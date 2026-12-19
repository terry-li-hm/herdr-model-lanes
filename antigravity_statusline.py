"""Antigravity CLI local status-line renderer.

The Antigravity CLI (``agy``) invokes the configured ``statusLine`` command
and pipes one JSON document over stdin. This renderer reads at most 1 MiB
of status-line JSON and never writes ``antigravity-quota.json`` or accesses
transcript files. The wrapper can cache the rendered line per agent process
under ``render-cache``.

The rendered line shows only session-local state, left to right: model and
reasoning effort, context depth in tokens, and active task/subagent counts.
Common display names are shortened to their codename, and a trailing effort
suffix never appears twice. Segments whose source is absent are omitted.
Quota buckets are never rendered; a Claude or GPT model only switches the
context colour thresholds to the third-party pool's. A costly effort and a
deep context are coloured unless ``NO_COLOR`` is set. The line does not
adapt to the terminal width.

When arguments follow ``--``, the original stdin bytes are forwarded to that
exact argv without a shell and with a short timeout; on success the
downstream command's stdout is passed through unchanged. Rendering happens
only when no downstream ran or the downstream failed.
"""

from __future__ import annotations

import codecs
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_INPUT_BYTES = 1 << 20
DOWNSTREAM_TIMEOUT_SECS = 1
# Context depth is coloured against absolute token counts, because the cost
# of a deep session follows tokens re-read per call, not the share of the
# window. Gemini sessions compact silently near 512K and carry a 400K
# hypoxia nudge, while third-party Claude/GPT pools warn at 200K/300K.
CONTEXT_WARN_TOKENS = 200_000
CONTEXT_HIGH_TOKENS = 300_000
GEMINI_CONTEXT_WARN_TOKENS = 350_000
GEMINI_CONTEXT_HIGH_TOKENS = 400_000
# Efforts that drain a subscription quickly enough to deserve a visible
# flag.
COSTLY_EFFORT_LEVELS = frozenset({"xhigh", "max"})
EFFORT_TOKENS = frozenset({"low", "medium", "high", "xhigh", "max"})
DEFAULT_MODEL = "Gemini"
# Long codenames shortened to their common form in the status line.
CODENAME_ABBREVIATIONS = {"Hydrogen": "Hydro"}
# Third-party model markers that switch the context thresholds away from
# Gemini's.
THIRD_PARTY_MARKERS = ("claude", "gpt")
ANSI_WARN = "\033[33m"
ANSI_HIGH = "\033[31m"
ANSI_RESET = "\033[0m"


class StatuslineError(Exception):
    """Raised on collector failure; messages never echo stdin content."""


