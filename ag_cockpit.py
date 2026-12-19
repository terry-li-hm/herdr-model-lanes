"""Launch Neon (Ultra or Pro) or Opus using only local quota caches."""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

ANTIGRAVITY_CACHE_FILENAME = "antigravity-quota.json"
ANTIGRAVITY_PRO_CACHE_FILENAME = "antigravity-pro-quota.json"
ANTIGRAVITY_WEEKLY_RESERVE_FLOOR = 20
WEEKLY_SAFETY_FLOOR = 3.0
SURPLUS_RESET_WINDOW_SECS = 48 * 3_600
ROUTE_WINDOW_SECONDS = 604_800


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
SESSION_WINDOW_SECONDS = 18_000
WINDOW_SPAN_SLACK_SECONDS = 3_600
CLAUDE_MAIN_PROFILE_DIRNAME = ".claude-account6"
CLAUDE_MAIN_PROFILES_DIRNAME = "profiles"
CLAUDE_STATUSLINE_CACHE_FILENAME = "claude-statusline.json"
CLAUDE_PACE_CACHE_MAX_BYTES = 64 * 1024
CLAUDE_PACE_MAX_AGE_SECS = 2 * 3_600
CLAUDE_PACE_MAX_AHEAD_SECS = 60
COCKPIT_ANTIGRAVITY_MAX_AGE_SECS = 30 * 60
COCKPIT_MAX_AHEAD_SECS = 60
COCKPIT_CLAUDE_WEEKLY_FLOOR = 10
COCKPIT_NEON_COMMAND = ("agy",)
COCKPIT_PRO_COMMAND = ("agy", "--vivesca-profile=pro")
COCKPIT_OPUS_COMMAND = (
    "claude",
    "--dangerously-skip-permissions",
    "--model",
    "claude-opus-5-5",
    "--effort",
    "xhigh",
)
COCKPIT_OPUS_ENV_UNSET = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
)
COCKPIT_OPUS_ENV_SET_STATIC = {
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_FEEDBACK_COMMAND": "1",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
}


@dataclass(frozen=True)
class _CockpitAntigravityWindow:
    used_percent: int | float
    remaining_percent: int | float
    resets_at: int | None
    window_seconds: int | float


@dataclass(frozen=True)
class _CockpitAntigravity:
    status: str = "missing"
    fetched_at: int | None = None
    age_seconds: int | None = None
    weekly_remaining: int | float | None = None
    weekly_resets_at: int | None = None
    session_remaining: int | float | None = None
    session_resets_at: int | None = None
    session_live: bool = False


@dataclass(frozen=True)
class _CockpitClaude:
    profile_exists: bool = False
    status: str = "not_checked"
    captured_at: int | None = None
    weekly_remaining: float | None = None
    weekly_resets_at: int | None = None
    session_remaining: float | None = None
    session_resets_at: int | None = None


@dataclass(frozen=True)
class CockpitLaunch:
    lane: str
    model: str
    reason: str
    command: tuple[str, ...]
    env_set: dict[str, str]
    env_unset: list[str]
    antigravity: _CockpitAntigravity
    claude: _CockpitClaude


def state_dir_from_env() -> Path | None:
    """Resolve the cache directory: Herdr's variable first, then the standalone one."""
    for name in ("HERDR_PLUGIN_STATE_DIR", "MODEL_LANES_STATE_DIR"):
        value = os.environ.get(name)
        if value:
            return Path(value)
    return None


def _default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    root = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return root / "herdr" / "plugins" / "terry.herdr-model-lanes"


def _is_real_directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _claude_main_profile_dir(state_dir: Path) -> Path | None:
    """Resolve the main profile cache, without following profile directory links."""
    base = Path(os.path.normpath(state_dir))
    if base.parent.name == CLAUDE_MAIN_PROFILES_DIRNAME:
        if base.name != CLAUDE_MAIN_PROFILE_DIRNAME:
            return None
        profiles, target = base.parent, base
    else:
        if base.name == CLAUDE_MAIN_PROFILES_DIRNAME or base.name.startswith("profile-"):
            return None
        profiles = base / CLAUDE_MAIN_PROFILES_DIRNAME
        target = profiles / CLAUDE_MAIN_PROFILE_DIRNAME
    if _is_real_directory(profiles) and _is_real_directory(target):
        return target
    return None


def _read_cache_file(path: Path) -> bytes | None:
    """Bounded, symlink-refusing, nonblocking read of a small cache file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        remaining = CLAUDE_PACE_CACHE_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 8192))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    return None  # More than the cache size limit.


def _unique_cache_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate quota cache field")
    return fields


def _reject_cache_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _load_cache_document(path: Path, *, strict: bool = False) -> dict | None:
    payload = _read_cache_file(path)
    if payload is None:
        return None
    try:
        text = payload.decode("utf-8")
        # Pro is opt-in on unambiguous data; retain the other readers' behavior.
        if strict:
            doc = json.loads(
                text,
                object_pairs_hook=_unique_cache_fields,
                parse_constant=_reject_cache_constant,
            )
        else:
            doc = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def _is_number(value: object) -> bool:
    """Reject booleans and non-finite floats without converting large ints."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


