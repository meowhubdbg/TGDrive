"""Helpers for creating managed storage bots through the main TGDrive bot.

The main bot acts as a Telegram *manager bot*: an authorized admin asks for
N bots, approves each creation from an official ``t.me/newbot`` link, and
TGDrive then exports the new bot's token, promotes it in the storage
channel and saves it as a storage connection. Tokens never pass through
chat messages or logs.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import quote

MAX_MANAGED_BOTS_PER_BATCH = 10

_PLAIN_NUMBER = re.compile(r"-?\d+")
_ADD_BOTS = re.compile(r"/addbots(?:@[A-Za-z0-9_]+)?(?:\s+(?P<rest>.*?))?\s*$", re.S)
_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,30}bot")


def parse_bot_count(text: str) -> int | None:
    """Return the requested count, ``None`` if unrelated, raise if invalid.

    Accepts a bare number (``5``) or ``/addbots 5``. Anything that looks
    like an attempt but is outside 1..10 or malformed raises ``ValueError``
    so the caller can answer with a Hebrew usage error instead of silently
    treating it as a folder query.
    """
    stripped = (text or "").strip()
    match = _ADD_BOTS.fullmatch(stripped)
    if match is not None:
        rest = (match.group("rest") or "").strip()
        if not _PLAIN_NUMBER.fullmatch(rest):
            raise ValueError("invalid bot count")
        count = int(rest)
    elif _PLAIN_NUMBER.fullmatch(stripped):
        count = int(stripped)
    else:
        return None
    if not 1 <= count <= MAX_MANAGED_BOTS_PER_BATCH:
        raise ValueError("bot count out of range")
    return count


def suggested_username() -> str:
    """A random, valid bot username: 5-32 chars, letters/digits/_, ends bot."""
    return f"tgdrive_{secrets.token_hex(6)}_bot"


def valid_bot_username(username: str) -> bool:
    return 5 <= len(username) <= 32 and _USERNAME.fullmatch(username) is not None


def creation_link(manager_username: str, username: str, name: str) -> str:
    """Official managed-bot creation deep link for one suggested bot."""
    manager = manager_username.lstrip("@")
    return (
        f"https://t.me/newbot/{quote(manager, safe='')}/"
        f"{quote(username, safe='')}?name={quote(name, safe='')}"
    )


@dataclass(slots=True)
class ManagedBotBatch:
    """In-memory progress for one admin's creation request."""

    admin_id: int
    requested: int
    usernames: list[str] = field(default_factory=list)
    completed: int = 0
    failed: int = 0
    duplicates: int = 0

    @property
    def finished(self) -> int:
        return self.completed + self.failed

    @property
    def done(self) -> bool:
        return self.finished >= self.requested
