"""
telegram_alert.py
=================
Telegram Bot API alerting for new setups.

Sends the same information as the email channel via a bot token + chat id. Uses
the ``requests`` HTTP library. Network failures are caught and logged.

Setup:
    1. Talk to @BotFather -> /newbot -> obtain TELEGRAM_BOT_TOKEN.
    2. Message your new bot once, then read the chat id from
       https://api.telegram.org/bot<token>/getUpdates and set TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import logging

from alert_format import format_alert
from config import Config

logger = logging.getLogger("london_open.telegram")


class TelegramAlert:
    """Thin, defensive Telegram Bot API wrapper."""

    API = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(self, config: Config):
        self.cfg = config

    @property
    def enabled(self) -> bool:
        return bool(
            self.cfg.TELEGRAM_ENABLED
            and self.cfg.TELEGRAM_BOT_TOKEN
            and self.cfg.TELEGRAM_CHAT_ID
        )

    def send_signal(self, signal) -> bool:
        if not self.enabled:
            logger.debug("Telegram disabled or misconfigured; skipping.")
            return False
        text = format_alert(signal, self.cfg.SYMBOL)
        return self.send(text)

    def send(self, text: str) -> bool:
        """Send a plain-text message to the configured chat."""
        try:
            import requests
        except ImportError:
            logger.error("requests not installed; cannot send Telegram alert.")
            return False

        url = self.API.format(token=self.cfg.TELEGRAM_BOT_TOKEN)
        payload = {
            "chat_id": self.cfg.TELEGRAM_CHAT_ID,
            "text": text,
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(url, data=payload, timeout=15)
            resp.raise_for_status()
            logger.info("Telegram alert sent.")
            return True
        except Exception as exc:  # noqa: BLE001 – never crash the trading loop
            logger.error("Failed to send Telegram alert: %s", exc)
            return False
