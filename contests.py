"""Fetching upcoming contests from clist.by and deciding which reminders are due."""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import aiohttp

log = logging.getLogger(__name__)

CLIST_URL = "https://clist.by/api/v4/contest/"
RESOURCES = "codeforces.com,atcoder.jp"


@dataclass(frozen=True)
class Contest:
    id: int
    name: str
    url: str
    start: int  # unix seconds
    duration: int  # seconds

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def parse_utc(s: str) -> int:
    """clist returns UTC times without a timezone suffix, e.g. 2026-12-05T12:00:00."""
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def parse_duration(s: str) -> int:
    """'1d', '1h', '30m', '90s' -> seconds."""
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    s = s.strip().lower()
    return int(s[:-1]) * units[s[-1]]


def is_wanted(name: str, include: list[str]) -> bool:
    """True when the contest name matches one of the `include` regexes (case-insensitive)."""
    return any(re.search(p, name, re.IGNORECASE) for p in include)


async def fetch(session: aiohttp.ClientSession, username: str, api_key: str) -> list[Contest]:
    """Raises on any failure so the caller can keep its previous data."""
    params = {
        "upcoming": "true",
        "resource__in": RESOURCES,
        "order_by": "start",
        "start_time__during": "7 days",
        "limit": 100,
    }
    headers = {"Authorization": f"ApiKey {username}:{api_key}"}
    timeout = aiohttp.ClientTimeout(total=30)
    async with session.get(CLIST_URL, params=params, headers=headers, timeout=timeout) as resp:
        resp.raise_for_status()
        data = await resp.json()

    contests = []
    for o in data["objects"]:
        contests.append(
            Contest(
                id=o["id"],
                name=o["event"],
                url=o["href"],
                start=parse_utc(o["start"]),
                duration=int(o.get("duration") or 0),
            )
        )
    contests.sort(key=lambda c: c.start)
    return contests


def due_reminders(
    contests: list[Contest],
    offsets: list[int],
    sent: set[str],
    now: int,
    grace: int,
) -> list[tuple[Contest, int, str]]:
    """Reminders whose time has come in the last `grace` seconds and were not sent yet.

    The key includes the start time, so a contest that gets rescheduled is reminded again.
    A reminder whose time passed more than `grace` ago (e.g. the bot was down, or the contest
    was only just announced) is skipped instead of being sent late.
    """
    due = []
    for c in contests:
        if c.start <= now:
            continue
        for off in offsets:
            at = c.start - off
            key = f"{c.id}:{c.start}:{off}"
            if at <= now < at + grace and key not in sent:
                due.append((c, off, key))
    return due


def human_offset(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400} 天"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小時"
    return f"{seconds // 60} 分鐘"