def _whole_epoch(value: object) -> int | None:
    """Return a whole, positive epoch number, or None for anything else."""
    if not _is_number(value):
        return None
    epoch = int(value)
    return epoch if epoch > 0 and value == epoch else None


def _plausible_window_span(
    captured_at: int, resets_at: int | None, window_seconds: float
) -> bool:
    """Check that a reset could belong to the window observed at capture."""
    return (
        resets_at is not None
        and captured_at < resets_at
        and resets_at - captured_at <= window_seconds + WINDOW_SPAN_SLACK_SECONDS
    )


def _cockpit_antigravity_window(
    raw: object, default_window_seconds: int | None = None
) -> _CockpitAntigravityWindow:
    if not isinstance(raw, dict):
        raise TypeError("Antigravity window is not an object")
    used = raw.get("used_percent")
    remaining = raw.get("remaining_percent")
    seconds = raw.get("window_seconds", default_window_seconds)
    if not (
        _is_number(used)
        and 0 <= used <= 100
        and _is_number(remaining)
        and 0 <= remaining <= 100
        and _is_number(seconds)
        and seconds > 0
        and "resets_at" in raw
    ):
        raise ValueError("Antigravity window values are invalid")
    reset = raw["resets_at"]
    resets_at = _whole_epoch(reset)
    # The native CLI may omit the countdown for a fully unused bucket.
    if resets_at is None and not (reset is None and (used, remaining) == (0, 100)):
        raise ValueError("Antigravity window reset is invalid")
    return _CockpitAntigravityWindow(used, remaining, resets_at, seconds)


def _read_cockpit_antigravity(state_dir: Path | None, now: int) -> _CockpitAntigravity:
    if state_dir is None:
        return _CockpitAntigravity()
    doc = _load_cache_document(state_dir / ANTIGRAVITY_CACHE_FILENAME)
    if doc is None or doc.get("source") is not None:
        return _CockpitAntigravity()
    fetched_at = _whole_epoch(doc.get("fetched_at"))
    if fetched_at is None:
        return _CockpitAntigravity()
    try:
        windows = {
            key: _cockpit_antigravity_window(doc[key], seconds)
            for key, seconds in (
                ("gemini_weekly", ROUTE_WINDOW_SECONDS),
                ("gemini", ROUTE_WINDOW_SECONDS),
                ("gemini_session", SESSION_WINDOW_SECONDS),
            )
            if doc.get(key) is not None
        }
    except (TypeError, ValueError):
        return _CockpitAntigravity()
    weekly = windows.get("gemini_weekly") or windows.get("gemini")
    if weekly is None:
        return _CockpitAntigravity()
    session = windows.get("gemini_session")
    session_resets_at = session.resets_at if session is not None else None
    age = now - fetched_at
    session_live = False
    if age < -COCKPIT_MAX_AHEAD_SECS:
        status = "stale"
    elif weekly.resets_at is None or weekly.resets_at <= now:
        status = "reset"
    else:
        weekly_span_valid = _plausible_window_span(
            fetched_at, weekly.resets_at, weekly.window_seconds
        )
        session_live = (
            session is not None
            and session_resets_at is not None
            and session_resets_at > now
            and _plausible_window_span(
                fetched_at, session_resets_at, session.window_seconds
            )
        )
        if not weekly_span_valid:
            status = "stale"
        elif age <= COCKPIT_ANTIGRAVITY_MAX_AGE_SECS:
            status = "fresh"
        else:
            # Live exhaustion remains actionable without a fresh cache update.
            weekly_exhausted = (
                weekly.remaining_percent <= 0
                or weekly.remaining_percent
                <= effective_weekly_floor(
                    ANTIGRAVITY_WEEKLY_RESERVE_FLOOR, weekly.resets_at, now
                )
            )
            session_exhausted = (
                session_live and session is not None and session.remaining_percent <= 0
            )
            status = "fresh" if weekly_exhausted or session_exhausted else "stale"
    return _CockpitAntigravity(
        status=status,
        fetched_at=fetched_at,
        age_seconds=age,
        weekly_remaining=weekly.remaining_percent,
        weekly_resets_at=weekly.resets_at,
        session_remaining=session.remaining_percent if session is not None else None,
        session_resets_at=session_resets_at,
        session_live=session_live,
    )


