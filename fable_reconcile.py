"""Reconcile Fable's weekly quota meter against local Claude Code transcripts."""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

RECONCILE_STATE_FILENAME = "fable-reconcile.json"
FABLE_PCT_PER_M_CACHE_CREATE = 0.659
FABLE_PCT_PER_M_CACHE_READ = 0.029
FABLE_PCT_PER_M_OUTPUT = 12.928
DEFAULT_MIN_UNEXPLAINED_PTS = 3.0
DEFAULT_MIN_RATE_RATIO = 2.0
DEFAULT_MIN_EXPECTED_FOR_RATIO = 0.25
_RESET_TOLERANCE_SECS = 3_600
_STATE_MAX_BYTES = 64 * 1024

_TOKEN_FIELDS = {
    "input_tokens": "input_tokens",
    "cache_creation_tokens": "cache_creation_input_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "output_tokens": "output_tokens",
}
_COMMAND_PREFIXES = (
    "/",
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-",
    "<bash-",
)


def estimate_fable_pct(
    cache_create_tokens: int, cache_read_tokens: int, output_tokens: int
) -> float:
    return (
        cache_create_tokens * FABLE_PCT_PER_M_CACHE_CREATE
        + cache_read_tokens * FABLE_PCT_PER_M_CACHE_READ
        + output_tokens * FABLE_PCT_PER_M_OUTPUT
    ) / 1_000_000.0


def _expected_pct(tokens: dict[str, int]) -> float:
    return estimate_fable_pct(
        tokens["cache_creation_tokens"],
        tokens["cache_read_tokens"],
        tokens["output_tokens"],
    )


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _prompt_preview(content: object) -> str:
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = [
            block.get("text")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
    else:
        return ""
    preview = []
    for text in texts:
        if isinstance(text, str):
            text = " ".join(text.split())
            if text and not text.startswith(_COMMAND_PREFIXES):
                preview.append(text)
    return " ".join(preview)[:120]


def _token_count(value: object) -> int:
    # Transcript token counters are nonnegative integers, not booleans.
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else 0
    )


def _scan_transcript(path: Path, start_ts: int, end_ts: int) -> tuple[dict, int]:
    session_id = None
    prompt_preview = ""
    usage_by_message: dict[str | int, dict] = {}
    with path.open("rb") as handle:
        for line_number, line in enumerate(handle):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            if session_id is None:
                candidate = event.get("sessionId")
                if isinstance(candidate, str) and candidate:
                    session_id = candidate
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            if event.get("type") == "user" and not prompt_preview:
                prompt_preview = _prompt_preview(message.get("content"))
            if event.get("type") != "assistant":
                continue
            message_id = message.get("id")
            key = (
                message_id
                if isinstance(message_id, str) and message_id
                else line_number
            )
            model = message.get("model")
            timestamp = _timestamp(event.get("timestamp"))
            if (
                not isinstance(model, str)
                or "fable" not in model.lower()
                or timestamp is None
                or not start_ts <= timestamp <= end_ts
            ):
                # Only the final record for this message can count in the window.
                usage_by_message.pop(key, None)
                continue
            usage = message.get("usage")
            usage_by_message[key] = usage if isinstance(usage, dict) else {}

    tokens = {
        name: sum(_token_count(usage.get(field)) for usage in usage_by_message.values())
        for name, field in _TOKEN_FIELDS.items()
    }
    input_tokens = tokens.pop("input_tokens")
    return {
        "session_id": session_id or path.stem,
        "turns": len(usage_by_message),
        **tokens,
        "expected_delta_pct": _expected_pct(tokens),
        "prompt_preview": prompt_preview,
    }, input_tokens


def scan_fable_transcripts(
    projects_dir: Path, start_ts: int, end_ts: int
) -> dict[str, object]:
    """Count the final usage of each Fable message in the inclusive UTC window."""
    totals = dict.fromkeys(_TOKEN_FIELDS, 0)
    turns = 0
    sessions = []
    for directory, subdirs, filenames in os.walk(projects_dir):
        subdirs.sort()
        for filename in sorted(filenames):
            if not filename.endswith(".jsonl"):
                continue
            path = Path(directory) / filename
            try:
                info = path.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_mtime < start_ts - 3600:
                    continue
                session, input_tokens = _scan_transcript(path, start_ts, end_ts)
            except OSError:
                continue
            if session["turns"]:
                sessions.append(session)
                turns += session["turns"]
                totals["input_tokens"] += input_tokens
                for name in (
                    "cache_creation_tokens",
                    "cache_read_tokens",
                    "output_tokens",
                ):
                    totals[name] += session[name]
    sessions.sort(
        key=lambda session: (-session["expected_delta_pct"], session["session_id"])
    )
    return {
        "turns": turns,
        **totals,
        "expected_delta_pct": _expected_pct(totals),
        "top_sessions": sessions[:5],
    }


