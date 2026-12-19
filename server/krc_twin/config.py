"""Configuration: a YAML profile plus environment variables for secrets and overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator


class NamespaceRef(BaseModel):
    uri: str | None = None
    fallback_index: int


class ControllerConfig(BaseModel):
    endpoint: str
    username_env: str = "KRC_OPCUA_USER"
    password_env: str = "KRC_OPCUA_PASSWORD"
    security: str = "None"
    connect_timeout_s: float = 5.0
    session_timeout_s: float = 30.0
    sampling_interval_ms: float = 50
    publishing_interval_ms: float = 100
    heartbeat_interval_s: float = 1.0
    stale_after_s: float = 3.0
    reconnect_min_s: float = 0.5
    reconnect_max_s: float = 30.0

    @property
    def username(self) -> str | None:
        return os.environ.get(self.username_env) or None

    @property
    def password(self) -> str | None:
        return os.environ.get(self.password_env) or None


class JointsConfig(BaseModel):
    count: int = Field(6, ge=1, le=12)
    position: str
    motor_temperature: str | None = None
    default_position_unit: Literal["deg", "rad"] = "deg"


class DeviceConfig(BaseModel):
    manufacturer: str | None = None
    model: str | None = None
    user_level: str | None = None
    components_folder: str | None = None


class StreamConfig(BaseModel):
    rate_hz: float = Field(20, gt=0, le=200)
    history_s: float = Field(300, gt=0)


class Settings(BaseModel):
    controller: ControllerConfig
    namespaces: dict[str, NamespaceRef]
    joints: JointsConfig
    device: DeviceConfig = DeviceConfig()
    stream: StreamConfig = StreamConfig()
    recordings_dir: Path = Path("recordings")
    robot_profile: str = "kr6_r900_sixx"

    @field_validator("namespaces")
    @classmethod
    def _namespaces_nonempty(cls, v: dict[str, NamespaceRef]) -> dict[str, NamespaceRef]:
        if not v:
            raise ValueError("at least one namespace must be defined")
        return v


DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "krc4-observed.yaml"


def load_settings(path: str | Path | None = None) -> Settings:
    """Load a profile. ``KRC_TWIN_CONFIG`` selects the file, ``KRC_ENDPOINT`` overrides the endpoint."""
    path = Path(path or os.environ.get("KRC_TWIN_CONFIG") or DEFAULT_CONFIG)
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    settings = Settings.model_validate(raw)
    if ep := os.environ.get("KRC_ENDPOINT"):
        settings.controller.endpoint = ep
    if not settings.recordings_dir.is_absolute():
        settings.recordings_dir = (path.parent.parent / settings.recordings_dir).resolve()
    return settings
