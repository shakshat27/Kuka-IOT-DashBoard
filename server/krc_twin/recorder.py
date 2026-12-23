"""Rolling history and on-disk recordings of real robot motion (the "real" half of real2sim)."""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .profile import RobotProfile

log = logging.getLogger(__name__)

RECORDING_ID = re.compile(r"^\d{8}T\d{6}Z(-[a-z0-9-]{1,40})?$")


@dataclass
class Frame:
    t: float
    stale: bool
    q_deg: list[float | None]
    temp_c: list[float | None]

    @property
    def complete(self) -> bool:
        return not self.stale and all(q is not None for q in self.q_deg)

    def to_json(self) -> dict[str, Any]:
        return {"t": round(self.t, 4), "stale": self.stale, "q_deg": self.q_deg, "temp_c": self.temp_c}


def frame_from_snapshot(snap: dict[str, Any]) -> Frame:
    q, temp = [], []
    for j in snap["joints"]:
        p = j["position_deg"]
        q.append(p["value"] if p["good"] else None)
        tc = j.get("motor_temperature_c")
        temp.append(tc["value"] if tc and tc["good"] else None)
    return Frame(t=snap["t"], stale=snap["stale"], q_deg=q, temp_c=temp)


class History:
    def __init__(self, rate_hz: float, seconds: float) -> None:
        self.frames: deque[Frame] = deque(maxlen=max(1, int(rate_hz * seconds)))

    def append(self, f: Frame) -> None:
        self.frames.append(f)

    def since(self, seconds: float) -> list[Frame]:
        if not self.frames:
            return []
        cutoff = self.frames[-1].t - seconds
        return [f for f in self.frames if f.t >= cutoff]


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:40].strip("-")


class RecordingError(RuntimeError):
    pass


@dataclass
class _Active:
    id: str
    meta: dict[str, Any]
    fh: io.TextIOWrapper
    writer: Any
    frames: int = 0
    incomplete: int = 0
    last_flush: float = field(default_factory=time.monotonic)


