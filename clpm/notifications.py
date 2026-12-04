"""Notifikasi (Fase 4).

Mendukung kanal log (default), Telegram, dan webhook generik.
Menerapkan dedup + cooldown per (tag, jenis temuan), menyertakan waktu
deteksi, serta mencatat kegagalan pengiriman tanpa membocorkan kredensial.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Callable, Optional

from .config import NotificationSettings
from .store import Store
from .validation import normalize_timestamp

logger = logging.getLogger(__name__)

_ORDER = {"Normal": 0, "Warning": 1, "Alarm": 2}

_KIND_LABEL = {
    "deviation": "Deviasi tinggi",
    "oscillation": "Osilasi",
    "saturation": "Output saturasi",
    "mode": "Mode Manual",
    "invalid": "Data tidak valid",
}


def _metrics_text(metrics: dict) -> str:
    parts = []
    for key, value in metrics.items():
        if key in ("note", "tag"):
            continue
        parts.append(f"{key}={value}")
    return ", ".join(parts) if parts else "-"


def _fmt_detection_time(value) -> str:
    if isinstance(value, datetime):
        dt = normalize_timestamp(value) or value
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    if value:
        return str(value)
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Notifier:
    def __init__(
        self,
        store: Store,
        settings: NotificationSettings,
        http_sender: Optional[Callable[[str, dict], None]] = None,
    ):
        self.store = store
        self.settings = settings
        self._http_sender = http_sender
        self.sent: list[dict] = []

    def notify(self, finding: dict, now: Optional[datetime] = None) -> bool:
        if not self.settings.enabled:
            return False
        if _ORDER.get(finding["severity"], 0) < _ORDER.get(self.settings.min_severity, 1):
            return False

        tag, kind = finding["tag"], finding["kind"]
        ref_now = normalize_timestamp(now) or datetime.now()
        last = self.store.last_notification_ts(tag, kind, sent_only=True)
        if last is not None:
            elapsed = (ref_now - last).total_seconds()
            if elapsed < self.settings.cooldown_seconds:
                return False

        detected_at = _fmt_detection_time(finding.get("start_ts"))
        message = (
            f"[{finding['severity']}] {tag} - {_KIND_LABEL.get(kind, kind)} "
            f"@ {detected_at}: {_metrics_text(finding.get('metrics', {}))}"
        )

        channels = ["log"]
        if self.settings.telegram_token and self.settings.telegram_chat:
            channels.append("telegram")
        if self.settings.webhook_url:
            channels.append("webhook")

        any_ok = False
        for channel in channels:
            try:
                if channel == "telegram":
                    self._send_telegram(message, finding)
                elif channel == "webhook":
                    self._send_webhook(message, finding)
                self.store.add_notification(
                    tag, kind, finding["severity"], message, channel, "sent"
                )
                any_ok = True
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}"
                logger.error(
                    "Gagal mengirim notifikasi via %s untuk %s (%s): %s",
                    channel, tag, kind, err_msg,
                )
                self.store.add_notification(
                    tag, kind, finding["severity"], message, channel, f"error: {err_msg}"
                )

        if any_ok:
            logger.info("Notifikasi dikirim: %s", message)
            self.sent.append(finding)
        return any_ok

    def _send_telegram(self, message: str, finding: dict) -> None:
        if self._http_sender is not None:
            self._http_sender("telegram", {"message": message, "finding": finding})
            return
        data = urllib.parse.urlencode({
            "chat_id": self.settings.telegram_chat,
            "text": message,
        }).encode()
        url = f"https://api.telegram.org/bot{self.settings.telegram_token}/sendMessage"
        with urllib.request.urlopen(url, data=data, timeout=5) as resp:  # noqa: S310
            resp.read()

    def _send_webhook(self, message: str, finding: dict) -> None:
        if self._http_sender is not None:
            self._http_sender("webhook", {"message": message, "finding": finding})
            return
        payload = json.dumps({
            "text": message,
            "tag": finding["tag"],
            "kind": finding["kind"],
            "severity": finding["severity"],
            "detected_at": _fmt_detection_time(finding.get("start_ts")),
        }).encode()
        req = urllib.request.Request(
            self.settings.webhook_url, data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            resp.read()