def _is_finite_number(value: object) -> bool:
    """True for a non-bool int/float that is neither NaN nor infinity."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _paint(text: str, level: str | None, color: bool) -> str:
    """Wrap text in the ANSI colour for ``level`` ("warn" or "high")."""
    if not color or level is None:
        return text
    return f"{ANSI_HIGH if level == 'high' else ANSI_WARN}{text}{ANSI_RESET}"


def _level(value: float, warn_at: float, high_at: float) -> str | None:
    if value >= high_at:
        return "high"
    if value >= warn_at:
        return "warn"
    return None


def _is_effort_token(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z]{1,8}", value))


def _paren_effort(paren: str | None) -> str | None:
    """The effort level inside a display-name suffix, when it is one."""
    if paren is None:
        return None
    lowered = paren.lower()
    return lowered if lowered in EFFORT_TOKENS else None


def _shorten_model(raw: str, explicit: str | None) -> tuple[str, str | None]:
    """Shorten a display name and split off its trailing effort suffix.

    ``"Gemini 4 Neon (XHigh)"`` reads ``"Neon 4"`` with effort ``xhigh``;
    ``"Claude Opus 5.5 (High)"`` reads ``"Opus 5.5"``; ``"Orchestrator
    (Neon)"`` reads ``"Orch Neon"``. An explicit ``model.effort`` wins over
    the suffix, and the suffix is stripped whenever an effort is displayed
    separately so it never appears twice.
    """
    match = re.fullmatch(r"Gemini (\d+(?:\.\d+)?) (\S+)(?: \(([^()]+)\))?", raw)
    if match:
        effort = explicit if explicit is not None else _paren_effort(match.group(3))
        codename = CODENAME_ABBREVIATIONS.get(match.group(2), match.group(2))
        return f"{codename} {match.group(1)}", effort
    match = re.fullmatch(r"Claude (\S+) (\d+(?:\.\d+)?)(?: \(([^()]+)\))?", raw)
    if match:
        effort = explicit if explicit is not None else _paren_effort(match.group(3))
        return f"{match.group(1)} {match.group(2)}", effort
    match = re.fullmatch(r"Orchestrator \(([^()]+)\)", raw)
    if match:
        return f"Orch {match.group(1)}", explicit
    match = re.fullmatch(r"(.+) \(([^()]+)\)", raw)
    if match:
        effort = explicit if explicit is not None else _paren_effort(match.group(2))
        if effort is not None:
            return match.group(1), effort
    return raw, explicit


def _model_and_effort(document: object) -> tuple[str, str | None, bool]:
    """Short model label, effort level, and whether the pool is third-party."""
    display = ""
    identifier = ""
    explicit: str | None = None
    if isinstance(document, dict):
        model_obj = document.get("model")
        if isinstance(model_obj, dict):
            value = model_obj.get("display_name")
            if isinstance(value, str) and value:
                display = value
            value = model_obj.get("id")
            if isinstance(value, str) and value:
                identifier = value
            effort = model_obj.get("effort")
            if _is_effort_token(effort):
                explicit = effort.lower()
    raw = display or identifier
    if raw:
        name, effort = _shorten_model(raw, explicit)
    else:
        name, effort = DEFAULT_MODEL, explicit
    third_party = any(
        marker in source.lower()
        for source in (display, identifier)
        if source
        for marker in THIRD_PARTY_MARKERS
    )
    return name, effort, third_party


def _context_tokens(document: object) -> float | None:
    """Context depth in tokens, or None before the first response.

    Prefers ``context_window.current_usage`` — fresh input plus cache
    writes and reads from the most recent response — and falls back to
    ``context_window.total_input_tokens``.
    """
    if not isinstance(document, dict):
        return None
    window = document.get("context_window")
    if not isinstance(window, dict):
        return None
    usage = window.get("current_usage")
    if isinstance(usage, dict):
        total = 0.0
        seen = False
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        ):
            value = usage.get(key)
            if _is_finite_number(value):
                seen = True
                total += value
        if seen and total > 0:
            return total
    tokens = window.get("total_input_tokens")
    if _is_finite_number(tokens) and tokens > 0:
        return tokens
    return None


def _context_amount(tokens: float) -> str:
    if tokens >= 999_500:
        return f"{tokens / 1_000_000:.1f}M"
    return f"{round(tokens / 1000)}K"


def _activity(document: object) -> str | None:
    """Active task and running-subagent counts, e.g. ``"2t 1sub"``."""
    if not isinstance(document, dict):
        return None
    parts: list[str] = []
    count = document.get("task_count")
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        parts.append(f"{count}t")
    subagents = document.get("subagents")
    if isinstance(subagents, list):
        running = sum(
            1
            for agent in subagents
            if isinstance(agent, dict) and agent.get("status") == "running"
        )
        if running:
            parts.append(f"{running}sub")
    return " ".join(parts) if parts else None


def render_status_line(document: object, *, color: bool | None = None) -> str:
    """Render model, effort, context depth and activity counts.

    ``color`` defaults to on unless the ``NO_COLOR`` environment variable is
    set to a non-empty value. Only session-local state is shown: the
    shortened model label and effort (``xhigh`` and ``max`` are flagged
    yellow), the context depth coloured at the Gemini thresholds or, for a
    Claude/GPT model, the third-party ones, and the task and running
    subagent counts. Absent segments are omitted; quota buckets are never
    rendered here.
    """
    if color is None:
        color = not os.environ.get("NO_COLOR")
    model, effort, third_party = _model_and_effort(document)
    tokens = _context_tokens(document)
    activity = _activity(document)
    if third_party:
        context_warn, context_high = CONTEXT_WARN_TOKENS, CONTEXT_HIGH_TOKENS
    else:
        context_warn, context_high = (
            GEMINI_CONTEXT_WARN_TOKENS,
            GEMINI_CONTEXT_HIGH_TOKENS,
        )

    # Model and effort read as one unit, so only a space ever parts them.
    unit = model
    if effort is not None:
        level = "warn" if effort in COSTLY_EFFORT_LEVELS else None
        unit += f" {_paint(effort, level, color)}"
    pieces = [unit]
    if tokens is not None:
        level = _level(tokens, context_warn, context_high)
        pieces.append(_paint(f"ctx {_context_amount(tokens)}", level, color))
    if activity is not None:
        pieces.append(activity)
    return " | ".join(pieces)


def _prune_render_cache(directory: Path, now: int) -> None:
    cutoff = now - 3600
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
                    continue
                with open(entry.path, "rb") as handle:
                    stamp = handle.readline(32)
                if stamp.endswith(b"\n") and int(stamp) < cutoff:
                    os.unlink(entry.path)
            except (OSError, ValueError):
                pass


def _save_render_cache(path: Path, output: bytes) -> None:
    directory = path.parent
    if directory.name != "render-cache" or directory.is_symlink():
        return
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    stamp = int(time.time())
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
            temp_name = handle.name
            os.fchmod(handle.fileno(), 0o600)
            handle.write(f"{stamp}\n".encode("ascii"))
            handle.write(output)
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if temp_name is not None:
            os.unlink(temp_name)
    _prune_render_cache(directory, stamp)


def print_and_cache_render(line: str, cache_path: str) -> None:
    """Print normally, then best-effort cache the exact stdout bytes."""
    stdout = sys.stdout
    output = None
    if isinstance(stdout, io.TextIOWrapper):
        try:
            codec = codecs.lookup(stdout.encoding)
            encoder = codec.incrementalencoder(stdout.errors)
            if codec.name in {"utf-16", "utf-32"} and not (
                stdout.seekable() and stdout.tell() == 0
            ):
                # TextIOWrapper skips those BOMs on a pipe or an append.
                encoder.setstate(0)
            output = encoder.encode(line) + encoder.encode("\n")
        except (OSError, ValueError, LookupError):
            pass
    print(line)
    if output is not None:
        stdout.flush()
        try:
            _save_render_cache(Path(cache_path), output)
        except (OSError, ValueError):
            pass


def run_downstream(argv: list[str], stdin_bytes: bytes) -> bool:
    """Forward stdin to argv without a shell; pass stdout through on success."""
    if not argv:
        return False
    try:
        completed = subprocess.run(
            argv,
            input=stdin_bytes,
            stdout=subprocess.PIPE,
            timeout=DOWNSTREAM_TIMEOUT_SECS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    sys.stdout.buffer.write(completed.stdout)
    sys.stdout.buffer.flush()
    return True


def read_stdin_bounded(stream: object) -> bytes:
    """Read at most MAX_INPUT_BYTES; refuse larger payloads."""
    data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise StatuslineError("status-line input exceeds 1 MiB")
    return data


def main(argv: list[str] | None = None) -> int:
    """Render or forward the status-line payload; never leak a traceback."""
    if argv is None:
        argv = sys.argv[1:]
    separator = argv.index("--") if "--" in argv else len(argv)
    if argv[:separator]:
        print(
            "usage: antigravity-statusline [-- downstream-command args...]",
            file=sys.stderr,
        )
        return 2
    downstream = argv[separator + 1 :]
    try:
        stdin_bytes = read_stdin_bounded(sys.stdin.buffer)
        try:
            document = json.loads(stdin_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise StatuslineError("status-line input is not valid JSON") from exc
        if not isinstance(document, dict):
            raise StatuslineError("status-line payload is not an object")
        if downstream and run_downstream(downstream, stdin_bytes):
            return 0
        line = render_status_line(document)
        cache_path = os.environ.get("MODEL_LANES_RENDER_CACHE") if not argv else None
        if cache_path:
            print_and_cache_render(line, cache_path)
        else:
            print(line)
        return 0
    except StatuslineError as exc:
        print(f"antigravity statusline error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