class Recorder:
    def __init__(self, directory: Path, joints: list[str], max_duration_s: float = 2 * 3600) -> None:
        self.dir = Path(directory)
        self.joints = joints
        self.max_duration_s = max_duration_s
        self.active: _Active | None = None

    def _columns(self) -> list[str]:
        return (["t", "stale"] + [f"{j}_deg" for j in self.joints]
                + [f"{j}_good" for j in self.joints] + [f"{j}_temp_c" for j in self.joints])

    def start(self, name: str, context: dict[str, Any]) -> dict[str, Any]:
        if self.active:
            raise RecordingError(f"recording {self.active.id} is already running")
        self.dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        slug = _slug(name)
        rid = f"{stamp}-{slug}" if slug else stamp
        if (self.dir / f"{rid}.csv").exists():
            raise RecordingError(f"recording {rid} already exists; wait a second and retry")
        meta = {"id": rid, "name": name, "started_at": time.time(), "stopped_at": None,
                "joints": self.joints, "units": {"position": "deg (controller convention)", "temp": "degC"},
                "columns": self._columns(), "frames": 0, "incomplete_frames": 0, **context}
        fh = open(self.dir / f"{rid}.csv", "w", newline="", encoding="utf-8")
        writer = csv.writer(fh)
        writer.writerow(self._columns())
        self.active = _Active(rid, meta, fh, writer)
        self._write_meta(meta)
        return meta

    def tick(self, f: Frame) -> None:
        a = self.active
        if not a:
            return
        a.writer.writerow([f"{f.t:.4f}", int(f.stale)]
                          + ["" if q is None else f"{q:.5f}" for q in f.q_deg]
                          + [int(q is not None) for q in f.q_deg]
                          + ["" if c is None else f"{c:.3f}" for c in f.temp_c])
        a.frames += 1
        a.incomplete += 0 if f.complete else 1
        if time.monotonic() - a.last_flush > 1.0:
            a.fh.flush()
            a.last_flush = time.monotonic()
        if time.time() - a.meta["started_at"] > self.max_duration_s:
            self.stop(reason="max duration reached")

    def stop(self, reason: str = "stopped by user") -> dict[str, Any]:
        a = self.active
        if not a:
            raise RecordingError("no recording is running")
        self.active = None
        a.fh.close()
        a.meta.update(stopped_at=time.time(), frames=a.frames, incomplete_frames=a.incomplete,
                      stop_reason=reason)
        self._write_meta(a.meta)
        return a.meta

    def status(self) -> dict[str, Any] | None:
        a = self.active
        if not a:
            return None
        return {"id": a.id, "frames": a.frames, "incomplete_frames": a.incomplete,
                "elapsed_s": round(time.time() - a.meta["started_at"], 1)}

    def _write_meta(self, meta: dict[str, Any]) -> None:
        tmp = self.dir / f"{meta['id']}.json.tmp"
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        tmp.replace(self.dir / f"{meta['id']}.json")

    def recover(self) -> None:
        """Close recordings that a crash or power cut left open, so they can be opened and exported."""
        for meta in self.list():
            if meta.get("stopped_at") or (self.active and self.active.id == meta["id"]):
                continue
            try:
                frames = list(self.frames(meta["id"]))
                meta.update(stopped_at=frames[-1].t if frames else meta["started_at"], frames=len(frames),
                            incomplete_frames=sum(not f.complete for f in frames),
                            stop_reason="interrupted: the bridge ended during the recording")
                self._write_meta(meta)
            except (OSError, RecordingError, KeyError, ValueError):
                log.warning("could not recover recording %s", meta.get("id"), exc_info=True)

    # ---------------- reading back ----------------

    def _path(self, rid: str, ext: str) -> Path:
        if not RECORDING_ID.match(rid):
            raise RecordingError(f"invalid recording id {rid!r}")
        p = self.dir / f"{rid}.{ext}"
        if not p.is_file():
            raise FileNotFoundError(rid)
        return p

    def list(self) -> list[dict[str, Any]]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json"), reverse=True):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def meta(self, rid: str) -> dict[str, Any]:
        return json.loads(self._path(rid, "json").read_text(encoding="utf-8"))

    def frames(self, rid: str) -> Iterator[Frame]:
        n = len(self.joints)
        with open(self._path(rid, "csv"), newline="", encoding="utf-8") as fh:
            reader = csv.reader(fh)
            next(reader, None)
            for row in reader:
                if len(row) < 2 + 3 * n:
                    continue  # truncated last line after a crash
                q = [float(v) if v else None for v in row[2:2 + n]]
                temp = [float(v) if v else None for v in row[2 + 2 * n:2 + 3 * n]]
                yield Frame(t=float(row[0]), stale=row[1] == "1", q_deg=q, temp_c=temp)

    def export_twin_csv(self, rid: str, profile: RobotProfile) -> tuple[str, int, int]:
        """Complete frames only, joint angles in the twin's radians, time from 0. Returns (csv, kept, dropped)."""
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["t"] + [f"{j.name}_rad" for j in profile.joints])
        kept = dropped = 0
        t0 = None
        for f in self.frames(rid):
            if not f.complete:
                dropped += 1
                continue
            t0 = f.t if t0 is None else t0
            w.writerow([f"{f.t - t0:.4f}"] + [f"{jc.to_twin_rad(q):.6f}" for jc, q in zip(profile.joints, f.q_deg)])
            kept += 1
        return buf.getvalue(), kept, dropped


SPEED_BASE_S = 0.2


def motion_stats(frames: list[Frame], joints: list[str]) -> dict[str, Any]:
    """Per-joint range and peak speed over complete frames; used to sanity-check a recording.

    Frames are taken on the bridge's clock while values arrive in publishing steps, so neighbouring
    frames can hold the same value and then jump. Speed is therefore measured over SPEED_BASE_S.
    """
    good = [f for f in frames if f.complete]
    stats: dict[str, Any] = {"frames": len(frames), "complete": len(good)}
    if len(good) < 2:
        return stats
    pairs, k = [], 0
    for b in good:
        while good[k + 1].t <= b.t - SPEED_BASE_S and good[k + 1] is not b:
            k += 1
        if b.t - good[k].t >= SPEED_BASE_S:
            pairs.append((good[k], b))
    for i, j in enumerate(joints):
        qs = [f.q_deg[i] for f in good]
        peak = 0.0
        for a, b in pairs:
            peak = max(peak, abs(b.q_deg[i] - a.q_deg[i]) / (b.t - a.t))
        stats[j] = {"min_deg": min(qs), "max_deg": max(qs), "peak_speed_dps": round(peak, 2)}
    stats["duration_s"] = round(good[-1].t - good[0].t, 3)
    return stats
