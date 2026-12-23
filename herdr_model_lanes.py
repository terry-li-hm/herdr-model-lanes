"""Herdr plugin: show subscription capacity and route model-class lanes.

Codex is queried through its local app-server. Claude Max, Grok, GLM,
Antigravity, and Kimi Code usage each come from a bundled helper subprocess
that is the sole credential boundary for that provider. The argparse CLI
exposes ``refresh``, ``clear``, ``route``, and ``ag`` (including
``ag usage`` and ``ag cockpit``). This plugin sees only normalized usage JSON
and never credentials.
"""

from __future__ import annotations

import argparse
import sys

_USAGE_PROVIDER_KEYS = (
    "codex",
    "claude",
    "grok",
    "glm",
    "antigravity",
    "antigravity_claude",
    "antigravity_pro",
    "kimi",
    "cursor",
)


def _usage_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ag usage",
        description=(
            "Print one row per configured provider with remaining percentage "
            "and reset time. Providers: Codex, Claude, Grok, GLM, Antigravity, "
            "Kimi Code, Cursor. A failed provider shows n/a with its error; the "
            "exit code is nonzero only if every provider fails. --plan marks "
            "each row unknown, conserve, on_pace, or surplus. For surplus, "
            "work down the ready, verifiable job list; do not create work for "
            "quota alone. Capacity is not demand."
        ),
        add_help=add_help,
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_mode",
        help="Emit a stable machine-readable object instead of rows",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass each reader's cache and query the provider now",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--plan",
        action="store_true",
        help="Add planning states and a quota-capacity recommendation",
    )
    scope.add_argument(
        "--observe-week",
        action="store_true",
        help="Start a one-week local observation of fresh Codex and Gemini reads; no polling",
    )
    scope.add_argument(
        "--history",
        action="store_true",
        help="Report local observations without contacting providers",
    )
    scope.add_argument(
        "--providers",
        nargs="+",
        choices=_USAGE_PROVIDER_KEYS,
        metavar="PROVIDER",
        help="Read only the selected quota rows. Choices: %(choices)s",
    )
    return parser


# The script can handle help and argument errors before loading the runtime.
_usage_args = None
if __name__ == "__main__" and sys.argv[1:3] == ["ag", "usage"]:
    _usage_args = _usage_parser().parse_args(sys.argv[3:])

if __name__ == "__main__" and sys.argv[1:3] == ["ag", "cockpit"]:
    from ag_cockpit import cockpit_command

    sys.exit(cockpit_command(sys.argv[3:]))

import fcntl
import io
import json
import math
import os
import queue
import re
import select
import shlex
import stat
import subprocess
import tempfile
import threading
import time
import tomllib
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, tzinfo
from decimal import Decimal, localcontext
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import BinaryIO, NoReturn, TypeVar

from weekly_refresh import decide_weekly_refresh, week_has_ended

_PROVIDER_USAGE_MODULES = {
    "antigravity_usage",
    "cursor_usage",
    "glm_usage",
    "kimi_usage",
}

WEEKLY_WINDOW_MINS = 10_080
WEEKLY_TOLERANCE_MINS = 240
CODEX_REFRESH_INTERVAL_SECS = 300
CLAUDE_REFRESH_INTERVAL_SECS = 1_800
CACHE_TTL_SECS = 6 * 3_600
SUBPROCESS_TIMEOUT_SECS = 15
CLAUDE_HELPER_TIMEOUT_SECS = 12
GROK_REFRESH_INTERVAL_SECS = 1_800
GROK_HELPER_TIMEOUT_SECS = 12
GLM_WINDOW_SECONDS = 5 * 3_600
GLM_REFRESH_INTERVAL_SECS = 300
GLM_HELPER_TIMEOUT_SECS = 12
ANTIGRAVITY_REFRESH_INTERVAL_SECS = 300
ANTIGRAVITY_HELPER_TIMEOUT_SECS = 12
KIMI_REFRESH_INTERVAL_SECS = 300
KIMI_HELPER_TIMEOUT_SECS = 12
CURSOR_REFRESH_INTERVAL_SECS = 1_800
CURSOR_HELPER_TIMEOUT_SECS = 12
MAX_HELPER_STDOUT_CHARS = 1 << 20
LAUNCH_TIMEOUT_SECS = 30
PLUGIN_ID = "terry.herdr-model-lanes"
TOKEN_LEGACY_NAME = "model_quota"
TOKEN_CORE_NAME = "model_quota_core"
TOKEN_OTHER_NAME = "model_quota_other"
TOKEN_NAMES = (TOKEN_LEGACY_NAME, TOKEN_CORE_NAME, TOKEN_OTHER_NAME)
TOKEN_TTL_MS = 2 * 60 * 60 * 1000
CODEX_CACHE_FILENAME = "codex-quota.json"
CODEX_RESET_HISTORY_FILENAME = "codex-reset-history.jsonl"
CLAUDE_CACHE_FILENAME = "claude-quota.json"
CLAUDE_MAIN_PROFILES_DIRNAME = "profiles"
CLAUDE_STATUSLINE_CACHE_FILENAME = "claude-statusline.json"
CLAUDE_SCOPED_CACHE_FILENAME = "claude-scoped-limit.json"
CLAUDE_FABLE_RECONCILE_FILENAME = "fable-reconcile.json"
CLAUDE_FABLE_ANOMALY_MAX_AGE_SECS = 24 * 3_600
CLAUDE_FABLE_RESET_TOLERANCE_SECS = 3_600
CLAUDE_PACE_CACHE_MAX_BYTES = 64 * 1024
CLAUDE_PACE_MAX_AGE_SECS = 2 * 3_600
CLAUDE_PACE_MAX_AHEAD_SECS = 60
CLAUDE_PACE_MAX_RESET_SPAN_SECS = 7 * 86_400
CLAUDE_PACE_SCOPE = "Fable"
GROK_CACHE_FILENAME = "grok-quota.json"
GLM_CACHE_FILENAME = "glm-quota.json"
ANTIGRAVITY_CACHE_FILENAME = "antigravity-quota.json"
ANTIGRAVITY_PRO_CACHE_FILENAME = "antigravity-pro-quota.json"
GEMINI_PROVIDERS = {"antigravity", "antigravity_pro"}
ANTIGRAVITY_WINDOW_KEYS = (
    "gemini",
    "third_party",
    "gemini_weekly",
    "gemini_session",
    "third_party_weekly",
    "third_party_session",
)
KIMI_CACHE_FILENAME = "kimi-quota.json"
CURSOR_CACHE_FILENAME = "cursor-quota.json"
CLASSES_FILENAME = "classes.toml"
ROUTE_WINDOW_SECONDS = 604_800
SURPLUS_HEALTH = 2.0
SURPLUS_RESET_WINDOW_SECS = 48 * 3_600
PLANNING_HEALTH_FLOOR = 0.95
ANTIGRAVITY_WEEKLY_RESERVE_FLOOR = 20
ANTIGRAVITY_SESSION_FLOOR = 5
WEEKLY_SAFETY_FLOOR = 3.0


def effective_weekly_floor(
    base_floor: float,
    resets_at: float | None,
    now: float,
    taper_window_seconds: float = SURPLUS_RESET_WINDOW_SECS,
    min_floor: float = WEEKLY_SAFETY_FLOOR,
) -> float:
    """Return the effective weekly reserve floor percentage.

    Holds at ``base_floor`` outside the final ``taper_window_seconds`` (48 hours)
    before reset and decays linearly down to a ``min_floor`` (3 percent) safety
    cushion inside that window. Fails closed to ``base_floor`` when
    ``resets_at`` is missing, malformed, or not in the future.
    """
    if isinstance(base_floor, bool) or not isinstance(base_floor, (int, float)):
        raise TypeError("base_floor must be numeric")
    if isinstance(min_floor, bool) or not isinstance(min_floor, (int, float)):
        raise TypeError("min_floor must be numeric")
    base = float(base_floor)
    if not math.isfinite(base) or base <= 0:
        return 0.0
    if (
        resets_at is None
        or isinstance(resets_at, bool)
        or not isinstance(resets_at, (int, float))
        or isinstance(now, bool)
        or not isinstance(now, (int, float))
        or isinstance(taper_window_seconds, bool)
        or not isinstance(taper_window_seconds, (int, float))
    ):
        return base
    reset_ts = float(resets_at)
    now_ts = float(now)
    window_secs = float(taper_window_seconds)
    if (
        not math.isfinite(reset_ts)
        or not math.isfinite(now_ts)
        or not math.isfinite(window_secs)
        or reset_ts <= 0
        or window_secs <= 0
    ):
        return base
    seconds_left = reset_ts - now_ts
    if seconds_left <= 0 or seconds_left >= window_secs:
        return base
    safety_raw = float(min_floor)
    safety = safety_raw if math.isfinite(safety_raw) and safety_raw > 0 else 0.0
    return min(base, max(safety, base * (seconds_left / window_secs)))


CREDIT_ROW_NAME = "claude_credit"
CREDIT_ROW_LABEL = "Claude API credit (Cr)"
CREDIT_SURPLUS_MIN_LEFT_PERCENT = 10
LANE_EXECUTABLES = {
    "claude": "claude",
    "pi": "pi",
    "grok": "grok",
    "cursor": "cursor-agent",
    "codex": "codex",
    "gemini": "gemini",
    "agy": "agy",
    "kimi": "kimi",
}
UNSET = object()
SIDEBAR_MAX_WIDTH = 36
NON_SUBSCRIPTION_PLAN_MARKERS = ("api", "payg", "usage", "trial")


def _provider_usage_module(name: str):
    # Internal lookups do not invoke module __getattr__; honor patched attributes.
    if name in globals():
        return globals()[name]
    return import_module(name)


