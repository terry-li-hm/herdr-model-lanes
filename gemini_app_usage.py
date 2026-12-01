"""Offline meter for manually observed consumer Gemini web app quota."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

STATE_NAME = "gemini-app"
CACHE_NAME = "gemini-app-usage.json"
LOCK_NAME = "gemini-app-usage.lock"
SOURCE = "manual_gemini_web_app"
HISTORY_LIMIT = 128
MAX_BYTES = 32 * 1024
CLOCK_SKEW = timedelta(seconds=60)
RESET_TOLERANCE = timedelta(minutes=5)
FRESH_FOR = timedelta(minutes=60)
OFFSETS = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)
APP_CUE = (
    "Weekly app headroom resets soon: existing authorized public/synthetic app "
    "work only; do not start work just to use quota."
)


class InputError(ValueError):
    """An error safe to show without echoing submitted values."""


class StateError(ValueError):
    """The cache or lock cannot safely be used."""


class RootError(StateError):
    """The outer state directory cannot safely be inspected for an app cache."""


def _parse_time(value: object) -> datetime:
    if isinstance(value, str) and OFFSETS.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise InputError("times must be ISO-8601 datetimes with explicit offsets")


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _now(epoch: float | None) -> datetime:
    return datetime.now(UTC) if epoch is None else datetime.fromtimestamp(epoch, UTC)


def _percent_arg(value: str) -> int:
    if re.fullmatch(r"[+-]?[0-9]+", value):
        return int(value)
    raise ValueError


@dataclass(frozen=True)
class Sample:
    observed_at: datetime
    current_used: int
    weekly_used: int
    current_reset: datetime
    weekly_reset: datetime
    extra_usage: str

    def validate(self, now: datetime) -> None:
        if any(
            type(n) is not int or not 0 <= n <= 100
            for n in (self.current_used, self.weekly_used)
        ):
            raise InputError("used percentages must be integers from 0 to 100")
        if self.extra_usage not in ("off", "on", "unknown"):
            raise InputError("extra usage must be off, on, or unknown")
        if self.observed_at - now > CLOCK_SKEW:
            raise InputError("observation is too far in the future")
        for reset, span in (
            (self.current_reset, timedelta(hours=5)),
            (self.weekly_reset, timedelta(days=7)),
        ):
            if not timedelta(0) < reset - self.observed_at <= span + RESET_TOLERANCE:
                raise InputError(
                    "reset must be after observation and within its window"
                )

    def stored(self) -> dict:
        return {
            "observed_at": _iso(self.observed_at),
            "current_used": self.current_used,
            "weekly_used": self.weekly_used,
            "current_reset": _iso(self.current_reset),
            "weekly_reset": _iso(self.weekly_reset),
            "extra_usage": self.extra_usage,
        }

    @classmethod
    def from_stored(cls, entry: object, now: datetime) -> Sample:
        if not isinstance(entry, dict):
            raise TypeError
        sample = cls(
            _parse_time(entry["observed_at"]),
            entry["current_used"],
            entry["weekly_used"],
            _parse_time(entry["current_reset"]),
            _parse_time(entry["weekly_reset"]),
            entry["extra_usage"],
        )
        sample.validate(now)
        if sample.stored() != entry:
            raise ValueError
        return sample


def _check_root(path: Path, fd: int) -> None:
    try:
        live = path.lstat()
        opened = os.fstat(fd)
    except OSError:
        raise RootError from None
    if (
        not stat.S_ISDIR(live.st_mode)
        or live.st_uid != os.geteuid()
        or live.st_mode & stat.S_IWOTH
        or not os.path.samestat(live, opened)
    ):
        raise RootError


@dataclass(frozen=True)
class _StateDirectory:
    path: Path
    root_fd: int
    fd: int

    def check(self) -> None:
        _check_root(self.path, self.root_fd)
        live = os.stat(STATE_NAME, dir_fd=self.root_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(live.st_mode)
            or live.st_uid != os.geteuid()
            or stat.S_IMODE(live.st_mode) != 0o700
            or not os.path.samestat(live, os.fstat(self.fd))
        ):
            raise StateError


@contextmanager
def _state_directory(path: Path, *, create: bool = False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if create:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_fd = os.open(path, flags)
    except FileNotFoundError:
        if create:
            raise RootError from None
        yield None
        return
    except OSError:
        raise RootError from None
    try:
        _check_root(path, root_fd)
        if create:
            try:
                os.mkdir(STATE_NAME, mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
        try:
            fd = os.open(STATE_NAME, flags, dir_fd=root_fd)
        except FileNotFoundError:
            if create:
                raise StateError from None
            _check_root(path, root_fd)
            yield None
            return
        try:
            state = _StateDirectory(path, root_fd, fd)
            state.check()
            yield state
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _private_file(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise StateError
    return info


def _fingerprint(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def _unchanged(dir_fd: int, name: str, before: os.stat_result | None) -> None:
    try:
        after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        if before is None:
            return
        raise StateError from None
    if before is None or _fingerprint(after) != _fingerprint(before):
        raise StateError


def _unique_keys(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _load(dir_fd: int, now: datetime) -> tuple[list[Sample], os.stat_result | None]:
    try:
        fd = os.open(
            CACHE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
        )
    except FileNotFoundError:
        return [], None
    with os.fdopen(fd, "rb") as handle:
        before = _private_file(fd)
        raw = handle.read(MAX_BYTES + 1)
        _unchanged(dir_fd, CACHE_NAME, before)
    if len(raw) > MAX_BYTES:
        raise StateError
    try:
        entries = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(entries, list) or not 1 <= len(entries) <= HISTORY_LIMIT:
            raise ValueError
        samples = [Sample.from_stored(entry, now) for entry in entries]
        if any(a.observed_at >= b.observed_at for a, b in pairwise(samples)):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise StateError from None
    return samples, before


def _read(path: Path, now: datetime) -> list[Sample]:
    try:
        with _state_directory(path) as state:
            if state is None:
                return []
            samples, _ = _load(state.fd, now)
            state.check()
            return samples
    except OSError:
        raise StateError from None


def _commit(
    state: _StateDirectory,
    samples: list[Sample],
    previous: os.stat_result | None,
    lock: os.stat_result,
) -> None:
    dir_fd = state.fd
    name = f".{CACHE_NAME}.{secrets.token_hex(8)}.tmp"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(fd, 0o600)
            json.dump(
                [sample.stored() for sample in samples], handle, separators=(",", ":")
            )
            handle.write("\n")
            handle.flush()
            os.fsync(fd)
            temp = _private_file(fd)
        # The lock coordinates recorders; these checks also catch external replacements.
        _unchanged(dir_fd, LOCK_NAME, lock)
        _unchanged(dir_fd, name, temp)
        _unchanged(dir_fd, CACHE_NAME, previous)
        state.check()
        os.replace(name, CACHE_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _record(path: Path, sample: Sample, now: datetime) -> None:
    sample.validate(now)
    try:
        with _state_directory(path, create=True) as state:
            if state is None:
                raise StateError
            dir_fd = state.fd
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            lock_fd = os.open(LOCK_NAME, flags, 0o600, dir_fd=dir_fd)
            try:
                lock = _private_file(lock_fd)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                state.check()
                _unchanged(dir_fd, LOCK_NAME, lock)
                samples, previous = _load(dir_fd, now)
                state.check()
                if samples:
                    latest = samples[-1]
                    if sample == latest:
                        return
                    if sample.observed_at <= latest.observed_at:
                        raise InputError(
                            "observation is older than or conflicts with the latest"
                        )
                samples = (samples + [sample])[-HISTORY_LIMIT:]
                _commit(state, samples, previous, lock)
            finally:
                os.close(lock_fd)
    except OSError:
        raise StateError from None


def _window(used: int, reset: datetime, now: datetime, stale: bool) -> dict:
    if reset <= now:
        status = "expired"
    elif stale:
        status = "stale"
    else:
        status = "depleted" if used == 100 else "fresh"
    observed = {"used_percent": used, "remaining_percent": 100 - used}
    result = {"status": status, "resets_at": _iso(reset)}
    if status in ("stale", "expired"):
        result.update(used_percent=None, remaining_percent=None, last_observed=observed)
    else:
        result.update(observed)
    return result


def _report(sample: Sample, now: datetime, *, plan: bool) -> dict:
    stale = now - sample.observed_at >= FRESH_FOR
    current = _window(sample.current_used, sample.current_reset, now, stale)
    weekly = _window(sample.weekly_used, sample.weekly_reset, now, stale)
    statuses = {current["status"], weekly["status"]}
    if statuses & {"stale", "expired"}:
        headroom = "unknown"
    elif "depleted" in statuses:
        headroom = "depleted"
    else:
        headroom = "available"
    result = {
        "source": SOURCE,
        "status": "stale" if stale else "fresh",
        "observed_at": _iso(sample.observed_at),
        "current": current,
        "weekly": weekly,
        "extra_usage": sample.extra_usage,
        "effective_headroom": headroom,
    }
    if (
        plan
        and headroom == "available"
        and weekly["remaining_percent"] >= 50
        and sample.weekly_reset - now <= timedelta(hours=48)
    ):
        result["advice"] = APP_CUE
    return result


def _unknown_report(status: str) -> dict:
    return {
        "source": SOURCE,
        "status": status,
        "observed_at": None,
        "current": None,
        "weekly": None,
        "extra_usage": "unknown",
        "effective_headroom": "unknown",
    }


def usage_report(path: Path, epoch: float, *, plan: bool) -> dict | None:
    """Opt-in section; show unavailable rather than omit an unreadable app cache."""
    now = _now(epoch)
    try:
        samples = _read(path, now)
    except RootError:
        return None  # It isn't safe to discover whether the app was configured here.
    except StateError:
        return _unknown_report("unavailable")
    return _report(samples[-1], now, plan=plan) if samples else None


def _text_time(utc: str) -> str:
    try:
        return datetime.fromisoformat(utc).astimezone().isoformat(sep=" ")
    except (OverflowError, OSError, ValueError):
        return utc


def format_report(report: dict) -> str:
    prefix = "Gemini web app (manual observation): "
    if report["observed_at"] is None:
        return prefix + f"{report['status']}; baseline headroom unknown"
    parts = [f"observed {_text_time(report['observed_at'])}"]
    for name, label in (("current", "current (5h)"), ("weekly", "weekly")):
        window = report[name]
        reset = _text_time(window["resets_at"])
        status = window["status"]
        if "last_observed" in window:
            used = window["last_observed"]["used_percent"]
            left = window["last_observed"]["remaining_percent"]
            parts.append(
                f"{label} unknown ({status}, reset {reset}; "
                f"last observed {used}% used, {left}% remaining)"
            )
        else:
            parts.append(
                f"{label} {window['used_percent']}% used, "
                f"{window['remaining_percent']}% remaining (reset {reset})"
            )
    parts.append(f"extra usage observed: {report['extra_usage']} (not baseline quota)")
    parts.append(f"baseline headroom {report['effective_headroom']}")
    if "advice" in report:
        parts.append(report["advice"])
    return prefix + " · ".join(parts)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse would otherwise echo unknown arguments and rejected values.
        raise InputError("invalid arguments; see ag gemini-app --help")


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error("duplicate option")
        setattr(namespace, self.dest, values)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="ag gemini-app", description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--json", action="store_true", help="Report the latest reading as JSON"
    )
    commands = parser.add_subparsers(dest="command")
    record = commands.add_parser(
        "record", help="Record a manual observation", allow_abbrev=False
    )
    for name in ("current-used", "weekly-used"):
        record.add_argument(
            f"--{name}",
            action=_Once,
            type=_percent_arg,
            metavar="INTEGER",
            required=True,
        )
    for name in ("current-reset", "weekly-reset", "observed-at"):
        record.add_argument(
            f"--{name}",
            action=_Once,
            type=_parse_time,
            metavar="OFFSET-DATETIME",
            required=name != "observed-at",
        )
    record.add_argument(
        "--extra-usage", action=_Once, choices=("off", "on", "unknown"), required=True
    )
    history = commands.add_parser(
        "history", help="Show historical observations", allow_abbrev=False
    )
    history.add_argument("--json", action="store_true", required=True)
    return parser


def command(argv: list[str], path: Path | None, *, now: float | None = None) -> int:
    """Dispatch only local cache operations; never run provider readers."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    except InputError as exc:
        print(f"ag gemini-app: {exc}", file=sys.stderr)
        return 2
    observed_now = _now(now)
    if args.command == "record":
        try:
            if path is None:
                raise StateError
            sample = Sample(
                args.observed_at or observed_now,
                args.current_used,
                args.weekly_used,
                args.current_reset,
                args.weekly_reset,
                args.extra_usage,
            )
            _record(path, sample, observed_now)
        except InputError as exc:
            print(f"ag gemini-app: {exc}", file=sys.stderr)
            return 2
        except StateError:
            print("ag gemini-app: cannot safely record observation", file=sys.stderr)
            return 1
        print("Gemini web app observation recorded.")
        return 0
    status = "missing"
    try:
        samples = _read(path, observed_now) if path is not None else []
    except StateError:
        status = "unavailable"
        samples = []
    if args.command == "history":
        report = {
            "source": SOURCE,
            "status": "historical" if samples else status,
            "samples": [sample.stored() for sample in samples],
        }
    elif samples:
        report = _report(samples[-1], observed_now, plan=True)
    else:
        report = _unknown_report(status)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return int(status == "unavailable")
