"""Cookie freshness checks for the Douyin sync.

Douyin decides how much of a creator's feed to show based on whether the
caller is signed in. A signed-in reader gets the author's newest posts; a
guest gets a reduced view with the newest posts left out. The same happens
once a session ages out: the cookie still parses, the request still succeeds,
and the response looks like a normal, complete feed - it is just missing
whatever the author published recently.

Two independent signals are therefore checked, and both are needed:

* the age of the cookie's ``login_time``, which says how long the credential
  has been in use, and
* what the last API response said about the session.

Either one on its own is a hint; together they are the difference between
"this feed is up to date" and "this feed is a fortnight old and nobody
noticed". A run that reports week-old posts as new is worse than a run that
reports nothing, because the notification looks like good news.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

#: How long a Douyin session is expected to stay usable.
#:
#: The session this pipeline started with was established on 2026-09-23 and
#: had stopped being recognised by 2026-12-01 - about 69 days. It was never
#: rotated, and nothing in the pipeline noticed: every run succeeded and every
#: notification carried a post that was a week to a fortnight old. A limit
#: below that window gives room to spare, and the rotation is a manual step
#: (a fresh cookie export), so the reminder has to arrive early enough to be
#: acted on.
COOKIE_MAX_AGE_DAYS = 60

#: Days remaining before the limit at which the reminder starts firing.
#:
#: The reminder is continuous rather than stepped: once the session enters
#: the window it keeps asking on every run, because the remedy - a fresh
#: cookie export - is a manual step that may be missed the first time it is
#: mentioned. A single threshold says what actually happens; a list of
#: near-duplicate numbers would imply a precision the code does not have.
#:
#: 45 days is a session already two weeks old - early enough to rotate
#: without pressure, late enough not to nag about a credential that is
#: still perfectly good.
COOKIE_WARN_THRESHOLD_DAYS = 45


@dataclass
class CookieHealth:
    """What is known about the credential's usability right now."""

    logged_in: Optional[bool] = None
    age_days: Optional[float] = None
    login_time: Optional[datetime] = None
    detail: str = ""

    @property
    def is_expired(self) -> bool:
        """The session is past its expected lifetime."""
        if self.age_days is None:
            return False
        return self.age_days > COOKIE_MAX_AGE_DAYS

    @property
    def days_remaining(self) -> Optional[float]:
        """Days left before the limit, or None when the age is unknown."""
        if self.age_days is None:
            return None
        return COOKIE_MAX_AGE_DAYS - self.age_days

    @property
    def should_warn(self) -> bool:
        """Whether a reminder about the credential is due.

        True once the session enters the warning window, and it stays true
        until the credential is replaced.
        """
        remaining = self.days_remaining
        if remaining is None:
            return False
        return remaining <= COOKIE_WARN_THRESHOLD_DAYS

    @property
    def is_usable(self) -> bool:
        """Whether the credential can be trusted to return a complete feed.

        A session that is not logged in, or that has aged out, cannot be
        trusted: either way the newest posts are missing from what Douyin
        returns, and reporting that as "no new episodes" is a false negative.
        """
        return self.logged_in is not False and not self.is_expired

    def summary(self) -> str:
        """One line describing the state, for logs and notifications."""
        bits = []
        if self.age_days is not None:
            bits.append(f"登录于 {self.age_days:.0f} 天前")
        else:
            bits.append("登录时间未知")
        if self.logged_in is True:
            bits.append("抖音已识别为登录态")
        elif self.logged_in is False:
            bits.append("抖音未识别为登录态（访客视角）")
        else:
            bits.append("登录态未检测")
        if self.detail:
            bits.append(self.detail.strip())
        return "；".join(bits)


def parse_cookie_login_time(cookie: str) -> Optional[datetime]:
    """Read the session's start time out of a cookie string.

    Douyin stores it as ``login_time`` in milliseconds since the epoch. The
    field is absent from a guest cookie, so its absence means "no session to
    age", not "a fresh session".
    """
    if not cookie:
        return None
    m = re.search(r"login_time=([^;]+)", cookie)
    if not m:
        return None
    try:
        login_ms = int(m.group(1).strip())
    except (TypeError, ValueError):
        return None
    if login_ms <= 0:
        return None
    return datetime.fromtimestamp(login_ms / 1000.0, tz=timezone.utc)


def cookie_age_days(cookie: str, now: Optional[datetime] = None) -> Optional[float]:
    """Age of the cookie's session in days, or None when it cannot be told."""
    login_time = parse_cookie_login_time(cookie)
    if login_time is None:
        return None
    reference = now or datetime.now(tz=timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return (reference - login_time).total_seconds() / 86400.0


def assess_cookie(
    cookie: str,
    logged_in: Optional[bool] = None,
    detail: str = "",
    now: Optional[datetime] = None,
) -> CookieHealth:
    """Combine the age of a credential with what the last response said."""
    login_time = parse_cookie_login_time(cookie)
    age = cookie_age_days(cookie, now=now)
    return CookieHealth(
        logged_in=logged_in,
        age_days=age,
        login_time=login_time,
        detail=detail,
    )


__all__ = [
    "COOKIE_MAX_AGE_DAYS",
    "COOKIE_WARN_THRESHOLD_DAYS",
    "CookieHealth",
    "assess_cookie",
    "cookie_age_days",
    "parse_cookie_login_time",
]
