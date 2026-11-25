"""Единый сервис Telegram-уведомлений и системного алертинга без импорта Admin/Routes."""

from __future__ import annotations

import shutil
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

TelegramSender = Callable[[str, str, str], tuple[bool, str]]


def mask_secret(message: str, *secrets_to_mask: str) -> str:
    """Маскирует токены и секреты в текстовых сообщениях перед логированием."""
    masked = str(message)
    for sec in secrets_to_mask:
        if sec:
            masked = masked.replace(sec, "***")
    return masked


def send_telegram_bot_message(
    bot_token: str,
    chat_id: str,
    text_msg: str,
    *,
    timeout: float = 6.0,
) -> tuple[bool, str]:
    """Отправляет текстовое сообщение в Telegram Bot API без утечки токена при ошибках."""
    if not bot_token or not chat_id:
        return False, "telegram_not_configured"
    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        res = requests.post(
            api_url,
            json={
                "chat_id": chat_id,
                "text": str(text_msg)[:3800],
                "disable_web_page_preview": True,
            },
            timeout=timeout,
        )
        if res.ok:
            return True, "ok"
        return False, f"http_{res.status_code}"
    except Exception:
        return False, "request_failed"


class NotificationService:
    """Узкий интерфейс уведомлений и алертинга для VOD, Telemetry, Recorder и Admin."""

    def __init__(
        self,
        *,
        token_provider: Callable[[], str],
        chat_id_provider: Callable[[], str],
        sender: TelegramSender = send_telegram_bot_message,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._token_provider = token_provider
        self._chat_id_provider = chat_id_provider
        self._sender = sender
        self._now_fn = now_fn
        self.lock = threading.Lock()
        self.cooldowns: dict[str, float] = {}
        self.http_5xx_timestamps: deque[float] = deque(maxlen=64)
        self._poller_started = False

    def is_configured(self) -> bool:
        return bool(self._token_provider() and self._chat_id_provider())

    def send_message(self, text_msg: str) -> tuple[bool, str]:
        token = self._token_provider()
        chat_id = self._chat_id_provider()
        if not token or not chat_id:
            return False, "telegram_not_configured"
        try:
            ok, detail = self._sender(token, chat_id, str(text_msg)[:3800])
            return bool(ok), mask_secret(str(detail), token)
        except Exception:
            return False, "request_failed"

    def maybe_send_alert(
        self,
        kind: str,
        text_msg: str,
        cooldown_s: float = 3600.0,
        *,
        async_send: bool = True,
    ) -> bool:
        if not self.is_configured():
            return False
        now = self._now_fn()
        with self.lock:
            last_ts = self.cooldowns.get(kind)
            if last_ts is not None and (now - last_ts) < cooldown_s:
                return False
            self.cooldowns[kind] = now
        if async_send:
            threading.Thread(
                target=self.send_message,
                args=(text_msg,),
                name=f"tg-alert-{kind}",
                daemon=True,
            ).start()
        else:
            self.send_message(text_msg)
        return True

    def record_5xx(self, status_code: int, path: str, *, async_send: bool = True) -> bool:
        now = self._now_fn()
        cutoff = now - 300.0
        with self.lock:
            self.http_5xx_timestamps.append(now)
            while self.http_5xx_timestamps and self.http_5xx_timestamps[0] < cutoff:
                self.http_5xx_timestamps.popleft()
            burst_count = len(self.http_5xx_timestamps)
        if burst_count >= 5:
            return self.maybe_send_alert(
                "http_5xx",
                f"[krafen.me] Зафиксирован всплеск 5xx на VPS: {burst_count} ошибок за 5 мин (последняя: {status_code} {path[:120]})",
                cooldown_s=1800.0,
                async_send=async_send,
            )
        return False

    def check_vps_health(
        self,
        *,
        data_dir: Path,
        alert_min_free_gb: float,
        recorder_channel: str,
        recorder_heartbeat: dict[str, Any] | None,
        async_send: bool = True,
    ) -> None:
        try:
            du = shutil.disk_usage(data_dir)
            free_gb = du.free / (1024.0 ** 3)
            if free_gb < alert_min_free_gb:
                self.maybe_send_alert(
                    "low_disk",
                    f"[krafen.me] Мало места на диске VPS: свободно {free_gb:.2f} ГБ (порог {alert_min_free_gb:.1f} ГБ)",
                    cooldown_s=21600.0,
                    async_send=async_send,
                )
        except OSError:
            pass

        if isinstance(recorder_heartbeat, dict) and recorder_heartbeat.get("ts"):
            age_s = self._now_fn() - float(recorder_heartbeat.get("ts") or 0)
            if age_s > 1800.0:
                ch = recorder_heartbeat.get("channel") or recorder_channel
                self.maybe_send_alert(
                    "home_recorder_stale",
                    f"[krafen.me] Домашний рекордер (@{ch}) не отвечает более {int(age_s // 60)} мин.",
                    cooldown_s=21600.0,
                    async_send=async_send,
                )

    def start_health_alert_poller(
        self,
        check_fn: Callable[[], None],
        *,
        interval_s: float = 600.0,
        initial_delay_s: float = 30.0,
    ) -> bool:
        with self.lock:
            if self._poller_started:
                return False
            self._poller_started = True

        def _poller() -> None:
            time.sleep(initial_delay_s)
            while True:
                check_fn()
                time.sleep(interval_s)

        threading.Thread(target=_poller, name="vps-health-alerts", daemon=True).start()
        return True
