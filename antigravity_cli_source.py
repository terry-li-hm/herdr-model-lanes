"""Opt-in usage from the separately configured native Antigravity CLI."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from datetime import datetime
from enum import Enum
from pathlib import Path

CLI_TIMEOUT_SECS = 9
MAX_RESPONSE_BYTES = 1 << 20
MAX_MARKER_BYTES = 256


class Source(Enum):
    LEGACY = None
    PUBLIC_PRO = "cli-public-pro"
    UNKNOWN = "unknown"


class PublicProError(Exception):
    """Only contains fixed messages, never CLI or marker contents."""


def _is_owner_marker(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o022
        and info.st_size <= MAX_MARKER_BYTES
    )


def selected_source() -> Source:
    """Only an absent marker permits legacy quota discovery."""
    try:
        marker = (
            Path.home() / ".config" / "herdr-model-lanes" / "antigravity-public-pro"
        )
        info = marker.lstat()
    except FileNotFoundError:
        return Source.LEGACY
    except (OSError, RuntimeError):
        return Source.UNKNOWN
    if not _is_owner_marker(info):
        return Source.UNKNOWN
    try:
        # Refuse symlink / FIFO replacements between lstat and open as well.
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not _is_owner_marker(os.fstat(handle.fileno())):
                return Source.UNKNOWN
            value = handle.read(MAX_MARKER_BYTES + 1)
    except OSError:
        return Source.UNKNOWN
    if len(value) <= MAX_MARKER_BYTES and value.strip() == b"public-pro":
        return Source.PUBLIC_PRO
    return Source.UNKNOWN


_POOLS = {
    "Gemini Models": ("gemini", "gemini"),
    "Claude and GPT models": ("third_party", "3p"),
}
_WINDOW_SECONDS = {"5h": 5 * 3600, "weekly": 7 * 86400}
_RESET_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_INVALID_USAGE = "Antigravity public-pro CLI returned unexpected quota data"
_UNSET_RESET = "1970-01-01T00:00:00Z"


def _validated_reset(value: object, fraction: float) -> str | None:
    # An unused bucket has no active reset. Epoch zero is a sentinel, not
    # a countdown, and is valid only for an exactly full bucket.
    if fraction == 1 and value == _UNSET_RESET:
        return None
    if not isinstance(value, str) or not _RESET_PATTERN.fullmatch(value):
        raise PublicProError(_INVALID_USAGE)
    try:
        epoch = int(datetime.fromisoformat(value).timestamp())
    except (ValueError, OverflowError, OSError):
        raise PublicProError(_INVALID_USAGE) from None
    if epoch <= 0:
        raise PublicProError(_INVALID_USAGE)
    return value


def parse_usage(payload: object) -> dict[str, dict[str, int | str | None]]:
    """Validate the native usage envelope, then normalize each reported pool."""
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        raise PublicProError(_INVALID_USAGE)
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise PublicProError(_INVALID_USAGE)
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise PublicProError(_INVALID_USAGE)
    windows = {}
    seen_pools = set()
    for group in groups:
        name = group.get("name") if isinstance(group, dict) else None
        if not isinstance(name, str) or name not in _POOLS:
            raise PublicProError(_INVALID_USAGE)
        pool, prefix = _POOLS[name]
        buckets = group.get("buckets")
        if pool in seen_pools or not isinstance(buckets, list):
            raise PublicProError(_INVALID_USAGE)
        seen_pools.add(pool)
        if not buckets:
            continue
        candidates = []
        seen_windows = set()
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise PublicProError(_INVALID_USAGE)
            window = bucket.get("window")
            fraction = bucket.get("remaining_fraction")
            if (
                not isinstance(window, str)
                or window not in _WINDOW_SECONDS
                or window in seen_windows
                or bucket.get("id") != f"{prefix}-{window}"
                or not isinstance(fraction, (int, float))
                or isinstance(fraction, bool)
                or not 0 <= fraction <= 1
            ):
                raise PublicProError(_INVALID_USAGE)
            seen_windows.add(window)
            candidates.append(
                (
                    fraction,
                    _WINDOW_SECONDS[window],
                    _validated_reset(bucket.get("reset_time"), fraction),
                )
            )
        fraction, seconds, reset = min(candidates, key=lambda item: (item[0], -item[1]))
        remaining = round(100 * fraction)
        windows[pool] = {
            "used_percent": 100 - remaining,
            "remaining_percent": remaining,
            "resets_at": reset,
            "window_seconds": seconds,
        }
    if not windows:
        raise PublicProError(_INVALID_USAGE)
    return windows


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise PublicProError(_INVALID_USAGE)
    return fields


def _reject_non_json_constant(_value: str) -> None:
    raise ValueError("non-JSON constant")


def fetch_public_pro() -> dict[str, dict[str, int | str | None]]:
    """Ask only the fixed public-profile launcher; retain no raw CLI output."""
    try:
        launcher = Path.home() / ".local" / "bin" / "agy"
        result = subprocess.run(
            [str(launcher), "usage", "--json"],
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CLI_TIMEOUT_SECS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PublicProError("Antigravity public-pro CLI timed out") from None
    except (OSError, RuntimeError):
        raise PublicProError("Antigravity public-pro CLI unavailable") from None
    if result.returncode != 0:
        raise PublicProError("Antigravity public-pro CLI usage failed")
    if len(result.stdout) > MAX_RESPONSE_BYTES:
        raise PublicProError("Antigravity public-pro CLI response too large")
    try:
        payload = json.loads(
            result.stdout,
            object_pairs_hook=_unique_fields,
            parse_constant=_reject_non_json_constant,
        )
    except (ValueError, RecursionError):
        raise PublicProError(
            "Antigravity public-pro CLI returned invalid JSON"
        ) from None
    return parse_usage(payload)