def _has_cockpit_pro_headroom(state_dir: Path, now: int) -> bool:
    doc = _load_cache_document(state_dir / ANTIGRAVITY_PRO_CACHE_FILENAME, strict=True)
    if doc is None or doc.get("source") is not None:
        return False
    fetched_at = _whole_epoch(doc.get("fetched_at"))
    if fetched_at is None or not (
        -COCKPIT_MAX_AHEAD_SECS <= now - fetched_at <= COCKPIT_ANTIGRAVITY_MAX_AGE_SECS
    ):
        return False

    # Require both named windows and their durations; the tightest-only field
    # cannot establish headroom in both windows.
    for key, seconds, use_tapered_floor in (
        ("gemini_weekly", ROUTE_WINDOW_SECONDS, True),
        ("gemini_session", SESSION_WINDOW_SECONDS, False),
    ):
        try:
            window = _cockpit_antigravity_window(doc.get(key))
        except (TypeError, ValueError):
            return False
        if (
            window.window_seconds != seconds
            or window.used_percent + window.remaining_percent != 100
        ):
            return False
        # Normalization permits a null reset only for a fully unused bucket.
        reset = window.resets_at
        if reset is not None and (
            reset <= now or not _plausible_window_span(fetched_at, reset, seconds)
        ):
            return False
        reserve = (
            effective_weekly_floor(ANTIGRAVITY_WEEKLY_RESERVE_FLOOR, reset, now)
            if use_tapered_floor
            else 0
        )
        if window.remaining_percent <= 0 or window.remaining_percent <= reserve:
            return False
    return True


def _cockpit_claude_window(raw: object) -> tuple[float | None, int | None]:
    if isinstance(raw, dict):
        utilization = raw.get("utilization")
        resets_at = _whole_epoch(raw.get("resets_at"))
        if _is_number(utilization) and 0 <= utilization <= 100 and resets_at is not None:
            return 100.0 - float(utilization), resets_at
    return None, None


def _read_cockpit_claude(
    state_dir: Path | None, profile_path: Path, now: int
) -> _CockpitClaude:
    if not _is_real_directory(profile_path):
        return _CockpitClaude()
    cache_dir = _claude_main_profile_dir(state_dir) if state_dir is not None else None
    doc = (
        _load_cache_document(cache_dir / CLAUDE_STATUSLINE_CACHE_FILENAME)
        if cache_dir is not None
        else None
    )
    if doc is None:
        return _CockpitClaude(profile_exists=True, status="missing")
    captured_at = _whole_epoch(doc.get("captured_at"))
    if captured_at is None or now - captured_at < -CLAUDE_PACE_MAX_AHEAD_SECS:
        return _CockpitClaude(profile_exists=True, status="stale", captured_at=captured_at)
    weekly_remaining, weekly_reset = _cockpit_claude_window(doc.get("seven_day"))
    session_remaining, session_reset = _cockpit_claude_window(doc.get("five_hour"))
    weekly_live = (
        weekly_reset is not None
        and weekly_reset > now
        and _plausible_window_span(captured_at, weekly_reset, ROUTE_WINDOW_SECONDS)
    )
    session_live = (
        session_reset is not None
        and session_reset > now
        and _plausible_window_span(captured_at, session_reset, SESSION_WINDOW_SECONDS)
    )
    weekly_blocked = (
        weekly_live
        and weekly_remaining is not None
        and weekly_remaining <= COCKPIT_CLAUDE_WEEKLY_FLOOR
    )
    session_blocked = (
        session_live and session_remaining is not None and session_remaining <= 0
    )
    resets = [reset for reset in (weekly_reset, session_reset) if reset is not None]
    if weekly_blocked or session_blocked:
        status = "fresh"
    elif resets and all(reset <= now for reset in resets):
        status = "reset"
    elif now - captured_at > CLAUDE_PACE_MAX_AGE_SECS:
        status = "stale"
    elif weekly_live or session_live:
        status = "fresh"
    else:
        status = "stale" if resets else "missing"
    if status == "stale":
        return _CockpitClaude(profile_exists=True, status=status, captured_at=captured_at)
    return _CockpitClaude(
        profile_exists=True,
        status=status,
        captured_at=captured_at,
        weekly_remaining=weekly_remaining,
        weekly_resets_at=weekly_reset,
        session_remaining=session_remaining,
        session_resets_at=session_reset,
    )


