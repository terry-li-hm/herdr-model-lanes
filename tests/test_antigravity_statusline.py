"""Tests for the Antigravity CLI local status-line renderer."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest import mock

import antigravity_statusline as collector

SYNTHETIC_SESSION = "agy-secret-session"
SYNTHETIC_TRANSCRIPT = "/home/user/.antigravity/secret.jsonl"


def setUpModule() -> None:
    """Isolate the suite from the launching session's width and colour.

    The suite reads a temporary HOME so an operator's own cache and launcher
    never leak into these expectations.
    """
    home = tempfile.TemporaryDirectory(prefix="herdr-legacy-home-")
    unittest.addModuleCleanup(home.cleanup)
    home_patch = mock.patch.dict(os.environ, {"HOME": home.name})
    home_patch.start()
    unittest.addModuleCleanup(home_patch.stop)
    patcher = mock.patch.dict(os.environ, {"NO_COLOR": "1"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    os.environ.pop("COLUMNS", None)


def _bucket(remaining_fraction: float, **extra: object) -> dict:
    """Documented bucket shape: remaining fraction plus one reset source."""
    return {
        "remaining_fraction": remaining_fraction,
        "reset_in_seconds": 17_640,
        **extra,
    }


def _payload(quota: object | None = None, **extra: object) -> dict:
    document = {
        "session_id": SYNTHETIC_SESSION,
        "transcript_path": SYNTHETIC_TRANSCRIPT,
        "cwd": "/home/user/secret-project",
        "agent_state": "working",
        "model": {"id": "gemini-4-neon", "display_name": "Gemini 4 Neon (XHigh)"},
        "terminal_width": 120,
        "context_window": {"current_usage": {"input_tokens": 61_000}},
        "task_count": 1,
    }
    if quota is not None:
        document["quota"] = quota
    document.update(extra)
    return document


def _live_quota() -> dict:
    """Four live buckets; none of them may reach the rendered line."""
    return {
        "gemini-5h": _bucket(0.99),
        "gemini-weekly": _bucket(0.86, reset_in_seconds=514_800),
        "3p-5h": _bucket(0.55),
        "3p-weekly": _bucket(0.78, reset_in_seconds=514_800),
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
    def stdout_text(self) -> str:
        self.out.flush()
        return self.out.buffer.getvalue().decode("utf-8")

    @property
    def stderr_text(self) -> str:
        self.err.flush()
        return self.err.buffer.getvalue().decode("utf-8")


class CollectorMainTests(unittest.TestCase):
    NOW = 1_795_341_005

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)
        self.cache = self.state / "antigravity-quota.json"
        patcher = mock.patch.dict(
            os.environ, {"HERDR_PLUGIN_STATE_DIR": str(self.state)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MODEL_LANES_RENDER_CACHE", None)

    def _seed_quota_cache(self) -> bytes:
        """A prior quota cache that a render must leave byte for byte."""
        prior = {"gemini": {"used_percent": 44, "remaining_percent": 56}}
        content = (json.dumps(prior, indent=2) + "\n").encode()
        self.cache.write_bytes(content)
        return content

    def _run(self, stdin_bytes: bytes, argv: list[str] | None = None) -> tuple:
        with _Stdio(stdin_bytes) as stdio:
            rc = collector.main(argv if argv is not None else [])
            output = stdio.stdout_text
            errors = stdio.stderr_text
        return rc, output, errors

    def test_working_session_renders_full_line_without_writing_files(self) -> None:
        payload = _payload(_live_quota(), subagents=[{"status": "running"}])
        rc, output, errors = self._run(json.dumps(payload).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(errors, "")
        self.assertEqual(output, "Neon 4 xhigh | ctx 61K | 1t 1sub\n")
        self.assertEqual(list(self.state.iterdir()), [])

    def test_quota_in_stdin_is_never_rendered(self) -> None:
        payload = _payload(_live_quota())
        rc, output, errors = self._run(json.dumps(payload).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(errors, "")
        self.assertEqual(output, "Neon 4 xhigh | ctx 61K | 1t\n")
        self.assertNotIn("%", output)

    def test_quota_in_stdin_keeps_prior_cache_byte_for_byte(self) -> None:
        before = self._seed_quota_cache()
        rc, output, errors = self._run(json.dumps(_payload(_live_quota())).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(errors, "")
        self.assertEqual(output, "Neon 4 xhigh | ctx 61K | 1t\n")
        self.assertEqual(self.cache.read_bytes(), before)

    def test_oversize_input_is_refused_without_persistence(self) -> None:
        rc, _, errors = self._run(b"x" * (collector.MAX_INPUT_BYTES + 1))

        self.assertEqual(rc, 1)
        self.assertIn("1 MiB", errors)
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("x" * 64, errors)
        self.assertFalse(self.cache.exists())

    def test_malformed_json_fails_safely(self) -> None:
        rc, _, errors = self._run(b"{not json")

        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("not json", errors)
        self.assertFalse(self.cache.exists())

    def test_non_object_payload_fails_safely(self) -> None:
        rc, _, errors = self._run(b"[1, 2]")

        self.assertEqual(rc, 1)
        self.assertIn("not an object", errors)
        self.assertFalse(self.cache.exists())

    def test_absent_quota_renders_session_state_and_keeps_prior_cache(self) -> None:
        before = self._seed_quota_cache()

        rc, output, _ = self._run(json.dumps(_payload()).encode())

        self.assertEqual(rc, 0)
        self.assertEqual(output, "Neon 4 xhigh | ctx 61K | 1t\n")
        self.assertEqual(self.cache.read_bytes(), before)

    def test_malformed_quota_buckets_change_nothing_and_never_write(self) -> None:
        before = self._seed_quota_cache()
        cases = [
            {"remaining_fraction": 1.5, "reset_in_seconds": 900},
            {"remaining_fraction": 0.5, "reset_in_seconds": -9_000},
            {"remaining_fraction": "0.5", "reset_in_seconds": 900},
            {"remaining_fraction": True, "reset_in_seconds": 900},
            {"remaining_fraction": float("nan"), "reset_in_seconds": 900},
            {"remaining_fraction": 0.5, "reset_time": "tomorrow"},
            {"remaining_fraction": 0.5, "reset_in_seconds": float("inf")},
            "not-a-bucket",
            None,
            "nope",
            [],
        ]
        for bad in cases:
            with self.subTest(quota=bad):
                rc, output, errors = self._run(
                    json.dumps(
                        _payload({"gemini-5h": bad, "gemini-weekly": bad})
                    ).encode()
                )
                self.assertEqual(rc, 0)
                self.assertEqual(errors, "")
                self.assertEqual(output, "Neon 4 xhigh | ctx 61K | 1t\n")
                self.assertEqual(self.cache.read_bytes(), before)

    def test_downstream_receives_stdin_bytes_without_shell(self) -> None:
        stdin_bytes = json.dumps(_payload(_live_quota()), indent=2).encode() + b"\n"
        argv = [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])",
        ]
        for cache_exists in (False, True):
            with self.subTest(cache_exists=cache_exists):
                before = self._seed_quota_cache() if cache_exists else None
                with mock.patch(
                    "antigravity_statusline.subprocess.run",
                    wraps=collector.subprocess.run,
                ) as run:
                    rc, output, errors = self._run(stdin_bytes, ["--", *argv])

                self.assertEqual(rc, 0)
                self.assertEqual(errors, "")
                self.assertEqual(output.encode("utf-8")[::-1], stdin_bytes)
                self.assertEqual(run.call_args.args[0], argv)
                self.assertFalse(run.call_args.kwargs.get("shell", False))
                if cache_exists:
                    self.assertEqual(self.cache.read_bytes(), before)
                else:
                    self.assertFalse(self.cache.exists())

    def test_downstream_failure_falls_back_to_rendering(self) -> None:
        argv = ["--", sys.executable, "-c", "import sys; sys.exit(3)"]
        rc, output, _ = self._run(json.dumps(_payload(_live_quota())).encode(), argv)

        self.assertEqual(rc, 0)
        self.assertIn("Neon 4 xhigh", output)

    def test_downstream_timeout_falls_back_to_rendering(self) -> None:
        argv = [
            "--",
            sys.executable,
            "-c",
            "import sys, time; time.sleep(2); sys.stdout.write('late')",
        ]
        rc, output, _ = self._run(json.dumps(_payload(_live_quota())).encode(), argv)

        self.assertEqual(rc, 0)
        self.assertIn("Neon 4 xhigh", output)
        self.assertNotIn("late", output)

    def test_narrow_terminal_width_does_not_shed_segments(self) -> None:
        outputs = []
        for width in (None, 12, 400, "wide"):
            with self.subTest(terminal_width=width):
                payload = _payload(_live_quota(), terminal_width=width)
                if width is None:
                    payload.pop("terminal_width")
                rc, output, errors = self._run(json.dumps(payload).encode())
                self.assertEqual(rc, 0)
                self.assertEqual(errors, "")
                outputs.append(output)
        self.assertEqual(outputs[0], "Neon 4 xhigh | ctx 61K | 1t\n")
        self.assertEqual(set(outputs), {outputs[0]})

    def test_arguments_before_separator_are_a_usage_error(self) -> None:
        rc, _, errors = self._run(b"{}", ["stray", "--"])

        self.assertEqual(rc, 2)
        self.assertIn("usage:", errors)
        self.assertFalse(self.cache.exists())


class RenderSegmentsTests(unittest.TestCase):
    """Model, effort, context depth and activity counts."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"NO_COLOR": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("COLUMNS", None)

    def _document(self, **extra: object) -> dict:
        document = {
            "model": {"id": "gemini-4-neon", "display_name": "Gemini 4 Neon (XHigh)"},
            "context_window": {
                "current_usage": {
                    "input_tokens": 118_000,
                    "cache_creation_input_tokens": 4_300,
                    "cache_read_input_tokens": 20_900,
                },
                "total_input_tokens": 40_000,
            },
            "task_count": 2,
            "subagents": [
                {"status": "running"},
                {"status": "done"},
                {"status": "running"},
            ],
        }
        document.update(extra)
        return document

    def _bare(self, **extra: object) -> dict:
        """The session document with context and activity stripped."""
        document = self._document(context_window=None, task_count=0, subagents=[])
        document.update(extra)
        return document

    def _render(self, document: object | None = None, **kwargs: object) -> str:
        kwargs.setdefault("color", False)
        return collector.render_status_line(
            self._document() if document is None else document, **kwargs
        )

    def test_full_line(self) -> None:
        line = self._render()

        self.assertEqual(line, "Neon 4 xhigh | ctx 143K | 2t 2sub")
        self.assertTrue(line.isascii())

    def test_shortens_common_model_labels(self) -> None:
        cases = {
            "Gemini 4 Neon (XHigh)": "Neon 4 xhigh",
            "Gemini 4 Hydrogen (High)": "Hydro 4 high",
            "Gemini 4 Carbon (High)": "Carbon 4 high",
            "Gemini 4 Argon (Medium)": "Argon 4 medium",
            "Gemini 3.8 Flash (High)": "Flash 3.8 high",
            "Orchestrator (Neon)": "Orch Neon",
            "Orchestrator (Carbon)": "Orch Carbon",
            "Orchestrator (Argon)": "Orch Argon",
            "Claude Opus 5.5 (High)": "Opus 5.5 high",
            "Claude Sonnet 5.5 (High)": "Sonnet 5.5 high",
            "GPT-5 Pro (High)": "GPT-5 Pro high",
            "Gemini 4 Neon": "Neon 4",
        }
        for display, expected in cases.items():
            with self.subTest(display=display):
                self.assertEqual(
                    self._render(self._bare(model={"display_name": display})), expected
                )

    def test_model_effort_sources_and_fallbacks(self) -> None:
        cases = [
            (
                {"display_name": "Gemini 4 Neon (XHigh)", "effort": "high"},
                "Neon 4 high",
            ),
            (
                {"display_name": "Gemini 4 Neon (XHigh)", "effort": "x high; rm"},
                "Neon 4 xhigh",
            ),
            ({"display_name": "Gemini 4 Neon (XHigh)", "effort": 3}, "Neon 4 xhigh"),
            ({"id": "gemini-4-neon"}, "gemini-4-neon"),
            ({"display_name": "", "id": "gemini-4-carbon"}, "gemini-4-carbon"),
            ({}, "Gemini"),
            ("Opus 4.5", "Gemini"),
        ]
        for model, expected in cases:
            with self.subTest(model=model):
                self.assertEqual(self._render(self._bare(model=model)), expected)

    def test_calm_readings_carry_no_escape_codes_even_with_colour_on(self) -> None:
        document = self._document(model={"display_name": "Gemini 4 Argon (Medium)"})
        self.assertEqual(
            self._render(document, color=True), "Argon 4 medium | ctx 143K | 2t 2sub"
        )

    def test_no_color_environment_variable_disables_colour(self) -> None:
        document = self._document(
            context_window={"current_usage": {"input_tokens": 360_000}}
        )
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            plain = self._render(document, color=None)
        environment = {
            key: value for key, value in os.environ.items() if key != "NO_COLOR"
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            coloured = self._render(document, color=None)
        self.assertNotIn("\033", plain)
        self.assertIn(f"{collector.ANSI_WARN}ctx 360K", coloured)

    def test_costly_effort_is_flagged_yellow(self) -> None:
        warn, reset = collector.ANSI_WARN, collector.ANSI_RESET
        self.assertEqual(collector.COSTLY_EFFORT_LEVELS, frozenset({"xhigh", "max"}))
        for effort in sorted(collector.COSTLY_EFFORT_LEVELS):
            with self.subTest(effort=effort):
                line = self._render(
                    self._bare(
                        model={"display_name": "Gemini 4 Argon", "effort": effort}
                    ),
                    color=True,
                )
                self.assertEqual(line, f"Argon 4 {warn}{effort}{reset}")
        plain = self._render(
            self._bare(model={"display_name": "Gemini 4 Argon (High)"}), color=True
        )
        self.assertEqual(plain, "Argon 4 high")

    def test_context_prefers_current_usage_and_falls_back(self) -> None:
        self.assertIn("ctx 143K", self._render())
        line = self._render(
            self._document(context_window={"total_input_tokens": 61_000})
        )
        self.assertIn("ctx 61K", line)
        line = self._render(
            self._document(
                context_window={
                    "current_usage": {
                        "input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                    "total_input_tokens": 61_000,
                }
            )
        )
        self.assertIn("ctx 61K", line)

    def test_invalid_or_absent_context_is_omitted(self) -> None:
        expected = "Neon 4 xhigh | 2t 2sub"
        documents = [
            self._document(context_window=None),
            self._document(context_window={}),
            self._document(context_window={"current_usage": {}}),
            self._document(
                context_window={
                    "current_usage": {
                        "input_tokens": "61k",
                        "cache_read_input_tokens": True,
                    },
                    "total_input_tokens": float("nan"),
                }
            ),
            self._document(context_window={"total_input_tokens": 0}),
            self._document(context_window={"total_input_tokens": "61000"}),
        ]
        for document in documents:
            with self.subTest(document=document):
                self.assertEqual(self._render(document), expected)

    def test_context_depth_formats_thousands_and_millions(self) -> None:
        cases = {
            400: "ctx 0K",
            1_499: "ctx 1K",
            999_499: "ctx 999K",
            999_500: "ctx 1.0M",
            1_240_000: "ctx 1.2M",
        }
        for tokens, expected in cases.items():
            with self.subTest(tokens=tokens):
                line = self._render(
                    self._document(
                        context_window={"current_usage": {"input_tokens": tokens}}
                    )
                )
                self.assertEqual(line, f"Neon 4 xhigh | {expected} | 2t 2sub")

    def test_context_thresholds_follow_the_model_pool(self) -> None:
        warn, high, reset = (
            collector.ANSI_WARN,
            collector.ANSI_HIGH,
            collector.ANSI_RESET,
        )
        gemini = {"id": "gemini-4-neon", "display_name": "Gemini 4 Argon (High)"}
        third_party = {
            "id": "claude-opus-5-5",
            "display_name": "Claude Opus 5.5 (High)",
        }
        cases = [
            (gemini, "Argon 4 high", 349_999, "ctx 350K"),
            (gemini, "Argon 4 high", 350_000, f"{warn}ctx 350K{reset}"),
            (gemini, "Argon 4 high", 399_999, f"{warn}ctx 400K{reset}"),
            (gemini, "Argon 4 high", 400_000, f"{high}ctx 400K{reset}"),
            (third_party, "Opus 5.5 high", 199_999, "ctx 200K"),
            (third_party, "Opus 5.5 high", 200_000, f"{warn}ctx 200K{reset}"),
            (third_party, "Opus 5.5 high", 299_999, f"{warn}ctx 300K{reset}"),
            (third_party, "Opus 5.5 high", 300_000, f"{high}ctx 300K{reset}"),
            (third_party, "Opus 5.5 high", 350_000, f"{high}ctx 350K{reset}"),
        ]
        for model, head, tokens, expected in cases:
            with self.subTest(model=model["id"], tokens=tokens):
                line = self._render(
                    self._bare(
                        model=model,
                        context_window={"current_usage": {"input_tokens": tokens}},
                    ),
                    color=True,
                )
                self.assertEqual(line, f"{head} | {expected}")

    def test_third_party_detection_reads_id_and_display_name(self) -> None:
        for model in (
            {"id": "gpt-5-pro"},
            {"display_name": "GPT-5 Pro"},
            {"display_name": "Claude Opus 5.5"},
        ):
            with self.subTest(model=model):
                line = self._render(
                    self._bare(
                        model=model,
                        context_window={"current_usage": {"input_tokens": 300_000}},
                    ),
                    color=True,
                )
                self.assertIn(f"{collector.ANSI_HIGH}ctx 300K", line)
        gemini = self._render(
            self._bare(
                model={"display_name": "Gemini 4 Argon (High)"},
                context_window={"current_usage": {"input_tokens": 300_000}},
            ),
            color=True,
        )
        self.assertEqual(gemini, "Argon 4 high | ctx 300K")

    def test_task_and_subagent_counts(self) -> None:
        cases = [
            ((3, [{"status": "running"}, {"status": "done"}]), "3t 1sub"),
            ((1, [{"status": "done"}, "running"]), "1t"),
            ((0, []), None),
            ((None, None), None),
            (("2", [{"status": "running"}]), "1sub"),
            ((True, None), None),
        ]
        for (task_count, subagents), expected in cases:
            with self.subTest(task_count=task_count, subagents=subagents):
                line = self._render(
                    self._document(task_count=task_count, subagents=subagents)
                )
                self.assertEqual(
                    line,
                    "Neon 4 xhigh | ctx 143K" + (f" | {expected}" if expected else ""),
                )

    def test_narrow_columns_in_the_environment_do_not_shed_segments(self) -> None:
        expected = "Neon 4 xhigh | ctx 143K | 2t 2sub"
        for raw in ("", "0", "12", "wide", "99999"):
            with (
                self.subTest(columns=raw),
                mock.patch.dict(os.environ, {"COLUMNS": raw}),
            ):
                self.assertEqual(self._render(), expected)


if __name__ == "__main__":
    unittest.main()
