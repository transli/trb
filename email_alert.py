"""
email_alert.py
==============
SMTP email alerting for new setups.

Sends a plain-text email (via STARTTLS by default, e.g. Gmail on port 587)
containing every field required by the spec. All failures are caught and logged
so a mail outage can never crash the trading loop.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import List

from alert_format import format_alert, format_subject
from config import Config

logger = logging.getLogger("london_open.email")


class EmailAlert:
    """Thin, defensive SMTP wrapper."""

    def __init__(self, config: Config):
        self.cfg = config

    @property
    def enabled(self) -> bool:
        return bool(
            self.cfg.EMAIL_ENABLED
            and self.cfg.SMTP_USER
            and self.cfg.EMAIL_TO
        )

    def send_signal(self, signal) -> bool:
        """Format ``signal`` and email it. Returns True on success."""
        if not self.enabled:
            logger.debug("Email disabled or misconfigured; skipping.")
            return False
        subject = format_subject(signal, self.cfg.SYMBOL)
        body = format_alert(signal, self.cfg.SYMBOL)
        return self.send(subject, body, self.cfg.EMAIL_TO)

    def send(self, subject: str, body: str, recipients: List[str]) -> bool:
        """Low-level send. Kept public so it can be reused for other alerts."""
        cfg = self.cfg
        message = MIMEMultipart()
        message["From"] = cfg.EMAIL_FROM or cfg.SMTP_USER
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        message.attach(MIMEText(body, "plain"))

        try:
            context = ssl.create_default_context()
            if cfg.SMTP_PORT == 465:
                with smtplib.SMTP_SSL(cfg.SMTP_HOST, cfg.SMTP_PORT, context=context) as srv:
                    srv.login(cfg.SMTP_USER, cfg.SMTP_PASSWORD)
                    srv.sendmail(message["From"], recipients, message.as_string())
            else:
                with smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=20) as srv:
                    srv.ehlo()
                    srv.starttls(context=context)
                    srv.login(cfg.SMTP_USER, cfg.SMTP_PASSWORD)
                    srv.sendmail(message["From"], recipients, message.as_string())
            logger.info("Email alert sent to %s.", ", ".join(recipients))
            return True
        except Exception as exc:  # noqa: BLE001 – never crash the trading loop
            logger.error("Failed to send email: %s", exc)
            return False