def reconcile_window(
    projects_dir: Path,
    start_ts: int,
    end_ts: int,
    observed_delta_pct: float,
    *,
    previous_utilization: float | None = None,
    current_utilization: float | None = None,
    min_unexplained_pts: float = DEFAULT_MIN_UNEXPLAINED_PTS,
    min_rate_ratio: float = DEFAULT_MIN_RATE_RATIO,
) -> dict[str, object]:
    local = scan_fable_transcripts(projects_dir, start_ts, end_ts)
    expected_delta_pct = local["expected_delta_pct"]
    unexplained_delta_pct = round(observed_delta_pct - expected_delta_pct, 3)
    rate_ratio = (
        round(observed_delta_pct / expected_delta_pct, 3)
        if expected_delta_pct >= DEFAULT_MIN_EXPECTED_FOR_RATIO
        else None
    )
    anomaly = observed_delta_pct >= min_unexplained_pts and (
        unexplained_delta_pct >= min_unexplained_pts
        or (rate_ratio is not None and rate_ratio >= min_rate_ratio)
    )
    summary = (
        f"observed {observed_delta_pct:.3f} pts, expected local {expected_delta_pct:.3f} pts, "
        f"unexplained {unexplained_delta_pct:.3f} pts"
    )
    if anomaly:
        summary += (
            "; likely headless --no-session-persistence calls or off-host activity"
        )
    return {
        "start_ts": start_ts,
        "end_ts": end_ts,
        "previous_utilization": previous_utilization,
        "current_utilization": current_utilization,
        "observed_delta_pct": observed_delta_pct,
        "expected_delta_pct": expected_delta_pct,
        "unexplained_delta_pct": unexplained_delta_pct,
        "rate_ratio": rate_ratio,
        "anomaly": anomaly,
        "turns": local["turns"],
        "cache_creation_tokens": local["cache_creation_tokens"],
        "cache_read_tokens": local["cache_read_tokens"],
        "output_tokens": local["output_tokens"],
        "top_sessions": local["top_sessions"],
        "summary": summary,
    }


def _is_finite_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _reconcile_readings(
    previous_scoped: dict | None,
    current_scoped: dict | None,
    *,
    fetched_at: int,
    projects_dir: Path,
    min_unexplained_pts: float = DEFAULT_MIN_UNEXPLAINED_PTS,
    min_rate_ratio: float = DEFAULT_MIN_RATE_RATIO,
) -> dict[str, object] | None:
    if not isinstance(previous_scoped, dict) or not isinstance(current_scoped, dict):
        return None
    previous_utilization = previous_scoped.get("utilization")
    current_utilization = current_scoped.get("utilization")
    previous_resets_at = previous_scoped.get("resets_at")
    current_resets_at = current_scoped.get("resets_at")
    previous_fetched_at = previous_scoped.get("fetched_at")
    if not all(
        _is_finite_number(value)
        for value in (
            previous_utilization,
            current_utilization,
            previous_resets_at,
            current_resets_at,
            previous_fetched_at,
            fetched_at,
        )
    ):
        return None
    if (
        abs(current_resets_at - previous_resets_at) > _RESET_TOLERANCE_SECS
        or current_utilization < previous_utilization
        or fetched_at <= previous_fetched_at
    ):
        return None
    observed_delta = current_utilization - previous_utilization
    if not _is_finite_number(observed_delta):
        return None
    result = reconcile_window(
        projects_dir,
        previous_fetched_at,
        fetched_at,
        observed_delta,
        previous_utilization=previous_utilization,
        current_utilization=current_utilization,
        min_unexplained_pts=min_unexplained_pts,
        min_rate_ratio=min_rate_ratio,
    )

    result["resets_at"] = current_resets_at
    return result