def decide_cockpit_launch(
    state_dir: Path | None, *, now: int | None = None, home_dir: Path | None = None
) -> CockpitLaunch:
    """Choose an agent without refreshing quota or starting any process."""
    if now is None:
        now = int(time.time())
    antigravity = _read_cockpit_antigravity(state_dir, now)
    claude = _CockpitClaude()
    neon_command = COCKPIT_NEON_COMMAND
    if antigravity.status != "fresh":
        reason = f"antigravity_{antigravity.status}"
    else:
        weekly_exhausted = (
            antigravity.weekly_remaining is not None
            and (
                antigravity.weekly_remaining <= 0
                or antigravity.weekly_remaining
                <= effective_weekly_floor(
                    ANTIGRAVITY_WEEKLY_RESERVE_FLOOR,
                    antigravity.weekly_resets_at,
                    now,
                )
            )
        )
        session_exhausted = (
            antigravity.session_live
            and antigravity.session_remaining is not None
            and antigravity.session_remaining <= 0
        )
        if not (weekly_exhausted or session_exhausted):
            reason = "antigravity_headroom"
        elif (
            weekly_exhausted
            and state_dir is not None
            and _has_cockpit_pro_headroom(state_dir, now)
        ):
            reason = "spillover_weekly_floor_to_pro"
            neon_command = COCKPIT_PRO_COMMAND
        else:
            home = Path.home() if home_dir is None else home_dir
            profile_path = home / CLAUDE_MAIN_PROFILE_DIRNAME
            claude = _read_cockpit_claude(state_dir, profile_path, now)
            if not claude.profile_exists:
                reason = "claude_profile_missing"
            elif (
                claude.captured_at is not None
                and claude.weekly_resets_at is not None
                and claude.weekly_resets_at > now
                and _plausible_window_span(
                    claude.captured_at, claude.weekly_resets_at, ROUTE_WINDOW_SECONDS
                )
                and claude.weekly_remaining is not None
                and claude.weekly_remaining <= COCKPIT_CLAUDE_WEEKLY_FLOOR
            ):
                reason = "claude_weekly_low"
            elif (
                claude.captured_at is not None
                and claude.session_resets_at is not None
                and claude.session_resets_at > now
                and _plausible_window_span(
                    claude.captured_at, claude.session_resets_at, SESSION_WINDOW_SECONDS
                )
                and claude.session_remaining is not None
                and claude.session_remaining <= 0
            ):
                reason = "claude_session_exhausted"
            else:
                return CockpitLaunch(
                    lane="opus",
                    model="claude-opus-5-5",
                    reason=(
                        "spillover_weekly_floor"
                        if weekly_exhausted
                        else "spillover_session_exhausted"
                    ),
                    command=COCKPIT_OPUS_COMMAND,
                    env_set={
                        "CLAUDE_CONFIG_DIR": str(profile_path),
                        **COCKPIT_OPUS_ENV_SET_STATIC,
                    },
                    env_unset=list(COCKPIT_OPUS_ENV_UNSET),
                    antigravity=antigravity,
                    claude=claude,
                )
    return CockpitLaunch(
        lane="neon",
        model="gemini-4-neon-high",
        reason=reason,
        command=neon_command,
        env_set={"AGY_CLI_HIDE_LOGO": "1"},
        env_unset=[],
        antigravity=antigravity,
        claude=claude,
    )


def _cockpit_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ag cockpit",
        description="Choose Neon (Ultra or Pro) or Opus using only local quota caches.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the launch plan without executing it",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_mode",
        help="Print the launch plan as JSON without executing it",
    )
    return parser


def cockpit_command(
    argv: list[str],
    *,
    now: int | None = None,
    state_dir: Path | None = None,
    home_dir: Path | None = None,
    base_env: dict[str, str] | None = None,
    exec_fn=os.execvpe,
) -> int:
    # Exact flags need no help formatter. Keep argparse for help, abbreviations,
    # and error messages so the fast path does not change CLI behavior.
    if all(arg in ("--dry-run", "--json") for arg in argv):
        dry_run, json_mode = "--dry-run" in argv, "--json" in argv
    else:
        args = _cockpit_parser().parse_args(argv)
        dry_run, json_mode = args.dry_run, args.json_mode
    if state_dir is None:
        state_dir = state_dir_from_env()
        if state_dir is None:
            state_dir = _default_state_dir()
            os.environ["HERDR_PLUGIN_STATE_DIR"] = str(state_dir)
    decision = decide_cockpit_launch(state_dir, now=now, home_dir=home_dir)
    if json_mode:
        print(json.dumps(asdict(decision), sort_keys=False))
        return 0
    if dry_run:
        from shlex import join

        print(
            f"ag cockpit: {decision.lane} ({decision.reason}): "
            f"{join(decision.command)}"
        )
        return 0
    env = dict(os.environ if base_env is None else base_env)
    for key in decision.env_unset:
        env.pop(key, None)
    env.update(decision.env_set)
    try:
        exec_fn(decision.command[0], decision.command, env)
    except FileNotFoundError:
        print(f"ag cockpit: {decision.command[0]} not found on PATH", file=sys.stderr)
        return 127
    return 0


if __name__ == "__main__":
    sys.exit(cockpit_command(sys.argv[1:]))
