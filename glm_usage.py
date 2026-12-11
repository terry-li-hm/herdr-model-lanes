"""Bundled GLM (Z.ai / bigmodel coding plan) usage helper.

This module is the sole credential boundary for GLM quota. It looks up the
API key from the process environment, then ``~/.env.resolved``, then Pi's
``models.json``, then the Zhipu/BigModel config files, calls the
Z.ai/BigModel quota endpoint, and prints only the normalized five-hour token
window as JSON. Keys that start with ``$`` (env refs) or ``!`` (sialyl
wrappers) are skipped. The key never appears in argv, logs, caches, stdout
errors, exception messages, or files.
"""

from __future__ import annotations

import json
import math
import os
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

PLUGIN_VERSION = "3.2.1"
FETCH_TIMEOUT_SECS = 5
MAX_RESPONSE_BYTES = 1 << 20
USER_AGENT = f"herdr-model-lanes/{PLUGIN_VERSION} (GLM usage helper)"
BIGMODEL_BASE = "https://open.bigmodel.cn"
ZAI_BASE = "https://api.z.ai"
QUOTA_PATH = "/api/monitor/usage/quota/limit"
TOKENS_LIMIT = "TOKENS_LIMIT"
ENV_KEY_NAMES = (
    "ZHIPU_API_KEY",
    "ZHIPUAI_API_KEY",
    "ZAI_API_KEY",
    "ZAI_KEY",
    "BIGMODEL_API_KEY",
    "GLM_API_KEY",
)
BIGMODEL_ENV_NAMES = frozenset({"ZHIPU_API_KEY", "ZHIPUAI_API_KEY", "BIGMODEL_API_KEY"})
UNUSABLE_KEY_PREFIXES = ("$", "!")
PI_MODELS_FILENAME = Path.home() / ".pi" / "agent" / "models.json"
ENV_RESOLVED_FILENAME = Path.home() / ".env.resolved"
CONFIG_KEY_FILES = (
    (Path.home() / ".config" / "zhipu" / "api_key", True),
    (Path.home() / ".config" / "bigmodel" / "api_key", True),
)


class GlmUsageError(Exception):
    """Raised when usage cannot be obtained without exposing credentials."""


def _usable_key(value: object) -> str | None:
    """Return a quota token, or None for empty, env-ref, and sialyl-wrapped values."""
    if not isinstance(value, str):
        return None
    key = value.strip()
    if not key or key.startswith(UNUSABLE_KEY_PREFIXES):
        return None
    return key


def _base_for_env_name(name: str) -> str:
    return BIGMODEL_BASE if name in BIGMODEL_ENV_NAMES else ZAI_BASE