def _read_reconciliation_state(path: Path) -> dict | None:
    """Read bounded prior state without following links or blocking on a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            with os.fdopen(fd, "rb", closefd=False) as handle:
                payload = handle.read(_STATE_MAX_BYTES + 1)
        finally:
            os.close(fd)
        if len(payload) > _STATE_MAX_BYTES:
            return None
        document = json.loads(payload.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return document if isinstance(document, dict) else None


def record_reconciliation(
    previous_scoped: dict | None,
    current_scoped: dict | None,
    *,
    fetched_at: int,
    projects_dir: Path,
    state_path: Path,
    min_unexplained_pts: float = DEFAULT_MIN_UNEXPLAINED_PTS,
    min_rate_ratio: float = DEFAULT_MIN_RATE_RATIO,
) -> dict[str, object] | None:
    """Write the latest comparable interval and retain its week's last anomaly."""
    result = _reconcile_readings(
        previous_scoped,
        current_scoped,
        fetched_at=fetched_at,
        projects_dir=projects_dir,
        min_unexplained_pts=min_unexplained_pts,
        min_rate_ratio=min_rate_ratio,
    )
    if result is None:
        return None
    last_anomaly = None
    if result["anomaly"]:
        last_anomaly = {
            key: result[key]
            for key in (
                "start_ts",
                "end_ts",
                "resets_at",
                "previous_utilization",
                "current_utilization",
                "observed_delta_pct",
                "expected_delta_pct",
                "unexplained_delta_pct",
                "rate_ratio",
                "summary",
            )
        }
    else:
        existing = _read_reconciliation_state(state_path)
        prior = existing.get("last_anomaly") if existing is not None else None
        if (
            isinstance(prior, dict)
            and all(
                _is_finite_number(prior.get(key))
                for key in (
                    "resets_at",
                    "end_ts",
                    "observed_delta_pct",
                    "expected_delta_pct",
                    "unexplained_delta_pct",
                )
            )
            and abs(result["resets_at"] - prior["resets_at"]) <= _RESET_TOLERANCE_SECS
        ):
            last_anomaly = prior
    result["last_anomaly"] = last_anomaly
    payload = json.dumps(result).encode("utf-8")
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=state_path.parent, prefix=f".{state_path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(fd, 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(fd)
        os.replace(temp_name, state_path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return result


def _replay_intervals(path: Path, projects_dir: Path) -> list[dict[str, object]]:
    with path.open(encoding="utf-8") as handle:
        intervals = json.load(handle)
    if not isinstance(intervals, list) or not all(
        isinstance(interval, dict) for interval in intervals
    ):
        raise ValueError("replay must contain a list of interval objects")
    records = []
    last_end = last_reset = None
    for interval in intervals:
        start_ts = interval.get("start_ts")
        end_ts = interval.get("end_ts")
        resets_at = interval.get("resets_at")
        # For adjacent intervals, the earlier one supplies the start reading's reset.
        previous_reset = last_reset if last_end == start_ts else resets_at
        last_end, last_reset = end_ts, resets_at
        result = _reconcile_readings(
            {
                "utilization": interval.get("previous_utilization"),
                "resets_at": previous_reset,
                "fetched_at": start_ts,
            },
            {
                "utilization": interval.get("current_utilization"),
                "resets_at": resets_at,
            },
            fetched_at=end_ts,
            projects_dir=projects_dir,
        )
        if result is not None:
            records.append(result)
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects-dir", type=Path, required=True)
    parser.add_argument("--start-ts", type=int)
    parser.add_argument("--end-ts", type=int)
    parser.add_argument("--observed-delta", type=float)
    parser.add_argument("--replay-intervals", type=Path, metavar="JSON_PATH")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--fail-on-anomaly", action="store_true")
    args = parser.parse_args(argv)

    window_args = (args.start_ts, args.end_ts, args.observed_delta)
    if args.replay_intervals is not None:
        if any(value is not None for value in window_args):
            parser.error(
                "--replay-intervals cannot be combined with single-window options"
            )
        try:
            records = _replay_intervals(args.replay_intervals, args.projects_dir)
        except (OSError, ValueError, RecursionError):
            parser.error(
                "cannot read replay intervals; expected a JSON list of interval objects"
            )
        anomaly_count = sum(record["anomaly"] for record in records)
        if args.as_json:
            print(json.dumps({"records": records, "anomaly_count": anomaly_count}))
        else:
            for record in records:
                print(record["summary"])
            print(
                f"{anomaly_count} anomalies across {len(records)} reconciled intervals"
            )
    else:
        if any(value is None for value in window_args):
            parser.error(
                "provide --replay-intervals or --start-ts, --end-ts and --observed-delta"
            )
        if args.end_ts < args.start_ts or not _is_finite_number(args.observed_delta):
            parser.error("provide an ordered time window and a finite observed delta")
        result = reconcile_window(args.projects_dir, *window_args)
        anomaly_count = int(result["anomaly"])
        print(json.dumps(result) if args.as_json else result["summary"])
    return int(args.fail_on_anomaly and anomaly_count > 0)


if __name__ == "__main__":
    raise SystemExit(main())
