"""HTTP + WebSocket API in front of the bridge.

Security defaults: binds to localhost (see cli.py), CORS limited to the dashboard origin, and an
optional bearer token (``KRC_TWIN_API_TOKEN``) required on every route except /api/health.
Nothing in this API can move the robot or write to the controller.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import secrets
import time
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import wear
from .bridge import KrcBridge
from .config import Settings
from .health import HealthEngine
from .profile import forward_kinematics
from .recorder import History, Recorder, RecordingError, frame_from_snapshot, motion_stats
from .trends import TrendStore

log = logging.getLogger(__name__)


class StartRecording(BaseModel):
    name: str = Field("", max_length=80)


class WearRequest(BaseModel):
    kind: str = Field("gearbox", pattern="^(gearbox|fan)$")
    axis: int = Field(3, ge=1, le=6)
    ramp_s: float = Field(300, gt=0, le=7 * 86400)
    severity: float = Field(0.6, gt=0, le=1.0)


class OriginGuard:
    """Refuse browser requests from other sites that CORS does not stop.

    CORS only hides responses. A web page anywhere could still open the WebSocket on localhost, or send
    a POST without a body (stop a recording, forget the baseline). Browsers always name the page's
    origin on both; clients that are not browsers send none and are let through.
    """

    def __init__(self, app: Any, origins: list[str]) -> None:
        self.app, self.origins = app, origins

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        guarded = scope["type"] == "websocket" or (scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS"))
        origin = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"origin"), None)
        if guarded and origin is not None and origin not in self.origins and "*" not in self.origins:
            if scope["type"] == "websocket":
                await receive()
                await send({"type": "websocket.close", "code": 4403, "reason": "origin not allowed"})
            else:
                await JSONResponse({"detail": f"origin {origin} not allowed (KRC_TWIN_CORS)"}, 403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _same(provided: str | None, token: str) -> bool:
    return bool(provided) and secrets.compare_digest(provided.encode(), token.encode())


def vibration_map(settings: Settings) -> dict[str, dict[str, str]]:
    """joint -> {feature: signal key} for external signals tagged with a joint."""
    out: dict[str, dict[str, str]] = {}
    for src in settings.external_sources:
        for key, sig in src.signals.items():
            if sig.joint:
                out.setdefault(sig.joint, {})[key.split(".")[-1]] = f"{src.name}.{key}"
    return out


def create_app(settings: Settings, bridge: KrcBridge | None = None) -> FastAPI:
    bridge = bridge or KrcBridge(settings)
    history = History(settings.stream.rate_hz, settings.stream.history_s)
    recorder = Recorder(settings.recordings_dir, bridge.joints)
    clients: set[asyncio.Queue[str]] = set()
    token = os.environ.get("KRC_TWIN_API_TOKEN") or None
    hc = settings.health
    store = TrendStore(hc.db, bucket_s=hc.trend_bucket_s, retention_days=hc.retention_days)
    engine = HealthEngine(hc, bridge.joints, vibration_map(settings), sample_hz=settings.stream.rate_hz)
    # A baseline belongs to one robot and one way of computing the features.
    endpoint = settings.controller.endpoint
    baseline_key = f"baseline2:{endpoint}:{bridge.profile.id}:{hc.window_s}:{hc.thermal_tau_s}"
    engine.load_baseline(store.get(baseline_key))
    previous = store.get("endpoint")
    if previous != endpoint:
        store.put("endpoint", endpoint)
        if previous:
            store.add_event(time.time(), "info", "system", None,
                            f"controller changed from {previous} to {endpoint}: earlier trends and events are from the old one")

    def condition_tick() -> None:
        t = time.time()
        sample = bridge.numeric_sample()
        events = engine.ingest(t, sample)   # first: a full disk must not stop the monitoring
        try:
            store.add(t, sample)
            for ev in events:
                store.add_event(ev.t, ev.level, ev.scope, ev.feature, ev.message, ev.data)
            if events and not engine.learning:   # the baseline, and which alarms are up, survive a restart
                store.put(baseline_key, engine.baseline_state())
        except Exception as exc:
            store.error = f"{type(exc).__name__}: {exc}"
            log.exception("trend store error")

    def full_snapshot() -> dict[str, Any]:
        snap = bridge.snapshot()
        snap["recording"] = recorder.status()
        st = engine.state()
        snap["condition"] = {"learning": st["learning"], "baseline_done": st["baseline_done"],
                             "baseline_needed": st["baseline_needed"],
                             "levels": {k: v["level"] for k, v in st["scopes"].items()}}
        return snap

    async def pump() -> None:
        period = 1.0 / settings.stream.rate_hz
        loop = asyncio.get_running_loop()
        next_t = loop.time()
        while True:
            next_t += period
            try:   # condition monitoring and recording must never cost the real-time twin its frames
                condition_tick()
            except Exception:
                log.exception("condition monitoring error")
            try:
                snap = full_snapshot()
                frame = frame_from_snapshot(snap)
                history.append(frame)
                try:
                    recorder.tick(frame)
                except Exception as exc:   # e.g. disk full
                    log.exception("recording stopped")
                    with contextlib.suppress(Exception):
                        recorder.stop(reason=f"failed: {type(exc).__name__}: {exc}")
                msg = json.dumps(snap, default=str)
                for q in list(clients):
                    if q.full():  # slow client: drop its oldest frame rather than block everyone
                        with contextlib.suppress(asyncio.QueueEmpty):
                            q.get_nowait()
                    q.put_nowait(msg)
            except Exception:  # the pump must never die
                log.exception("stream pump error")
            await asyncio.sleep(max(0.0, next_t - loop.time()))
            if loop.time() - next_t > 1.0:  # fell far behind (e.g. laptop sleep): resync
                next_t = loop.time()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        recorder.recover()
        await bridge.start()
        task = asyncio.create_task(pump(), name="stream-pump")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if recorder.active:
                with contextlib.suppress(OSError):
                    recorder.stop(reason="server shutdown")
            await bridge.stop()   # first, so that a store error cannot leave the session open
            store.close()

    app = FastAPI(title="krc-twin", version="0.2.0", lifespan=lifespan,
                  description="Read-only OPC UA bridge and digital twin for KUKA KRC controllers.")
    origins = [o.strip() for o in os.environ.get("KRC_TWIN_CORS", "http://localhost:3000,http://127.0.0.1:3000").split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"],
                       allow_headers=["Authorization", "Content-Type"])
    app.add_middleware(OriginGuard, origins=origins)
    app.state.bridge, app.state.recorder, app.state.history = bridge, recorder, history
    app.state.engine, app.state.store = engine, store

    def check(provided: str | None) -> None:
        if token and not _same(provided, token):
            raise HTTPException(401, "missing or invalid API token")

    def auth(request: Request) -> None:
        h = request.headers.get("authorization", "")
        check(h[7:] if h.lower().startswith("bearer ") else None)

    app.state.auth_dep = auth

    # Routes that touch live state are async: they run on the event loop, so they cannot race the pump.

    @app.get("/api/health")
    async def health() -> JSONResponse:
        """Liveness of this process plus a summary; 503 when the controller link is down or stale."""
        c = bridge.conn
        ok = c.state == "connected" and not bridge.stale
        body = {"status": "ok" if ok else ("degraded" if c.state == "connected" else "down"),
                "controller": c.state, "stale": bridge.stale, "last_error": c.last_error,
                "last_error_kind": c.last_error_kind, "read_only": True}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/api/state", dependencies=[Depends(auth)])
    async def state() -> dict[str, Any]:
        return full_snapshot()

    @app.get("/api/profile", dependencies=[Depends(auth)])
    def profile() -> dict[str, Any]:
        p = bridge.profile
        return {**p.raw, "home_points": forward_kinematics(p, list(p.home_deg))}

    @app.get("/api/history", dependencies=[Depends(auth)])
    async def get_history(seconds: float = Query(60, gt=0, le=3600)) -> dict[str, Any]:
        frames = history.since(seconds)
        return {"joints": bridge.joints, "frames": [f.to_json() for f in frames],
                "stats": motion_stats(frames, bridge.joints)}

    @app.get("/api/recordings", dependencies=[Depends(auth)])
    def list_recordings() -> dict[str, Any]:
        return {"active": recorder.status(), "recordings": recorder.list()}

    @app.post("/api/recordings", dependencies=[Depends(auth)], status_code=201)
    async def start_recording(body: StartRecording) -> dict[str, Any]:
        ctx = {"endpoint": settings.controller.endpoint, "robot_profile": bridge.profile.id,
               "profile_verified": bridge.profile.verified, "rate_hz": settings.stream.rate_hz,
               "device": bridge.device, "namespaces": bridge.conn.namespaces,
               "calibration": [{"name": j.name, "sign": j.sign, "offset_deg": j.offset_deg}
                               for j in bridge.profile.joints]}
        try:
            return recorder.start(body.name, ctx)
        except RecordingError as e:
            raise HTTPException(409, str(e)) from e
        except OSError as e:
            raise HTTPException(500, f"cannot write the recording: {e}") from e

    @app.post("/api/recordings/stop", dependencies=[Depends(auth)])
    async def stop_recording() -> dict[str, Any]:
        try:
            return recorder.stop()
        except RecordingError as e:
            raise HTTPException(409, str(e)) from e

    def _get(rid: str, fn):  # noqa: ANN001
        try:
            return fn()
        except RecordingError as e:
            raise HTTPException(400, str(e)) from e
        except FileNotFoundError as e:
            raise HTTPException(404, f"no recording {rid}") from e

    @app.get("/api/recordings/{rid}", dependencies=[Depends(auth)])
    def get_recording(rid: str, max_frames: int = Query(2000, ge=10, le=100_000)) -> dict[str, Any]:
        meta = _get(rid, lambda: recorder.meta(rid))
        frames = _get(rid, lambda: list(recorder.frames(rid)))
        step = max(1, math.ceil(len(frames) / max_frames))
        return {"meta": meta, "stats": motion_stats(frames, bridge.joints),
                "decimation": step, "frames": [f.to_json() for f in frames[::step]]}

    @app.get("/api/recordings/{rid}/twin.csv", dependencies=[Depends(auth)])
    def export_twin(rid: str) -> PlainTextResponse:
        text, kept, dropped = _get(rid, lambda: recorder.export_twin_csv(rid, bridge.profile))
        return PlainTextResponse(text, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{rid}-twin.csv"',
            "X-Frames-Kept": str(kept), "X-Frames-Dropped": str(dropped)})

    # ---------------- condition monitoring ----------------

    @app.get("/api/condition", dependencies=[Depends(auth)])
    async def condition() -> dict[str, Any]:
        """Health per axis and controller, what the controller offers, and external sensor status."""
        snap = bridge.snapshot()
        return {**engine.state(), "discovery": bridge.discovery, "stale": snap["stale"], "storage_error": store.error,
                "vibration_configured": bool(vibration_map(settings)),
                "external": snap.get("external", {}), "controller": snap.get("controller", {}),
                "robot": snap.get("robot", {})}

    @app.get("/api/condition/signals", dependencies=[Depends(auth)])
    def trend_signals() -> dict[str, Any]:
        return {"signals": store.signals(), "bucket_s": store.bucket_s}

    @app.get("/api/condition/trend", dependencies=[Depends(auth)])
    def trend(signal: str = Query(..., max_length=120), hours: float = Query(24, gt=0, le=24 * 365),
              max_points: int = Query(500, ge=10, le=5000)) -> dict[str, Any]:
        now = time.time()
        since = now - hours * 3600
        return {"signal": signal, "bucket_s": store.bucket_s, "now": now,
                "point_s": store.point_s(since, now, max_points),
                "points": store.series(signal, since, now, max_points)}

    @app.get("/api/condition/events", dependencies=[Depends(auth)])
    def events(hours: float = Query(24 * 7, gt=0, le=24 * 365), limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
        return {"events": store.events(time.time() - hours * 3600, limit)}

    @app.post("/api/condition/baseline/reset", dependencies=[Depends(auth)])
    async def reset_baseline() -> dict[str, Any]:
        """Forget the learned healthy baseline (e.g. after maintenance or a program change) and relearn."""
        nonlocal engine
        store.delete(baseline_key)
        engine = HealthEngine(hc, bridge.joints, vibration_map(settings), sample_hz=settings.stream.rate_hz)
        app.state.engine = engine
        store.add_event(time.time(), "info", "system", None, "baseline reset by user; relearning", {})
        return engine.state()

    # ---------------- a real wear experiment, replayed (not this robot) ----------------

    @app.get("/api/wear", dependencies=[Depends(auth)])
    def wear_summary() -> dict[str, Any]:
        return wear.summary()

    @app.get("/api/wear/{op}", dependencies=[Depends(auth)])
    def wear_replay(op: str) -> dict[str, Any]:
        if op not in wear.experiment()["runs"]:
            raise HTTPException(404, "unknown operation")
        return wear.replay(op)

    @app.websocket("/ws/state")
    async def ws_state(ws: WebSocket, token_q: str | None = Query(None, alias="token")) -> None:
        if token and not _same(token_q, token):
            await ws.close(code=4401)
            return
        await ws.accept()
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=4)
        clients.add(q)
        try:
            while True:
                await ws.send_text(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            clients.discard(q)

    return app


def with_simulator(app: FastAPI, sim: Any) -> FastAPI:
    """Wrap an app's lifespan so a simulated KRC starts before the bridge and stops after it.

    Also adds /api/sim/* routes that only exist in simulator mode: they change the in-process
    simulation (e.g. inject gearbox wear), never a controller.
    """
    krc = getattr(sim, "krc", sim)
    deps = [Depends(app.state.auth_dep)]

    @app.get("/api/sim", dependencies=deps)
    def sim_info() -> dict[str, Any]:
        return {"simulated": True, "wear": [w.__dict__ for w in krc.model.wear], "sim_time_s": krc.model.s.t}

    @app.post("/api/sim/wear", dependencies=deps)
    def sim_wear(body: WearRequest) -> dict[str, Any]:
        from .sim_model import Wear

        krc.add_wear(Wear(kind=body.kind, axis=body.axis, ramp_s=body.ramp_s, severity=body.severity))
        return sim_info()

    @app.post("/api/sim/wear/clear", dependencies=deps)
    def sim_wear_clear() -> dict[str, Any]:
        krc.clear_wear()
        return sim_info()

    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a: FastAPI):
        await sim.start()
        try:
            async with inner(a):
                yield
        finally:
            await sim.stop()

    app.router.lifespan_context = lifespan
    app.state.sim = sim
    return app
