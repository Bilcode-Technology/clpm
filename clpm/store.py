"""Penyimpanan & query (Fase 2: Data Acquisition & Infrastructure).

Menggunakan SQLite (WAL) sebagai persistent storage agar data historis,
temuan, transisi mode, catatan kualitas data, dan notifikasi tetap bertahan
safer lintas restart aplikasi.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

from .models import LoopConfig, LoopStatus, Sample, is_valid_number
from .validation import normalize_mode, normalize_timestamp

logger = logging.getLogger(__name__)

ISO = "%Y-%m-%dT%H:%M:%S.%f"

SCHEMA = """
CREATE TABLE IF NOT EXISTS loops (
    tag       TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    area      TEXT NOT NULL,
    pv_min    REAL NOT NULL,
    pv_max    REAL NOT NULL,
    op_min    REAL NOT NULL,
    op_max    REAL NOT NULL,
    unit      TEXT,
    op_unit   TEXT,
    enabled   INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS samples (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,
    tag            TEXT NOT NULL,
    pv             REAL,
    sp             REAL,
    op             REAL,
    mode           TEXT,
    quality        TEXT,
    quality_reason TEXT,
    source_ts      TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_tag_ts ON samples(tag, ts);

CREATE TABLE IF NOT EXISTS quality_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    tag        TEXT NOT NULL,
    reason     TEXT NOT NULL,
    quality    TEXT NOT NULL,
    raw_pv     TEXT,
    raw_sp     TEXT,
    raw_op     TEXT,
    created_ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quality_events_tag_ts ON quality_events(tag, ts);

CREATE TABLE IF NOT EXISTS mode_transitions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tag         TEXT NOT NULL,
    from_mode   TEXT NOT NULL,
    to_mode     TEXT NOT NULL,
    ts          TEXT NOT NULL,
    prev_ts     TEXT,
    gap_seconds REAL DEFAULT 0.0,
    created_ts  TEXT NOT NULL,
    UNIQUE(tag, ts, from_mode, to_mode)
);
CREATE INDEX IF NOT EXISTS idx_mode_trans_tag_ts ON mode_transitions(tag, ts);

CREATE TABLE IF NOT EXISTS findings (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    tag                 TEXT NOT NULL,
    loop_name           TEXT,
    kind                TEXT NOT NULL,
    severity            TEXT NOT NULL,
    start_ts            TEXT NOT NULL,
    end_ts              TEXT,
    status              TEXT NOT NULL,           -- Open | Closed
    metrics             TEXT,                    -- JSON
    sp_ref              REAL,
    pv_ref              REAL,
    op_ref              REAL,
    detection_latency_s REAL,
    acknowledged        INTEGER NOT NULL DEFAULT 0,
    acknowledged_by     TEXT,
    acknowledged_at     TEXT,
    resolution_note     TEXT,
    created_ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_tag ON findings(tag, kind, status);

CREATE TABLE IF NOT EXISTS loop_status (
    tag        TEXT PRIMARY KEY,
    ts         TEXT NOT NULL,
    pi         REAL NOT NULL,
    status     TEXT NOT NULL,
    worst_kind TEXT,
    detail     TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tag        TEXT NOT NULL,
    kind       TEXT NOT NULL,
    severity   TEXT NOT NULL,
    message    TEXT,
    channel    TEXT,
    ts         TEXT NOT NULL,
    status     TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_tag ON notifications(tag, kind, ts);

CREATE TABLE IF NOT EXISTS system_health (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    component     TEXT NOT NULL,
    ok            INTEGER NOT NULL,
    message       TEXT,
    samples_count INTEGER DEFAULT 0,
    ts            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_health_comp_ts ON system_health(component, ts);
"""


def _dt(value: datetime) -> str:
    norm = normalize_timestamp(value) or datetime.now()
    return norm.strftime(ISO)


def _parse(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, ISO)
    except ValueError:
        return normalize_timestamp(datetime.fromisoformat(value))


def _safe_float(v) -> Optional[float]:
    return float(v) if is_valid_number(v) else None


class Store:
    """Akses SQLite yang aman dipakai lintas thread dengan dukungan migrasi aman."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _columns(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}

    def _migrate(self) -> None:
        loop_cols = self._columns("loops")
        if "op_unit" not in loop_cols:
            self._conn.execute("ALTER TABLE loops ADD COLUMN op_unit TEXT")

        sample_cols = self._columns("samples")
        if "quality_reason" not in sample_cols:
            self._conn.execute("ALTER TABLE samples ADD COLUMN quality_reason TEXT")
        if "source_ts" not in sample_cols:
            self._conn.execute("ALTER TABLE samples ADD COLUMN source_ts TEXT")

        # Deduplikasi baris (tag, ts) lama sebelum memasang unique index
        idx_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_samples_unique_tag_ts'"
        ).fetchone()
        if not idx_exists:
            self._conn.execute(
                "DELETE FROM samples WHERE id NOT IN ("
                "SELECT MIN(id) FROM samples GROUP BY tag, ts)"
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_samples_unique_tag_ts ON samples(tag, ts)"
            )

        finding_cols = self._columns("findings")
        for col, ddl in (
            ("loop_name", "TEXT"),
            ("sp_ref", "REAL"),
            ("pv_ref", "REAL"),
            ("op_ref", "REAL"),
            ("detection_latency_s", "REAL"),
            ("acknowledged", "INTEGER NOT NULL DEFAULT 0"),
            ("acknowledged_by", "TEXT"),
            ("acknowledged_at", "TEXT"),
            ("resolution_note", "TEXT"),
        ):
            if col not in finding_cols:
                self._conn.execute(f"ALTER TABLE findings ADD COLUMN {col} {ddl}")

    # ------------------------------------------------------------------ loops
    def upsert_loops(self, loops: Iterable[LoopConfig]) -> None:
        rows = [
            (l.tag, l.name, l.area, l.pv_min, l.pv_max, l.op_min, l.op_max,
             l.unit, l.op_unit, int(l.enabled))
            for l in loops
        ]
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT INTO loops(tag,name,area,pv_min,pv_max,op_min,op_max,unit,op_unit,enabled) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(tag) DO UPDATE SET name=excluded.name, area=excluded.area, "
                    "pv_min=excluded.pv_min, pv_max=excluded.pv_max, op_min=excluded.op_min, "
                    "op_max=excluded.op_max, unit=excluded.unit, op_unit=excluded.op_unit, "
                    "enabled=excluded.enabled",
                    rows,
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menyimpan konfigurasi loop")
                raise

    # ---------------------------------------------------------------- samples
    def insert_samples(self, samples: Iterable[Sample]) -> int:
        rows = []
        for s in samples:
            if s.ts is None:
                continue
            rows.append((
                _dt(s.ts),
                s.tag,
                _safe_float(s.pv),
                _safe_float(s.sp),
                _safe_float(s.op),
                normalize_mode(s.mode),
                s.quality or "Good",
                s.quality_reason or "",
                _dt(s.source_ts) if s.source_ts is not None else None,
            ))
        if not rows:
            return 0
        with self._lock:
            try:
                before = self._conn.total_changes
                self._conn.executemany(
                    "INSERT OR IGNORE INTO samples"
                    "(ts,tag,pv,sp,op,mode,quality,quality_reason,source_ts) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                self._conn.commit()
                return self._conn.total_changes - before
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menyimpan sampel ke SQLite")
                raise

    def recent_samples(self, tag: str, seconds: int, now: Optional[datetime] = None) -> list[Sample]:
        now = normalize_timestamp(now) or datetime.now()
        since = now - timedelta(seconds=seconds)
        return self.samples_between(tag, since, now)

    def samples_between(self, tag: str, start: datetime, end: datetime) -> list[Sample]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts,tag,pv,sp,op,mode,quality,quality_reason,source_ts FROM samples "
                "WHERE tag=? AND ts>=? AND ts<=? ORDER BY ts",
                (tag, _dt(start), _dt(end)),
            )
            return [
                Sample(
                    ts=_parse(r["ts"]),
                    tag=r["tag"],
                    pv=r["pv"],
                    sp=r["sp"],
                    op=r["op"],
                    mode=normalize_mode(r["mode"]),
                    quality=r["quality"] or "Good",
                    quality_reason=r["quality_reason"] or "",
                    source_ts=_parse(r["source_ts"]),
                )
                for r in cur.fetchall()
            ]

    def purge_old_samples(self, retention_hours: int) -> None:
        cutoff = _dt(datetime.now() - timedelta(hours=retention_hours))
        with self._lock:
            try:
                self._conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
                self._conn.execute("DELETE FROM quality_events WHERE ts < ?", (cutoff,))
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal purge data lama")

    def sample_stats(self, tag: str, seconds: int = 3600, now: Optional[datetime] = None) -> dict:
        ref = normalize_timestamp(now) or datetime.now()
        since = _dt(ref - timedelta(seconds=seconds))
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*) n, "
                "SUM(CASE WHEN quality IS NULL OR quality!='Good' OR pv IS NULL "
                "OR sp IS NULL THEN 1 ELSE 0 END) bad, "
                "MAX(ts) last_ts "
                "FROM samples WHERE tag=? AND ts>=?",
                (tag, since),
            ).fetchone()
            q_cnt = self._conn.execute(
                "SELECT COUNT(*) n FROM quality_events WHERE tag=? AND ts>=? "
                "AND (reason LIKE '%duplicate_ts%' OR reason LIKE '%missing_ts%')",
                (tag, since),
            ).fetchone()["n"] or 0
        n = (r["n"] or 0) + q_cnt
        bad = (r["bad"] or 0) + q_cnt
        return {
            "count": n,
            "bad": bad,
            "bad_pct": (bad / n * 100) if n else 0.0,
            "last_ts": _parse(r["last_ts"]),
        }

    # --------------------------------------------------------- quality events
    def insert_quality_events(self, events: Iterable[dict]) -> int:
        rows = [
            (
                _dt(e["ts"]) if isinstance(e.get("ts"), datetime) else _dt(datetime.now()),
                e["tag"],
                str(e.get("reason", "")),
                str(e.get("quality", "Bad")),
                e.get("raw_pv"),
                e.get("raw_sp"),
                e.get("raw_op"),
                _dt(datetime.now()),
            )
            for e in events
        ]
        if not rows:
            return 0
        with self._lock:
            try:
                self._conn.executemany(
                    "INSERT INTO quality_events"
                    "(ts,tag,reason,quality,raw_pv,raw_sp,raw_op,created_ts) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    rows,
                )
                self._conn.commit()
                return len(rows)
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menyimpan quality_events")
                raise

    def list_quality_events(self, limit: int = 100, tag: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM quality_events WHERE 1=1"
        args: list = []
        if tag:
            sql += " AND tag=?"
            args.append(tag)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    # ------------------------------------------------------- mode transitions
    def record_mode_transitions(self, transitions: Iterable[dict]) -> int:
        rows = [
            (
                t["tag"],
                t["from_mode"],
                t["to_mode"],
                _dt(t["ts"]),
                _dt(t["prev_ts"]) if t.get("prev_ts") else None,
                float(t.get("gap_seconds", 0.0)),
                _dt(datetime.now()),
            )
            for t in transitions
        ]
        if not rows:
            return 0
        with self._lock:
            try:
                before = self._conn.total_changes
                self._conn.executemany(
                    "INSERT OR IGNORE INTO mode_transitions"
                    "(tag,from_mode,to_mode,ts,prev_ts,gap_seconds,created_ts) "
                    "VALUES(?,?,?,?,?,?,?)",
                    rows,
                )
                self._conn.commit()
                return self._conn.total_changes - before
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menyimpan transisi mode")
                raise

    def list_mode_transitions(self, tag: Optional[str] = None, limit: int = 200) -> list[dict]:
        sql = "SELECT * FROM mode_transitions WHERE 1=1"
        args: list = []
        if tag:
            sql += " AND tag=?"
            args.append(tag)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    # --------------------------------------------------------------- findings
    def open_findings(self) -> dict[tuple[str, str], dict]:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM findings WHERE status='Open'")
            return {(r["tag"], r["kind"]): self._finding_row(r) for r in cur.fetchall()}

    def create_finding(
        self,
        tag: str,
        kind: str,
        severity: str,
        ts: datetime,
        metrics: dict,
        loop_name: str = "",
        sp_ref: Optional[float] = None,
        pv_ref: Optional[float] = None,
        op_ref: Optional[float] = None,
        detection_latency_s: Optional[float] = None,
    ) -> int:
        with self._lock:
            try:
                cur = self._conn.execute(
                    "INSERT INTO findings(tag,loop_name,kind,severity,start_ts,end_ts,status,"
                    "metrics,sp_ref,pv_ref,op_ref,detection_latency_s,created_ts) "
                    "VALUES(?,?,?,?,?,?, 'Open', ?,?,?,?,?,?)",
                    (
                        tag, loop_name, kind, severity, _dt(ts), _dt(ts),
                        json.dumps(metrics), _safe_float(sp_ref), _safe_float(pv_ref),
                        _safe_float(op_ref), _safe_float(detection_latency_s),
                        _dt(datetime.now()),
                    ),
                )
                self._conn.commit()
                return int(cur.lastrowid)
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal membuat temuan")
                raise

    def update_finding(
        self,
        finding_id: int,
        severity: str,
        ts: datetime,
        metrics: dict,
        sp_ref: Optional[float] = None,
        pv_ref: Optional[float] = None,
        op_ref: Optional[float] = None,
    ) -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE findings SET severity=?, end_ts=?, metrics=?, "
                    "sp_ref=COALESCE(?, sp_ref), pv_ref=COALESCE(?, pv_ref), "
                    "op_ref=COALESCE(?, op_ref) WHERE id=?",
                    (severity, _dt(ts), json.dumps(metrics),
                     _safe_float(sp_ref), _safe_float(pv_ref), _safe_float(op_ref),
                     finding_id),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal memperbarui temuan id=%s", finding_id)
                raise

    def acknowledge_finding(self, finding_id: int, by: str = "Operator",
                            note: str = "") -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE findings SET acknowledged=1, acknowledged_by=?, "
                    "acknowledged_at=?, resolution_note=CASE WHEN ?!='' THEN ? ELSE resolution_note END "
                    "WHERE id=?",
                    (by, _dt(datetime.now()), note, note, finding_id),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal acknowledge temuan id=%s", finding_id)
                raise

    def close_finding(self, finding_id: int, ts: datetime,
                      resolution_note: Optional[str] = None) -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "UPDATE findings SET status='Closed', end_ts=?, "
                    "resolution_note=COALESCE(?, resolution_note) WHERE id=?",
                    (_dt(ts), resolution_note, finding_id),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menutup temuan id=%s", finding_id)
                raise

    def list_findings(
        self,
        limit: int = 200,
        tag: Optional[str] = None,
        kind: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[dict]:
        sql = "SELECT * FROM findings WHERE 1=1"
        args: list = []
        if tag:
            sql += " AND tag=?"
            args.append(tag)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY start_ts DESC, id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            cur = self._conn.execute(sql, args)
            return [self._finding_row(r) for r in cur.fetchall()]

    def active_finding_count(self, severity: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) n FROM findings WHERE status='Open'"
        args: list = []
        if severity:
            sql += " AND severity=?"
            args.append(severity)
        with self._lock:
            return int(self._conn.execute(sql, args).fetchone()["n"])

    @staticmethod
    def _finding_row(r: sqlite3.Row) -> dict:
        keys = r.keys()
        return {
            "id": r["id"],
            "tag": r["tag"],
            "loop_name": r["loop_name"] if "loop_name" in keys else "",
            "kind": r["kind"],
            "severity": r["severity"],
            "start_ts": r["start_ts"],
            "end_ts": r["end_ts"],
            "status": r["status"],
            "metrics": json.loads(r["metrics"]) if r["metrics"] else {},
            "sp_ref": r["sp_ref"] if "sp_ref" in keys else None,
            "pv_ref": r["pv_ref"] if "pv_ref" in keys else None,
            "op_ref": r["op_ref"] if "op_ref" in keys else None,
            "detection_latency_s": r["detection_latency_s"] if "detection_latency_s" in keys else None,
            "acknowledged": bool(r["acknowledged"]) if "acknowledged" in keys else False,
            "acknowledged_by": r["acknowledged_by"] if "acknowledged_by" in keys else None,
            "acknowledged_at": r["acknowledged_at"] if "acknowledged_at" in keys else None,
            "resolution_note": r["resolution_note"] if "resolution_note" in keys else None,
        }

    # ------------------------------------------------------------ loop status
    def upsert_status(self, st: LoopStatus) -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO loop_status(tag,ts,pi,status,worst_kind,detail) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(tag) DO UPDATE SET "
                    "ts=excluded.ts, pi=excluded.pi, status=excluded.status, "
                    "worst_kind=excluded.worst_kind, detail=excluded.detail",
                    (st.tag, _dt(st.ts), st.pi, st.status, st.worst_kind,
                     json.dumps(st.detail)),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menyimpan loop_status")
                raise

    def all_status(self) -> list[dict]:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM loop_status")
            return [
                {
                    "tag": r["tag"], "ts": r["ts"], "pi": r["pi"],
                    "status": r["status"], "worst_kind": r["worst_kind"],
                    "detail": json.loads(r["detail"]) if r["detail"] else {},
                }
                for r in cur.fetchall()
            ]

    # ----------------------------------------------------------- notifications
    def add_notification(self, tag: str, kind: str, severity: str, message: str,
                         channel: str, status: str = "sent") -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO notifications(tag,kind,severity,message,channel,ts,status) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (tag, kind, severity, message, channel, _dt(datetime.now()), status),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal menyimpan log notifikasi")
                raise

    def last_notification_ts(self, tag: str, kind: str,
                             sent_only: bool = True) -> Optional[datetime]:
        sql = "SELECT ts FROM notifications WHERE tag=? AND kind=?"
        if sent_only:
            sql += " AND status='sent'"
        sql += " ORDER BY ts DESC LIMIT 1"
        with self._lock:
            r = self._conn.execute(sql, (tag, kind)).fetchone()
        return _parse(r["ts"]) if r else None

    def list_notifications(self, limit: int = 100) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM notifications ORDER BY ts DESC LIMIT ?", (limit,)
            )
            return [dict(r) for r in cur.fetchall()]

    # ---------------------------------------------------------- system health
    def record_health(self, component: str, ok: bool, message: str = "",
                      samples_count: int = 0) -> None:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO system_health(component,ok,message,samples_count,ts) "
                    "VALUES(?,?,?,?,?)",
                    (component, int(ok), message, samples_count, _dt(datetime.now())),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                logger.exception("Gagal mencatat system_health")

    def system_availability(self, hours: int = 24) -> Optional[float]:
        since = _dt(datetime.now() - timedelta(hours=hours))
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*) total, SUM(ok) ok_count FROM system_health WHERE ts>=?",
                (since,),
            ).fetchone()
        total = r["total"] or 0
        if not total:
            return None
        return round((r["ok_count"] or 0) / total * 100.0, 1)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
