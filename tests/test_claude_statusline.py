"""Tests for the Claude Code status-line quota collector and renderer."""

import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest import mock

import claude_statusline as collector


def setUpModule() -> None:
    """Isolate the suite from the launching session's profile and colour setting.

    A session started under a non-default ``CLAUDE_CONFIG_DIR`` would otherwise
    key every cache path under ``profiles/`` and add an account label.
    """
    patcher = mock.patch.dict(os.environ, {"NO_COLOR": "1"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    os.environ.pop("COLUMNS", None)


def _payload(
    five_hour: object | None = None,
    seven_day: object | None = None,
    **extra: object,
) -> dict:
    document = {
        "session_id": "0193-secret-session",
        "transcript_path": "/home/user/.claude/projects/secret.jsonl",
        "cwd": "/home/user/secret-project",
        "workspace": {"current_dir": "/home/user/secret-project", "project_dir": "/"},
        "version": "2.0.0",
        "output_style": {"name": "default"},
        "cost": {"total_cost_usd": 1.25, "total_duration_ms": 9000},
        "exceeds_200k_tokens": False,
        "model": {"id": "claude-sonnet-4-5", "display_name": "Opus 4.5"},
    }
    if five_hour is not None or seven_day is not None:
        document["rate_limits"] = {}
        if five_hour is not None:
            document["rate_limits"]["five_hour"] = five_hour
        if seven_day is not None:
            document["rate_limits"]["seven_day"] = seven_day
    document.update(extra)
    return document


def _live_window(used_percentage: object, resets_in_secs: int = 3600) -> dict:
    """Documented status-line window shape: used_percentage plus reset epoch."""
    return {
        "used_percentage": used_percentage,
        "resets_at": int(time.time()) + resets_in_secs,
    }


class _Stdio:
    """Patch stdin/stdout/stderr with in-memory buffers."""

    def __init__(self, stdin_bytes: bytes) -> None:
        self.stdin = SimpleNamespace(buffer=io.BytesIO(stdin_bytes))
        self.out = io.TextIOWrapper(io.BytesIO())
        self.err = io.TextIOWrapper(io.BytesIO())

    def __enter__(self) -> Self:
        self._patchers = [
            mock.patch("sys.stdin", self.stdin),
            mock.patch("sys.stdout", self.out),
            mock.patch("sys.stderr", self.err),
        ]
        for patcher in self._patchers:
            patcher.start()
        return self

    def __exit__(self, *_args) -> None:
        for patcher in self._patchers:
            patcher.stop()

    @property
    def stdout_bytes(self) -> bytes:
        self.out.flush()
        return self.out.buffer.getvalue()

    @property
    def stderr_text(self) -> str:
        self.err.flush()
        return self.err.buffer.getvalue().decode("utf-8")

    @property
    def stdout_text(self) -> str:
        return self.stdout_bytes.decode("utf-8")


class StatePathPrecedenceTests(unittest.TestCase):
    def _env(self, **overrides: str | None) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "HERDR_PLUGIN_STATE_DIR",
                "MODEL_LANES_STATE_DIR",
                "XDG_STATE_HOME",
                "CLAUDE_CONFIG_DIR",
            )
        }
        env.update({k: v for k, v in overrides.items() if v is not None})
        return env

    def test_herdr_plugin_state_dir_wins(self) -> None:
        with mock.patch.dict(
            os.environ,
            self._env(
                HERDR_PLUGIN_STATE_DIR="/state/a",
                MODEL_LANES_STATE_DIR="/state/b",
                XDG_STATE_HOME="/state/c",
            ),
        ):
            self.assertEqual(
                collector.statusline_cache_path(),
                Path("/state/a/claude-statusline.json"),
            )

    def test_model_lanes_state_dir_then_xdg_then_local(self) -> None:
        with mock.patch.dict(
            os.environ,
            self._env(MODEL_LANES_STATE_DIR="/state/b", XDG_STATE_HOME="/state/c"),
        ):
            self.assertEqual(
                collector.statusline_cache_path(),
                Path("/state/b/claude-statusline.json"),
            )
        with mock.patch.dict(os.environ, self._env(XDG_STATE_HOME="/state/c")):
            self.assertEqual(
                collector.statusline_cache_path(),
                Path(
                    "/state/c/herdr/plugins/terry.herdr-model-lanes/claude-statusline.json"
                ),
            )
        with mock.patch.dict(os.environ, self._env()):
            self.assertEqual(
                collector.statusline_cache_path(),
                Path(
                    os.path.join(
                        os.path.expanduser("~"),
                        ".local/state/herdr/plugins/terry.herdr-model-lanes",
                        "claude-statusline.json",
                    )
                ),
            )


class CollectorMainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)
        self.cache = self.state / "claude-statusline.json"
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("HERDR_PLUGIN_STATE_DIR", "CLAUDE_CONFIG_DIR")
        }
        env["HERDR_PLUGIN_STATE_DIR"] = str(self.state)
        self._env = env
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, stdin_bytes: bytes, argv: list[str] | None = None) -> tuple:
        with _Stdio(stdin_bytes) as stdio:
            rc = collector.main(argv if argv is not None else [])
            output = stdio.stdout_text
            errors = stdio.stderr_text
        return rc, output, errors

    def test_persists_normalized_windows_atomically_and_privately(self) -> None:
        rc, output, _ = self._run(
            json.dumps(
                _payload(
                    five_hour=_live_window(42.5),
                    seven_day=_live_window(80, resets_in_secs=86400),
                )
            ).encode()
        )

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertTrue(self.cache.exists())
        mode = stat.S_IMODE(self.cache.stat().st_mode)
        self.assertEqual(mode, 0o600)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(set(cached), {"captured_at", "five_hour", "seven_day"})
        for window in (cached["five_hour"], cached["seven_day"]):
            self.assertEqual(set(window), {"utilization", "resets_at"})
        self.assertEqual(cached["five_hour"]["utilization"], 42.5)
        self.assertEqual(cached["seven_day"]["utilization"], 80)
        leftovers = [p.name for p in self.state.iterdir() if p.name != self.cache.name]
        self.assertEqual(leftovers, [])

    def test_save_cache_stores_used_utilization_after_rendering(self) -> None:
        # Rendering never touches the quota windows; saving is what persists them.
        now = 1788950000
        five_hour = {"utilization": 42.5, "resets_at": now + 3600}
        seven_day = {"utilization": 80, "resets_at": now + 86400}

        collector.render_status_line({})
        collector.save_cache(self.cache, now, five_hour, seven_day)

        self.assertEqual(
            json.loads(self.cache.read_text()),
            {
                "captured_at": now,
                "five_hour": {"utilization": 42.5, "resets_at": now + 3600},
                "seven_day": {"utilization": 80, "resets_at": now + 86400},
            },
        )

    def test_never_persists_sensitive_input_fields(self) -> None:
        rc, _, _ = self._run(
            json.dumps(
                _payload(five_hour=_live_window(10), seven_day=_live_window(20))
            ).encode()
        )
        self.assertEqual(rc, 0)
        raw = self.cache.read_text()
        for secret in (
            "0193-secret-session",
            "secret-project",
            "secret.jsonl",
            "Opus 4.5",
            "claude-sonnet-4-5",
            "total_cost_usd",
        ):
            self.assertNotIn(secret, raw)

    def test_oversize_input_is_refused_without_persistence(self) -> None:
        rc, _, errors = self._run(b"x" * (collector.MAX_INPUT_BYTES + 1))

        self.assertEqual(rc, 1)
        self.assertIn("1 MiB", errors)
        self.assertNotIn("Traceback", errors)
        self.assertFalse(self.cache.exists())

    def test_malformed_json_fails_safely(self) -> None:
        rc, _, errors = self._run(b"{not json")

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", errors)
        self.assertFalse(self.cache.exists())

    def test_absent_rate_limits_renders_model_and_keeps_prior_cache(self) -> None:
        rc, _, _ = self._run(
            json.dumps(
                _payload(five_hour=_live_window(10), seven_day=_live_window(20))
            ).encode()
        )
        self.assertEqual(rc, 0)
        before = self.cache.read_text()

        rc, output, _ = self._run(json.dumps(_payload()).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertEqual(self.cache.read_text(), before)

    def test_no_valid_live_window_never_overwrites_prior_cache(self) -> None:
        # An invalid window renders nothing; there is no "n/a" placeholder.
        rc, _, _ = self._run(
            json.dumps(
                _payload(five_hour=_live_window(10), seven_day=_live_window(20))
            ).encode()
        )
        before = json.loads(self.cache.read_text())

        cases = [
            {"used_percentage": 42, "resets_at": int(time.time()) - 10},
            {"used_percentage": 150, "resets_at": int(time.time()) + 3600},
            {"used_percentage": "42", "resets_at": int(time.time()) + 3600},
            {"used_percentage": 42, "resets_at": "tomorrow"},
            {"used_percentage": float("nan"), "resets_at": int(time.time()) + 3600},
            {"used_percentage": float("inf"), "resets_at": int(time.time()) + 3600},
            {"used_percentage": 42, "resets_at": float("nan")},
            {"used_percentage": 42, "resets_at": float("inf")},
            {"used_percentage": 42, "resets_at": 10**30},
        ]
        for bad in cases:
            with self.subTest(window=bad):
                rc, output, _ = self._run(
                    json.dumps(_payload(five_hour=bad, seven_day=bad)).encode()
                )
                self.assertEqual(rc, 0)
                self.assertEqual(output.strip(), "Opus 4.5")
                self.assertEqual(json.loads(self.cache.read_text()), before)

    def test_invalid_five_hour_alone_keeps_valid_seven_day(self) -> None:
        rc, _, _ = self._run(
            json.dumps(
                _payload(five_hour={"used_percentage": 999}, seven_day=_live_window(30))
            ).encode()
        )
        self.assertEqual(rc, 0)
        cached = json.loads(self.cache.read_text())
        self.assertIsNone(cached["five_hour"])
        self.assertEqual(cached["seven_day"]["utilization"], 30)

    def test_downstream_receives_stdin_bytes_without_shell(self) -> None:
        stdin_bytes = json.dumps(
            _payload(five_hour=_live_window(1), seven_day=_live_window(2))
        ).encode()
        argv = [
            "--",
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])",
        ]
        with mock.patch(
            "claude_statusline.subprocess.run", wraps=collector.subprocess.run
        ) as run:
            rc, output, _ = self._run(stdin_bytes, argv)

        self.assertEqual(rc, 0)
        self.assertEqual(output.encode("utf-8")[::-1], stdin_bytes)
        self.assertEqual(
            run.call_args.args[0],
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])",
            ],
        )
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_successful_downstream_still_writes_cache(self) -> None:
        stdin_bytes = json.dumps(
            _payload(five_hour=_live_window(11), seven_day=_live_window(22))
        ).encode()
        argv = [
            "--",
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])",
        ]
        rc, output, _ = self._run(stdin_bytes, argv)

        self.assertEqual(rc, 0)
        self.assertEqual(output.encode("utf-8")[::-1], stdin_bytes)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(cached["five_hour"]["utilization"], 11)
        self.assertEqual(cached["seven_day"]["utilization"], 22)

    def test_five_hour_only_event_preserves_prior_cache(self) -> None:
        rc, _, _ = self._run(
            json.dumps(
                _payload(five_hour=_live_window(10), seven_day=_live_window(20))
            ).encode()
        )
        self.assertEqual(rc, 0)
        before = self.cache.read_text()

        rc, output, _ = self._run(
            json.dumps(_payload(five_hour=_live_window(55))).encode()
        )

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertEqual(self.cache.read_text(), before)

    def test_cache_write_failure_warns_but_still_renders(self) -> None:
        payload = json.dumps(
            _payload(five_hour=_live_window(10), seven_day=_live_window(20))
        ).encode()
        with mock.patch(
            "claude_statusline.save_cache",
            side_effect=OSError("disk failure at /secret/state/path"),
        ):
            rc, output, errors = self._run(payload)

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertEqual(
            errors.strip(), "claude statusline warning: cannot persist cache"
        )
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("/secret/state/path", errors)
        self.assertFalse(self.cache.exists())

    def test_cache_write_failure_still_forwards_byte_exact_stdin(self) -> None:
        stdin_bytes = json.dumps(
            _payload(five_hour=_live_window(1), seven_day=_live_window(2))
        ).encode()
        argv = [
            "--",
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])",
        ]
        with mock.patch(
            "claude_statusline.save_cache",
            side_effect=OSError("disk failure at /secret/state/path"),
        ):
            rc, output, errors = self._run(stdin_bytes, argv)

        self.assertEqual(rc, 0)
        self.assertEqual(output.encode("utf-8")[::-1], stdin_bytes)
        self.assertEqual(
            errors.strip(), "claude statusline warning: cannot persist cache"
        )
        self.assertFalse(self.cache.exists())

    def _transcript(self, age_secs: int) -> str:
        transcript = self.state / "session.jsonl"
        transcript.write_text("{}\n")
        stamp = time.time() - age_secs
        os.utime(transcript, (stamp, stamp))
        return str(transcript)

    def test_idle_session_renders_but_never_overwrites_the_cache(self) -> None:
        active = _payload(
            five_hour=_live_window(45),
            seven_day=_live_window(30),
            transcript_path=self._transcript(age_secs=5),
        )
        rc, _, _ = self._run(json.dumps(active).encode())
        self.assertEqual(rc, 0)
        before = self.cache.read_text()

        idle = _payload(
            five_hour=_live_window(10),
            seven_day=_live_window(20),
            transcript_path=self._transcript(
                age_secs=collector.ACTIVE_TRANSCRIPT_SECS + 30
            ),
        )
        rc, output, errors = self._run(json.dumps(idle).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertEqual(errors, "")
        self.assertEqual(self.cache.read_text(), before)

    def test_recently_written_transcript_still_writes_the_cache(self) -> None:
        payload = _payload(
            five_hour=_live_window(45),
            seven_day=_live_window(30),
            transcript_path=self._transcript(
                age_secs=collector.ACTIVE_TRANSCRIPT_SECS - 20
            ),
        )
        rc, _, _ = self._run(json.dumps(payload).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(self.cache.read_text())["seven_day"]["utilization"], 30
        )

    def test_unprompted_session_is_current_only_for_its_first_minute(self) -> None:
        now = int(time.time())
        missing = str(self.state / "not-yet-written.jsonl")
        limit_ms = collector.ACTIVE_TRANSCRIPT_SECS * 1000
        cases = {
            limit_ms: True,
            limit_ms + 1: False,
            None: True,
            "9000": True,
            float("nan"): True,
        }
        for running_ms, expected in cases.items():
            with self.subTest(running_ms=running_ms):
                document = {
                    "transcript_path": missing,
                    "cost": {"total_duration_ms": running_ms},
                }
                self.assertIs(collector.windows_are_current(document, now), expected)
        self.assertTrue(
            collector.windows_are_current({"transcript_path": missing}, now)
        )

        idle = _payload(
            five_hour=_live_window(10),
            seven_day=_live_window(20),
            transcript_path=missing,
            cost={"total_duration_ms": limit_ms * 30},
        )
        rc, output, _ = self._run(json.dumps(idle).encode())
        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertFalse(self.cache.exists())

    def test_unusable_transcript_path_counts_as_current(self) -> None:
        now = int(time.time())
        for transcript in (None, "", 7, "/nonexistent/session.jsonl", "bad\0path"):
            with self.subTest(transcript=transcript):
                self.assertTrue(
                    collector.windows_are_current({"transcript_path": transcript}, now)
                )
        self.assertTrue(collector.windows_are_current([], now))

    def test_live_quota_windows_are_never_rendered(self) -> None:
        payload = _payload(five_hour=_live_window(10), seven_day=_live_window(20))
        rc, output, _ = self._run(json.dumps(payload).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Opus 4.5")
        self.assertNotIn("%", output)
        self.assertTrue(self.cache.exists())

    def test_narrow_columns_do_not_shed_segments(self) -> None:
        payload = _payload(
            effort={"level": "max"},
            context_window={"total_input_tokens": 250_000},
        )
        document = json.dumps(payload).encode()
        rc, full, _ = self._run(document)
        with mock.patch.dict(os.environ, {"COLUMNS": "12"}):
            rc_narrow, narrow, _ = self._run(document)
        with mock.patch.dict(os.environ, {"COLUMNS": "400"}):
            rc_wide, wide, _ = self._run(document)

        self.assertEqual((rc, rc_narrow, rc_wide), (0, 0, 0))
        self.assertEqual(full, "Opus 4.5 max | ctx 250K\n")
        self.assertEqual(narrow, full)
        self.assertEqual(wide, full)

    def test_arguments_before_separator_are_a_usage_error(self) -> None:
        rc, _, errors = self._run(b"{}", ["--explain"])

        self.assertEqual(rc, 2)
        self.assertIn("usage:", errors)
        self.assertNotIn("Traceback", errors)

    def test_downstream_failure_falls_back_to_rendering(self) -> None:
        rc, output, _ = self._run(
            b"{}",
            ["--", sys.executable, "-c", "import sys; sys.exit(3)"],
        )

        self.assertEqual(rc, 0)
        self.assertEqual(output.strip(), "Claude")

    def test_downstream_timeout_falls_back_to_rendering(self) -> None:
        rc, output, _ = self._run(
            b"{}",
            ["--", sys.executable, "-c", "import time; time.sleep(30)"],
        )
        self.assertEqual(rc, 0)
        self.assertIn("Claude", output)
        self.assertLessEqual(collector.DOWNSTREAM_TIMEOUT_SECS, 10)


if __name__ == "__main__":
    unittest.main()


class RenderSegmentsTests(unittest.TestCase):
    """Model, effort, context depth and the account label."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)
        patcher = mock.patch.dict(
            os.environ, {"HERDR_PLUGIN_STATE_DIR": str(self.state)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _document(self, **extra: object) -> dict:
        document = {
            "model": {"display_name": "Fable 5.2"},
            "effort": {"level": "xhigh"},
            "context_window": {
                "total_input_tokens": 143_200,
                "total_output_tokens": 900,
            },
        }
        document.update(extra)
        return document

    def _render(self, document: object, **kwargs: object) -> str:
        kwargs.setdefault("color", False)
        return collector.render_status_line(document, **kwargs)

    def test_full_line_for_a_numbered_account_profile(self) -> None:
        config_dir = os.path.join(os.path.expanduser("~"), ".claude-account6")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config_dir}):
            line = self._render(self._document())
        self.assertEqual(line, "Fable 5.2 xhigh | ctx 143K | a6")
        self.assertTrue(line.isascii())

    def test_absent_or_invalid_context_and_effort_are_omitted(self) -> None:
        expected = "Fable 5.2"
        documents = [
            {"model": {"display_name": "Fable 5.2"}},
            self._document(effort=None, context_window=None),
            self._document(effort={"level": "x high; rm"}, context_window={}),
            self._document(
                effort={"level": 3}, context_window={"total_input_tokens": 0}
            ),
            self._document(
                effort="max", context_window={"total_input_tokens": float("nan")}
            ),
            self._document(effort={}, context_window={"total_input_tokens": "143200"}),
            self._document(
                effort={"level": ""}, context_window={"total_input_tokens": True}
            ),
        ]
        for document in documents:
            with self.subTest(document=document):
                self.assertEqual(self._render(document), expected)

    def test_context_depth_formats_thousands_and_millions(self) -> None:
        cases = {
            400: "ctx 0K",
            1_499: "ctx 1K",
            199_600: "ctx 200K",
            1_240_000: "ctx 1.2M",
        }
        for tokens, expected in cases.items():
            with self.subTest(tokens=tokens):
                line = self._render(
                    self._document(context_window={"total_input_tokens": tokens})
                )
                self.assertEqual(line, f"Fable 5.2 xhigh | {expected}")

    def test_readings_near_a_limit_are_coloured(self) -> None:
        warn, high, reset = (
            collector.ANSI_WARN,
            collector.ANSI_HIGH,
            collector.ANSI_RESET,
        )
        line = self._render(
            self._document(
                effort={"level": "max"}, context_window={"total_input_tokens": 150_000}
            ),
            color=True,
        )
        self.assertEqual(line, f"Fable 5.2 {warn}max{reset} | {warn}ctx 150K{reset}")
        deep = self._render(
            self._document(context_window={"total_input_tokens": 200_000}), color=True
        )
        self.assertIn(f"{high}ctx 200K{reset}", deep)

    def test_context_colour_boundaries_are_absolute_token_counts(self) -> None:
        warn, high, reset = (
            collector.ANSI_WARN,
            collector.ANSI_HIGH,
            collector.ANSI_RESET,
        )
        for tokens, expected in (
            (149_400, "ctx 149K"),
            (150_000, f"{warn}ctx 150K{reset}"),
            (199_400, f"{warn}ctx 199K{reset}"),
            (200_000, f"{high}ctx 200K{reset}"),
        ):
            with self.subTest(tokens=tokens):
                line = self._render(
                    self._document(context_window={"total_input_tokens": tokens}),
                    color=True,
                )
                self.assertEqual(line, f"Fable 5.2 xhigh | {expected}")

    def test_plain_effort_is_not_coloured(self) -> None:
        line = self._render(self._document(), color=True)
        self.assertEqual(line, "Fable 5.2 xhigh | ctx 143K")

    def test_calm_readings_carry_no_escape_codes_even_with_colour_on(self) -> None:
        self.assertNotIn("\033", self._render(self._document(), color=True))

    def test_no_color_environment_variable_disables_colour(self) -> None:
        document = self._document(context_window={"total_input_tokens": 250_000})
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            plain = self._render(document, color=None)
        environment = {
            key: value for key, value in os.environ.items() if key != "NO_COLOR"
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            coloured = self._render(document, color=None)
        self.assertNotIn("\033", plain)
        self.assertIn(f"{collector.ANSI_HIGH}ctx 250K", coloured)

    def test_narrow_terminal_width_keeps_every_segment(self) -> None:
        config_dir = os.path.join(os.path.expanduser("~"), ".claude-account6")
        expected = "Fable 5.2 xhigh | ctx 143K | a6"
        for raw in ("", "0", "12", "wide", "99999"):
            with (
                self.subTest(columns=raw),
                mock.patch.dict(
                    os.environ, {"CLAUDE_CONFIG_DIR": config_dir, "COLUMNS": raw}
                ),
            ):
                self.assertEqual(self._render(self._document()), expected)

    def test_account_label_only_for_a_non_default_profile(self) -> None:
        home = os.path.expanduser("~")
        cases = {
            "": None,
            os.path.join(home, ".claude"): None,
            os.path.join(home, ".claude-account2"): "a2",
            os.path.join(home, ".claude-account12"): "a12",
            os.path.join(home, ".claude-work"): "work",
            "/opt/My Profile!": "MyProfile",
            "/srv/a-very-long-profile-directory-name": "a-very-long-",
        }
        for config_dir, expected in cases.items():
            with self.subTest(config_dir=config_dir):
                self.assertEqual(collector._account_label(config_dir), expected)

    def test_main_prints_context_and_effort_and_hides_quota(self) -> None:
        payload = _payload(
            five_hour=_live_window(10),
            seven_day=_live_window(20),
            effort={"level": "high"},
            context_window={
                "total_input_tokens": 61_000,
                "context_window_size": 1_000_000,
            },
        )
        with _Stdio(json.dumps(payload).encode()) as stdio:
            rc = collector.main([])
            output = stdio.stdout_text
        self.assertEqual(rc, 0)
        self.assertEqual(output, "Opus 4.5 high | ctx 61K\n")
        cache = json.loads((self.state / "claude-statusline.json").read_text())
        self.assertEqual(sorted(cache), ["captured_at", "five_hour", "seven_day"])


class ProfileScopedCacheTests(unittest.TestCase):
    """A non-default CLAUDE_CONFIG_DIR must not collide with ~/.claude."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)

    def _env(self, **overrides: str | None) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "HERDR_PLUGIN_STATE_DIR",
                "MODEL_LANES_STATE_DIR",
                "XDG_STATE_HOME",
                "CLAUDE_CONFIG_DIR",
            )
        }
        env.update({k: v for k, v in overrides.items() if v is not None})
        return env

    def _run(self, stdin_bytes: bytes) -> tuple:
        with _Stdio(stdin_bytes) as stdio:
            rc = collector.main([])
            output = stdio.stdout_text
            errors = stdio.stderr_text
        return rc, output, errors

    def test_unset_or_default_config_dir_uses_root_state(self) -> None:
        for config_dir in (None, "~/.claude"):
            with (
                self.subTest(claude_config_dir=config_dir),
                mock.patch.dict(
                    os.environ,
                    self._env(
                        HERDR_PLUGIN_STATE_DIR=str(self.state),
                        CLAUDE_CONFIG_DIR=config_dir,
                    ),
                ),
            ):
                self.assertEqual(
                    collector.statusline_cache_path(),
                    self.state / "claude-statusline.json",
                )

    def test_non_default_profile_keys_into_profiles_subdir(self) -> None:
        with mock.patch.dict(
            os.environ,
            self._env(
                HERDR_PLUGIN_STATE_DIR=str(self.state),
                CLAUDE_CONFIG_DIR="~/.claude-account3",
            ),
        ):
            expected = (
                self.state / "profiles" / ".claude-account3" / "claude-statusline.json"
            )
            self.assertEqual(collector.statusline_cache_path(), expected)
            self.assertEqual(
                collector.root_statusline_cache_path(),
                self.state / "claude-statusline.json",
            )

    def test_non_home_config_dir_keys_by_sanitized_basename_and_digest(self) -> None:
        raw = "/opt/claude/team profile"
        digest = hashlib.sha256(os.path.normpath(raw).encode("utf-8")).hexdigest()[:12]
        expected = (
            self.state
            / "profiles"
            / f"team_profile-{digest}"
            / "claude-statusline.json"
        )
        with mock.patch.dict(
            os.environ, self._env(HERDR_PLUGIN_STATE_DIR=str(self.state))
        ):
            self.assertEqual(collector.statusline_cache_path(config_dir=raw), expected)

    def test_already_scoped_state_dir_does_not_double_nest(self) -> None:
        for leaf in ("profiles/.claude-account3", "profile-abc"):
            with self.subTest(leaf=leaf):
                scoped = str(self.state / leaf)
                with mock.patch.dict(
                    os.environ,
                    self._env(
                        HERDR_PLUGIN_STATE_DIR=scoped,
                        CLAUDE_CONFIG_DIR="~/.claude-account3",
                    ),
                ):
                    self.assertEqual(
                        collector.statusline_cache_path(),
                        Path(scoped) / "claude-statusline.json",
                    )

    def test_main_writes_profile_cache_and_root_cache(self) -> None:
        env = self._env(
            HERDR_PLUGIN_STATE_DIR=str(self.state),
            CLAUDE_CONFIG_DIR="~/.claude-account3",
        )
        payload = json.dumps(
            _payload(five_hour=_live_window(10), seven_day=_live_window(20))
        ).encode()
        with mock.patch.dict(os.environ, env):
            rc, _output, errors = self._run(payload)

        self.assertEqual(rc, 0)
        self.assertNotIn("warning", errors)
        profile_cache = (
            self.state / "profiles" / ".claude-account3" / "claude-statusline.json"
        )
        root_cache = self.state / "claude-statusline.json"
        for path in (profile_cache, root_cache):
            self.assertTrue(path.exists(), path)
            cached = json.loads(path.read_text())
            self.assertEqual(cached["five_hour"]["utilization"], 10)
            self.assertEqual(cached["seven_day"]["utilization"], 20)
        self.assertEqual(stat.S_IMODE(profile_cache.stat().st_mode), 0o600)
