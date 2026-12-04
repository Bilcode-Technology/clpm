"""Konfigurasi terpusat (Fase 1: Initiation & Feasibility Study).

Semua parameter dan mapping loop dapat dikonfigurasi melalui environment
variable dan file konfigurasi JSON eksternal (CLPM_LOOPS_FILE) tanpa
mengubah kode sumber maupun menyimpan kredensial/IP sensitif di repo.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from .models import LoopConfig

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("CLPM_DATA_DIR", BASE_DIR / "data"))


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


@dataclass
class DetectorSettings:
    """Ambang batas algoritma. Semua rasio terhadap span PV kecuali disebut lain.

    Catatan: Ambang batas dan bobot Performance Index bersifat provisional dan
    dapat dikalibrasi oleh tim Control/Instrumentation Engineer per plant/loop.
    """

    window_seconds: int = int(_env_float("CLPM_WINDOW_SECONDS", 300))
    min_samples: int = int(_env_float("CLPM_MIN_SAMPLES", 30))

    # Deviasi: |PV-SP| / span_pv serta syarat durasi agar spike singkat tidak memicu alarm
    deviation_band: float = _env_float("CLPM_DEV_BAND", 0.03)
    deviation_threshold: float = _env_float("CLPM_DEV_THRESHOLD", 0.03)
    deviation_min_duration_s: float = _env_float("CLPM_DEV_MIN_DURATION_S", 15.0)
    deviation_min_duration_frac: float = _env_float("CLPM_DEV_MIN_DURATION_FRAC", 0.25)

    # Osilasi: amplitudo dominan / span_pv, pada pita frekuensi 0.005-0.1 Hz
    oscillation_threshold: float = _env_float("CLPM_OSC_THRESHOLD", 0.02)
    oscillation_min_cycles: float = _env_float("CLPM_OSC_MIN_CYCLES", 2.0)
    oscillation_min_regularity: float = _env_float("CLPM_OSC_MIN_REGULARITY", 0.22)
    oscillation_fmin: float = _env_float("CLPM_OSC_FMIN", 0.005)
    oscillation_fmax: float = _env_float("CLPM_OSC_FMAX", 0.1)

    # Saturasi: fraksi waktu & durasi OP menempel di batas op_min/op_max
    saturation_tolerance: float = _env_float("CLPM_SAT_TOL", 0.02)
    saturation_threshold: float = _env_float("CLPM_SAT_THRESHOLD", 0.30)
    saturation_min_duration_s: float = _env_float("CLPM_SAT_MIN_DURATION_S", 15.0)

    # Mode Auto/Manual
    manual_threshold: float = _env_float("CLPM_MANUAL_THRESHOLD", 0.10)
    max_mode_gap_seconds: float = _env_float("CLPM_MAX_MODE_GAP_S", 30.0)

    # Data tidak valid & stale
    invalid_threshold: float = _env_float("CLPM_INVALID_THRESHOLD", 0.10)
    stale_seconds: float = _env_float("CLPM_STALE_SECONDS", 30.0)
    range_margin_pct: float = _env_float("CLPM_RANGE_MARGIN_PCT", 0.0)

    # Bobot kontribusi tiap detektor terhadap Performance Index (provisional)
    weights: dict = field(default_factory=lambda: {
        "deviation": 0.30,
        "oscillation": 0.25,
        "saturation": 0.20,
        "mode": 0.15,
        "invalid": 0.10,
    })

    # Ambang severity berdasarkan badness
    warning_at: float = _env_float("CLPM_WARNING_AT", 0.33)
    alarm_at: float = _env_float("CLPM_ALARM_AT", 0.66)

    # Frekuensi analisis (detik)
    analyze_interval: int = int(_env_float("CLPM_ANALYZE_INTERVAL", 10))

    # Retensi penyimpanan
    raw_retention_hours: int = int(_env_float("CLPM_RAW_RETENTION_HOURS", 72))

    def for_loop(self, loop: LoopConfig) -> DetectorSettings:
        """Gabungkan konfigurasi global dengan override spesifik per loop."""
        if not loop.thresholds:
            return self
        allowed = {
            "window_seconds", "min_samples",
            "deviation_band", "deviation_threshold",
            "deviation_min_duration_s", "deviation_min_duration_frac",
            "oscillation_threshold", "oscillation_min_cycles",
            "oscillation_min_regularity", "oscillation_fmin", "oscillation_fmax",
            "saturation_tolerance", "saturation_threshold", "saturation_min_duration_s",
            "manual_threshold", "max_mode_gap_seconds",
            "invalid_threshold", "stale_seconds", "range_margin_pct",
            "warning_at", "alarm_at",
        }
        overrides = {k: v for k, v in loop.thresholds.items() if k in allowed}
        if not overrides:
            return self
        return replace(self, **overrides)


@dataclass
class AcquisitionSettings:
    source: str = _env_str("CLPM_SOURCE", "simulator")   # simulator | opcua
    opc_url: str = _env_str("CLPM_OPC_URL", "")
    opc_user: str = _env_str("CLPM_OPC_USER", "")
    opc_password: str = _env_str("CLPM_OPC_PASSWORD", "")
    poll_interval: float = _env_float("CLPM_POLL_INTERVAL", 1.0)
    connect_timeout: float = _env_float("CLPM_OPC_TIMEOUT", 5.0)
    max_reconnect_delay: float = _env_float("CLPM_OPC_MAX_BACKOFF", 30.0)


@dataclass
class NotificationSettings:
    enabled: bool = os.getenv("CLPM_NOTIFY", "1") == "1"
    min_severity: str = _env_str("CLPM_NOTIFY_MIN_SEVERITY", "Warning")
    cooldown_seconds: int = int(_env_float("CLPM_NOTIFY_COOLDOWN", 900))
    telegram_token: str = _env_str("CLPM_TELEGRAM_TOKEN", "")
    telegram_chat: str = _env_str("CLPM_TELEGRAM_CHAT", "")
    webhook_url: str = _env_str("CLPM_WEBHOOK_URL", "")


@dataclass
class Settings:
    db_path: Path = Path(os.getenv("CLPM_DB", DATA_DIR / "clpm.sqlite3"))
    loops_file: str = _env_str("CLPM_LOOPS_FILE", "")
    detectors: DetectorSettings = field(default_factory=DetectorSettings)
    acquisition: AcquisitionSettings = field(default_factory=AcquisitionSettings)
    notifications: NotificationSettings = field(default_factory=NotificationSettings)
    dashboard_host: str = _env_str("CLPM_HOST", "0.0.0.0")
    dashboard_port: int = int(_env_float("CLPM_PORT", 8051))
    plant: str = _env_str("CLPM_PLANT", "Pilot Plant - Process Control")


DEFAULT_PILOT_LOOPS: list[LoopConfig] = [
    LoopConfig("TI-1025", "Kiln Inlet Temperature", "Kiln", 900, 1300, unit="degC",
               sim_scenario="deviation"),
    LoopConfig("PI-3401", "Calciner Pressure", "Calciner", 100, 200, unit="kPa",
               sim_scenario="oscillation"),
    LoopConfig("FI-2103", "Coal Mill Feed Flow", "Raw Mill", 0, 400, unit="t/h",
               sim_scenario="saturation"),
    LoopConfig("TI-2208", "Cooler Inlet Temp", "Cooler", 100, 300, unit="degC",
               sim_scenario="slow"),
    LoopConfig("PV-1187", "Kiln Hood Pressure", "Kiln", 0, 100, unit="kPa",
               sim_scenario="normal"),
    LoopConfig("LI-4120", "Raw Mill Level", "Raw Mill", 0, 100, unit="%",
               sim_scenario="invalid"),
]


def load_loops(path: Optional[Path | str] = None) -> list[LoopConfig]:
    """Muat daftar control loop dari file JSON eksternal jika tersedia."""
    cfg_path = path or os.getenv("CLPM_LOOPS_FILE", "")
    if not cfg_path:
        return [replace(l) for l in DEFAULT_PILOT_LOOPS]
    p = Path(cfg_path)
    if not p.exists():
        raise FileNotFoundError(f"Loop configuration file not found: {p}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("loops", [])
    loops: list[LoopConfig] = []
    for item in raw:
        loops.append(LoopConfig(
            tag=str(item["tag"]),
            name=str(item.get("name", item["tag"])),
            area=str(item.get("area", "General")),
            pv_min=float(item["pv_min"]),
            pv_max=float(item["pv_max"]),
            op_min=float(item.get("op_min", 0.0)),
            op_max=float(item.get("op_max", 100.0)),
            unit=str(item.get("unit", "")),
            enabled=bool(item.get("enabled", True)),
            pv_node=str(item.get("pv_node", "")),
            sp_node=str(item.get("sp_node", "")),
            op_node=str(item.get("op_node", "")),
            mode_node=str(item.get("mode_node", "")),
            sim_scenario=str(item.get("sim_scenario", "normal")),
            op_unit=str(item.get("op_unit", "%")),
            thresholds=dict(item.get("thresholds", {})),
        ))
    return loops


PILOT_LOOPS: list[LoopConfig] = load_loops()
SETTINGS = Settings()
