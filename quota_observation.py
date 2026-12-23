"""Opt-in, one-week observation of successful quota reads. No provider calls."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

LOG = "quota-observation.jsonl"
WEEK = 7 * 86400
HOUR = 3600
MAX_GAP = 6 * HOUR
CLOCK_TOLERANCE = 60
SOURCES = {"codex", "antigravity", "antigravity_pro"}


@contextmanager
def _log(directory: Path, *, start: int | None = None, append: bool = False):
    path = directory / LOG
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if start is not None:
        directory.mkdir(exist_ok=True, parents=True)
        try:
            descriptor = os.open(
                path, flags | os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600
            )
        except FileExistsError:
            pass  # Never truncate or extend an existing trial.
        else:
            with os.fdopen(descriptor, "w") as handle:
                handle.write(f"{start}\n")
    descriptor = os.open(
        path, flags | (os.O_RDWR | os.O_APPEND if append else os.O_RDONLY)
    )
    with os.fdopen(descriptor, "a+b" if append else "rb") as handle:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError("expected a private, owner-only observation file")
        fcntl.flock(handle, fcntl.LOCK_EX if append else fcntl.LOCK_SH)
        handle.seek(0)
        header = handle.readline(32)
        if not header.endswith(b"\n"):
            raise ValueError("invalid observation header")
        started = int(header)
        if not 0 < started <= 253402300799 - WEEK:
            raise ValueError("invalid observation start")
        yield handle, started


def record(directory: Path, source: str, fetched_at: int, **windows) -> None:
    """Never let an absent or broken optional recorder break a quota refresh."""
    readings = {}
    for name, window in windows.items():
        if (
            window is not None
            and window.resets_at is not None
            and window.resets_at > fetched_at
        ):
            readings[name] = [window.remaining_percent, window.resets_at]
    if not readings:
        return
    try:
        with _log(directory, append=True) as (handle, started):
            if started <= fetched_at < started + WEEK:
                handle.write(
                    (json.dumps([fetched_at, source, readings]) + "\n").encode()
                )
    except (OSError, ValueError):
        return


def _summarize(name: str, samples: list[tuple[int, int, int]], now: int) -> dict:
    first = previous = samples[0]
    max_gap = 0
    measured_seconds = 0
    observed_drop = 0
    events = []
    count = 1
    for current in samples[1:]:
        timestamp, left, reset = current
        old_time, old_left, old_reset = previous
        if timestamp <= old_time:
            continue
        count += 1
        gap = timestamp - old_time
        max_gap = max(max_gap, gap)
        # Idle five-hour meters can quote "five hours from now" on every read.
        sliding_idle = (
            name.endswith(".session")
            and old_left == left == 100
            and abs(old_reset - old_time - 5 * HOUR) <= CLOCK_TOLERANCE
            and abs(reset - timestamp - 5 * HOUR) <= CLOCK_TOLERANCE
        )
        kind = None
        if timestamp >= old_reset:
            kind = "window_crossed"
        elif left > old_left:
            kind = (
                "possible_early_refill"
                if reset > old_reset + CLOCK_TOLERANCE
                else "balance_rise"
            )
        elif not sliding_idle and abs(reset - old_reset) > CLOCK_TOLERANCE:
            kind = "deadline_changed"
        if kind:
            events.append(
                {
                    "kind": kind,
                    "from_at": old_time,
                    "to_at": timestamp,
                    "before": old_left,
                    "after": left,
                }
            )
        if kind or gap > MAX_GAP:
            first = current
        else:
            measured_seconds += gap
            observed_drop += old_left - left
        previous = current
    timestamp, left, reset = previous
    elapsed = timestamp - first[0]
    stale = now - timestamp > MAX_GAP or now >= reset
    rate = None
    if elapsed >= HOUR and not stale:
        rate = round((first[1] - left) * HOUR / elapsed, 3)
    return {
        "samples": count,
        "first_at": samples[0][0],
        "last_at": timestamp,
        "remaining_percent": left,
        "resets_at": reset,
        "max_gap_seconds": max_gap,
        "measured_seconds": measured_seconds,
        "observed_drop_points": observed_drop,
        "stale": stale,
        "segment_start": first[0],
        "points_per_hour": rate,
        "events": events,
    }


def report(directory: Path, now: int, *, start: bool = False) -> dict:
    series: dict[str, list[tuple[int, int, int]]] = {}
    with _log(directory, start=now if start else None) as (handle, started):
        for line in handle:
            timestamp, source, readings = json.loads(line)
            if (
                type(timestamp) is not int
                or not started <= timestamp < started + WEEK
                or timestamp > now
                or source not in SOURCES
                or not isinstance(readings, dict)
            ):
                raise ValueError("invalid observation")
            for window, pair in readings.items():
                left, reset = pair
                if (
                    window not in {"weekly", "session"}
                    or type(left) is not int
                    or not 0 <= left <= 100
                    or type(reset) is not int
                    or reset <= timestamp
                ):
                    raise ValueError("invalid observation window")
                series.setdefault(f"{source}.{window}", []).append(
                    (timestamp, left, reset)
                )
    return {
        "started_at": started,
        "ends_at": started + WEEK,
        "active": started <= now < started + WEEK,
        "windows": {
            name: _summarize(name, samples, now)
            for name, samples in sorted(series.items())
        },
    }


def display(result: dict) -> str:
    end = (
        datetime.fromtimestamp(result["ends_at"])
        .astimezone()
        .isoformat(timespec="minutes")
    )
    state = "active until" if result["active"] else "ended"
    lines = [
        f"Local quota observation {state} {end}. Fresh reads only; no attribution."
    ]
    for name, row in result["windows"].items():
        rate = row["points_per_hour"]
        pace = f"{rate:g} pts/h" if rate is not None else "no rate"
        if row["stale"]:
            pace = "stale; no rate"
        last = datetime.fromtimestamp(row["last_at"]).strftime("%m-%d %H:%M")
        lines.append(
            f"{name}: {row['remaining_percent']}% at {last}, samples: {row['samples']}, {pace}, max gap {row['max_gap_seconds'] / HOUR:.1f}h"
        )
        lines.append(
            f"  observed drop: {row['observed_drop_points']} pts across "
            f"{row['measured_seconds'] / HOUR:.1f}h of comparable intervals"
        )
        for event in row["events"]:
            when = datetime.fromtimestamp(event["to_at"]).strftime("%m-%d %H:%M")
            lines.append(
                f"  {when} {event['kind']}: {event['before']}% to {event['after']}%"
            )
    return "\n".join(lines)