def __getattr__(name: str):
    if name in _PROVIDER_USAGE_MODULES:
        return _provider_usage_module(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class QuotaError(Exception):
    """Raised when quota data cannot be safely obtained or parsed."""


@dataclass(frozen=True)
class QuotaWindow:
    used_percent: int
    remaining_percent: int
    resets_at: int | None
    window_seconds: int = ROUTE_WINDOW_SECONDS


@dataclass(frozen=True)
class ClaudePaceReading:
    """One validated main-account weekly utilization reading."""

    utilization: float
    elapsed_percent: float
    pace_points: float
    observed_at: int
    resets_at: int


@dataclass(frozen=True)
class ClaudeMainPace:
    """Main Claude account weekly pace; either side may be unavailable."""

    overall: ClaudePaceReading | None
    fable: ClaudePaceReading | None

    @property
    def comparable(self) -> bool:
        return (
            self.overall is not None
            and self.fable is not None
            and self.overall.resets_at == self.fable.resets_at
        )

    @property
    def overall_ahead_of_fable(self) -> bool | None:
        if not self.comparable:
            return None
        return self.overall.utilization > self.fable.utilization


@dataclass(frozen=True)
class FableAnomaly:
    """A recent reconciliation anomaly for the current Fable reset week."""

    start_ts: int
    end_ts: int
    resets_at: int
    observed_delta_pct: float
    expected_delta_pct: float
    unexplained_delta_pct: float
    rate_ratio: float | None
    age_seconds: int


@dataclass(frozen=True)
class CodexResetCredit:
    expires_at: int
    granted_at: int | None = None
    status: str = "available"
    reset_type: str = "codexRateLimits"
    title: str = "Full reset"


@dataclass(frozen=True)
class CodexResetCreditBank:
    """Authoritative count and expiry coverage at the snapshot's fetch time."""

    available_count: int
    expiries_complete: bool
    non_expiring_count: int


@dataclass(frozen=True)
class CodexUsage:
    weekly: QuotaWindow
    fetched_at: int
    plan: str
    reset_credits: tuple[CodexResetCredit, ...] = ()
    reset_credit_bank: CodexResetCreditBank | None = None


@dataclass(frozen=True)
class ClaudeUsage:
    weekly: QuotaWindow
    session: QuotaWindow | None
    sonnet: QuotaWindow | None
    fetched_at: int
    source_stale: bool = False


@dataclass(frozen=True)
class GrokUsage:
    weekly: QuotaWindow
    fetched_at: int


@dataclass(frozen=True)
class GlmUsage:
    five_hour: QuotaWindow
    fetched_at: int


@dataclass(frozen=True)
class AntigravityUsage:
    gemini: QuotaWindow | None
    fetched_at: int
    third_party: QuotaWindow | None = None
    gemini_weekly: QuotaWindow | None = None
    gemini_session: QuotaWindow | None = None
    third_party_weekly: QuotaWindow | None = None
    third_party_session: QuotaWindow | None = None


@dataclass(frozen=True)
class KimiUsage:
    coding: QuotaWindow
    fetched_at: int


@dataclass(frozen=True)
class CursorUsage:
    monthly: QuotaWindow
    fetched_at: int


@dataclass(frozen=True)
class RefreshOutcome:
    codex: CodexUsage | None
    claude: ClaudeUsage | None
    codex_stale: bool
    claude_stale: bool
    errors: tuple[str, ...] = ()
    grok: GrokUsage | None = None
    grok_stale: bool = False
    glm: GlmUsage | None = None
    glm_stale: bool = False
    antigravity: AntigravityUsage | None = None
    antigravity_stale: bool = False
    kimi: KimiUsage | None = None
    kimi_stale: bool = False
    cursor: CursorUsage | None = None
    cursor_stale: bool = False


@dataclass(frozen=True)
class CreditPoolPaths:
    """The three local files behind the credit row, resolved under one home."""

    config: Path
    ledger: Path
    marker: Path


@dataclass(frozen=True)
class CreditPool:
    """Prepaid Claude API credit for one cycle, estimated from local files only."""

    # Money is exact decimal text from the JSON files, never binary floats,
    # so the balance does not depend on the order the charges were summed in.
    cap_usd: Decimal
    left_usd: Decimal
    cycle_start: int
    refill: int


@dataclass(frozen=True)
class UsageRow:
    """One provider's row for ``ag usage``; carries only normalized quota."""

    name: str
    label: str
    window: QuotaWindow | None
    stale: bool
    error: str | None
    reset_credits: tuple[CodexResetCredit, ...] = ()
    session_window: QuotaWindow | None = None
    credit_pool: CreditPool | None = None


# ---------------------------------------------------------------------------
# Parsing and formatting
# ---------------------------------------------------------------------------


def _percent(value: object, field: str) -> tuple[int, int]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise QuotaError(f"{field} is not numeric")
    if not 0 <= value <= 100:
        raise QuotaError(f"invalid {field}: {value!r}")
    used = round(value)
    return used, round(100 - value)


def _pick_weekly_window(rate_limits: dict) -> dict:
    windows = []
    for key in ("primary", "secondary"):
        window = rate_limits.get(key)
        if isinstance(window, dict):
            duration = window.get("windowDurationMins")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                windows.append(window)
    for window in windows:
        if (
            abs(window["windowDurationMins"] - WEEKLY_WINDOW_MINS)
            <= WEEKLY_TOLERANCE_MINS
        ):
            return window
    raise QuotaError("no weekly (10,080-minute) Codex window in response")


def _credit_epoch(value: object) -> int | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if value <= 0 or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return max(1, int(value))


def _parse_reset_credits(
    value: object, *, cached: bool = False
) -> tuple[CodexResetCredit, ...]:
    if not isinstance(value, list):
        return ()
    expires_key = "expires_at" if cached else "expiresAt"
    granted_key = "granted_at" if cached else "grantedAt"
    reset_type_key = "reset_type" if cached else "resetType"
    credits = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if not isinstance(status, str) or status.lower() != "available":
            continue
        expires_at = _credit_epoch(entry.get(expires_key))
        if expires_at is None:
            continue
        reset_type = entry.get(reset_type_key)
        title = entry.get("title")
        credits.append(
            CodexResetCredit(
                expires_at=expires_at,
                granted_at=_credit_epoch(entry.get(granted_key)),
                reset_type=(
                    reset_type
                    if isinstance(reset_type, str) and reset_type
                    else "codexRateLimits"
                ),
                title=title if isinstance(title, str) and title else "Full reset",
            )
        )
    return tuple(sorted(credits, key=lambda credit: credit.expires_at))


def _is_future_credit_expiry(value: object, fetched_at: int) -> bool:
    # Last Unix second representable as a UTC calendar date (9999-12-31).
    return type(value) is int and max(0, fetched_at) < value <= 253_402_300_799


def _parse_reset_credit_bank(
    value: object, fetched_at: int
) -> CodexResetCreditBank | None:
    if not isinstance(value, dict):
        return None
    count = value.get("availableCount")
    if type(count) is not int or count < 0:
        return None

    credits = value.get("credits")
    if not isinstance(credits, list):
        # A null or absent list reports only the count; zero needs no details.
        return CodexResetCreditBank(count, count == 0 and credits is None, 0)

    available_ids: set[str] = set()
    inactive_ids: set[str] = set()
    non_expiring_ids: set[str] = set()
    complete = True
    for credit in credits:
        if not isinstance(credit, dict):
            complete = False
            continue
        status = credit.get("status")
        status = status.lower() if isinstance(status, str) else None
        credit_id = credit.get("id")
        has_id = isinstance(credit_id, str) and bool(credit_id.strip())
        if status in ("used", "expired", "redeeming", "redeemed"):
            if has_id:
                inactive_ids.add(credit_id)
            continue
        if status != "available" or not has_id:
            complete = False
            continue
        if credit_id in available_ids:
            complete = False
        available_ids.add(credit_id)
        if "expiresAt" in credit and credit["expiresAt"] is None:
            non_expiring_ids.add(credit_id)
        elif not _is_future_credit_expiry(credit.get("expiresAt"), fetched_at):
            complete = False

    complete = (
        complete
        and len(available_ids) == count
        and available_ids.isdisjoint(inactive_ids)
    )
    non_expiring = len(non_expiring_ids)
    if non_expiring > count:
        # This contradiction cannot be represented without misreporting a count.
        return None
    return CodexResetCreditBank(count, complete, non_expiring)


def parse_codex_usage(payload: dict, fetched_at: int) -> CodexUsage:
    """Parse an ``account/rateLimits/read`` result."""
    if not isinstance(payload, dict):
        raise QuotaError("Codex rate-limit payload is not an object")
    rate_limits = payload.get("rateLimits")
    if not isinstance(rate_limits, dict):
        raise QuotaError("Codex payload missing 'rateLimits' object")

    window = _pick_weekly_window(rate_limits)
    used, remaining = _percent(window.get("usedPercent"), "Codex used percentage")
    resets_at = window.get("resetsAt")
    if not isinstance(resets_at, (int, float)) or isinstance(resets_at, bool):
        raise QuotaError("Codex weekly window missing numeric resetsAt")

    plan = rate_limits.get("planType")
    plan = plan if isinstance(plan, str) else ""
    if plan and any(marker in plan.lower() for marker in NON_SUBSCRIPTION_PLAN_MARKERS):
        raise QuotaError(f"Codex plan {plan!r} is not a subscription plan")

    credit_bank = payload.get("rateLimitResetCredits")
    return CodexUsage(
        weekly=QuotaWindow(used, remaining, int(resets_at)),
        fetched_at=fetched_at,
        plan=plan,
        reset_credits=_parse_reset_credits(
            credit_bank.get("credits") if isinstance(credit_bank, dict) else None
        ),
        reset_credit_bank=_parse_reset_credit_bank(credit_bank, fetched_at),
    )


def _parse_timestamp(value: object, field: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QuotaError(f"{field} is not an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise QuotaError(f"{field} is not an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise QuotaError(f"{field} has no timezone")
    return int(parsed.timestamp())


def parse_grok_usage(payload: dict, fetched_at: int) -> GrokUsage:
    """Parse the normalized, credential-free output of the Grok helper."""
    if not isinstance(payload, dict):
        raise QuotaError("Grok helper payload is not an object")
    weekly = _parse_grok_window(payload.get("weekly"), "Grok weekly")
    if weekly is None:
        raise QuotaError("Grok helper payload has no weekly window")
    if weekly.resets_at is None:
        raise QuotaError("Grok helper weekly window has no reset timestamp")
    return GrokUsage(weekly=weekly, fetched_at=fetched_at)


def _parse_grok_window(value: object, field: str) -> QuotaWindow | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise QuotaError(f"{field} window is not an object")
    used, remaining = _percent(value.get("used_percent"), f"{field} used percentage")
    resets_at = _parse_timestamp(value.get("resets_at"), f"{field} resets_at")
    return QuotaWindow(used, remaining, resets_at)


def _parse_glm_window(value: object, field: str) -> QuotaWindow | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise QuotaError(f"{field} window is not an object")
    reported_used = value.get("used_percent")
    used, remaining = _percent(reported_used, f"{field} used percentage")
    resets_at = value.get("resets_at")
    if resets_at is None:
        # Check the reported balance before rounding can hide small usage.
        if reported_used != 0 or value.get("remaining_percent") != 100:
            raise QuotaError(f"{field} needs a reset timestamp unless fully unused")
    elif (
        not isinstance(resets_at, (int, float))
        or isinstance(resets_at, bool)
        or (isinstance(resets_at, float) and not math.isfinite(resets_at))
    ):
        raise QuotaError(f"{field} resets_at is not a unix timestamp")
    return QuotaWindow(
        used,
        remaining,
        None if resets_at is None else int(resets_at),
        window_seconds=GLM_WINDOW_SECONDS,
    )


def parse_glm_usage(payload: dict, fetched_at: int) -> GlmUsage:
    """Parse the normalized, credential-free output of the GLM helper."""
    if not isinstance(payload, dict):
        raise QuotaError("GLM helper payload is not an object")
    five_hour = _parse_glm_window(payload.get("five_hour"), "GLM five_hour")
    if five_hour is None:
        raise QuotaError("GLM helper payload has no five_hour window")
    return GlmUsage(five_hour=five_hour, fetched_at=fetched_at)


def _parse_antigravity_window(value: object, field: str) -> QuotaWindow | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise QuotaError(f"{field} window is not an object")
    used, remaining = _percent(value.get("used_percent"), f"{field} used percentage")
    resets_at = _parse_timestamp(value.get("resets_at"), f"{field} resets_at")
    window_seconds = value.get("window_seconds", ROUTE_WINDOW_SECONDS)
    if not isinstance(window_seconds, (int, float)) or isinstance(window_seconds, bool):
        raise QuotaError(f"{field} window_seconds is not numeric")
    if window_seconds <= 0:
        raise QuotaError(f"{field} window_seconds must be positive")
    return QuotaWindow(used, remaining, resets_at, window_seconds=int(window_seconds))


def _antigravity_reset_is_valid(window: QuotaWindow) -> bool:
    # A reading may come from the native CLI, whose fully unused bucket has
    # no countdown.
    if window.resets_at is None:
        return (window.used_percent, window.remaining_percent) == (0, 100)
    return window.resets_at > 0


def parse_antigravity_usage(payload: dict, fetched_at: int) -> AntigravityUsage:
    """Parse the normalized, credential-free quota from the helper."""
    if not isinstance(payload, dict):
        raise QuotaError("Antigravity helper payload is not an object")
    windows = {
        key: _parse_antigravity_window(payload.get(key), f"Antigravity {key}")
        for key in ANTIGRAVITY_WINDOW_KEYS
    }
    if windows["gemini"] is None and windows["third_party"] is None:
        raise QuotaError("Antigravity gemini window missing")
    for key, window in windows.items():
        if window is not None and not _antigravity_reset_is_valid(window):
            raise QuotaError(f"Antigravity helper {key} window has no reset timestamp")
    return AntigravityUsage(fetched_at=fetched_at, **windows)


def parse_kimi_usage(payload: dict, fetched_at: int) -> KimiUsage:
    """Parse the normalized, credential-free output of the Kimi helper."""
    if not isinstance(payload, dict):
        raise QuotaError("Kimi helper payload is not an object")
    coding = _parse_antigravity_window(payload.get("coding"), "Kimi coding")
    if coding is None:
        raise QuotaError("Kimi helper payload has no coding window")
    if coding.resets_at is None:
        raise QuotaError("Kimi helper coding window has no reset timestamp")
    return KimiUsage(coding=coding, fetched_at=fetched_at)


def parse_cursor_usage(payload: dict, fetched_at: int) -> CursorUsage:
    """Parse the normalized, credential-free output of the Cursor helper."""
    if not isinstance(payload, dict):
        raise QuotaError("Cursor helper payload is not an object")
    monthly = _parse_antigravity_window(payload.get("monthly"), "Cursor monthly")
    if monthly is None:
        raise QuotaError("Cursor helper payload has no monthly window")
    if monthly.resets_at is None:
        raise QuotaError("Cursor helper monthly window has no reset timestamp")
    return CursorUsage(monthly=monthly, fetched_at=fetched_at)


def _parse_claude_window(value: object, field: str) -> QuotaWindow | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise QuotaError(f"Claude {field} window is not an object")
    used, remaining = _percent(value.get("utilization"), f"Claude {field} utilization")
    resets_at = _parse_timestamp(value.get("resets_at"), f"Claude {field} resets_at")
    return QuotaWindow(used, remaining, resets_at)


def parse_claude_usage(payload: dict, fetched_at: int) -> ClaudeUsage:
    """Parse the normalized, credential-free output of the bundled helper."""
    if not isinstance(payload, dict):
        raise QuotaError("Claude helper payload is not an object")
    weekly = _parse_claude_window(payload.get("seven_day"), "weekly")
    if weekly is None:
        raise QuotaError("Claude helper payload has no weekly window")

    source_stale = payload.get("stale") is True
    source_age = payload.get("stale_age_seconds")
    source_fetched_at = fetched_at
    if source_stale:
        if isinstance(source_age, (int, float)) and not isinstance(source_age, bool):
            source_fetched_at = fetched_at - max(0, int(source_age))
    elif weekly.resets_at is None:
        raise QuotaError("live Claude weekly window has no reset timestamp")

    return ClaudeUsage(
        weekly=weekly,
        session=_parse_claude_window(payload.get("five_hour"), "five-hour"),
        sonnet=_parse_claude_window(payload.get("seven_day_sonnet"), "Sonnet weekly"),
        fetched_at=source_fetched_at,
        source_stale=source_stale,
    )


def _countdown(resets_at: int | None, now: int) -> str:
    if resets_at is None:
        return ""
    return _duration(max(resets_at - now, 0))


def _duration(seconds: int) -> str:
    days, remainder = divmod(seconds, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h"
    return f"{remainder // 60}m"


def _active_reset_credits(
    credits: tuple[CodexResetCredit, ...], now: int
) -> tuple[CodexResetCredit, ...]:
    return tuple(
        sorted(
            (c for c in credits if c.status == "available" and c.expires_at > now),
            key=lambda c: c.expires_at,
        )
    )


def _format_credit_expiry(ts: int, tz: tzinfo | None = None) -> str:
    try:
        expiry = datetime.fromtimestamp(ts, UTC).astimezone(tz)
    except (OverflowError, OSError, ValueError):
        return "expiry outside calendar range"
    return expiry.strftime("%Y-%m-%d %H:%M %Z")


def _warning(remaining: int) -> str:
    if remaining < 10:
        return "!!"
    if remaining < 20:
        return "!"
    return ""


def _format_window(
    label: str,
    window: QuotaWindow,
    now: int,
    stale: bool,
    *,
    warning: str | None = None,
) -> str:
    remaining = max(0, min(100, window.remaining_percent))
    marker = "~" if stale else ""
    reset = _countdown(window.resets_at, now)
    suffix = f" · {reset}" if reset else ""
    if warning is None:
        warning = _warning(remaining)
    return f"{label} {remaining}%{warning}{marker}{suffix}"


def _format_constraint(label: str, window: QuotaWindow, now: int) -> str:
    return _format_window(label, window, now, stale=False)


def _optional_segments() -> tuple:
    """Optional providers in display order: (value later)."""
    return (
        ("grok", GrokUsage, "Gk", lambda u: u.weekly),
        ("glm", GlmUsage, "Gl", lambda u: u.five_hour),
        ("antigravity", AntigravityUsage, "Ag", lambda u: u.gemini),
        ("kimi", KimiUsage, "Km", lambda u: u.coding),
        ("cursor", CursorUsage, "Cu", lambda u: u.monthly),
    )


def _tighter_claude_constraints(claude: ClaudeUsage) -> list[tuple[str, QuotaWindow]]:
    """Claude windows tighter than the weekly budget, in display order."""
    constraints = []
    for label, window in (("5h", claude.session), ("S", claude.sonnet)):
        if window is not None and (
            window.remaining_percent < claude.weekly.remaining_percent
            or window.remaining_percent < 20
        ):
            constraints.append((label, window))
    return constraints


def format_quota(
    codex: CodexUsage | None,
    claude: ClaudeUsage | None,
    now: int,
    codex_stale: bool = False,
    claude_stale: bool = False,
    grok: GrokUsage | None | object = UNSET,
    grok_stale: bool = False,
    glm: GlmUsage | None | object = UNSET,
    glm_stale: bool = False,
    antigravity: AntigravityUsage | None | object = UNSET,
    antigravity_stale: bool = False,
    kimi: KimiUsage | None | object = UNSET,
    kimi_stale: bool = False,
    cursor: CursorUsage | None | object = UNSET,
    cursor_stale: bool = False,
) -> str:
    codex_text = "Cx n/a"
    if codex is not None:
        codex_text = _format_window("Cx", codex.weekly, now, codex_stale)

    claude_text = "Cl n/a"
    if claude is not None:
        claude_text = _format_window(
            "Cl", claude.weekly, now, claude_stale or claude.source_stale
        )
        constraints = []
        for label, window in (("5h", claude.session), ("S", claude.sonnet)):
            if window is not None and (
                window.remaining_percent < claude.weekly.remaining_percent
                or window.remaining_percent < 20
            ):
                constraints.append(_format_constraint(label, window, now))
        if constraints:
            claude_text += " / " + " / ".join(constraints)

    line = f"{codex_text} | {claude_text}"
    # Optional segments in display order; UNSET omits one, wrong types show n/a.
    values = {
        "grok": grok,
        "glm": glm,
        "antigravity": antigravity,
        "kimi": kimi,
        "cursor": cursor,
    }
    stales = {
        "grok": grok_stale,
        "glm": glm_stale,
        "antigravity": antigravity_stale,
        "kimi": kimi_stale,
        "cursor": cursor_stale,
    }
    for key, usage_type, label, window_of in _optional_segments():
        value = values[key]
        if value is UNSET:
            continue
        usage = value if isinstance(value, usage_type) else None
        text = f"{label} n/a"
        if usage is not None:
            # A window can be absent (Antigravity third-party-only), so the
            # segment falls back to n/a instead of dereferencing None.
            window = window_of(usage)
            if window is not None:
                text = _format_window(label, window, now, stales[key])
        line += f" | {text}"
    return line


def _sidebar_segment(label: str, window: QuotaWindow, now: int, stale: bool) -> str:
    """One compact sidebar segment, such as ``Cx 75%!·2d0h``."""
    remaining = max(0, min(100, window.remaining_percent))
    marker = "~" if stale else ""
    text = f"{label} {remaining}%{_warning(remaining)}{marker}"
    reset = _countdown(window.resets_at, now)
    if reset:
        text += f"·{reset}"
    return text


def _fit_sidebar_segments(segments: list[str]) -> str:
    """Join whole segments with two spaces, ``+N`` overflow, within 36 chars."""
    for count in range(len(segments), 0, -1):
        base = "  ".join(segments[:count])
        omitted = len(segments) - count
        suffix = f"  +{omitted}" if omitted else ""
        if len(base) + len(suffix) <= SIDEBAR_MAX_WIDTH:
            return base + suffix
    return ""


def format_sidebar_rows(
    codex: CodexUsage | None,
    claude: ClaudeUsage | None,
    now: int,
    codex_stale: bool = False,
    claude_stale: bool = False,
    grok: GrokUsage | None | object = UNSET,
    grok_stale: bool = False,
    glm: GlmUsage | None | object = UNSET,
    glm_stale: bool = False,
    antigravity: AntigravityUsage | None | object = UNSET,
    antigravity_stale: bool = False,
    kimi: KimiUsage | None | object = UNSET,
    kimi_stale: bool = False,
    cursor: CursorUsage | None | object = UNSET,
    cursor_stale: bool = False,
) -> tuple[str, str]:
    """Two compact sidebar rows (core, other); live windows only, no n/a."""
    core_segments: list[str] = []
    if codex is not None:
        core_segments.append(_sidebar_segment("Cx", codex.weekly, now, codex_stale))
    if claude is not None:
        core_segments.append(
            _sidebar_segment(
                "Cl", claude.weekly, now, claude_stale or claude.source_stale
            )
        )

    other_segments: list[str] = []
    if claude is not None:
        for label, window in _tighter_claude_constraints(claude):
            other_segments.append(_sidebar_segment(label, window, now, False))
    values = {
        "grok": grok,
        "glm": glm,
        "antigravity": antigravity,
        "kimi": kimi,
        "cursor": cursor,
    }
    stales = {
        "grok": grok_stale,
        "glm": glm_stale,
        "antigravity": antigravity_stale,
        "kimi": kimi_stale,
        "cursor": cursor_stale,
    }
    for key, usage_type, label, window_of in _optional_segments():
        usage = values[key]
        if not isinstance(usage, usage_type):
            continue
        window = window_of(usage)
        if window is None:
            continue
        other_segments.append(_sidebar_segment(label, window, now, stales[key]))

    return (
        _fit_sidebar_segments(core_segments),
        _fit_sidebar_segments(other_segments),
    )


# ---------------------------------------------------------------------------
# Normalized caches and process locking
# ---------------------------------------------------------------------------


def _window_to_dict(window: QuotaWindow | None) -> dict | None:
    if window is None:
        return None
    return {
        "used_percent": window.used_percent,
        "remaining_percent": window.remaining_percent,
        "resets_at": window.resets_at,
    }


def _window_from_dict(value: object, field: str) -> QuotaWindow | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError(f"{field} is not an object")
    used = int(value["used_percent"])
    remaining = int(value["remaining_percent"])
    resets_raw = value.get("resets_at")
    resets_at = None if resets_raw is None else int(resets_raw)
    if not 0 <= used <= 100 or not 0 <= remaining <= 100:
        raise ValueError(f"{field} percentage out of range")
    return QuotaWindow(used, remaining, resets_at)


def _save_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name, suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _open_codex_reset_history(
    path: Path, *, append: bool = False, create: bool = False
) -> BinaryIO:
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= (os.O_RDWR | os.O_APPEND) if append else os.O_RDONLY
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Codex reset history is not a regular file")
        return os.fdopen(fd, "a+b" if append else "rb")
    except BaseException:
        os.close(fd)
        raise


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"{value!r} is not a JSON value")


def _codex_reset_history_objects(handle: BinaryIO) -> Iterator[dict]:
    for line in handle:
        try:
            entry = json.loads(
                line.decode("utf-8"), parse_constant=_reject_json_constant
            )
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            yield entry


def load_codex_reset_history(path: Path, *, limit: int | None = None) -> list[dict]:
    """Read valid history objects in file order, optionally keeping only the newest."""
    if limit is not None and limit <= 0:
        return []
    try:
        with _open_codex_reset_history(path) as handle:
            entries = _codex_reset_history_objects(handle)
            return list(entries if limit is None else deque(entries, maxlen=limit))
    except OSError:
        return []


_ResetCreditSignature = tuple[int, int | None, str, str]


def _sorted_reset_signatures(
    credits: Iterable[_ResetCreditSignature],
) -> tuple[_ResetCreditSignature, ...]:
    return tuple(
        sorted(credits, key=lambda c: (c[0], c[1] is not None, c[1] or 0, c[2], c[3]))
    )


def _stored_reset_signature(
    credits: object,
) -> tuple[_ResetCreditSignature, ...] | None:
    if not isinstance(credits, list):
        return None
    signature = []
    for credit in credits:
        if not isinstance(credit, dict):
            return None
        expires_at = credit.get("expires_at")
        granted_at = credit.get("granted_at")
        reset_type = credit.get("reset_type")
        title = credit.get("title")
        if (
            type(expires_at) is not int
            or (granted_at is not None and type(granted_at) is not int)
            or not isinstance(reset_type, str)
            or not isinstance(title, str)
        ):
            return None
        signature.append((expires_at, granted_at, reset_type, title))
    return _sorted_reset_signatures(signature)


def _append_codex_reset_history(path: Path, usage: CodexUsage) -> None:
    now = usage.fetched_at
    current = _sorted_reset_signatures(
        (c.expires_at, c.granted_at, c.reset_type, c.title)
        for c in _active_reset_credits(usage.reset_credits, now)
    )
    try:
        with _open_codex_reset_history(
            path, append=True, create=bool(current)
        ) as handle:
            # Compare and append under one lock, including for direct cache writers.
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.seek(0)
            previous: tuple[_ResetCreditSignature, ...] = ()
            for entry in _codex_reset_history_objects(handle):
                signature = _stored_reset_signature(entry.get("credits"))
                if signature is not None:
                    previous = signature
            if current == previous:
                return

            current_expiries = {credit[0] for credit in current}
            previous_expiries = {credit[0] for credit in previous}
            removed = sorted(previous_expiries - current_expiries)
            entry = {
                "observed_at": now,
                "available_count": len(current),
                "next_expires_at": current[0][0] if current else None,
                "added_expiries": sorted(current_expiries - previous_expiries),
                "expired_expiries": [expiry for expiry in removed if expiry <= now],
                "consumed_or_removed_expiries": [
                    expiry for expiry in removed if expiry > now
                ],
                "credits": [
                    {
                        "expires_at": expires_at,
                        "granted_at": granted_at,
                        "reset_type": reset_type,
                        "title": title,
                    }
                    for expires_at, granted_at, reset_type, title in current
                ],
            }
            # Preserve a truncated final line, but start the new object on its own line.
            prefix = b""
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    prefix = b"\n"
            payload = json.dumps(entry, separators=(",", ":")).encode("utf-8")
            handle.write(prefix + payload + b"\n")
    except OSError:
        # History is best-effort; the quota cache has already been saved.
        pass


def _valid_reset_credit_bank_counts(count: object, non_expiring: object) -> bool:
    return (
        type(count) is int and type(non_expiring) is int and 0 <= non_expiring <= count
    )


def save_codex_cache(path: Path, usage: CodexUsage) -> None:
    payload = {
        "weekly": _window_to_dict(usage.weekly),
        "fetched_at": usage.fetched_at,
        "plan": usage.plan,
        "reset_credits": [asdict(credit) for credit in usage.reset_credits],
    }
    bank = usage.reset_credit_bank
    if bank is not None and _valid_reset_credit_bank_counts(
        bank.available_count, bank.non_expiring_count
    ):
        payload["reset_credit_bank"] = asdict(bank)
    _save_json(path, payload)
    _append_codex_reset_history(path.with_name(CODEX_RESET_HISTORY_FILENAME), usage)
    if path.name == CODEX_CACHE_FILENAME:
        from quota_observation import record

        record(path.parent, "codex", usage.fetched_at, weekly=usage.weekly)


def _load_reset_credit_bank(
    value: object, credits: object, fetched_at: object
) -> CodexResetCreditBank | None:
    if not isinstance(value, dict) or value.keys() != {
        "available_count",
        "expiries_complete",
        "non_expiring_count",
    }:
        return None
    count = value["available_count"]
    complete = value["expiries_complete"]
    non_expiring = value["non_expiring_count"]
    if type(complete) is not bool or not _valid_reset_credit_bank_counts(
        count, non_expiring
    ):
        return None

    # Only the producer saw credit IDs. Keep its coverage claim only if the
    # cached dates support it, without using legacy normalization as proof.
    if complete:
        credits = [] if credits is None else credits
        complete = (
            type(fetched_at) is int
            and isinstance(credits, list)
            and len(credits) == count - non_expiring
            and all(
                isinstance(credit, dict)
                and credit.get("status") == "available"
                and _is_future_credit_expiry(credit.get("expires_at"), fetched_at)
                for credit in credits
            )
        )
    return CodexResetCreditBank(count, complete, non_expiring)


_WeeklyUsage = TypeVar("_WeeklyUsage", CodexUsage, ClaudeUsage, GrokUsage)
_WEEKLY_EXPIRED_RESET_FIELD = "expired_weekly_resets_at"


def _load_weekly_cache_state(
    path: Path,
    decode: Callable[[dict, QuotaWindow, int], _WeeklyUsage | None],
) -> tuple[_WeeklyUsage | None, int | None]:
    """Read a validated balance or the reset-only record of an expired balance."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None, None
        if _WEEKLY_EXPIRED_RESET_FIELD in raw:
            reset = raw[_WEEKLY_EXPIRED_RESET_FIELD]
            if len(raw) == 1 and type(reset) is int:
                return None, reset
            return None, None

        # A malformed row must not supply a reset that clears attempt backoff.
        weekly = raw["weekly"]
        if not isinstance(weekly, dict):
            return None, None
        used = weekly["used_percent"]
        remaining = weekly["remaining_percent"]
        reset = weekly.get("resets_at")
        fetched_at = raw["fetched_at"]
        if (
            type(used) is not int
            or type(remaining) is not int
            or not 0 <= used <= 100
            or not 0 <= remaining <= 100
            or (reset is not None and type(reset) is not int)
            or type(fetched_at) is not int
        ):
            return None, None
        usage = decode(raw, QuotaWindow(used, remaining, reset), fetched_at)
        return usage, reset if usage is not None else None
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None, None


def _decode_codex_cache(
    raw: dict, weekly: QuotaWindow, fetched_at: int
) -> CodexUsage | None:
    if weekly.resets_at is None:
        return None
    credits = raw.get("reset_credits")
    return CodexUsage(
        weekly,
        fetched_at,
        str(raw.get("plan", "")),
        _parse_reset_credits(credits, cached=True),
        _load_reset_credit_bank(raw.get("reset_credit_bank"), credits, fetched_at),
    )


def load_codex_cache(path: Path) -> CodexUsage | None:
    usage, _ = _load_weekly_cache_state(path, _decode_codex_cache)
    return usage


def save_claude_cache(path: Path, usage: ClaudeUsage) -> None:
    _save_json(
        path,
        {
            "weekly": _window_to_dict(usage.weekly),
            "session": _window_to_dict(usage.session),
            "sonnet": _window_to_dict(usage.sonnet),
            "fetched_at": usage.fetched_at,
            "source_stale": usage.source_stale,
        },
    )


def _decode_claude_cache(
    raw: dict, weekly: QuotaWindow, fetched_at: int
) -> ClaudeUsage:
    return ClaudeUsage(
        weekly=weekly,
        session=_window_from_dict(raw.get("session"), "Claude session"),
        sonnet=_window_from_dict(raw.get("sonnet"), "Claude Sonnet"),
        fetched_at=fetched_at,
        source_stale=raw.get("source_stale") is True,
    )


def load_claude_cache(path: Path) -> ClaudeUsage | None:
    usage, _ = _load_weekly_cache_state(path, _decode_claude_cache)
    return usage


def _attempt_path(cache_path: Path) -> Path:
    return cache_path.with_suffix(".attempt.json")


def save_grok_cache(path: Path, usage: GrokUsage) -> None:
    _save_json(
        path,
        {"weekly": _window_to_dict(usage.weekly), "fetched_at": usage.fetched_at},
    )


def _decode_grok_cache(
    _raw: dict, weekly: QuotaWindow, fetched_at: int
) -> GrokUsage | None:
    if weekly.resets_at is None:
        return None
    return GrokUsage(weekly, fetched_at)


def load_grok_cache(path: Path) -> GrokUsage | None:
    usage, _ = _load_weekly_cache_state(path, _decode_grok_cache)
    return usage


def _discard_weekly_balance(path: Path, resets_at: int | None) -> None:
    if resets_at is not None:
        try:
            _save_json(path, {_WEEKLY_EXPIRED_RESET_FIELD: resets_at})
            return
        except OSError:
            # Still remove the expired balance if its reset cannot be saved.
            pass
    try:
        path.unlink()
    except OSError:
        pass


def save_glm_cache(path: Path, usage: GlmUsage) -> None:
    _save_json(
        path,
        {"five_hour": _window_to_dict(usage.five_hour), "fetched_at": usage.fetched_at},
    )


def load_glm_cache(path: Path) -> GlmUsage | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        five_hour = _parse_glm_window(raw["five_hour"], "GLM five_hour")
        if five_hour is None:
            return None
        return GlmUsage(five_hour, int(raw["fetched_at"]))
    except (OSError, KeyError, TypeError, ValueError, OverflowError, QuotaError):
        return None


def _antigravity_window_to_dict(window: QuotaWindow) -> dict:
    payload = _window_to_dict(window) or {}
    payload["window_seconds"] = window.window_seconds
    return payload


def save_antigravity_cache(path: Path, usage: AntigravityUsage) -> None:
    payload: dict[str, object] = {}
    for key in ANTIGRAVITY_WINDOW_KEYS:
        window = getattr(usage, key)
        if window is not None:
            payload[key] = _antigravity_window_to_dict(window)
    payload["fetched_at"] = usage.fetched_at
    _save_json(path, payload)
    source = {
        ANTIGRAVITY_CACHE_FILENAME: "antigravity",
        ANTIGRAVITY_PRO_CACHE_FILENAME: "antigravity_pro",
    }.get(path.name)
    if source:
        from quota_observation import record

        record(
            path.parent,
            source,
            usage.fetched_at,
            weekly=usage.gemini_weekly,
            session=usage.gemini_session,
        )


def _load_antigravity_window(raw: object) -> QuotaWindow | None:
    """One cached window; ``None`` only for an absent key, else raise."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise TypeError("window is not an object")
    used = int(raw["used_percent"])
    remaining = int(raw["remaining_percent"])
    resets_raw = raw["resets_at"]
    resets_at = None if resets_raw is None else int(resets_raw)
    window_seconds = int(raw.get("window_seconds", ROUTE_WINDOW_SECONDS))
    if not 0 <= used <= 100 or not 0 <= remaining <= 100 or window_seconds <= 0:
        raise ValueError("window values out of range")
    window = QuotaWindow(used, remaining, resets_at, window_seconds)
    if not _antigravity_reset_is_valid(window):
        raise ValueError("window has no reset timestamp")
    return window


def load_antigravity_cache(path: Path) -> AntigravityUsage | None:
    """Read an unstamped Antigravity quota cache."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("source") is not None:
            return None
        windows = {
            key: _load_antigravity_window(raw.get(key))
            for key in ANTIGRAVITY_WINDOW_KEYS
        }
        if windows["gemini"] is None and windows["third_party"] is None:
            return None
        return AntigravityUsage(fetched_at=int(raw["fetched_at"]), **windows)
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def save_kimi_cache(path: Path, usage: KimiUsage) -> None:
    payload = _window_to_dict(usage.coding) or {}
    payload["window_seconds"] = usage.coding.window_seconds
    _save_json(path, {"coding": payload, "fetched_at": usage.fetched_at})


def load_kimi_cache(path: Path) -> KimiUsage | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        coding_raw = raw["coding"]
        if not isinstance(coding_raw, dict):
            return None
        used = int(coding_raw["used_percent"])
        remaining = int(coding_raw["remaining_percent"])
        resets_raw = coding_raw.get("resets_at")
        if resets_raw is None:
            return None
        window_seconds = int(coding_raw.get("window_seconds", ROUTE_WINDOW_SECONDS))
        if not 0 <= used <= 100 or not 0 <= remaining <= 100 or window_seconds <= 0:
            return None
        return KimiUsage(
            QuotaWindow(used, remaining, int(resets_raw), window_seconds),
            int(raw["fetched_at"]),
        )
    except (OSError, KeyError, TypeError, ValueError, QuotaError):
        return None


def save_cursor_cache(path: Path, usage: CursorUsage) -> None:
    payload = _window_to_dict(usage.monthly) or {}
    payload["window_seconds"] = usage.monthly.window_seconds
    _save_json(path, {"monthly": payload, "fetched_at": usage.fetched_at})


def load_cursor_cache(path: Path) -> CursorUsage | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        monthly_raw = raw["monthly"]
        if not isinstance(monthly_raw, dict):
            return None
        used = int(monthly_raw["used_percent"])
        remaining = int(monthly_raw["remaining_percent"])
        resets_raw = monthly_raw.get("resets_at")
        if resets_raw is None:
            return None
        window_seconds = int(monthly_raw.get("window_seconds", ROUTE_WINDOW_SECONDS))
        if not 0 <= used <= 100 or not 0 <= remaining <= 100 or window_seconds <= 0:
            return None
        return CursorUsage(
            QuotaWindow(used, remaining, int(resets_raw), window_seconds),
            int(raw["fetched_at"]),
        )
    except (OSError, KeyError, TypeError, ValueError, QuotaError):
        return None


@dataclass(frozen=True)
class _AttemptRecord:
    attempted_at: int | None = None
    unconfirmed: bool = False

    def leaves_cache_stale(self, fetched_at: int | None) -> bool:
        # Timestamp-only rows imply staleness only if newer than the cache.
        return (
            fetched_at is not None
            and self.attempted_at is not None
            and (self.unconfirmed or self.attempted_at > fetched_at)
        )


def _load_attempt(path: Path) -> _AttemptRecord:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("source") is not None:
            # An attempt stamped by the removed selector is not ours.
            return _AttemptRecord()
        return _AttemptRecord(int(raw["attempted_at"]), raw.get("failed") is True)
    except (OSError, KeyError, TypeError, ValueError):
        return _AttemptRecord()


def _save_attempt(path: Path, attempted_at: int, *, unconfirmed: bool = False) -> None:
    # Record the attempt before querying so even crashes enter backoff. The
    # on-disk failure flag covers pending attempts until a replacement is saved.
    payload = {"attempted_at": attempted_at}
    if unconfirmed:
        payload["failed"] = True
    _save_json(path, payload)


@contextmanager
def _cache_lock(cache_path: Path) -> Iterator[None]:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.with_suffix(cache_path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _discard_expired(path: Path, usage: CodexUsage | ClaudeUsage | None, now: int):
    if usage is not None and now - usage.fetched_at <= CACHE_TTL_SECS:
        return usage
    if usage is not None:
        try:
            path.unlink()
        except OSError:
            pass
    return None


# ---------------------------------------------------------------------------
# Bounded data-source clients
# ---------------------------------------------------------------------------


def _codex_request(
    request_id: int | None, method: str, params: dict | None = None
) -> str:
    request: dict = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        request["id"] = request_id
    if params is not None:
        request["params"] = params
    return json.dumps(request)


def query_codex(now: int | None = None, codex_bin: str = "codex") -> CodexUsage:
    """Query Codex app-server without reading credential or session stores."""
    if now is None:
        now = int(time.time())
    try:
        process = subprocess.Popen(
            [codex_bin, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        raise QuotaError(f"cannot start Codex app-server: {exc}") from exc

    deadline = time.monotonic() + SUBPROCESS_TIMEOUT_SECS
    lines: queue.Queue[str] = queue.Queue()

    def pump_stdout() -> None:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                lines.put(line)
        except OSError:
            pass
        finally:
            lines.put("")

    threading.Thread(target=pump_stdout, daemon=True).start()

    def send(line: str) -> None:
        if deadline - time.monotonic() <= 0:
            raise QuotaError("Codex app-server deadline exceeded")
        assert process.stdin is not None
        try:
            process.stdin.write(line + "\n")
            process.stdin.flush()
        except OSError as exc:
            raise QuotaError(f"Codex app-server stdin failure: {exc}") from exc

    def read_result(target_id: int) -> dict:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise QuotaError("Codex app-server deadline exceeded")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise QuotaError("Codex app-server deadline exceeded") from None
            if line == "":
                raise QuotaError("Codex app-server closed its output stream")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == target_id:
                if "error" in message:
                    raise QuotaError("Codex app-server returned an error")
                return message.get("result") or {}

    rate_limit_payload: dict | None = None
    try:
        send(
            _codex_request(
                1,
                "initialize",
                {"clientInfo": {"name": "herdr-model-lanes", "version": "2"}},
            )
        )
        read_result(1)
        send(_codex_request(None, "initialized", {}))
        send(_codex_request(2, "account/read", {}))
        account = read_result(2)
        auth = account.get("authMethod")
        if isinstance(account.get("auth"), dict):
            auth = auth or account["auth"].get("method")
        if auth and "api" in str(auth).lower():
            raise QuotaError("Codex uses API-key authentication, not a subscription")
        send(_codex_request(3, "account/rateLimits/read", {}))
        rate_limit_payload = read_result(3)
    except QuotaError:
        raise
    except (OSError, ValueError) as exc:
        raise QuotaError(f"Codex app-server protocol failure: {exc}") from exc
    finally:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    if rate_limit_payload is None:
        raise QuotaError("no Codex rate-limit response received")
    return parse_codex_usage(rate_limit_payload, fetched_at=now)


def _load_helper_payload(command: list[str], timeout: int, label: str) -> object:
    """Run a usage helper and parse its stdout; never forward helper text."""
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise QuotaError(
            f"cannot obtain {label} usage from helper: {type(exc).__name__}"
        ) from exc
    if completed.returncode != 0:
        raise QuotaError(f"{label} helper failed with rc={completed.returncode}")
    stdout = completed.stdout or ""
    if len(stdout) > MAX_HELPER_STDOUT_CHARS:
        raise QuotaError(f"{label} helper returned too much output")
    try:
        return json.loads(stdout)
    except (ValueError, RecursionError) as exc:
        raise QuotaError(f"{label} helper returned invalid JSON") from exc


def default_claude_command() -> list[str]:
    """Default helper invocation: current interpreter, bundled module path."""
    return [sys.executable, str(Path(__file__).with_name("claude_max_usage.py"))]


def query_claude(
    now: int | None = None, claude_command: list[str] | None = None
) -> ClaudeUsage:
    """Obtain normalized Claude Max usage from the bundled helper subprocess."""
    if now is None:
        now = int(time.time())
    command = claude_command if claude_command is not None else default_claude_command()
    payload = _load_helper_payload(command, CLAUDE_HELPER_TIMEOUT_SECS, "Claude")
    usage = parse_claude_usage(payload, fetched_at=now)
    if now - usage.fetched_at > CACHE_TTL_SECS:
        raise QuotaError(
            "Claude helper fallback is older than the six-hour display limit"
        )
    return usage


# ---------------------------------------------------------------------------
# Herdr workspace publication
# ---------------------------------------------------------------------------


def default_grok_command() -> list[str]:
    """Default Grok helper invocation: current interpreter, bundled module."""
    return [sys.executable, str(Path(__file__).with_name("grok_usage.py"))]


def query_grok(
    now: int | None = None, grok_command: list[str] | None = None
) -> GrokUsage:
    """Obtain normalized Grok usage from the bundled helper subprocess."""
    if now is None:
        now = int(time.time())
    command = grok_command if grok_command is not None else default_grok_command()
    payload = _load_helper_payload(command, GROK_HELPER_TIMEOUT_SECS, "Grok")
    return parse_grok_usage(payload, fetched_at=now)


def default_glm_command() -> list[str]:
    """Default GLM helper invocation: current interpreter, bundled module."""
    return [sys.executable, str(Path(__file__).with_name("glm_usage.py"))]


def default_antigravity_command() -> list[str]:
    """Default Antigravity helper invocation: current interpreter, bundled module."""
    return [sys.executable, str(Path(__file__).with_name("antigravity_usage.py"))]


def query_glm(now: int | None = None, glm_command: list[str] | None = None) -> GlmUsage:
    """Obtain normalized GLM usage from the bundled helper subprocess."""
    if now is None:
        now = int(time.time())
    command = glm_command if glm_command is not None else default_glm_command()
    payload = _load_helper_payload(command, GLM_HELPER_TIMEOUT_SECS, "GLM")
    return parse_glm_usage(payload, fetched_at=now)


def query_antigravity(
    now: int | None = None, antigravity_command: list[str] | None = None
) -> AntigravityUsage:
    """Obtain quota from the bundled helper, which asks the native CLI first."""
    if now is None:
        now = int(time.time())
    command = (
        antigravity_command
        if antigravity_command is not None
        else default_antigravity_command()
    )
    payload = _load_helper_payload(
        command, ANTIGRAVITY_HELPER_TIMEOUT_SECS, "Antigravity"
    )
    return parse_antigravity_usage(payload, fetched_at=now)


def default_kimi_command() -> list[str]:
    """Default Kimi helper invocation: current interpreter, bundled module."""
    return [sys.executable, str(Path(__file__).with_name("kimi_usage.py"))]


def query_kimi(
    now: int | None = None, kimi_command: list[str] | None = None
) -> KimiUsage:
    """Obtain normalized Kimi Code usage from the bundled helper subprocess."""
    if now is None:
        now = int(time.time())
    command = kimi_command if kimi_command is not None else default_kimi_command()
    payload = _load_helper_payload(command, KIMI_HELPER_TIMEOUT_SECS, "Kimi")
    return parse_kimi_usage(payload, fetched_at=now)


def default_cursor_command() -> list[str]:
    """Default Cursor helper invocation: current interpreter, bundled module."""
    return [sys.executable, str(Path(__file__).with_name("cursor_usage.py"))]


def query_cursor(
    now: int | None = None, cursor_command: list[str] | None = None
) -> CursorUsage:
    """Obtain normalized Cursor usage from the bundled helper subprocess."""
    if now is None:
        now = int(time.time())
    command = cursor_command if cursor_command is not None else default_cursor_command()
    payload = _load_helper_payload(command, CURSOR_HELPER_TIMEOUT_SECS, "Cursor")
    return parse_cursor_usage(payload, fetched_at=now)


def _herdr(herdr_bin: str, args: list[str]) -> dict:
    command = args[1] if len(args) > 1 else args[0]
    try:
        completed = subprocess.run(
            [herdr_bin, *args],
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_SECS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise QuotaError(f"herdr {command} failed: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise QuotaError(f"herdr {command} failed: rc={completed.returncode}")
    try:
        return json.loads(completed.stdout or "{}")
    except ValueError:
        return {}


def _list_workspaces(herdr_bin: str) -> list[dict]:
    result = _herdr(herdr_bin, ["workspace", "list"])
    return (result.get("result") or {}).get("workspaces") or []


def publish_to_focused_workspace(
    core_row: str, other_row: str, herdr_bin: str = "herdr"
) -> None:
    """Set the two sidebar tokens on the focused workspace; clear elsewhere.

    One ``report-metadata`` call per workspace: the legacy ``model_quota``
    token is always cleared, nonempty rows are set on the focused workspace
    while empty rows are cleared, and both row tokens are cleared elsewhere.
    """
    workspaces = _list_workspaces(herdr_bin)
    for workspace in workspaces:
        args = [
            "workspace",
            "report-metadata",
            workspace["workspace_id"],
            "--source",
            PLUGIN_ID,
            "--ttl-ms",
            str(TOKEN_TTL_MS),
            "--clear-token",
            TOKEN_LEGACY_NAME,
        ]
        if workspace.get("focused"):
            for name, row in (
                (TOKEN_CORE_NAME, core_row),
                (TOKEN_OTHER_NAME, other_row),
            ):
                args.extend(
                    ["--token", f"{name}={row}"] if row else ["--clear-token", name]
                )
        else:
            args.extend(
                ["--clear-token", TOKEN_CORE_NAME, "--clear-token", TOKEN_OTHER_NAME]
            )
        _herdr(herdr_bin, args)


def clear_all(herdr_bin: str = "herdr") -> None:
    """Clear every model quota token from every workspace."""
    for workspace in _list_workspaces(herdr_bin):
        args = [
            "workspace",
            "report-metadata",
            workspace["workspace_id"],
            "--source",
            PLUGIN_ID,
            "--clear-token",
            TOKEN_LEGACY_NAME,
            "--clear-token",
            TOKEN_CORE_NAME,
            "--clear-token",
            TOKEN_OTHER_NAME,
        ]
        _herdr(herdr_bin, args)


# ---------------------------------------------------------------------------
# Independent refresh orchestration
# ---------------------------------------------------------------------------


def _weekly_source_is_stale(usage: CodexUsage | ClaudeUsage | GrokUsage | None) -> bool:
    return isinstance(usage, ClaudeUsage) and usage.source_stale


def _refresh_weekly(
    force: bool,
    cache_path: Path,
    now: int,
    *,
    provider: str,
    refresh_interval: int,
    decode: Callable[[dict, QuotaWindow, int], _WeeklyUsage | None],
    query: Callable[[int], _WeeklyUsage],
    save: Callable[[Path, _WeeklyUsage], None],
) -> tuple[_WeeklyUsage | None, bool, str | None]:
    with _cache_lock(cache_path):
        cached, cached_reset = _load_weekly_cache_state(cache_path, decode)
        attempt_path = _attempt_path(cache_path)
        attempt = _load_attempt(attempt_path)
        decision = decide_weekly_refresh(
            now=now,
            fetched_at=cached.fetched_at if cached is not None else None,
            resets_at=cached_reset,
            attempted_at=attempt.attempted_at,
            attempt_unconfirmed=attempt.unconfirmed,
            force=force,
            refresh_interval=refresh_interval,
            cache_ttl=CACHE_TTL_SECS,
        )
        # Strip aged balances even during backoff, but retain recent ended
        # rows on disk so their reset still governs the next attempt.
        if decision.discard_expired_balance:
            _discard_weekly_balance(cache_path, cached_reset)
        if not decision.use_cached_balance:
            cached = None
        if not decision.should_refresh:
            stale = decision.stale_from_attempt or _weekly_source_is_stale(cached)
            return cached, stale, None

        now = decision.effective_now
        _save_attempt(attempt_path, now, unconfirmed=True)
        try:
            usage = query(now)
            if week_has_ended(usage.weekly.resets_at, now):
                raise QuotaError(f"{provider} weekly window has already ended")
            save(cache_path, usage)
        except QuotaError as exc:
            return cached, cached is not None, str(exc)
        _save_attempt(attempt_path, now)
        return usage, _weekly_source_is_stale(usage), None


def _refresh_codex(
    force: bool,
    cache_path: Path,
    now: int,
    codex_bin: str,
) -> tuple[CodexUsage | None, bool, str | None]:
    return _refresh_weekly(
        force,
        cache_path,
        now,
        provider="Codex",
        refresh_interval=CODEX_REFRESH_INTERVAL_SECS,
        decode=_decode_codex_cache,
        query=lambda now: query_codex(now=now, codex_bin=codex_bin),
        save=save_codex_cache,
    )


def _refresh_claude(
    force: bool,
    cache_path: Path,
    now: int,
    claude_command: list[str] | None,
) -> tuple[ClaudeUsage | None, bool, str | None]:
    return _refresh_weekly(
        force,
        cache_path,
        now,
        provider="Claude",
        refresh_interval=CLAUDE_REFRESH_INTERVAL_SECS,
        decode=_decode_claude_cache,
        query=lambda now: query_claude(now=now, claude_command=claude_command),
        save=save_claude_cache,
    )


def _refresh_grok(
    force: bool,
    cache_path: Path,
    now: int,
    grok_command: list[str] | None,
) -> tuple[GrokUsage | None, bool, str | None]:
    return _refresh_weekly(
        force,
        cache_path,
        now,
        provider="Grok",
        refresh_interval=GROK_REFRESH_INTERVAL_SECS,
        decode=_decode_grok_cache,
        query=lambda now: query_grok(now=now, grok_command=grok_command),
        save=save_grok_cache,
    )


def _refresh_glm(
    force: bool,
    cache_path: Path,
    now: int,
    glm_command: list[str] | None,
) -> tuple[GlmUsage | None, bool, str | None]:
    return _refresh_five_minute(
        force,
        cache_path,
        now,
        window_keys=("five_hour",),
        refresh_interval=GLM_REFRESH_INTERVAL_SECS,
        load=load_glm_cache,
        query=lambda now: query_glm(now=now, glm_command=glm_command),
        save=save_glm_cache,
    )


def _refresh_antigravity(
    force: bool,
    cache_path: Path,
    now: int,
    antigravity_command: list[str] | None,
) -> tuple[AntigravityUsage | None, bool, str | None]:
    return _refresh_five_minute(
        force,
        cache_path,
        now,
        window_keys=ANTIGRAVITY_WINDOW_KEYS,
        refresh_interval=ANTIGRAVITY_REFRESH_INTERVAL_SECS,
        load=load_antigravity_cache,
        query=lambda now: query_antigravity(
            now=now, antigravity_command=antigravity_command
        ),
        save=save_antigravity_cache,
    )


_FiveMinuteUsage = TypeVar("_FiveMinuteUsage", GlmUsage, AntigravityUsage)
_EXPIRED_WINDOW_RESETS_FIELD = "expired_window_resets_at"


def _window_resets(
    usage: GlmUsage | AntigravityUsage, window_keys: tuple[str, ...]
) -> dict[str, int]:
    resets = {}
    for key in window_keys:
        window = getattr(usage, key)
        if window is not None and window.resets_at is not None:
            resets[key] = window.resets_at
    return resets


def _load_five_minute_cache_state(
    path: Path,
    window_keys: tuple[str, ...],
    load: Callable[[Path], _FiveMinuteUsage | None],
) -> tuple[_FiveMinuteUsage | None, dict[str, int]]:
    # Reserve the timing marker before calling the normal loaders, which tolerate
    # extra fields. A mixed record must not supply either balances or resets.
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None, {}
    if not isinstance(raw, dict):
        return None, {}
    if _EXPIRED_WINDOW_RESETS_FIELD in raw:
        resets = raw[_EXPIRED_WINDOW_RESETS_FIELD]
        if (
            len(raw) == 1
            and isinstance(resets, dict)
            and all(
                key in window_keys and type(reset) is int
                for key, reset in resets.items()
            )
        ):
            return None, resets
        return None, {}

    cached = load(path)
    if cached is None:
        return None, {}
    return cached, _window_resets(cached, window_keys)


def _load_five_minute_attempt(path: Path) -> _AttemptRecord:
    # Match _load_attempt's record rules, but only a missing file is a cold start.
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("source") is not None:
            return _AttemptRecord()
        return _AttemptRecord(int(raw["attempted_at"]), raw.get("failed") is True)
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        return _AttemptRecord()


def _refresh_five_minute(
    force: bool,
    cache_path: Path,
    now: int,
    *,
    window_keys: tuple[str, ...],
    refresh_interval: int,
    load: Callable[[Path], _FiveMinuteUsage | None],
    query: Callable[[int], _FiveMinuteUsage],
    save: Callable[[Path, _FiveMinuteUsage], None],
) -> tuple[_FiveMinuteUsage | None, bool, str | None]:
    with _cache_lock(cache_path):
        cached, resets = _load_five_minute_cache_state(cache_path, window_keys, load)
        attempt_path = _attempt_path(cache_path)
        attempt_error = None
        try:
            attempt = _load_five_minute_attempt(attempt_path)
        except OSError as exc:
            # Without the recorded clock, only TTL eviction at supplied now is safe.
            attempt_error = str(exc) or type(exc).__name__
            attempt = _AttemptRecord()
        if attempt.attempted_at is not None:
            now = max(now, attempt.attempted_at)

        # The latest crossed boundary subsumes earlier ones for backoff. Keep
        # every later reset on disk, even when no usable primary survives.
        ended = {
            key: reset for key, reset in resets.items() if week_has_ended(reset, now)
        }
        decision = decide_weekly_refresh(
            now=now,
            fetched_at=cached.fetched_at if cached is not None else None,
            resets_at=max(ended.values(), default=None),
            attempted_at=attempt.attempted_at,
            attempt_unconfirmed=attempt.unconfirmed,
            force=force,
            refresh_interval=refresh_interval,
            cache_ttl=CACHE_TTL_SECS,
        )
        if decision.discard_expired_balance:
            try:
                _save_json(cache_path, {_EXPIRED_WINDOW_RESETS_FIELD: resets})
            except OSError:
                # A delayed caller could still see the balance at the TTL boundary.
                _discard_expired(cache_path, cached, now)
            cached = None
        if attempt_error is not None:
            return None, False, attempt_error

        if cached is not None and ended:
            # A reset invalidates only its own window, not the live siblings.
            if isinstance(cached, GlmUsage):
                cached = None
            else:
                cached = replace(cached, **dict.fromkeys(ended))
                if cached.gemini is None and cached.third_party is None:
                    cached = None

        if not decision.should_refresh:
            stale = cached is not None and attempt.leaves_cache_stale(cached.fetched_at)
            return cached, stale, None

        try:
            _save_attempt(attempt_path, now, unconfirmed=True)
            usage = query(now)
            for key, reset in _window_resets(usage, window_keys).items():
                if week_has_ended(reset, now):
                    raise QuotaError(f"{key} window has already ended")
            save(cache_path, usage)
            _save_attempt(attempt_path, now)
        except (QuotaError, OSError) as exc:
            return cached, cached is not None, str(exc) or type(exc).__name__
        return usage, False, None


def _refresh_kimi(
    force: bool,
    cache_path: Path,
    now: int,
    kimi_command: list[str] | None,
) -> tuple[KimiUsage | None, bool, str | None]:
    with _cache_lock(cache_path):
        cached = _discard_expired(cache_path, load_kimi_cache(cache_path), now)
        attempt_path = _attempt_path(cache_path)
        attempt = _load_attempt(attempt_path)
        fetched_at = cached.fetched_at if cached is not None else None
        freshness = max(fetched_at or 0, attempt.attempted_at or 0)
        if not force and freshness and now - freshness < KIMI_REFRESH_INTERVAL_SECS:
            return cached, attempt.leaves_cache_stale(fetched_at), None
        _save_attempt(attempt_path, now, unconfirmed=True)
        try:
            usage = query_kimi(now=now, kimi_command=kimi_command)
            save_kimi_cache(cache_path, usage)
        except QuotaError as exc:
            return cached, cached is not None, str(exc)
        _save_attempt(attempt_path, now)
        return usage, False, None


def _refresh_cursor(
    force: bool,
    cache_path: Path,
    now: int,
    cursor_command: list[str] | None,
) -> tuple[CursorUsage | None, bool, str | None]:
    with _cache_lock(cache_path):
        cached = _discard_expired(cache_path, load_cursor_cache(cache_path), now)
        attempt_path = _attempt_path(cache_path)
        attempt = _load_attempt(attempt_path)
        fetched_at = cached.fetched_at if cached is not None else None
        freshness = max(fetched_at or 0, attempt.attempted_at or 0)
        if not force and freshness and now - freshness < CURSOR_REFRESH_INTERVAL_SECS:
            return cached, attempt.leaves_cache_stale(fetched_at), None
        _save_attempt(attempt_path, now, unconfirmed=True)
        try:
            usage = query_cursor(now=now, cursor_command=cursor_command)
            save_cursor_cache(cache_path, usage)
        except QuotaError as exc:
            return cached, cached is not None, str(exc)
        _save_attempt(attempt_path, now)
        return usage, False, None


def state_dir_from_env() -> Path | None:
    """Resolve the cache directory: Herdr's variable first, then the standalone one."""
    for name in ("HERDR_PLUGIN_STATE_DIR", "MODEL_LANES_STATE_DIR"):
        value = os.environ.get(name)
        if value:
            return Path(value)
    return None


_RefreshResult = TypeVar("_RefreshResult")


def _run_provider_refreshes(
    tasks: Sequence[Callable[[], _RefreshResult]],
) -> list[_RefreshResult]:
    """Run independent provider refreshes concurrently while preserving order."""
    if len(tasks) <= 1:
        return [task() for task in tasks]
    with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        futures = [executor.submit(task) for task in tasks]
        return [future.result() for future in futures]


def refresh(
    force: bool = False,
    state_dir: Path | None = None,
    now: int | None = None,
    herdr_bin: str = "herdr",
    codex_bin: str = "codex",
    claude_command: list[str] | None = None,
    grok_command: list[str] | None = None,
    include_grok: bool = False,
    glm_command: list[str] | None = None,
    include_glm: bool = False,
    antigravity_command: list[str] | None = None,
    include_antigravity: bool = False,
    kimi_command: list[str] | None = None,
    include_kimi: bool = False,
    cursor_command: list[str] | None = None,
    include_cursor: bool = False,
    emit: bool = True,
) -> RefreshOutcome:
    if now is None:
        now = int(time.time())
    if state_dir is None:
        state_dir = state_dir_from_env()
        if state_dir is None:
            line = format_quota(None, None, now)
            print(line, file=sys.stdout if emit else sys.stderr, flush=True)
            return RefreshOutcome(None, None, False, False, ("no state dir",))

    tasks: list[tuple[str, Callable[[], tuple[object, bool, str | None]]]] = [
        (
            "codex",
            partial(
                _refresh_codex,
                force,
                state_dir / CODEX_CACHE_FILENAME,
                now,
                codex_bin,
            ),
        ),
        (
            "claude",
            partial(
                _refresh_claude,
                force,
                state_dir / CLAUDE_CACHE_FILENAME,
                now,
                claude_command,
            ),
        ),
    ]
    if include_grok:
        tasks.append(
            (
                "grok",
                partial(
                    _refresh_grok,
                    force,
                    state_dir / GROK_CACHE_FILENAME,
                    now,
                    grok_command,
                ),
            )
        )
    if include_glm:
        tasks.append(
            (
                "glm",
                partial(
                    _refresh_glm,
                    force,
                    state_dir / GLM_CACHE_FILENAME,
                    now,
                    glm_command,
                ),
            )
        )
    if include_antigravity:
        tasks.append(
            (
                "antigravity",
                partial(
                    _refresh_antigravity,
                    force,
                    state_dir / ANTIGRAVITY_CACHE_FILENAME,
                    now,
                    antigravity_command,
                ),
            )
        )
    if include_kimi:
        tasks.append(
            (
                "kimi",
                partial(
                    _refresh_kimi,
                    force,
                    state_dir / KIMI_CACHE_FILENAME,
                    now,
                    kimi_command,
                ),
            )
        )
    if include_cursor:
        tasks.append(
            (
                "cursor",
                partial(
                    _refresh_cursor,
                    force,
                    state_dir / CURSOR_CACHE_FILENAME,
                    now,
                    cursor_command,
                ),
            )
        )

    outcomes = dict(
        zip(
            (name for name, _ in tasks),
            _run_provider_refreshes([task for _, task in tasks]),
            strict=True,
        )
    )
    codex, codex_stale, codex_error = outcomes["codex"]
    claude, claude_stale, claude_error = outcomes["claude"]
    grok, grok_stale, grok_error = outcomes.get("grok", (None, False, None))
    glm, glm_stale, glm_error = outcomes.get("glm", (None, False, None))
    antigravity, antigravity_stale, antigravity_error = outcomes.get(
        "antigravity", (None, False, None)
    )
    kimi, kimi_stale, kimi_error = outcomes.get("kimi", (None, False, None))
    cursor, cursor_stale, cursor_error = outcomes.get("cursor", (None, False, None))
    line = format_quota(
        codex,
        claude,
        now,
        codex_stale,
        claude_stale,
        grok if include_grok else UNSET,
        grok_stale,
        glm if include_glm else UNSET,
        glm_stale,
        antigravity if include_antigravity else UNSET,
        antigravity_stale,
        kimi if include_kimi else UNSET,
        kimi_stale,
        cursor if include_cursor else UNSET,
        cursor_stale,
    )
    core_row, other_row = format_sidebar_rows(
        codex,
        claude,
        now,
        codex_stale,
        claude_stale,
        grok if include_grok else UNSET,
        grok_stale,
        glm if include_glm else UNSET,
        glm_stale,
        antigravity if include_antigravity else UNSET,
        antigravity_stale,
        kimi if include_kimi else UNSET,
        kimi_stale,
        cursor if include_cursor else UNSET,
        cursor_stale,
    )
    try:
        publish_to_focused_workspace(core_row, other_row, herdr_bin=herdr_bin)
    except QuotaError:
        pass
    print(line, file=sys.stdout if emit else sys.stderr, flush=True)
    errors = tuple(
        error
        for error in (
            codex_error,
            claude_error,
            grok_error,
            glm_error,
            antigravity_error,
            kimi_error,
            cursor_error,
        )
        if error
    )
    return RefreshOutcome(
        codex,
        claude,
        codex_stale,
        claude_stale,
        errors,
        grok,
        grok_stale,
        glm,
        glm_stale,
        antigravity,
        antigravity_stale,
        kimi,
        kimi_stale,
        cursor,
        cursor_stale,
    )


# ---------------------------------------------------------------------------
# Model-class routing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LaneSpec:
    name: str
    kind: str
    args: tuple[str, ...]
    quota: str
    classified_ok: bool


@dataclass(frozen=True)
class ClassSpec:
    name: str
    description: str
    lanes: tuple[LaneSpec, ...]


def load_class_spec(name: str, path: Path | None = None) -> ClassSpec:
    """Load one model class from ``classes.toml`` beside the manifest."""
    if path is None:
        path = Path(__file__).with_name(CLASSES_FILENAME)
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise QuotaError(
            f"cannot read {CLASSES_FILENAME}: {type(exc).__name__}"
        ) from exc
    classes = document.get("classes")
    entry = classes.get(name) if isinstance(classes, dict) else None
    if not isinstance(entry, dict):
        raise QuotaError(f"unknown model class: {name!r}")
    lanes = []
    for lane in entry.get("lanes", []):
        lanes.append(
            LaneSpec(
                name=str(lane["name"]),
                kind=str(lane["kind"]),
                args=tuple(str(arg) for arg in lane.get("args", [])),
                quota=str(lane["quota"]),
                classified_ok=lane.get("classified_ok", False) is True,
            )
        )
    if not lanes:
        raise QuotaError(f"model class {name!r} has no lanes")
    return ClassSpec(
        name=name,
        description=str(entry.get("description", "")),
        lanes=tuple(lanes),
    )


def _lane_health(window: QuotaWindow | None, now: int) -> float | None:
    """quota_left / time_left; ``None`` ranks the lane last."""
    if window is None or window.resets_at is None or window.resets_at <= now:
        return None
    time_left = max(
        (window.resets_at - now) / window.window_seconds,
        1e-9,
    )
    quota_left = max(0, min(100, window.remaining_percent)) / 100
    return quota_left / time_left


def select_lane(
    class_spec: ClassSpec,
    quotas: dict[str, QuotaWindow | None],
    now: int,
    classified: bool = False,
) -> tuple[LaneSpec, list[str]]:
    """Pick a lane from remaining quota; pure, unit-tested."""
    lanes = [lane for lane in class_spec.lanes if not classified or lane.classified_ok]
    if not lanes:
        raise QuotaError(f"model class {class_spec.name!r} has no eligible lanes")

    rationale: list[str] = []
    for lane in lanes:
        window = quotas.get(lane.quota)
        health = _lane_health(window, now)
        if health is None:
            rationale.append(f"{lane.name}: n/a ({lane.quota} quota unavailable)")
            continue
        remaining = max(0, min(100, window.remaining_percent))
        eta = _countdown(window.resets_at, now)
        rationale.append(
            f"{lane.name}: {remaining}% left, resets in {eta}, health {health:.2f}"
        )

    candidates = [
        (index, lane, quotas[lane.quota])
        for index, lane in enumerate(lanes)
        if (window := quotas.get(lane.quota)) is not None
        and (health := _lane_health(window, now)) is not None
        and health >= 1
        and max(0, min(100, window.remaining_percent)) >= 20
    ]
    surplus = [
        (index, lane, window)
        for index, lane, window in candidates
        if window.window_seconds > SURPLUS_RESET_WINDOW_SECS
        and _lane_health(window, now) >= SURPLUS_HEALTH
        and 0 <= window.resets_at - now <= SURPLUS_RESET_WINDOW_SECS
    ]
    if surplus:
        pick = min(
            surplus,
            key=lambda item: (-_lane_health(item[2], now), item[0]),
        )[1]
        reason = "surplus before reset"
    elif candidates:
        pick = candidates[0][1]
        reason = "first healthy lane in order"
    else:
        available = [
            (index, lane, quotas[lane.quota])
            for index, lane in enumerate(lanes)
            if (window := quotas.get(lane.quota)) is not None
            and _lane_health(window, now) is not None
        ]
        if available:
            pick = min(
                available,
                key=lambda item: (
                    -_lane_health(item[2], now),
                    item[0],
                ),
            )[1]
            reason = "least unhealthy lane"
        else:
            pick = lanes[0]
            reason = "no lane has quota data; first lane by order"
    rationale.append(f"pick: {pick.name} ({reason})")
    return pick, rationale


def _run_herdr_command(
    herdr_bin: str, args: list[str], what: str
) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(
            [herdr_bin, *args],
            capture_output=True,
            text=True,
            timeout=LAUNCH_TIMEOUT_SECS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise QuotaError(f"{what} failed: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise QuotaError(f"{what} failed with rc={completed.returncode}")
    return completed


def _launch(herdr_bin: str, class_spec: ClassSpec, lane: LaneSpec, line: str) -> None:
    """Create the tab, echo the rationale, and start the agent once."""
    pane_id = os.environ.get("HERDR_PANE_ID", "")
    cwd = os.environ.get("HOME", "/tmp")
    if pane_id:
        completed = _run_herdr_command(
            herdr_bin, ["pane", "get", pane_id], "herdr pane get"
        )
        try:
            document = json.loads(completed.stdout or "{}")
            pane = (document.get("result") or document).get("pane") or {}
            pane_cwd = pane.get("cwd")
            if isinstance(pane_cwd, str) and pane_cwd:
                cwd = pane_cwd
        except ValueError:
            pass

    workspace_id = os.environ.get("HERDR_WORKSPACE_ID", "")
    if not workspace_id:
        raise QuotaError("launch requires HERDR_WORKSPACE_ID")
    completed = _run_herdr_command(
        herdr_bin,
        [
            "tab",
            "create",
            "--workspace",
            workspace_id,
            "--cwd",
            cwd,
            "--label",
            f"{class_spec.name}: {lane.name}",
        ],
        "herdr tab create",
    )
    try:
        document = json.loads(completed.stdout or "{}")
    except ValueError as exc:
        raise QuotaError("herdr tab create returned invalid JSON") from exc
    result = document.get("result") or document
    root_pane = result.get("root_pane") or {}
    tab = result.get("tab") or {}
    new_pane = root_pane.get("pane_id")
    tabnum = tab.get("number") or tab.get("tab_id")
    if not isinstance(new_pane, str) or not new_pane:
        raise QuotaError("herdr tab create returned no pane id")

    _run_herdr_command(
        herdr_bin,
        ["pane", "run", new_pane, f"printf '%s\\n' {shlex.quote(line)}"],
        "herdr pane run",
    )
    _run_herdr_command(
        herdr_bin,
        [
            "agent",
            "start",
            f"{class_spec.name}-{lane.name}-{tabnum}",
            "--kind",
            lane.kind,
            "--pane",
            new_pane,
            "--",
            *lane.args,
        ],
        "herdr agent start",
    )


def _lane_executable(kind: str) -> str:
    """Map a lane kind to the binary `ag` will exec."""
    return LANE_EXECUTABLES.get(kind, kind)


def lane_command(lane: LaneSpec) -> list[str]:
    """The shell command a lane runs, executable first."""
    return [_lane_executable(lane.kind), *lane.args]


def _notify_route(herdr_bin: str, class_name: str, pick_line: str) -> None:
    """Show the pick as a Herdr notification; non-fatal without Herdr."""
    try:
        _run_herdr_command(
            herdr_bin,
            [
                "notification",
                "show",
                f"Route: {class_name}",
                "--body",
                pick_line,
            ],
            "herdr notification show",
        )
    except QuotaError as exc:
        print(f"notification skipped: {exc}", file=sys.stderr)


def _route_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="route",
        description="Pick a model-class lane from remaining subscription quota.",
        add_help=add_help,
    )
    parser.add_argument(
        "class_name",
        metavar="CLASS",
        help="Model class, such as medium or high",
    )
    parser.add_argument(
        "--explain",
        action="store_true",
        help="Print one line per lane plus the pick (default unless --launch or --argv)",
    )
    parser.add_argument(
        "--launch",
        action="store_true",
        help="Create a Herdr tab and start the chosen agent",
    )
    parser.add_argument(
        "--argv",
        action="store_true",
        dest="argv_mode",
        help="Print the chosen command on stdout and the rationale on stderr",
    )
    parser.add_argument(
        "--classified",
        action="store_true",
        help="Hide lanes that are not classified-ok",
    )
    parser.add_argument(
        "--lane", metavar="NAME", help="Override the pick with this lane"
    )
    return parser


def _ag_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ag",
        description=(
            "Show each lane's quota, mark the suggestion, and exec the chosen "
            "agent in this shell. Enter accepts the star, a number starts that "
            "lane, q quits."
        ),
        epilog=(
            "Examples:\n"
            "  ag\n"
            "  ag high\n"
            "  ag --classified\n"
            "  ag medium -y\n"
            "  ag usage [--json] [--refresh] [--plan]\n"
            "  ag cockpit [--dry-run] [--json]\n"
            "\n"
            "Environment: AG_YES=1 skips the prompt; AG_TIMEOUT seconds until "
            "auto-accept (default 10)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=add_help,
    )
    parser.add_argument(
        "class_name",
        metavar="CLASS",
        nargs="?",
        default="medium",
        help="Model class (default: medium)",
    )
    parser.add_argument(
        "--explain",
        action="store_true",
        help="Print the rationale and exit without starting an agent",
    )
    parser.add_argument(
        "--classified",
        action="store_true",
        help="Hide lanes that are not classified-ok",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Start the suggested lane without prompting",
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="herdr_model_lanes.py",
        description="Show subscription capacity and route a model-class lane.",
    )
    sub = parser.add_subparsers(dest="command")
    refresh_p = sub.add_parser(
        "refresh", help="Refresh quota caches and publish the sidebar line"
    )
    refresh_p.add_argument(
        "--force",
        action="store_true",
        help="Bypass per-source refresh intervals",
    )
    sub.add_parser("clear", help="Clear the model quota tokens from every workspace")
    route_parent = _route_parser(add_help=False)
    sub.add_parser(
        "route",
        parents=[route_parent],
        help="Pick a lane for a model class",
        description=route_parent.description,
    )
    ag_parent = _ag_parser(add_help=False)
    sub.add_parser(
        "ag",
        parents=[ag_parent],
        help="Pick a lane and exec it in this shell",
        prog="ag",
        description=ag_parent.description,
        epilog=ag_parent.epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    return parser


def resolve_route(
    class_name: str,
    *,
    classified: bool = False,
    lane_override: str | None = None,
    herdr_bin: str = "herdr",
    now: int | None = None,
    emit: bool = True,
) -> tuple[ClassSpec, LaneSpec, list[str]]:
    """Load quota, pick a lane, and apply an optional user override."""
    if now is None:
        now = int(time.time())
    class_spec = load_class_spec(class_name)
    outcome = refresh(
        state_dir=state_dir_from_env(),
        now=now,
        herdr_bin=herdr_bin,
        include_grok=True,
        include_glm=True,
        include_antigravity=True,
        include_kimi=True,
        include_cursor=True,
        emit=emit,
    )
    # Stale samples can still be displayed, but do not count as current quota.
    codex = None if outcome.codex_stale else outcome.codex
    claude = None if outcome.claude_stale else outcome.claude
    if claude is not None and claude.source_stale:
        claude = None
    grok = None if outcome.grok_stale else outcome.grok
    glm = None if outcome.glm_stale else outcome.glm
    antigravity = None if outcome.antigravity_stale else outcome.antigravity
    kimi = None if outcome.kimi_stale else outcome.kimi
    cursor = None if outcome.cursor_stale else outcome.cursor
    quotas: dict[str, QuotaWindow | None] = {
        "codex": codex.weekly if codex else None,
        "claude": claude.weekly if claude else None,
        "grok": grok.weekly if grok else None,
        "glm": glm.five_hour if glm else None,
        "antigravity": antigravity.gemini if antigravity else None,
        "kimi": kimi.coding if kimi else None,
        "cursor": cursor.monthly if cursor else None,
    }
    lane, rationale = select_lane(class_spec, quotas, now, classified=classified)
    if lane_override:
        chosen = next(
            (item for item in class_spec.lanes if item.name == lane_override), None
        )
        if chosen is None:
            raise QuotaError(f"no lane {lane_override!r} in class {class_name!r}")
        if classified and not chosen.classified_ok:
            raise QuotaError(f"lane {lane_override!r} is not classified-ok")
        lane = chosen
        rationale.append(f"override: {lane.name} (chosen by user)")
    return class_spec, lane, rationale


def route_command(
    argv: list[str],
    herdr_bin: str = "herdr",
    now: int | None = None,
) -> int:
    """``route <class> [--explain] [--launch] [--argv] [--classified] [--lane NAME]``."""
    parser = _route_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    argv_mode = args.argv_mode
    explain = args.explain or not (args.launch or argv_mode)
    try:
        class_spec, lane, rationale = resolve_route(
            args.class_name,
            classified=args.classified,
            lane_override=args.lane,
            herdr_bin=herdr_bin,
            now=now,
            emit=not argv_mode,
        )
    except QuotaError as exc:
        print(f"route: {exc}", file=sys.stderr)
        return 2 if "lane" in str(exc) else 1
    stream = sys.stderr if argv_mode else sys.stdout
    for line in rationale:
        print(line, file=stream)
    pick_line = rationale[-1]
    if argv_mode:
        print(shlex.join(lane_command(lane)), flush=True)
    if explain and not argv_mode:
        _notify_route(herdr_bin, args.class_name, pick_line)
    if args.launch:
        _launch(herdr_bin, class_spec, lane, pick_line)
    return 0


def picker_lines(rationale: list[str], pick_name: str) -> tuple[list[str], list[str]]:
    """Numbered picker rows and the lane names they refer to."""
    names: list[str] = []
    rows: list[str] = []
    for line in rationale:
        if line.startswith(("pick:", "override:")):
            continue
        name = line.split(":", 1)[0]
        names.append(name)
        mark = "*" if name == pick_name else " "
        rows.append(f"{mark} {len(names)}) {line}")
    return names, rows


def _ag_timeout_secs() -> int:
    raw = os.environ.get("AG_TIMEOUT", "10")
    try:
        return max(0, int(raw))
    except ValueError:
        return 10


def read_picker_choice(timeout_secs: int) -> str:
    """Read a picker answer from the controlling tty, or '' on timeout."""
    if not sys.stdin.isatty():
        return ""
    try:
        fd = os.open("/dev/tty", os.O_RDONLY)
    except OSError:
        return ""
    try:
        ready, _, _ = select.select([fd], [], [], timeout_secs)
        if not ready:
            return ""
        data = os.read(fd, 256).decode("utf-8", "replace")
    except OSError:
        return ""
    finally:
        os.close(fd)
    line = data.splitlines()[0] if data else ""
    return line.strip()


def _ensure_ag_state_dir() -> None:
    if state_dir_from_env() is not None:
        return
    xdg = os.environ.get("XDG_STATE_HOME")
    root = Path(xdg) if xdg else Path.home() / ".local" / "state"
    os.environ["HERDR_PLUGIN_STATE_DIR"] = str(
        root / "herdr" / "plugins" / "terry.herdr-model-lanes"
    )


def _grok_login_exists() -> bool:
    return Path.home().joinpath(".grok", "auth.json").exists()


# ---------------------------------------------------------------------------
# ag usage: consolidated per-provider quota rows
# ---------------------------------------------------------------------------


def collect_usage(
    force: bool,
    state_dir: Path,
    now: int,
    *,
    providers: set[str] | None = None,
    prefer_weekly: bool = False,
) -> list[UsageRow]:
    """Read the selected configured providers through their existing cached readers."""
    specs = (
        (
            "codex",
            "Codex weekly (Cx)",
            lambda: True,
            _refresh_codex,
            CODEX_CACHE_FILENAME,
            lambda usage: usage.weekly,
            "codex",
        ),
        (
            "claude",
            "Claude weekly (Cl)",
            lambda: True,
            _refresh_claude,
            CLAUDE_CACHE_FILENAME,
            lambda usage: usage.weekly,
            None,
        ),
        (
            "grok",
            "Grok weekly (Gk)",
            _grok_login_exists,
            _refresh_grok,
            GROK_CACHE_FILENAME,
            lambda usage: usage.weekly,
            None,
        ),
        (
            "glm",
            "GLM 5h (Gl)",
            lambda: _provider_usage_module("glm_usage").key_available(),
            _refresh_glm,
            GLM_CACHE_FILENAME,
            lambda usage: usage.five_hour,
            None,
        ),
        (
            "antigravity",
            "Antigravity Gemini (Ag)",
            lambda: _provider_usage_module("antigravity_usage").probe_available(),
            _refresh_antigravity,
            ANTIGRAVITY_CACHE_FILENAME,
            lambda usage: (
                (usage.gemini_weekly or usage.gemini) if prefer_weekly else usage.gemini
            ),
            None,
        ),
        (
            "antigravity_pro",
            "Antigravity Pro Gemini (AgP)",
            # The profile-specific cache is the opt-in. A scoped request
            # can also initialize it without probing ordinary Antigravity.
            lambda: (
                providers is not None
                or (state_dir / ANTIGRAVITY_PRO_CACHE_FILENAME).is_file()
            ),
            _refresh_antigravity,
            ANTIGRAVITY_PRO_CACHE_FILENAME,
            lambda usage: usage.gemini_weekly if prefer_weekly else usage.gemini,
            [*default_antigravity_command(), "--profile", "pro"],
        ),
        (
            "kimi",
            "Kimi coding (Km)",
            lambda: _provider_usage_module("kimi_usage").key_available(),
            _refresh_kimi,
            KIMI_CACHE_FILENAME,
            lambda usage: usage.coding,
            None,
        ),
        (
            "cursor",
            "Cursor monthly (Cu)",
            lambda: _provider_usage_module("cursor_usage").key_available(),
            _refresh_cursor,
            CURSOR_CACHE_FILENAME,
            lambda usage: usage.monthly,
            None,
        ),
    )
    selected = []
    for name, label, configured, refresh_fn, cache_name, window_of, command in specs:
        include_row = providers is None or name in providers
        include_third_party = name == "antigravity" and (
            providers is None or "antigravity_claude" in providers
        )
        if not (include_row or include_third_party) or not configured():
            continue
        selected.append(
            (
                name,
                label,
                include_row,
                include_third_party,
                refresh_fn,
                cache_name,
                window_of,
                command,
            )
        )

    def _run_one(
        refresh_fn: Callable[..., tuple[object, bool, str | None]],
        cache_path: Path,
        command: str | None,
    ) -> tuple[object, bool, str | None]:
        try:
            return refresh_fn(force, cache_path, now, command)
        except Exception as exc:  # noqa: BLE001 - one reader's bug must not hide the others
            return None, False, type(exc).__name__

    results = _run_provider_refreshes(
        [
            partial(_run_one, refresh_fn, state_dir / cache_name, command)
            for (
                _name,
                _label,
                _include_row,
                _include_third_party,
                refresh_fn,
                cache_name,
                _window_of,
                command,
            ) in selected
        ]
    )

    rows = []
    for (
        (
            name,
            label,
            include_row,
            include_third_party,
            _refresh_fn,
            _cache_name,
            window_of,
            _command,
        ),
        (usage, stale, error),
    ) in zip(selected, results, strict=True):
        if include_row:
            rows.append(
                UsageRow(
                    name,
                    label,
                    window_of(usage) if usage is not None else None,
                    stale,
                    error,
                    reset_credits=(
                        _active_reset_credits(usage.reset_credits, now)
                        if name == "codex" and usage is not None
                        else ()
                    ),
                    session_window=(
                        usage.gemini_session
                        if prefer_weekly
                        and name in GEMINI_PROVIDERS
                        and usage is not None
                        else None
                    ),
                )
            )
        if include_third_party:
            # Share the reading; report n/a for a missing pool only if requested.
            third_party = usage.third_party if usage is not None else None
            session = None
            if prefer_weekly and usage is not None:
                third_party = usage.third_party_weekly or third_party
                session = usage.third_party_session
            if third_party is not None or providers is not None:
                rows.append(
                    UsageRow(
                        "antigravity_claude",
                        "Antigravity Claude (AgC)",
                        third_party,
                        stale,
                        error,
                        session_window=session,
                    )
                )
    return rows


@contextmanager
def _open_report_directory(home: Path, directory: Path) -> Iterator[int]:
    """Open each directory beneath home without allowing links to redirect reads."""
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(home, flags)
    try:
        # Pin each parent while opening its child so a replaced path cannot redirect us.
        for name in directory.relative_to(home).parts:
            child = os.open(name, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _open_report_file(path: Path | str, *, dir_fd: int | None = None) -> BinaryIO:
    """Open a regular report file without following a link or waiting on a FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("report source is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_small_report_file(handle: BinaryIO) -> bytes | None:
    payload = handle.read(CLAUDE_PACE_CACHE_MAX_BYTES + 1)
    return payload if len(payload) <= CLAUDE_PACE_CACHE_MAX_BYTES else None


def _reporting_basename(home: Path, field: str) -> str | None:
    """Read only the requested name; an invalid sibling does not disable it."""
    directory = home / ".config" / "herdr-model-lanes"
    try:
        with (
            _open_report_directory(home, directory) as fd,
            _open_report_file("reporting.json", dir_fd=fd) as handle,
        ):
            payload = _read_small_report_file(handle)
        if payload is None:
            return None
        document = json.loads(
            payload.decode("utf-8"), parse_constant=_reject_json_constant
        )
    except (OSError, ValueError, RecursionError):
        return None
    name = document.get(field) if isinstance(document, dict) else None
    if (
        isinstance(name, str)
        and len(name) <= 128
        and re.fullmatch(r"\.?[A-Za-z0-9][A-Za-z0-9._-]*", name)
    ):
        return name
    return None


def _claude_main_profile_dir(state_dir: Path) -> Path | None:
    """Resolve only the locally configured Claude profile, refusing symlinks.

    Consult ``<state_dir>/profiles/<configured name>`` or the state dir
    itself when it already is that exact path. Another direct profile dir
    or a link in place of ``profiles`` or the chosen profile is unavailable.
    """
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        return None
    profile_name = _reporting_basename(home, "claude_cache_profile")
    if profile_name is None:
        return None
    base = Path(os.path.normpath(state_dir))
    parent = Path(os.path.dirname(base))
    if parent.name == CLAUDE_MAIN_PROFILES_DIRNAME:
        # A direct profile state dir: only the exact main profile is ours.
        if base.name != profile_name:
            return None
        try:
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return None
        except OSError:
            return None
        target = base
    else:
        if base.name == CLAUDE_MAIN_PROFILES_DIRNAME or base.name.startswith(
            "profile-"
        ):
            return None
        profiles = base / CLAUDE_MAIN_PROFILES_DIRNAME
        try:
            if os.path.lexists(profiles) and not stat.S_ISDIR(profiles.lstat().st_mode):
                return None
        except OSError:
            return None
        target = profiles / profile_name
    try:
        info = target.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return target


def _read_pace_cache_file(path: Path) -> bytes | None:
    """Bounded, symlink-refusing, nonblocking read of a small cache file."""
    try:
        with _open_report_file(path) as handle:
            return _read_small_report_file(handle)
    except OSError:
        return None


def _load_pace_document(path: Path) -> object:
    payload = _read_pace_cache_file(path)
    if payload is None:
        return None
    try:
        document = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    return document


def _is_pace_number(value: object) -> bool:
    """A non-bool int or float; every int is finite, floats must be.

    ``math.isfinite`` raises ``OverflowError`` for ints too large for a
    float, so ints are not converted here.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    return True


def _pace_float(value: object) -> float | None:
    """Convert a validated number without raising on oversized ints."""
    try:
        return float(value)
    except OverflowError:
        return None


def _pace_epoch(value: object) -> int | None:
    """A whole, positive epoch number; None for anything else."""
    if not _is_pace_number(value):
        return None
    epoch = int(value)
    if epoch <= 0 or value != epoch:
        return None
    return epoch


def _pace_reading(
    utilization_raw: object, observed_raw: object, resets_raw: object, now: int
) -> ClaudePaceReading | None:
    """Validate one weekly reading against ``now``; None when unusable."""
    if not _is_pace_number(utilization_raw):
        return None
    utilization = _pace_float(utilization_raw)
    observed_at = _pace_epoch(observed_raw)
    resets_at = _pace_epoch(resets_raw)
    if (
        utilization is None
        or not 0.0 <= utilization <= 100.0
        or observed_at is None
        or resets_at is None
    ):
        return None
    age = now - observed_at
    if age > CLAUDE_PACE_MAX_AGE_SECS or age < -CLAUDE_PACE_MAX_AHEAD_SECS:
        return None
    if resets_at <= now or resets_at <= observed_at:
        return None
    if resets_at - observed_at > CLAUDE_PACE_MAX_RESET_SPAN_SECS:
        return None
    week = ROUTE_WINDOW_SECONDS
    elapsed_seconds = observed_at - (resets_at - week)
    elapsed_percent = elapsed_seconds / week * 100.0
    pace_points = utilization - elapsed_percent
    return ClaudePaceReading(
        utilization, elapsed_percent, pace_points, observed_at, resets_at
    )


def read_claude_main_pace(state_dir: Path, now: int) -> ClaudeMainPace:
    """Read the main Claude account's weekly pace from native caches.

    Read-only: no refresh, network, or credential access. Each side is
    validated independently and fails soft to ``None``.
    """
    profile_dir = _claude_main_profile_dir(state_dir)
    if profile_dir is None:
        return ClaudeMainPace(None, None)
    overall: ClaudePaceReading | None = None
    document = _load_pace_document(profile_dir / CLAUDE_STATUSLINE_CACHE_FILENAME)
    if isinstance(document, dict):
        captured_at = document.get("captured_at")
        seven_day = document.get("seven_day")
        if isinstance(seven_day, dict):
            overall = _pace_reading(
                seven_day.get("utilization"),
                captured_at,
                seven_day.get("resets_at"),
                now,
            )
    fable: ClaudePaceReading | None = None
    document = _load_pace_document(profile_dir / CLAUDE_SCOPED_CACHE_FILENAME)
    if isinstance(document, dict) and document.get("scope") == CLAUDE_PACE_SCOPE:
        fable = _pace_reading(
            document.get("utilization"),
            document.get("fetched_at"),
            document.get("resets_at"),
            now,
        )
    return ClaudeMainPace(overall, fable)


def read_fable_anomaly(
    state_dir: Path, now: int, *, expected_resets_at: int | None = None
) -> FableAnomaly | None:
    """Read a recent same-week anomaly without refreshing or changing state."""
    profile_dir = _claude_main_profile_dir(state_dir)
    if profile_dir is None:
        return None
    document = _load_pace_document(profile_dir / CLAUDE_FABLE_RECONCILE_FILENAME)
    if not isinstance(document, dict):
        return None
    candidate = document.get("last_anomaly")
    if candidate is None and document.get("anomaly") is True:
        candidate = document
    if not isinstance(candidate, dict):
        return None

    start_ts = _pace_epoch(candidate.get("start_ts"))
    end_ts = _pace_epoch(candidate.get("end_ts"))
    resets_at = _pace_epoch(candidate.get("resets_at"))
    if (
        start_ts is None
        or end_ts is None
        or resets_at is None
        or start_ts >= end_ts
        or any(_pace_float(epoch) is None for epoch in (start_ts, end_ts, resets_at))
    ):
        return None
    age = now - end_ts
    if not -CLAUDE_PACE_MAX_AHEAD_SECS <= age <= CLAUDE_FABLE_ANOMALY_MAX_AGE_SECS:
        return None
    if resets_at <= now or (
        expected_resets_at is not None
        and abs(resets_at - expected_resets_at) > CLAUDE_FABLE_RESET_TOLERANCE_SECS
    ):
        return None

    observed = candidate.get("observed_delta_pct")
    expected = candidate.get("expected_delta_pct")
    unexplained = candidate.get("unexplained_delta_pct")
    ratio = candidate.get("rate_ratio")
    if not all(_is_pace_number(value) for value in (observed, expected, unexplained)):
        return None
    observed, expected, unexplained = map(
        _pace_float, (observed, expected, unexplained)
    )
    if (
        observed is None
        or observed <= 0.0
        or expected is None
        or expected < 0.0
        or unexplained is None
        or unexplained <= 0.0
    ):
        return None
    rate_ratio = None
    if ratio is not None:
        if not _is_pace_number(ratio):
            return None
        rate_ratio = _pace_float(ratio)
        if rate_ratio is None:
            return None
    return FableAnomaly(
        start_ts,
        end_ts,
        resets_at,
        observed,
        expected,
        unexplained,
        rate_ratio,
        max(0, age),
    )


def _pace_reading_to_dict(reading: ClaudePaceReading | None) -> dict | None:
    if reading is None:
        return None
    return {
        "utilization": reading.utilization,
        "elapsed_percent": reading.elapsed_percent,
        "pace_points": reading.pace_points,
        "observed_at": reading.observed_at,
        "resets_at": reading.resets_at,
    }


def _format_signed(value: float) -> str:
    return f"{value:+.1f}"


def _format_pace_side(reading: ClaudePaceReading | None) -> str:
    if reading is None:
        return "n/a"
    return f"{reading.utilization:.0f}% used, pace {_format_signed(reading.pace_points)} pts"


def _format_anomaly_age(seconds: int) -> str:
    hours, minutes = divmod(seconds // 60, 60)
    if not hours:
        return f"{minutes}m" if minutes else "<1m"
    return f"{hours}h{minutes}m" if minutes else f"{hours}h"


def _claude_main_pace_lines(
    pace: ClaudeMainPace,
    *,
    fable_anomaly: FableAnomaly | None = None,
) -> list[str]:
    """Text for ``--plan``: weekly pace and an optional anomaly warning."""
    summary = (
        "Main Claude weekly pace: "
        f"overall {_format_pace_side(pace.overall)}; "
        f"Fable {_format_pace_side(pace.fable)}"
    )
    lines = [summary]
    if fable_anomaly is not None:
        lines.append(
            f"Fable burn anomaly: +{fable_anomaly.observed_delta_pct:.1f} pts vs "
            f"{fable_anomaly.expected_delta_pct:.1f} pts local "
            f"({fable_anomaly.unexplained_delta_pct:+.1f} pts unexplained, "
            f"{_format_anomaly_age(fable_anomaly.age_seconds)} ago)"
        )
    return lines


def _planned_claude_main_pace(state_dir: Path, now: int) -> ClaudeMainPace:
    """Read the pace for ``--plan``; a reader bug must not hide the rows."""
    try:
        return read_claude_main_pace(state_dir, now)
    except Exception:  # noqa: BLE001 - pace is additive; providers still print
        return ClaudeMainPace(None, None)


def _planned_fable_anomaly(
    state_dir: Path, now: int, *, expected_resets_at: int | None = None
) -> FableAnomaly | None:
    """Read the anomaly for ``--plan`` without risking the core output."""
    try:
        return read_fable_anomaly(state_dir, now, expected_resets_at=expected_resets_at)
    except Exception:  # noqa: BLE001 - an optional warning must not hide the plan
        return None


def _claude_main_pace_payload(pace: ClaudeMainPace) -> dict:
    return {
        "overall": _pace_reading_to_dict(pace.overall),
        "fable": _pace_reading_to_dict(pace.fable),
        "overall_ahead_of_fable": pace.overall_ahead_of_fable,
    }


# ---------------------------------------------------------------------------
# Claude API credit: a prepaid pool estimated from local files for --plan
# ---------------------------------------------------------------------------


def credit_pool_paths(home: Path) -> CreditPoolPaths | None:
    """Resolve all three credit files under ``home`` with the same namespace."""
    namespace = _reporting_basename(home, "credit_namespace")
    if namespace is None:
        return None
    return CreditPoolPaths(
        config=home / ".config" / namespace / "credit.json",
        ledger=home / ".local" / "share" / namespace / "credit-spend.jsonl",
        marker=home / ".local" / "state" / namespace / "credit-exhausted.json",
    )


def _credit_number(value: object) -> float | None:
    """A finite, non-bool number as a float; None for anything else."""
    exact = _credit_decimal(value)
    if exact is None:
        return None
    try:
        return float(exact)
    except OverflowError:
        return None


def _credit_decimal(value: object) -> Decimal | None:
    """A finite, non-bool JSON number as an exact Decimal; None for anything else.

    Ledger and config decimals are parsed straight from their text, so a
    ``0.02`` charge is exactly 2 cents. A float, when one reaches us, converts
    to its exact binary value rather than through its shortest repr.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(value)
    except (OverflowError, ValueError):
        return None
    if not number.is_finite():
        return None
    # Beyond the float range the dollars could never be printed or emitted
    # as JSON, and the subtraction below would need astronomically many
    # digits; such a number is unusable, like the float it would overflow.
    return number if math.isfinite(float(number)) else None


@contextmanager
def _credit_exact_arithmetic() -> Iterator[None]:
    # Decimal results only round when they exceed the context precision. Every
    # accepted number is within the float range, so a thousand digits cover
    # any sum of them down to the smallest sub-cent fraction exactly, while
    # keeping a hostile literal such as 1e99999999999999999 cheap to round.
    with localcontext() as context:
        context.prec = 1000
        yield


def _json_decimal(text: str) -> Decimal:
    # json.loads' parse_float hook: keep the decimal literal instead of a float.
    return Decimal(text)


def _credit_date(value: object) -> int | None:
    """A ``YYYY-MM-DD`` calendar date as a UTC epoch; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
    return int(day.timestamp())


def _credit_ledger_ts(value: object) -> int | None:
    """A ledger ``ts`` as a UTC epoch; None for anything but a number or ISO string.

    The real ledger mixes ISO 8601 strings with Unix epoch seconds written as
    JSON numbers, so both forms must count. A naive ISO time is taken as UTC.
    """
    epoch = _credit_number(value)
    if epoch is not None:
        return int(epoch)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def _credit_line_cost(line: str, cycle_start: int) -> Decimal:
    """What one ledger line charges this cycle; 0 for every skipped line."""
    try:
        row = json.loads(line, parse_float=_json_decimal)
    except (ValueError, RecursionError, ArithmeticError):
        # ArithmeticError: a decimal literal too extreme for Decimal to hold.
        return Decimal(0)
    if not isinstance(row, dict) or row.get("fallback") is not None:
        return Decimal(0)
    cost = _credit_decimal(row.get("cost"))
    ts = _credit_ledger_ts(row.get("ts"))
    if cost is None or ts is None or ts < cycle_start:
        return Decimal(0)
    return cost


def _open_credit_local_directory(path: Path) -> AbstractContextManager[int]:
    # The ledger and marker both live at home/.local/<kind>/<namespace>/<file>.
    return _open_report_directory(path.parents[3], path.parent)


def _credit_spend(path: Path, cycle_start: int) -> Decimal | None:
    """Sum this cycle's costs exactly; None when the ledger cannot be read.

    A missing ledger is a cycle with no recorded spend, not an error. The
    caller holds ``_credit_exact_arithmetic`` so the sum never rounds.
    """
    total = Decimal(0)
    try:
        with (
            _open_credit_local_directory(path) as fd,
            _open_report_file(path.name, dir_fd=fd) as handle,
            io.TextIOWrapper(handle, encoding="utf-8") as text,
        ):
            for line in text:
                total += _credit_line_cost(line, cycle_start)
    except FileNotFoundError:
        return Decimal(0)
    except (OSError, UnicodeDecodeError):
        return None
    return total


def _credit_marker_present(path: Path) -> bool:
    """Only a missing marker is clear; never open or follow the marker itself."""
    try:
        with _open_credit_local_directory(path) as fd:
            os.stat(path.name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        # If we cannot check the marker safely, don't infer credit is available.
        return True
    return True


def read_credit_pool(home: Path) -> CreditPool | None:
    """Estimate the Claude API credit left this cycle from local files only.

    Read-only: no network, subprocess, or key. Returns None, never raising
    for a file problem, when the config is missing or unusable or the ledger
    cannot be read. Dates are ``YYYY-MM-DD`` taken as midnight UTC.
    """
    paths = credit_pool_paths(home)
    if paths is None:
        return None
    try:
        with (
            _open_report_directory(home, paths.config.parent) as fd,
            _open_report_file(paths.config.name, dir_fd=fd) as handle,
        ):
            document = json.loads(
                handle.read().decode("utf-8"), parse_float=_json_decimal
            )
    except (OSError, ValueError, RecursionError, ArithmeticError):
        return None
    if not isinstance(document, dict):
        return None
    cap_usd = _credit_decimal(document.get("cap_usd"))
    cycle_start = _credit_date(document.get("cycle_start"))
    refill = _credit_date(document.get("refill"))
    if (
        cap_usd is None
        or cap_usd <= 0
        or float(cap_usd) <= 0
        or cycle_start is None
        or refill is None
    ):
        return None
    if refill <= cycle_start:
        return None
    if _credit_marker_present(paths.marker):
        # The marker outranks the ledger: nothing is left until the refill.
        left_usd = Decimal(0)
    else:
        with _credit_exact_arithmetic():
            spend = _credit_spend(paths.ledger, cycle_start)
            if spend is None:
                return None
            left_usd = min(cap_usd, max(Decimal(0), cap_usd - spend))
    return CreditPool(cap_usd, left_usd, cycle_start, refill)


def _planned_credit_pool() -> CreditPool | None:
    """Read the credit estimate for ``--plan`` from the user's home.

    None when the home cannot be determined, the files are missing or
    unusable, or the reader fails; none of that may hide the provider rows.
    """
    try:
        return read_credit_pool(Path.home())
    except Exception:  # noqa: BLE001 - the credit row is additive; providers still print
        return None


def credit_usage_row(pool: CreditPool) -> UsageRow:
    """The credit pool as one plan row: share of the cap beside the dollars.

    The window is the cycle, so ``usage_plan_state`` applies the same
    expired guard as every other row and ``--json`` keeps its shape.
    """
    with _credit_exact_arithmetic():
        remaining_percent = round(pool.left_usd / pool.cap_usd * 100)
    window = QuotaWindow(
        used_percent=100 - remaining_percent,
        remaining_percent=remaining_percent,
        resets_at=pool.refill,
        window_seconds=pool.refill - pool.cycle_start,
    )
    return UsageRow(
        CREDIT_ROW_NAME,
        CREDIT_ROW_LABEL,
        window,
        stale=False,
        error=None,
        credit_pool=pool,
    )


def _format_credit_pool(pool: CreditPool, now: int) -> str:
    """Dollars left of the cap, then time to refill, like the other rows."""
    with _credit_exact_arithmetic():
        dollars = f"${round(pool.left_usd)} of ${round(pool.cap_usd)}"
    return f"{CREDIT_ROW_LABEL} {dollars} · {_countdown(pool.refill, now)}"


def _credit_plan_state(pool: CreditPool, seconds_to_refill: int) -> str:
    """spent with nothing left; surplus near a refill with plenty left; else on_pace."""
    if pool.left_usd <= 0:
        return "spent"
    with _credit_exact_arithmetic():
        strictly_above_ten_percent = (
            pool.left_usd * 100 > CREDIT_SURPLUS_MIN_LEFT_PERCENT * pool.cap_usd
        )
    if seconds_to_refill < SURPLUS_RESET_WINDOW_SECS and strictly_above_ten_percent:
        return "surplus"
    return "on_pace"


@dataclass(frozen=True)
class CodexPace:
    elapsed_seconds: int
    points_per_day: float | None
    projected_empty_at: int | None
    bank_expires_at: int | None


def codex_weekly_pace(row: UsageRow, now: int) -> CodexPace | None:
    """Estimate this week's run rate, never assuming a banked reset is used."""
    window = row.window
    if (
        row.name != "codex"
        or row.stale
        or row.error
        or window is None
        or window.window_seconds != ROUTE_WINDOW_SECONDS
        or window.resets_at is None
        or not now < window.resets_at <= now + window.window_seconds
    ):
        return None
    elapsed = window.window_seconds - (window.resets_at - now)
    expiry = next(
        (
            credit.expires_at
            for credit in _active_reset_credits(row.reset_credits, now)
            if credit.reset_type == "codexRateLimits"
            and credit.expires_at < window.resets_at
        ),
        None,
    )
    # A partial first day overweights a single burst. Use the current window
    # only: a new clock automatically drops the old plan's consumption.
    rate = None
    empty_at = now if window.remaining_percent == 0 else None
    if elapsed >= 86_400:
        rate = window.used_percent * 86_400 / elapsed
        if window.used_percent:
            seconds = round(window.remaining_percent * elapsed / window.used_percent)
            if now + seconds < window.resets_at:
                empty_at = now + seconds
    return CodexPace(elapsed, rate, empty_at, expiry)


def _codex_pace_line(pace: CodexPace, now: int) -> str:
    parts = [f"Codex pace over ~{_duration(pace.elapsed_seconds)}"]
    if pace.points_per_day is not None:
        parts.append(f"{pace.points_per_day:.1f} pts/day")
    if pace.projected_empty_at == now:
        parts.append("empty")
    elif pace.points_per_day is None:
        parts.append("first 24h, too early to project")
    elif pace.projected_empty_at is None:
        parts.append("likely to last until refresh")
    else:
        estimate = f"empty in ~{_countdown(pace.projected_empty_at, now)}"
        if pace.bank_expires_at is not None:
            if pace.projected_empty_at < pace.bank_expires_at:
                estimate += " before bank expiry"
            else:
                estimate += " at or after bank expiry"
        parts.append(estimate)
    if pace.bank_expires_at is not None:
        parts.append("expiry is not a refill")
    return " · ".join(parts)


def usage_plan_state(row: UsageRow, now: int) -> str:
    """Classify a quota row for read-only capacity planning."""
    window = row.window
    if row.stale or window is None:
        return "unknown"
    gemini_weekly = (
        row.name in GEMINI_PROVIDERS
        and window.window_seconds > SURPLUS_RESET_WINDOW_SECS
    )
    if gemini_weekly:
        if window.resets_at is not None and window.resets_at <= now:
            return "unknown"
        floor = effective_weekly_floor(
            ANTIGRAVITY_WEEKLY_RESERVE_FLOOR, window.resets_at, now
        )
        # Plan against the displayed balance; launchers recheck live quota.
        if window.remaining_percent <= floor:
            return "conserve"
        session = _live_usage_session(row, now)
        if (
            session is not None
            and session.remaining_percent <= ANTIGRAVITY_SESSION_FLOOR
        ):
            return "conserve"
        if session is None and row.name == "antigravity_pro":
            return "unknown"
    if window.resets_at is None:
        # A full long window has capacity, but no active reset to race.
        if (window.used_percent, window.remaining_percent) == (
            0,
            100,
        ) and window.window_seconds > SURPLUS_RESET_WINDOW_SECS:
            return "on_pace"
        return "unknown"
    if window.resets_at <= now:
        return "unknown"
    if row.credit_pool is not None:
        return _credit_plan_state(row.credit_pool, window.resets_at - now)
    remaining = max(0, min(100, window.remaining_percent))
    # A banked credit's expiry neither refills nor shortens this window.
    health = _lane_health(window, now)
    if (
        remaining > WEEKLY_SAFETY_FLOOR
        and window.window_seconds > SURPLUS_RESET_WINDOW_SECS
        and window.resets_at - now <= SURPLUS_RESET_WINDOW_SECS
        and health is not None
        and health >= SURPLUS_HEALTH
    ):
        return "surplus"
    if gemini_weekly:
        return "on_pace"
    weekly_floor = (
        effective_weekly_floor(ANTIGRAVITY_WEEKLY_RESERVE_FLOOR, window.resets_at, now)
        if window.window_seconds > SURPLUS_RESET_WINDOW_SECS
        else float(ANTIGRAVITY_WEEKLY_RESERVE_FLOOR)
    )
    if (
        remaining <= 0
        or remaining < weekly_floor
        or health is None
        or health < PLANNING_HEALTH_FLOOR
    ):
        return "conserve"
    return "on_pace"


def _usage_recommendation(rows: list[UsageRow], now: int) -> str:
    states = [(row, usage_plan_state(row, now)) for row in rows]
    surplus_labels = [row.label for row, state in states if state == "surplus"]
    if surplus_labels:
        labels = ", ".join(surplus_labels)
        return (
            f"surplus {labels}: work down the ready, verifiable job list; "
            "do not create work for quota alone"
        )
    if any(state == "on_pace" for _, state in states):
        return (
            "no expiring surplus; route ready work normally; do not pull work "
            "forward for quota alone"
        )
    if any(state == "conserve" for _, state in states):
        return "conserve available capacity; start no new quota-driven work"
    return "quota state unavailable; do not make a quota-driven decision"


def _live_usage_session(row: UsageRow, now: int) -> QuotaWindow | None:
    session = row.session_window
    if session is not None and (session.resets_at is None or session.resets_at > now):
        return session
    return None


def _plan_warning(row: UsageRow, state: str, now: int) -> str:
    """Mark the limiting window, not a healthy balance near its reset."""
    if row.window is None or state != "conserve":
        return ""
    if row.window.remaining_percent <= 0:
        return "!!"
    session = _live_usage_session(row, now)
    if session is not None and session.remaining_percent <= ANTIGRAVITY_SESSION_FLOOR:
        return ""  # The five-hour warning appears beside its own balance.
    return "!" if row.window.remaining_percent <= 20 else ""


def usage_command(argv: list[str], now: int | None = None) -> int:
    """Print provider quota rows, optionally scoped to selected providers."""
    return _run_usage(_usage_parser().parse_args(argv), now=now)


def _run_usage(args: argparse.Namespace, now: int | None = None) -> int:
    if now is None:
        now = int(time.time())
    _ensure_ag_state_dir()
    state_dir = state_dir_from_env()
    if state_dir is None:  # defensive: _ensure_ag_state_dir always sets one
        print("ag usage: no state dir", file=sys.stderr)
        return 1
    if args.observe_week or args.history:
        from quota_observation import display, report

        if args.refresh:
            print(
                "ag usage: observation commands do not refresh providers",
                file=sys.stderr,
            )
            return 2
        try:
            result = report(state_dir, now, start=args.observe_week)
            print(json.dumps(result) if args.json_mode else display(result))
        except FileNotFoundError:
            print(
                "ag usage: no observation; start with --observe-week", file=sys.stderr
            )
            return 1
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            print("ag usage: cannot read private quota observation", file=sys.stderr)
            return 1
        return 0
    if args.providers is None:
        if args.plan:
            rows = collect_usage(args.refresh, state_dir, now, prefer_weekly=args.plan)
        else:
            rows = collect_usage(args.refresh, state_dir, now)
    else:
        if args.plan:
            rows = collect_usage(
                args.refresh,
                state_dir,
                now,
                providers=set(args.providers),
                prefer_weekly=True,
            )
        else:
            rows = collect_usage(
                args.refresh, state_dir, now, providers=set(args.providers)
            )
    provider_rows = rows
    if args.plan:
        pool = _planned_credit_pool()
        if pool is not None:
            # After the provider rows; the exit code still counts providers only.
            rows = [*rows, credit_usage_row(pool)]
    codex = next((row for row in rows if row.name == "codex"), None)
    codex_credits = _active_reset_credits(codex.reset_credits, now) if codex else ()
    pace = None
    codex_pace = None
    fable_anomaly = None
    if args.plan:
        if codex is not None:
            codex_pace = codex_weekly_pace(codex, now)
        pace = _planned_claude_main_pace(state_dir, now)
        fable_anomaly = _planned_fable_anomaly(
            state_dir,
            now,
            expected_resets_at=pace.fable.resets_at if pace.fable else None,
        )
    if args.json_mode:
        providers = {}
        for row in rows:
            provider = {
                "remaining_percent": (
                    row.window.remaining_percent if row.window is not None else None
                ),
                "resets_at": row.window.resets_at if row.window is not None else None,
                "stale": row.stale,
                "error": row.error,
            }
            if args.plan:
                provider["state"] = usage_plan_state(row, now)
                session = _live_usage_session(row, now)
                if session is not None:
                    provider["session_remaining_percent"] = session.remaining_percent
                    provider["session_resets_at"] = session.resets_at
            if row.credit_pool is not None:
                # Cents as a float for JSON; the Decimal itself is not serializable.
                with _credit_exact_arithmetic():
                    provider["remaining_usd"] = float(
                        round(row.credit_pool.left_usd, 2)
                    )
                provider["cap_usd"] = float(row.credit_pool.cap_usd)
            if row.name == "codex":
                provider["available_reset_credits"] = len(codex_credits)
                provider["next_reset_credit_expires_at"] = (
                    codex_credits[0].expires_at if codex_credits else None
                )
                provider["reset_credits"] = [
                    {
                        "expires_at": credit.expires_at,
                        "granted_at": credit.granted_at,
                        "reset_type": credit.reset_type,
                        "title": credit.title,
                    }
                    for credit in codex_credits
                ]
            providers[row.name] = provider
        payload = {"providers": providers}
        if codex_pace is not None:
            payload["codex_pace"] = asdict(codex_pace)
        if pace is not None:
            payload["recommendation"] = _usage_recommendation(rows, now)
            payload["claude_main_pace"] = _claude_main_pace_payload(pace)
        if fable_anomaly is not None:
            payload["fable_anomaly"] = asdict(fable_anomaly)
        print(json.dumps(payload, indent=2))
    else:
        for row in rows:
            state = usage_plan_state(row, now) if args.plan else None
            if row.credit_pool is not None:
                line = _format_credit_pool(row.credit_pool, now)
            elif row.window is not None:
                line = _format_window(
                    row.label,
                    row.window,
                    now,
                    row.stale,
                    warning=_plan_warning(row, state, now)
                    if state is not None
                    else None,
                )
            elif state is not None:
                line = f"{row.label} n/a"
            else:
                detail = f" ({row.error})" if row.error else ""
                line = f"{row.label} n/a{detail}"
            if row.name == "codex" and codex_credits:
                count = len(codex_credits)
                noun = "reset" if count == 1 else "resets"
                countdown = _countdown(codex_credits[0].expires_at, now)
                line += f" · {count} banked {noun} (next {countdown})"
            if state is not None:
                session = _live_usage_session(row, now)
                if (
                    session is not None
                    and not row.stale
                    and session.remaining_percent < 20
                ):
                    remaining = session.remaining_percent
                    warning = ""
                    if remaining <= ANTIGRAVITY_SESSION_FLOOR:
                        warning = "!!" if remaining == 0 else "!"
                    line += f" · 5h {remaining}%{warning}"
                    if session.resets_at is not None:
                        line += f" ({_countdown(session.resets_at, now)})"
                line += f" [{state}]"
                if row.error:
                    line += f" ({row.error})"
            if row.credit_pool is not None:
                line += " (local estimate)"
            print(line)
        if codex_credits:
            expiries = ", ".join(
                _format_credit_expiry(credit.expires_at) for credit in codex_credits
            )
            print(f"Codex banked resets ({len(codex_credits)}): {expiries}")
        if codex_pace is not None:
            print(_codex_pace_line(codex_pace, now))
        if pace is not None:
            for line in _claude_main_pace_lines(pace, fable_anomaly=fable_anomaly):
                print(line)
            print(_usage_recommendation(rows, now))
    if all(row.window is None for row in provider_rows):
        return 1
    return 0


def ag_command(
    argv: list[str],
    herdr_bin: str = "herdr",
    now: int | None = None,
    exec_fn=os.execvp,
    choice_fn=None,
) -> int:
    """Dispatch the lane picker, usage, or cockpit launcher."""
    if argv[:1] == ["usage"]:
        try:
            return usage_command(argv[1:], now=now)
        except SystemExit as exc:
            return int(exc.code or 0)
    if argv[:1] == ["cockpit"]:
        try:
            return import_module("ag_cockpit").cockpit_command(argv[1:], now=now)
        except SystemExit as exc:
            if isinstance(exc.code, int) or exc.code is None:
                return exc.code or 0
            print(exc.code, file=sys.stderr)
            return 1
    parser = _ag_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    _ensure_ag_state_dir()
    assume_yes = args.yes or os.environ.get("AG_YES") == "1"
    try:
        class_spec, lane, rationale = resolve_route(
            args.class_name,
            classified=args.classified,
            herdr_bin=herdr_bin,
            now=now,
            emit=False,
        )
    except QuotaError as exc:
        print(f"ag: {exc}", file=sys.stderr)
        return 1
    names, rows = picker_lines(rationale, lane.name)
    for row in rows:
        print(row, file=sys.stderr)
    print(rationale[-1], file=sys.stderr)
    if args.explain:
        return 0
    timeout = _ag_timeout_secs()
    if not assume_yes:
        print(
            f"ag: Enter = start {lane.name}, number = other lane, q = quit "
            f"(auto in {timeout}s): ",
            end="",
            file=sys.stderr,
            flush=True,
        )
        reader = choice_fn if choice_fn is not None else read_picker_choice
        answer = reader(timeout)
        print(file=sys.stderr)
        if answer in {"q", "Q"}:
            print("ag: aborted", file=sys.stderr)
            return 0
        if answer not in {"", "y", "Y"}:
            chosen = None
            for index, name in enumerate(names, start=1):
                if str(index) == answer:
                    chosen = name
                    break
            if chosen is None:
                print(f"ag: no lane number {answer}", file=sys.stderr)
                return 2
            try:
                class_spec, lane, rationale = resolve_route(
                    args.class_name,
                    classified=args.classified,
                    lane_override=chosen,
                    herdr_bin=herdr_bin,
                    now=now,
                    emit=False,
                )
            except QuotaError as exc:
                print(f"ag: {exc}", file=sys.stderr)
                return 2
            print(rationale[-1], file=sys.stderr)
    pane_id = os.environ.get("HERDR_PANE_ID", "")
    if pane_id:
        try:
            _run_herdr_command(
                herdr_bin,
                ["pane", "rename", pane_id, f"{class_spec.name}: {lane.name}"],
                "herdr pane rename",
            )
        except QuotaError:
            pass
        _notify_route(herdr_bin, f"ag {class_spec.name} -> {lane.name}", rationale[-1])
    print(f"ag: starting {lane.name}", file=sys.stderr)
    command = lane_command(lane)
    try:
        exec_fn(command[0], command)
    except FileNotFoundError:
        print(f"ag: {command[0]} not found on PATH", file=sys.stderr)
        return 127
    return 0


def _cmd_refresh(force: bool) -> int:
    include_grok = _grok_login_exists()
    refresh(
        force=force,
        include_grok=include_grok,
        include_glm=_provider_usage_module("glm_usage").key_available(),
        include_antigravity=_provider_usage_module(
            "antigravity_usage"
        ).probe_available(),
        include_kimi=_provider_usage_module("kimi_usage").key_available(),
        include_cursor=_provider_usage_module("cursor_usage").key_available(),
    )
    return 0


def main(argv: list[str]) -> int:
    parser = build_parser()
    if not argv:
        return _cmd_refresh(force=False)
    if argv[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    if argv[0] not in {"refresh", "clear", "route", "ag"}:
        argv = ["refresh", *argv]
    if argv[0] == "ag" and argv[1:2] in (["usage"], ["cockpit"]):
        # These subcommands have their own flags, separate from the picker.
        return ag_command(argv[1:])
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.command == "clear":
        clear_all()
        return 0
    if args.command == "route":
        try:
            return route_command(argv[1:], herdr_bin="herdr")
        except QuotaError as exc:
            print(f"route error: {exc}", file=sys.stderr)
            return 1
    if args.command == "ag":
        return ag_command(argv[1:])
    return _cmd_refresh(force=getattr(args, "force", False))


if __name__ == "__main__":
    if _usage_args is not None:
        sys.exit(_run_usage(_usage_args))
    sys.exit(main(sys.argv[1:]))
