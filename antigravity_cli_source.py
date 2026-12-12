"""Usage from the fixed native Antigravity CLI launcher."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

CLI_TIMEOUT_SECS = 9
MAX_RESPONSE_BYTES = 1 << 20


class NativeCliError(Exception):
    """Only contains fixed messages, never CLI contents."""


_POOLS = {
    "Gemini Models": ("gemini", "gemini"),
    "Claude and GPT models": ("third_party", "3p"),
}
_WINDOW_SECONDS = {"5h": 5 * 3600, "weekly": 7 * 86400}
_RESET_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_INVALID_USAGE = "Antigravity native CLI returned unexpected quota data"
_UNSET_RESET = "1970-01-01T00:00:00Z"


def _validated_reset(value: object, fraction: float) -> str | None:
    # An unused bucket has no active reset. Epoch zero is a sentinel, not
    # a countdown, and is valid only for an exactly full bucket.
    if fraction == 1 and value == _UNSET_RESET:
        return None
    if not isinstance(value, str) or not _RESET_PATTERN.fullmatch(value):
        raise NativeCliError(_INVALID_USAGE)
    try:
        epoch = int(datetime.fromisoformat(value).timestamp())
    except (ValueError, OverflowError, OSError):
        raise NativeCliError(_INVALID_USAGE) from None
    if epoch <= 0:
        raise NativeCliError(_INVALID_USAGE)
    return value


def parse_usage(
    payload: object, *, gemini_only: bool = False
) -> dict[str, dict[str, int | str | None]]:
    """Normalize tightest, weekly and 5h windows for all pools or just Gemini."""
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        raise NativeCliError(_INVALID_USAGE)
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise NativeCliError(_INVALID_USAGE)
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise NativeCliError(_INVALID_USAGE)
    windows = {}
    seen_pools = set()
    for group in groups:
        name = group.get("name") if isinstance(group, dict) else None
        if not isinstance(name, str) or name not in _POOLS:
            raise NativeCliError(_INVALID_USAGE)
        pool, prefix = _POOLS[name]
        if gemini_only and pool != "gemini":
            # Require a known group name without validating the optional buckets.
            continue
        buckets = group.get("buckets")
        if pool in seen_pools or not isinstance(buckets, list):
            raise NativeCliError(_INVALID_USAGE)
        seen_pools.add(pool)
        candidates = {}
        # Disabled buckets still claim their window, so duplicates fail closed.
        seen_windows = set()
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise NativeCliError(_INVALID_USAGE)
            window = bucket.get("window")
            disabled = bucket.get("disabled", False)
            if (
                not isinstance(window, str)
                or window not in _WINDOW_SECONDS
                or window in seen_windows
                or bucket.get("id") != f"{prefix}-{window}"
                or not isinstance(disabled, bool)
            ):
                raise NativeCliError(_INVALID_USAGE)
            seen_windows.add(window)
            if disabled is True:
                continue
            fraction = bucket.get("remaining_fraction")
            if (
                not isinstance(fraction, (int, float))
                or isinstance(fraction, bool)
                or not 0 <= fraction <= 1
            ):
                raise NativeCliError(_INVALID_USAGE)
            seconds = _WINDOW_SECONDS[window]
            # The ordinary CLI can omit the reset only for unused third-party windows.
            if pool == "third_party" and fraction == 1 and "reset_time" not in bucket:
                reset = None
            else:
                reset = _validated_reset(bucket.get("reset_time"), fraction)
            remaining = round(100 * fraction)
            normalized = {
                "used_percent": 100 - remaining,
                "remaining_percent": remaining,
                "resets_at": reset,
                "window_seconds": seconds,
            }
            candidates[window] = (fraction, seconds, normalized)
        if not candidates:
            continue
        _, _, tightest = min(candidates.values(), key=lambda item: (item[0], -item[1]))
        windows[pool] = tightest.copy()
        for window, (_, _, normalized) in candidates.items():
            suffix = "weekly" if window == "weekly" else "session"
            windows[f"{pool}_{suffix}"] = normalized
    if not windows:
        raise NativeCliError(_INVALID_USAGE)
    return windows


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise NativeCliError(_INVALID_USAGE)
    return fields


def _reject_non_json_constant(_value: str) -> None:
    raise ValueError("non-JSON constant")


def fetch_native_cli(
    *, pro_profile: bool = False
) -> dict[str, dict[str, int | str | None]]:
    """Ask only the fixed native launcher; retain no raw CLI output."""
    try:
        launcher = Path.home() / ".local" / "bin" / "agy"
        command = [str(launcher)]
        if pro_profile:
            # The launcher owns profile resolution and authentication.
            command.append("--vivesca-profile=pro")
        command.extend(["usage", "--json"])
        result = subprocess.run(
            command,
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CLI_TIMEOUT_SECS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise NativeCliError("Antigravity native CLI timed out") from None
    except (OSError, RuntimeError):
        raise NativeCliError("Antigravity native CLI unavailable") from None
    if result.returncode != 0:
        raise NativeCliError("Antigravity native CLI usage failed")
    if len(result.stdout) > MAX_RESPONSE_BYTES:
        raise NativeCliError("Antigravity native CLI response too large")
    try:
        payload = json.loads(
            result.stdout,
            object_pairs_hook=_unique_fields,
            parse_constant=_reject_non_json_constant,
        )
    except (ValueError, RecursionError):
        raise NativeCliError("Antigravity native CLI returned invalid JSON") from None
    if not pro_profile:
        return parse_usage(payload)

    # Pro still requires valid Gemini and a strict envelope. Once those pass,
    # only the optional pool can fail strict parsing, and it must be omitted whole.
    gemini_windows = parse_usage(payload, gemini_only=True)
    try:
        return parse_usage(payload)
    except NativeCliError:
        return gemini_windows