def _read_env_file_value(path: Path, name: str) -> str | None:
    """Read ``name`` from a KEY=value file. Never logs the value."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    prefix = f"{name}="
    export_prefix = f"export {name}="
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(export_prefix):
            value = line[len(export_prefix) :]
        elif line.startswith(prefix):
            value = line[len(prefix) :]
        else:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return _usable_key(value)
    return None


def _find_key(env: Callable[[str], str] | None = None) -> tuple[str, str] | None:
    """Return ``(key, base)`` from the first source that has a usable key."""
    getenv = env if env is not None else os.environ.get
    for name in ENV_KEY_NAMES:
        value = _usable_key(getenv(name))
        if value:
            return value, _base_for_env_name(name)
    for name in ENV_KEY_NAMES:
        value = _read_env_file_value(ENV_RESOLVED_FILENAME, name)
        if value:
            return value, _base_for_env_name(name)
    try:
        document = json.loads(PI_MODELS_FILENAME.read_text(encoding="utf-8"))
        api_key = (
            (document.get("providers") or {}).get("bigmodel-coding", {}).get("apiKey")
        )
    except (OSError, ValueError):
        api_key = None
    usable = _usable_key(api_key)
    if usable:
        return usable, BIGMODEL_BASE
    for path, _is_bigmodel in CONFIG_KEY_FILES:
        try:
            first_line = path.read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError):
            continue
        usable = _usable_key(first_line)
        if usable:
            return usable, BIGMODEL_BASE
    return None


def _canonical_base(value: str, *allowed: str) -> str:
    for base in allowed:
        if value in (base, base + "/"):
            return base
    raise GlmUsageError("unapproved GLM base URL")


def resolve_key(env: Callable[[str], str] | None = None) -> tuple[str, str]:
    """Resolve the API key and restrict its base URL to the discovered realm."""
    found = _find_key(env)
    if found is None:
        raise GlmUsageError("no GLM API key found")
    key, base = found
    override = (
        env("MODEL_LANES_GLM_BASE")
        if env is not None
        else os.environ.get("MODEL_LANES_GLM_BASE")
    )
    return key, _canonical_base(override or base, base)


def key_available(env: Callable[[str], str] | None = None) -> bool:
    """Report whether a key exists, without returning it."""
    try:
        resolve_key(env)
    except GlmUsageError:
        return False
    return True


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (not isinstance(value, float) or math.isfinite(value))
    )


def _token_window_size(entry: dict) -> tuple[int | float, int | float] | None:
    unit, number = entry.get("unit"), entry.get("number")
    if _is_finite_number(unit) and _is_finite_number(number):
        return unit, number
    return None


def _pick_tokens_limit(limits: list) -> dict:
    """Prefer an identified five-hour window, falling back to timed legacy rows."""
    tokens = [
        entry
        for entry in limits
        if isinstance(entry, dict) and entry.get("type") == TOKENS_LIMIT
    ]
    if not tokens:
        raise GlmUsageError("quota response has no TOKENS_LIMIT entry")
    explicit_five_hour = []
    legacy = []
    for entry in tokens:
        size = _token_window_size(entry)
        if size == (3, 5):
            explicit_five_hour.append(entry)
        elif size is None:
            legacy.append(entry)

    # Once identified, 5h rows must stand on their own; other clocks cannot rescue them.
    candidates = explicit_five_hour or legacy
    if not candidates:
        raise GlmUsageError("quota response has no five-hour TOKENS_LIMIT entry")
    timed = [
        entry for entry in candidates if _is_finite_number(entry.get("nextResetTime"))
    ]
    if timed:
        return min(timed, key=lambda entry: entry["nextResetTime"])

    # An untimed legacy row makes an idle 5h reading ambiguous, just like a second 5h row.
    if len(explicit_five_hour) == 1 and all(
        _is_finite_number(entry.get("nextResetTime")) for entry in legacy
    ):
        entry = explicit_five_hour[0]
        percentage = entry.get("percentage")
        if (
            entry.get("nextResetTime") is None
            and _is_finite_number(percentage)
            and percentage == 0
        ):
            return entry
    raise GlmUsageError("TOKENS_LIMIT entry has no numeric nextResetTime")


def parse_quota(payload: dict) -> dict:
    """Normalize the quota response to a single five-hour token window."""
    if not isinstance(payload, dict):
        raise GlmUsageError("quota response is not an object")
    if payload.get("success") is not True:
        raise GlmUsageError("quota response reports success false")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise GlmUsageError("quota response has no data object")
    limits = data.get("limits")
    if not isinstance(limits, list):
        raise GlmUsageError("quota response has no limits list")
    entry = _pick_tokens_limit(limits)

    percentage = entry.get("percentage")
    if isinstance(percentage, (int, float)) and not isinstance(percentage, bool):
        used = percentage
    else:
        usage = entry.get("usage")
        remaining = entry.get("remaining")
        if not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in (usage, remaining)
        ):
            raise GlmUsageError("TOKENS_LIMIT entry has no usable usage figures")
        total = usage + remaining
        if total <= 0:
            raise GlmUsageError("TOKENS_LIMIT usage and remaining sum to zero")
        used = 100 * usage / total
    if not 0 <= used <= 100:
        raise GlmUsageError("TOKENS_LIMIT usage percentage out of range")

    next_reset = entry.get("nextResetTime")
    used_percent = round(used)
    return {
        "five_hour": {
            "used_percent": used_percent,
            "remaining_percent": 100 - used_percent,
            "resets_at": None if next_reset is None else int(next_reset / 1000),
        }
    }


class RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the key is never forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GlmUsageError(f"quota endpoint refused a redirect (HTTP {code})")


def fetch_quota(
    key: str,
    base: str = BIGMODEL_BASE,
    timeout: int = FETCH_TIMEOUT_SECS,
    opener: Callable[[urllib.request.Request, int], object] | None = None,
) -> dict:
    """Fetch and normalize the five-hour token window."""
    base = _canonical_base(base, BIGMODEL_BASE, ZAI_BASE)
    request = urllib.request.Request(
        f"{base}{QUOTA_PATH}",
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    if opener is None:
        opener = urllib.request.build_opener(RejectRedirectHandler).open
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", 200) or 200
            if status != 200:
                raise GlmUsageError(f"quota endpoint returned HTTP {status}")
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except GlmUsageError:
        raise
    except Exception as exc:
        raise GlmUsageError(f"quota request failed: {type(exc).__name__}") from exc
    if len(body) > MAX_RESPONSE_BYTES:
        raise GlmUsageError("quota endpoint response exceeded 1 MiB")
    try:
        document = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise GlmUsageError("quota endpoint returned invalid JSON") from exc
    return parse_quota(document)


def main() -> int:
    """Print the normalized five-hour window, or a credential-free error."""
    try:
        key, base = resolve_key()
        window = fetch_quota(key, base=base, timeout=FETCH_TIMEOUT_SECS)
    except GlmUsageError as exc:
        print(f"glm usage error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(window))
    return 0


if __name__ == "__main__":
    sys.exit(main())
