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
import os
import secrets
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .bridge import KrcBridge
from .config import Settings
from .profile import forward_kinematics
from .recorder import History, Recorder, RecordingError, frame_from_snapshot, motion_stats

log = logging.getLogger(__name__)


class StartRecording(BaseModel):
    name: str = Field("", max_length=80)


def create_app(settings: Settings, bridge: KrcBridge | None = None) -> FastAPI:
    bridge = bridge or KrcBridge(settings)
    history = History(settings.stream.rate_hz, settings.stream.history_s)
    recorder = Recorder(settings.recordings_dir, bridge.joints)
    clients: set[asyncio.Queue[str]] = set()
    token = os.environ.get("KRC_TWIN_API_TOKEN") or None
    latest: dict[str, Any] = {}

    async def pump() -> None:
        period = 1.0 / settings.stream.rate_hz
        loop = asyncio.get_running_loop()
        next_t = loop.time()
        while True:
            next_t += period
            try:
                snap = bridge.snapshot()
                frame = frame_from_snapshot(snap)
                history.append(frame)
                recorder.tick(frame)
                snap["recording"] = recorder.status()
                latest.clear()
                latest.update(snap)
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
        await bridge.start()
        task = asyncio.create_task(pump(), name="stream-pump")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if recorder.active:
                recorder.stop(reason="server shutdown")
            await bridge.stop()

    app = FastAPI(title="krc-twin", version="0.2.0", lifespan=lifespan,
                  description="Read-only OPC UA bridge and digital twin for KUKA KRC controllers.")
    origins = [o.strip() for o in os.environ.get("KRC_TWIN_CORS", "http://localhost:3000,http://127.0.0.1:3000").split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"],
                       allow_headers=["Authorization", "Content-Type"])
    app.state.bridge, app.state.recorder, app.state.history = bridge, recorder, history

    def check(provided: str | None) -> None:
        if token and not (provided and secrets.compare_digest(provided, token)):
            raise HTTPException(401, "missing or invalid API token")

    def auth(request: Request) -> None:
        h = request.headers.get("authorization", "")
        check(h[7:] if h.lower().startswith("bearer ") else None)

    def current() -> dict[str, Any]:
        return dict(latest) if latest else bridge.snapshot()

    @app.get("/api/health")
    def health() -> JSONResponse:
        """Liveness of this process plus a summary; 503 when the controller link is down or stale."""
        c = bridge.conn
        ok = c.state == "connected" and not bridge.stale
        body = {"status": "ok" if ok else ("degraded" if c.state == "connected" else "down"),
                "controller": c.state, "stale": bridge.stale, "last_error": c.last_error,
                "last_error_kind": c.last_error_kind, "read_only": True}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/api/state", dependencies=[Depends(auth)])
    def state() -> dict[str, Any]:
        return current()

    @app.get("/api/profile", dependencies=[Depends(auth)])
    def profile() -> dict[str, Any]:
        p = bridge.profile
        return {**p.raw, "home_points": forward_kinematics(p, list(p.home_deg))}

    @app.get("/api/history", dependencies=[Depends(auth)])
    def get_history(seconds: float = Query(60, gt=0, le=3600)) -> dict[str, Any]:
        frames = history.since(seconds)
        return {"joints": bridge.joints, "frames": [f.to_json() for f in frames],
                "stats": motion_stats(frames, bridge.joints)}

    @app.get("/api/recordings", dependencies=[Depends(auth)])
    def list_recordings() -> dict[str, Any]:
        return {"active": recorder.status(), "recordings": recorder.list()}

    @app.post("/api/recordings", dependencies=[Depends(auth)], status_code=201)
    def start_recording(body: StartRecording) -> dict[str, Any]:
        ctx = {"endpoint": settings.controller.endpoint, "robot_profile": bridge.profile.id,
               "profile_verified": bridge.profile.verified, "rate_hz": settings.stream.rate_hz,
               "device": bridge.device, "namespaces": bridge.conn.namespaces,
               "calibration": [{"name": j.name, "sign": j.sign, "offset_deg": j.offset_deg}
                               for j in bridge.profile.joints]}
        try:
            return recorder.start(body.name, ctx)
        except RecordingError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/recordings/stop", dependencies=[Depends(auth)])
    def stop_recording() -> dict[str, Any]:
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
        step = max(1, len(frames) // max_frames)
        return {"meta": meta, "stats": motion_stats(frames, bridge.joints),
                "decimation": step, "frames": [f.to_json() for f in frames[::step]]}

    @app.get("/api/recordings/{rid}/twin.csv", dependencies=[Depends(auth)])
    def export_twin(rid: str) -> PlainTextResponse:
        text, kept, dropped = _get(rid, lambda: recorder.export_twin_csv(rid, bridge.profile))
        return PlainTextResponse(text, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{rid}-twin.csv"',
            "X-Frames-Kept": str(kept), "X-Frames-Dropped": str(dropped)})

    @app.websocket("/ws/state")
    async def ws_state(ws: WebSocket, token_q: str | None = Query(None, alias="token")) -> None:
        if token and not (token_q and secrets.compare_digest(token_q, token)):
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
    """Wrap an app's lifespan so a simulated KRC starts before the bridge and stops after it."""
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
