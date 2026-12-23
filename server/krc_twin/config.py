"""Configuration: a YAML profile plus environment variables for secrets and overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel as _PydanticModel
from pydantic import ConfigDict, Field, field_validator


class BaseModel(_PydanticModel):
    # a misspelt limit or timeout must be an error, not silently the default
    model_config = ConfigDict(extra="forbid")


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
    publishing_interval_ms: float = 50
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


SignalType = Literal["number", "bool", "string", "datetime"]


class DiscoveredSignal(BaseModel):
    """An optional signal found by its standard BrowseName (OPC 40010-1), never by a guessed node id."""
    browse_name: str
    type: SignalType = "number"
    unit: str | None = None


class ConditionConfig(BaseModel):
    # siblings of each axis's ActualPosition (the axis ParameterSet)
    axis: dict[str, DiscoveredSignal] = {}
    # siblings of each motor's MotorTemperature (the motor ParameterSet)
    motor: dict[str, DiscoveredSignal] = {}
    # ParameterSet of the motion device (the object that owns the Axes folder)
    motion_device: dict[str, DiscoveredSignal] = {}
    # searched (breadth-first, bounded) under the device components folder
    controller: dict[str, DiscoveredSignal] = {}
    search_depth: int = Field(4, ge=1, le=8)


class ExternalSignal(BaseModel):
    node: str                     # node id template, may use {namespace} placeholders
    type: SignalType = "number"
    unit: str | None = None
    joint: str | None = None      # which axis this sensor belongs to, if any


class ExternalSource(BaseModel):
    """A second OPC UA server, e.g. an IO-Link gateway carrying vibration sensors."""
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
    endpoint: str
    simulated: bool = False
    username_env: str | None = None
    password_env: str | None = None
    namespaces: dict[str, NamespaceRef] = {}
    signals: dict[str, ExternalSignal]
    connect_timeout_s: float = 5.0
    heartbeat_interval_s: float = 1.0
    stale_after_s: float = 5.0
    publishing_interval_ms: float = 500

    @property
    def username(self) -> str | None:
        return os.environ.get(self.username_env) if self.username_env else None

    @property
    def password(self) -> str | None:
        return os.environ.get(self.password_env) if self.password_env else None


class HealthConfig(BaseModel):
    window_s: float = Field(60, gt=0)          # feature window
    baseline_windows: int = Field(240, ge=5)   # healthy windows needed before drift alerts
    thermal_tau_s: float = Field(600, gt=0)    # motor thermal time constant used by the model
    watch_z: float = 4.0
    alarm_z: float = 6.0
    persist_windows: int = Field(3, ge=1)      # consecutive windows before raising
    motor_temp_alarm_c: float = 110.0          # hard limits (vendor values go here)
    load_rate_alarm_pct: float = 100.0
    cabinet_temp_alarm_c: float = 55.0
    trend_bucket_s: float = Field(60, gt=0)    # aggregation bucket for long-term trends
    db: Path = Path("data/condition.sqlite")
    retention_days: int = 365


class StreamConfig(BaseModel):
    rate_hz: float = Field(20, gt=0, le=200)
    history_s: float = Field(300, gt=0)


class Settings(BaseModel):
    controller: ControllerConfig
    namespaces: dict[str, NamespaceRef]
    joints: JointsConfig
    device: DeviceConfig = DeviceConfig()
    stream: StreamConfig = StreamConfig()
    condition: ConditionConfig = ConditionConfig()
    external_sources: list[ExternalSource] = []
    health: HealthConfig = HealthConfig()
    recordings_dir: Path = Path("recordings")
    robot_profile: str = "kr16_2"

    @field_validator("namespaces")
    @classmethod
    def _namespaces_nonempty(cls, v: dict[str, NamespaceRef]) -> dict[str, NamespaceRef]:
        if not v:
            raise ValueError("at least one namespace must be defined")
        return v


DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "krc5.yaml"


def load_settings(path: str | Path | None = None) -> Settings:
    """Load a profile. ``KRC_TWIN_CONFIG`` selects the file, ``KRC_ENDPOINT`` overrides the endpoint."""
    path = Path(path or os.environ.get("KRC_TWIN_CONFIG") or DEFAULT_CONFIG)
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    settings = Settings.model_validate(raw)
    if ep := os.environ.get("KRC_ENDPOINT"):
        settings.controller.endpoint = ep
    base = path.parent.parent
    if not settings.recordings_dir.is_absolute():
        settings.recordings_dir = (base / settings.recordings_dir).resolve()
    if not settings.health.db.is_absolute():
        settings.health.db = (base / settings.health.db).resolve()
    return settings
