"""Deterministic natural-language channel routing.

The owner should not have to know internal channel ids. This module maps the
ordinary phrases an owner uses ("make a video for football", "my main
channel", "Shadow Files Football", "Football Odessa") to a registered channel
slug. It is a plain application-side resolver, not a prompt, so the same text
always produces the same channel.

Rules:

- an explicit channel phrase always wins over a topic mention;
- the most specific phrase wins ("Shadow Files Football" is football);
- a topic mention alone ("football" without a channel phrase) is not a
  channel choice;
- a channel already chosen in the conversation is reused when the new request
  names no channel;
- when nothing establishes a channel, the caller must ask one clarification.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

GENERAL_SLUG = "shadow-files"
FOOTBALL_SLUG = "football"

CHANNEL_NAMES: dict[str, str] = {
    GENERAL_SLUG: "Shadow Files",
    FOOTBALL_SLUG: "Shadow Files Football",
}

# Ordered most specific first: the first table that matches wins.
_CHANNEL_PHRASES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        FOOTBALL_SLUG,
        (
            re.compile(r"\bshadow\s*files\s+football\b"),
            re.compile(r"\bfootball\s+odessa\b"),
            re.compile(r"\bodessa\s+football\b"),
            re.compile(r"\bfor\s+(the\s+)?football(\s+(channel|video|one))?\b"),
            re.compile(r"\b(football|soccer)\s+(channel|video)\b"),
            re.compile(r"\bcreate\s+a\s+(football|soccer)\s+video\b"),
            re.compile(r"\bmake\s+a\s+(football|soccer)\s+video\b"),
            re.compile(r"\bthe\s+football\s+channel\b"),
        ),
    ),
    (
        GENERAL_SLUG,
        (
            re.compile(r"\bshadow\s*files\b(?!\s+football)"),
            re.compile(r"\b(my\s+)?main\s+channel\b"),
            re.compile(r"\b(the\s+)?general\s+channel\b"),
            re.compile(r"\b(the\s+)?documentary\s+channel\b"),
        ),
    ),
)

CLARIFICATION_TEXT = (
    "Which channel should I use: Shadow Files or Shadow Files Football?"
)


@dataclass(frozen=True)
class ChannelIntent:
    """Result of reading one message for a channel choice."""

    slug: str | None
    reason: str  # "explicit" | "remembered" | "none"
    matched: str | None = None

    @property
    def resolved(self) -> bool:
        return self.slug is not None


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _explicit_slug(text: str) -> tuple[str | None, str | None]:
    normalized = _normalize(text)
    for slug, patterns in _CHANNEL_PHRASES:
        for pattern in patterns:
            found = pattern.search(normalized)
            if found:
                return slug, found.group(0)
    return None, None


def resolve_channel_intent(
    text: str,
    *,
    remembered: str | None = None,
) -> ChannelIntent:
    """Resolve the channel for one production request.

    ``remembered`` is the channel chosen earlier in the same conversation. It
    is used only when the new text names no channel, so an explicit choice is
    never overridden by an unrelated topic mention.
    """

    slug, matched = _explicit_slug(text)
    if slug is not None:
        return ChannelIntent(slug, "explicit", matched)
    if remembered in CHANNEL_NAMES:
        return ChannelIntent(remembered, "remembered")
    return ChannelIntent(None, "none")


_ANSWER_ALIASES: dict[str, str] = {
    "football": FOOTBALL_SLUG,
    "soccer": FOOTBALL_SLUG,
    "shadow files football": FOOTBALL_SLUG,
    "football odessa": FOOTBALL_SLUG,
    "the football channel": FOOTBALL_SLUG,
    "shadow files": GENERAL_SLUG,
    "main": GENERAL_SLUG,
    "general": GENERAL_SLUG,
    "main channel": GENERAL_SLUG,
    "the main channel": GENERAL_SLUG,
    "shadow": GENERAL_SLUG,
}


def clarification_choice(text: str) -> str | None:
    """Read a short answer to the one channel clarification question."""

    normalized = _normalize(text).strip(" .!?")
    return _ANSWER_ALIASES.get(normalized)


def explicit_channel(text: str) -> str | None:
    """Return only an explicit channel phrase, ignoring conversation memory."""

    slug, _ = _explicit_slug(text)
    return slug


def channel_display_name(slug: str) -> str:
    return CHANNEL_NAMES.get(slug, slug)
