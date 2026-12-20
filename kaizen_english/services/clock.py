"""Time source in one place, so "today" is the user's local day and tests can fake it."""
from __future__ import annotations

from datetime import date, datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class Clock:
    """Knows the bot's default time zone and can answer for any user time zone."""

    def __init__(self, tz_name: str = "Europe/Moscow"):
        self.tz: tzinfo = self._load(tz_name) or timezone.utc   # tzdata missing -> UTC
        self.default_name = tz_name

    @staticmethod
    def _load(name: str | None) -> tzinfo | None:
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return None

    def zone(self, tz_name: str | None = None) -> tzinfo:
        return self._load(tz_name) or self.tz

    def now(self, tz_name: str | None = None) -> datetime:
        return datetime.now(self.zone(tz_name))

    def today(self, tz_name: str | None = None) -> date:
        return self.now(tz_name).date()
