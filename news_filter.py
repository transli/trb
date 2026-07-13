"""
news_filter.py
==============
Economic-calendar / red-folder news filter.

Blocks trading in a window of +/- N minutes around high-impact GBP or USD
events. Two data sources are supported:

1. A free Forex Factory weekly JSON feed (default). Network access is required;
   failures degrade gracefully (the filter fails *open* – i.e. it will not block
   trading just because the feed is unreachable, but every failure is logged so
   a VPS operator can alert on it).
2. A manual CSV override (``NEWS_CSV_PATH``) with columns:
       datetime_utc,currency,impact,title
   This is the recommended, deterministic source for backtesting.

The class caches the parsed calendar in memory for the current process.
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

logger = logging.getLogger("london_open.news")


@dataclass
class NewsEvent:
    """A single scheduled economic release."""

    time_utc: datetime          # tz-aware UTC
    currency: str
    impact: str
    title: str


class NewsFilter:
    """
    Fetch and query an economic calendar for blackout windows.

    Parameters
    ----------
    currencies : list[str]
        Currencies we care about (e.g. ["GBP", "USD"]).
    impacts : list[str]
        Impact levels that trigger a blackout (e.g. ["High"]).
    blackout_minutes : int
        Half-width of the blackout window around each event.
    calendar_url : str
        Forex Factory (or compatible) weekly JSON endpoint.
    csv_path : str
        Optional path to a manual CSV calendar; takes priority over the URL.
    """

    def __init__(
        self,
        currencies: List[str],
        impacts: List[str],
        blackout_minutes: int = 30,
        calendar_url: str = "",
        csv_path: str = "",
    ):
        self.currencies = {c.upper() for c in currencies}
        self.impacts = {i.lower() for i in impacts}
        self.blackout = timedelta(minutes=blackout_minutes)
        self.calendar_url = calendar_url
        self.csv_path = csv_path
        self._events: Optional[List[NewsEvent]] = None

    # ------------------------------------------------------------------ #
    # Loading
    # ------------------------------------------------------------------ #
    def load(self, force: bool = False) -> List[NewsEvent]:
        """Load events from CSV (if configured) or the JSON feed. Cached."""
        if self._events is not None and not force:
            return self._events

        events: List[NewsEvent] = []
        if self.csv_path:
            events = self._load_csv(self.csv_path)
        elif self.calendar_url:
            events = self._load_url(self.calendar_url)

        # Keep only currencies/impacts we care about.
        events = [
            e
            for e in events
            if e.currency.upper() in self.currencies
            and e.impact.lower() in self.impacts
        ]
        self._events = events
        logger.info("Loaded %d relevant news events.", len(events))
        return events

    def _load_csv(self, path: str) -> List[NewsEvent]:
        events: List[NewsEvent] = []
        try:
            with open(path, "r", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    ts = self._parse_dt(row.get("datetime_utc", ""))
                    if ts is None:
                        continue
                    events.append(
                        NewsEvent(
                            time_utc=ts,
                            currency=(row.get("currency") or "").strip(),
                            impact=(row.get("impact") or "").strip(),
                            title=(row.get("title") or "").strip(),
                        )
                    )
        except OSError as exc:
            logger.error("Could not read news CSV %s: %s", path, exc)
        return events

    def _load_url(self, url: str) -> List[NewsEvent]:
        try:
            import requests  # local import keeps module import cheap
        except ImportError:
            logger.error("requests not installed – news URL feed disabled.")
            return []

        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001 - network/parse: fail open
            logger.warning("News feed fetch failed (%s). Filter fails open.", exc)
            return []

        events: List[NewsEvent] = []
        for item in data:
            ts = self._parse_ff_datetime(item)
            if ts is None:
                continue
            events.append(
                NewsEvent(
                    time_utc=ts,
                    currency=str(item.get("country", "")).strip(),
                    impact=str(item.get("impact", "")).strip(),
                    title=str(item.get("title", "")).strip(),
                )
            )
        return events

    # ------------------------------------------------------------------ #
    # Datetime parsing helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _parse_dt(value: str) -> Optional[datetime]:
        """Parse an ISO-ish UTC datetime string into a tz-aware UTC datetime."""
        value = (value or "").strip()
        if not value:
            return None
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%dT%H:%M",
        ):
            try:
                dt = datetime.strptime(value, fmt)
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        # Try full ISO 8601 with offset.
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    @staticmethod
    def _parse_ff_datetime(item: dict) -> Optional[datetime]:
        """
        Parse a Forex Factory JSON row's datetime.

        The feed exposes an ISO 8601 'date' field with an offset, e.g.
        "2024-05-10T12:30:00-04:00". We normalise to UTC.
        """
        raw = item.get("date") or item.get("datetime")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    # ------------------------------------------------------------------ #
    # Query
    # ------------------------------------------------------------------ #
    def is_blackout(self, when_utc: datetime) -> bool:
        """True if ``when_utc`` falls inside any relevant event's blackout."""
        return self.next_conflict(when_utc) is not None

    def next_conflict(self, when_utc: datetime) -> Optional[NewsEvent]:
        """
        Return the news event whose blackout window contains ``when_utc``,
        or None. ``when_utc`` must be tz-aware UTC.
        """
        if when_utc.tzinfo is None:
            when_utc = when_utc.replace(tzinfo=timezone.utc)
        for event in self.load():
            if abs(event.time_utc - when_utc) <= self.blackout:
                return event
        return None
