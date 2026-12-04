"""Struktur data inti yang dipakai seluruh modul."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


def is_valid_number(value: Any) -> bool:
    """Return True only for finite real numbers (rejecting bool, str, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


@dataclass
class LoopConfig:
    """Definisi satu control loop pilot.

    Nilai `*_node` hanya dipakai pada mode live (OPC UA/historian).
    `pv_min`/`pv_max` dan `op_min`/`op_max` dipakai untuk validasi range
    serta normalisasi (span) algoritma deteksi.
    `thresholds` memungkinkan override ambang batas per loop tanpa mengubah kode.
    """

    tag: str
    name: str
    area: str
    pv_min: float
    pv_max: float
    op_min: float = 0.0
    op_max: float = 100.0
    unit: str = ""
    enabled: bool = True
    pv_node: str = ""
    sp_node: str = ""
    op_node: str = ""
    mode_node: str = ""
    sim_scenario: str = "normal"
    op_unit: str = "%"
    thresholds: dict[str, float] = field(default_factory=dict)

    @property
    def pv_span(self) -> float:
        return max(self.pv_max - self.pv_min, 1e-9)

    @property
    def op_span(self) -> float:
        return max(self.op_max - self.op_min, 1e-9)


@dataclass
class Sample:
    """Satu sampel dari sebuah loop pada satu waktu."""

    ts: Optional[datetime]
    tag: str
    pv: Optional[Any]
    sp: Optional[Any]
    op: Optional[Any]
    mode: Optional[str] = "UNKNOWN"
    quality: str = "Good"
    quality_reason: str = ""
    source_ts: Optional[datetime] = None

    @property
    def valid(self) -> bool:
        """Sampel dianggap valid bila timestamp ada, kualitas Good, serta PV/SP numerik finit.

        OP boleh kosong jika node OP tidak dikonfigurasi; bila OP terisi namun bukan angka
        finit (NaN/Inf/tipe salah), sampel dianggap tidak valid.
        """
        if self.ts is None or self.quality != "Good":
            return False
        if not (is_valid_number(self.pv) and is_valid_number(self.sp)):
            return False
        if self.op is not None and not is_valid_number(self.op):
            return False
        return True


@dataclass
class Detection:
    """Hasil satu algoritma deteksi."""

    kind: str
    badness: float           # 0..1, semakin tinggi semakin buruk
    triggered: bool
    severity: str            # Alarm / Warning / Normal
    metrics: dict = field(default_factory=dict)


@dataclass
class LoopStatus:
    """Ringkasan kondisi terbaru sebuah loop."""

    tag: str
    ts: datetime
    pi: float
    status: str
    worst_kind: str
    detail: dict = field(default_factory=dict)
