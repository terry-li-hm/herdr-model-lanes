import contextlib
import io
import json
import os
import shutil
import signal
import tempfile
import unittest
from datetime import UTC
from pathlib import Path
from unittest import mock

import herdr_model_lanes as quota

NOW = 1_700_000_000


def window(
    used: int,
    remaining: int,
    reset_delta: int | None,
    window_seconds: int = quota.ROUTE_WINDOW_SECONDS,
) -> quota.QuotaWindow:
    resets_at = None if reset_delta is None else NOW + reset_delta
    return quota.QuotaWindow(used, remaining, resets_at, window_seconds)


CODEX_OK = quota.CodexUsage(window(25, 75, 2 * 86_400), NOW, "pro")
CLAUDE_OK = quota.ClaudeUsage(window(9, 91, 5 * 86_400), None, None, NOW)
GROK_OK = quota.GrokUsage(window(70, 30, 3 * 86_400), NOW)
GLM_OK = quota.GlmUsage(window(50, 50, 2 * 3_600, quota.GLM_WINDOW_SECONDS), NOW)
ANTIGRAVITY_OK = quota.AntigravityUsage(window(10, 90, 6 * 86_400), NOW)
# Gemini window plus a third-party (Claude/GPT) five-hour pool reading.
ANTIGRAVITY_CLAUDE = quota.AntigravityUsage(
    window(10, 90, 6 * 86_400), NOW, window(40, 60, 2 * 3_600, 18_000)
)
KIMI_OK = quota.KimiUsage(window(20, 80, 4 * 86_400), NOW)
CURSOR_OK = quota.CursorUsage(window(40, 60, 12 * 86_400), NOW)


def fake_refresh(usage, error=None, stale=False, calls=None, commands=None):
    def _run(force, cache_path, now, command):
        if calls is not None:
            calls.append(force)
        if commands is not None:
            commands.append(command)
        return usage, stale, error

    return _run


class HermeticUsageTests(unittest.TestCase):
    """Shared hermetic fixture: temp state dir, every provider reader stubbed."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        # Every provider reader is stubbed: no network, Keychain, or live quota.
        self.calls: dict[str, list[bool]] = {}
        self.commands: dict[str, list[str | None]] = {}
        defaults = {
            "codex": CODEX_OK,
            "claude": CLAUDE_OK,
            "grok": GROK_OK,
            "glm": GLM_OK,
            "antigravity": ANTIGRAVITY_OK,
            "kimi": KIMI_OK,
            "cursor": CURSOR_OK,
        }
        self.refresh_mocks = {}
        for name, usage in defaults.items():
            self.calls[name] = []
            self.commands[name] = []
            patcher = mock.patch.object(
                quota,
                f"_refresh_{name}",
                fake_refresh(
                    usage,
                    calls=self.calls[name],
                    commands=self.commands[name],
                ),
            )
            self.refresh_mocks[name] = patcher
        self.configured = {
            "grok": mock.patch.object(quota, "_grok_login_exists", return_value=True),
            "glm": mock.patch.object(
                quota.glm_usage, "key_available", return_value=True
            ),
            "antigravity": mock.patch.object(
                quota.antigravity_usage, "probe_available", return_value=True
            ),
            "kimi": mock.patch.object(
                quota.kimi_usage, "key_available", return_value=True
            ),
            "cursor": mock.patch.object(
                quota.cursor_usage, "key_available", return_value=True
            ),
        }
        for patcher in (*self.refresh_mocks.values(), *self.configured.values()):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stub_refresh(self, name, usage, error=None, stale=False) -> None:
        """Stack a replacement reader; cleanups unwind in reverse order."""
        patcher = mock.patch.object(
            quota,
            f"_refresh_{name}",
            fake_refresh(
                usage,
                error=error,
                stale=stale,
                calls=self.calls[name],
                commands=self.commands[name],
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.refresh_mocks[name] = patcher

    def run_usage(self, argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = quota.ag_command(["usage", *argv], now=NOW)
        return code, stdout.getvalue()


class UsageCommandTests(HermeticUsageTests):
    def test_plain_output_prints_one_row_per_provider(self) -> None:
        for name, usage in (
            ("codex", CODEX_OK),
            ("claude", CLAUDE_OK),
            ("grok", GROK_OK),
            ("glm", GLM_OK),
            ("antigravity", ANTIGRAVITY_OK),
            ("kimi", KIMI_OK),
            ("cursor", CURSOR_OK),
        ):
            self.stub_refresh(name, usage)

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        lines = [line for line in out.splitlines() if line]
        self.assertEqual(len(lines), 7)
        self.assertIn("Codex weekly (Cx) 75% · 2d0h", out)
        self.assertIn("Claude weekly (Cl) 91% · 5d0h", out)
        self.assertIn("Grok weekly (Gk) 30% · 3d0h", out)
        self.assertIn("GLM 5h (Gl) 50% · 2h", out)
        self.assertIn("Antigravity Gemini (Ag) 90% · 6d0h", out)
        self.assertIn("Kimi coding (Km) 80% · 4d0h", out)
        self.assertIn("Cursor monthly (Cu) 60% · 12d0h", out)

    def test_banked_resets_in_plain_plan_and_json(self) -> None:
        weekly = window(11, 89, 6 * 86_400 + 13 * 3_600)
        earliest = NOW + 19 * 3_600
        credits = (
            quota.CodexResetCredit(NOW + 8 * 86_400),
            quota.CodexResetCredit(NOW, NOW - 3_600),
            quota.CodexResetCredit(NOW + 1, status="used"),
            quota.CodexResetCredit(NOW + 3 * 86_400),
            quota.CodexResetCredit(earliest, NOW - 3_600),
        )
        self.stub_refresh("codex", quota.CodexUsage(weekly, NOW, "pro", credits))
        format_expiry = quota._format_credit_expiry
        with mock.patch.object(
            quota,
            "_format_credit_expiry",
            side_effect=lambda ts: format_expiry(ts, UTC),
        ):
            plain_code, plain = self.run_usage([])
            planned_code, planned = self.run_usage(["--plan"])

        self.assertEqual((plain_code, planned_code), (0, 0))
        summary = (
            "Codex banked resets (3): 2023-11-15 17:13 UTC, "
            "2023-11-17 22:13 UTC, 2023-11-22 22:13 UTC"
        )
        codex_line = "Codex weekly (Cx) 89% · 6d13h · 3 banked resets (next 19h)"
        plain_lines = plain.splitlines()
        self.assertEqual(len(plain_lines), 8)
        self.assertEqual(plain_lines[0], codex_line)
        self.assertEqual(plain_lines[7], summary)
        planned_lines = planned.splitlines()
        self.assertEqual(planned_lines[0], f"{codex_line} [surplus]")
        self.assertEqual(planned_lines[7], summary)
        self.assertTrue(planned_lines[8].startswith("Main Claude weekly pace:"))
        self.assertTrue(planned_lines[9].startswith("surplus Codex weekly (Cx):"))

        for argv in (["--json"], ["--plan", "--json"]):
            with self.subTest(argv=argv):
                code, encoded = self.run_usage(argv)
                self.assertEqual(code, 0)
                providers = json.loads(encoded)["providers"]
                expected = {
                    "remaining_percent": 89,
                    "resets_at": weekly.resets_at,
                    "stale": False,
                    "error": None,
                    "available_reset_credits": 3,
                    "next_reset_credit_expires_at": earliest,
                    "reset_credits": [
                        {
                            "expires_at": credit.expires_at,
                            "granted_at": credit.granted_at,
                            "reset_type": "codexRateLimits",
                            "title": "Full reset",
                        }
                        for credit in (credits[4], credits[3], credits[0])
                    ],
                }
                if "--plan" in argv:
                    expected["state"] = "surplus"
                self.assertEqual(providers["codex"], expected)
                credit_keys = {
                    "available_reset_credits",
                    "next_reset_credit_expires_at",
                    "reset_credits",
                }
                for name, provider in providers.items():
                    if name != "codex":
                        self.assertTrue(credit_keys.isdisjoint(provider))

    def test_one_banked_reset_uses_singular(self) -> None:
        credit = quota.CodexResetCredit(NOW + 3_600)
        self.stub_refresh(
            "codex", quota.CodexUsage(CODEX_OK.weekly, NOW, "pro", (credit,))
        )

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[0].endswith(" · 1 banked reset (next 1h)"))
        self.assertTrue(out.splitlines()[-1].startswith("Codex banked resets (1): "))

    def test_inactive_resets_leave_plain_output_unchanged(self) -> None:
        _, original = self.run_usage([])
        _, original_plan = self.run_usage(["--plan"])
        credits = (
            quota.CodexResetCredit(NOW - 1),
            quota.CodexResetCredit(NOW),
            quota.CodexResetCredit(NOW + 3_600, status="used"),
        )
        self.stub_refresh(
            "codex", quota.CodexUsage(CODEX_OK.weekly, NOW, "pro", credits)
        )

        self.assertEqual(self.run_usage([]), (0, original))
        self.assertEqual(self.run_usage(["--plan"]), (0, original_plan))
        code, out = self.run_usage(["--json"])
        self.assertEqual(code, 0)
        codex = json.loads(out)["providers"]["codex"]
        self.assertEqual(codex["available_reset_credits"], 0)
        self.assertIsNone(codex["next_reset_credit_expires_at"])
        self.assertEqual(codex["reset_credits"], [])

    def test_antigravity_claude_row_in_plain_plan_and_json(self) -> None:
        self.stub_refresh("antigravity", ANTIGRAVITY_CLAUDE)

        code, plain = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Antigravity Gemini (Ag) 90% · 6d0h", plain)
        self.assertIn("Antigravity Claude (AgC) 60% · 2h", plain)
        self.assertLess(
            plain.index("Antigravity Gemini (Ag)"),
            plain.index("Antigravity Claude (AgC)"),
        )
        # One refresh serves both pools.
        self.assertEqual(self.calls["antigravity"], [False])

        code, planned = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertIn("Antigravity Claude (AgC) 60% · 2h [on_pace]", planned)

        code, encoded = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        providers = json.loads(encoded)["providers"]
        self.assertIn("antigravity_claude", providers)
        self.assertEqual(providers["antigravity_claude"]["remaining_percent"], 60)
        self.assertEqual(providers["antigravity_claude"]["resets_at"], NOW + 7_200)
        self.assertFalse(providers["antigravity_claude"]["stale"])
        self.assertIsNone(providers["antigravity_claude"]["error"])

    def test_antigravity_claude_omitted_without_third_party(self) -> None:
        for argv in ([], ["--plan"], ["--json"]):
            with self.subTest(argv=argv):
                code, out = self.run_usage(argv)

                self.assertEqual(code, 0)
                self.assertNotIn("antigravity_claude", out)
                self.assertNotIn("AgC", out)

    def test_antigravity_claude_omitted_when_the_reader_fails(self) -> None:
        self.stub_refresh("antigravity", None, error="Antigravity offline")

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Antigravity Gemini (Ag) n/a (Antigravity offline)", out)
        self.assertNotIn("AgC", out)
        self.assertEqual(self.calls["antigravity"], [False])

    def test_json_output_is_stable_and_normalized(self) -> None:
        for name, usage in (
            ("codex", CODEX_OK),
            ("claude", CLAUDE_OK),
            ("grok", GROK_OK),
            ("glm", GLM_OK),
            ("antigravity", ANTIGRAVITY_OK),
            ("kimi", KIMI_OK),
            ("cursor", CURSOR_OK),
        ):
            self.stub_refresh(name, usage)

        code, out = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(
            set(payload["providers"]),
            {"codex", "claude", "grok", "glm", "antigravity", "kimi", "cursor"},
        )
        claude = payload["providers"]["claude"]
        self.assertEqual(claude["remaining_percent"], 91)
        self.assertEqual(claude["resets_at"], NOW + 5 * 86_400)
        self.assertFalse(claude["stale"])
        self.assertIsNone(claude["error"])
        self.assertNotIn("token", out.lower())

    def test_codex_reader_receives_executable_name(self) -> None:
        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assertEqual(self.commands["codex"], ["codex"])

    def test_existing_output_has_no_plan_fields(self) -> None:
        _, plain = self.run_usage([])
        _, encoded = self.run_usage(["--json"])

        self.assertNotIn("[unknown]", plain)
        self.assertNotIn("[conserve]", plain)
        self.assertNotIn("[on_pace]", plain)
        self.assertNotIn("[surplus]", plain)
        payload = json.loads(encoded)
        self.assertNotIn("recommendation", payload)
        self.assertTrue(
            all("state" not in provider for provider in payload["providers"].values())
        )

    def test_refresh_flag_bypasses_reader_caches(self) -> None:
        self.stub_refresh("grok", GROK_OK)

        self.run_usage(["--refresh"])
        self.assertEqual(self.calls["grok"], [True])

        self.run_usage([])
        self.assertEqual(self.calls["grok"], [True, False])

    def test_partial_failure_is_visible_and_exit_zero(self) -> None:
        self.stub_refresh("grok", None, error="Grok helper failed with rc=1")
        self.stub_refresh("claude", CLAUDE_OK)

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Grok weekly (Gk) n/a (Grok helper failed with rc=1)", out)
        self.assertIn("Claude weekly (Cl) 91%", out)

    def test_partial_failure_json_keeps_error_per_provider(self) -> None:
        self.stub_refresh("kimi", None, error="Kimi helper failed with rc=2")

        code, out = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        kimi = json.loads(out)["providers"]["kimi"]
        self.assertIsNone(kimi["remaining_percent"])
        self.assertEqual(kimi["error"], "Kimi helper failed with rc=2")

    def test_total_failure_exits_nonzero(self) -> None:
        for name in self.refresh_mocks:
            self.stub_refresh(name, None, error=f"{name} unavailable")

        code, out = self.run_usage([])

        self.assertEqual(code, 1)
        self.assertIn("Claude weekly (Cl) n/a", out)

    def test_unconfigured_provider_is_skipped(self) -> None:
        patcher = mock.patch.object(quota, "_grok_login_exists", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertNotIn("Grok weekly", out)

    def test_invalid_flag_exits_nonzero(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = quota.ag_command(["usage", "--bogus"], now=NOW)

        self.assertEqual(code, 2)

    def test_usage_never_enters_lane_picker(self) -> None:
        with mock.patch.object(
            quota, "resolve_route", side_effect=AssertionError("picker reached")
        ):
            code, _ = self.run_usage([])
            planned_code, _ = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertEqual(planned_code, 0)

    def test_plan_state_unknown_for_missing_stale_and_expired(self) -> None:
        missing = quota.UsageRow("x", "X", None, False, None)
        missing_reset = quota.UsageRow("x", "X", window(20, 80, None), False, None)
        stale = quota.UsageRow("x", "X", window(20, 80, 3_600), True, None)
        expired = quota.UsageRow("x", "X", window(20, 80, 0), False, None)

        self.assertEqual(quota.usage_plan_state(missing, NOW), "unknown")
        self.assertEqual(quota.usage_plan_state(missing_reset, NOW), "unknown")
        self.assertEqual(quota.usage_plan_state(stale, NOW), "unknown")
        self.assertEqual(quota.usage_plan_state(expired, NOW), "unknown")

    def test_plan_state_only_uses_eligible_earlier_credits(self) -> None:
        weekly = window(11, 89, 6 * 86_400 + 13 * 3_600)
        later = quota.CodexResetCredit(NOW + 8 * 86_400)
        early = quota.CodexResetCredit(NOW + 19 * 3_600)
        ineligible = (
            later,
            quota.CodexResetCredit(weekly.resets_at),
            quota.CodexResetCredit(NOW),
            quota.CodexResetCredit(NOW + 1, status="used"),
            quota.CodexResetCredit(NOW + 2, reset_type="otherResetType"),
        )
        cases = (
            ("earlier credit", weekly, False, (*ineligible, early), "surplus"),
            ("no eligible credit", weekly, False, ineligible, "on_pace"),
            (
                "earlier reset improves pace without triggering surplus",
                window(35, 65, 6 * 86_400),
                False,
                (quota.CodexResetCredit(NOW + 3 * 86_400),),
                "on_pace",
            ),
            ("zero quota", window(100, 0, 6 * 86_400), False, (early,), "conserve"),
            ("stale", weekly, True, (early,), "unknown"),
            ("no window", None, False, (early,), "unknown"),
            ("no reset", window(11, 89, None), False, (early,), "unknown"),
            ("expired window", window(11, 89, 0), False, (early,), "unknown"),
        )
        for label, quota_window, stale, credits, expected in cases:
            with self.subTest(label=label):
                row = quota.UsageRow("codex", "Cx", quota_window, stale, None, credits)
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)
                self.assertIs(row.window, quota_window)

    def test_plan_state_surplus_below_twenty_at_high_health(self) -> None:
        row = quota.UsageRow("x", "X", window(90, 10, 3_600), False, None)

        self.assertGreater(quota._lane_health(row.window, NOW), 2)
        self.assertEqual(quota.usage_plan_state(row, NOW), "surplus")

    def test_plan_state_surplus_guardrails(self) -> None:
        two_days = 48 * 3_600
        cases = (
            ("no remaining quota", window(100, 0, 3_600), "conserve"),
            # A long synthetic window keeps health above 2 even past the reset limit.
            (
                "reset just outside 48 hours",
                window(90, 10, two_days + 1, 25 * two_days),
                "conserve",
            ),
            ("below surplus health", window(90, 10, 12 * 3_600), "conserve"),
            (
                "reset at 48 hours with health exactly 2",
                window(90, 10, two_days, 20 * two_days),
                "surplus",
            ),
            (
                "duration exactly 48 hours",
                window(90, 10, 3_600, two_days),
                "conserve",
            ),
        )
        for label, quota_window, expected in cases:
            with self.subTest(label=label):
                row = quota.UsageRow("x", "X", quota_window, False, None)
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)

    def test_plan_state_conserves_below_planning_health_floor(self) -> None:
        row = quota.UsageRow(
            "x", "X", window(6, 94, 6 * 86_400 + 23 * 3_600), False, None
        )

        self.assertLess(quota._lane_health(row.window, NOW), 0.95)
        self.assertEqual(quota.usage_plan_state(row, NOW), "conserve")

    def test_plan_state_tolerates_rounded_weekly_boundary(self) -> None:
        row = quota.UsageRow(
            "codex",
            "Cx",
            window(1, 99, 6 * 86_400 + 23 * 3_600),
            False,
            None,
        )

        self.assertLess(quota._lane_health(row.window, NOW), 1)
        self.assertGreaterEqual(
            quota._lane_health(row.window, NOW), quota.PLANNING_HEALTH_FLOOR
        )
        self.assertEqual(quota.usage_plan_state(row, NOW), "on_pace")

    def test_plan_state_on_pace_outside_surplus_window(self) -> None:
        row = quota.UsageRow("x", "X", window(20, 80, 4 * 86_400), False, None)

        self.assertEqual(quota.usage_plan_state(row, NOW), "on_pace")

    def test_plan_state_weekly_surplus_within_forty_eight_hours(self) -> None:
        row = quota.UsageRow("x", "X", window(50, 50, 24 * 3_600), False, None)

        self.assertEqual(quota.usage_plan_state(row, NOW), "surplus")

    def test_plan_state_five_hour_window_is_never_surplus(self) -> None:
        row = quota.UsageRow(
            "glm",
            "Gl",
            window(0, 100, 3_600, quota.GLM_WINDOW_SECONDS),
            False,
            None,
        )

        self.assertEqual(quota.usage_plan_state(row, NOW), "on_pace")

    def test_planned_plain_rows_include_states_and_error_detail(self) -> None:
        self.stub_refresh("grok", None, error="helper failed")
        self.stub_refresh("kimi", KIMI_OK, error="cached fallback", stale=True)

        code, out = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertIn("Codex weekly (Cx) 75% · 2d0h [surplus]", out)
        self.assertIn("GLM 5h (Gl) 50% · 2h [on_pace]", out)
        self.assertIn("Grok weekly (Gk) n/a [unknown] (helper failed)", out)
        self.assertIn("Kimi coding (Km) 80%~ · 4d0h [unknown] (cached fallback)", out)
        self.assertEqual(out.count("(cached fallback)"), 1)
        self.assertTrue(
            out.rstrip().endswith(
                "surplus Codex weekly (Cx): work down the ready, verifiable job list; "
                "do not create work for quota alone"
            )
        )

    def test_plan_recommendation_precedence_and_all_summary_branches(self) -> None:
        def row(label, state_window, stale=False):
            return quota.UsageRow(label.lower(), label, state_window, stale, None)

        surplus = row("S", window(50, 50, 24 * 3_600))
        on_pace = row("O", window(20, 80, 4 * 86_400))
        conserve = row("C", window(50, 50, 6 * 86_400))
        unknown = row("U", None)

        self.assertEqual(
            quota._usage_recommendation([conserve, surplus, on_pace], NOW),
            "surplus S: work down the ready, verifiable job list; "
            "do not create work for quota alone",
        )
        self.assertEqual(
            quota._usage_recommendation([conserve, on_pace], NOW),
            "no expiring surplus; route ready work normally; do not pull work "
            "forward for quota alone",
        )
        self.assertEqual(
            quota._usage_recommendation([unknown, conserve], NOW),
            "conserve available capacity; start no new quota-driven work",
        )
        self.assertEqual(
            quota._usage_recommendation([unknown], NOW),
            "quota state unavailable; do not make a quota-driven decision",
        )

    def test_planned_json_adds_states_and_recommendation(self) -> None:
        code, out = self.run_usage(["--json", "--plan"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["providers"]["codex"]["state"], "surplus")
        self.assertEqual(payload["providers"]["glm"]["state"], "on_pace")
        self.assertEqual(
            payload["recommendation"],
            "surplus Codex weekly (Cx): work down the ready, verifiable job list; "
            "do not create work for quota alone",
        )

    def test_planned_claude_weekly_surplus_at_nine_percent(self) -> None:
        reset_delta = 2 * 3_600 + 60
        claude = quota.ClaudeUsage(window(91, 9, reset_delta), None, None, NOW)
        self.stub_refresh("claude", claude)

        code, plain = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertIn("Claude weekly (Cl) 9%!! · 2h [surplus]", plain.splitlines())

        code, encoded = self.run_usage(["--json", "--plan"])

        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(encoded)["providers"]["claude"],
            {
                "remaining_percent": 9,
                "resets_at": NOW + reset_delta,
                "stale": False,
                "error": None,
                "state": "surplus",
            },
        )

    def test_main_dispatches_usage_flags_past_ag_parser(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = quota.main(["ag", "usage", "--json"])

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["providers"]["grok"]["remaining_percent"], 30)

    def test_main_usage_help_and_invalid_flag(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            help_code = quota.main(["ag", "usage", "--help"])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            bad_code = quota.main(["ag", "usage", "--bogus"])

        self.assertEqual(help_code, 0)
        self.assertIn("--refresh", stdout.getvalue())
        self.assertIn("--plan", stdout.getvalue())
        self.assertIn("on_pace", stdout.getvalue())
        self.assertIn("Capacity is not demand", stdout.getvalue())
        self.assertEqual(bad_code, 2)

    def test_existing_ag_parser_still_offers_picker(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = quota.main(["ag", "--help"])

        self.assertEqual(code, 0)
        self.assertIn("--classified", stdout.getvalue())
        self.assertIn("ag usage", stdout.getvalue())


class ScopedUsageTests(HermeticUsageTests):
    def test_scope_skips_all_excluded_provider_work(self) -> None:
        self.stub_refresh("antigravity", ANTIGRAVITY_CLAUDE)
        credit = quota.CodexResetCredit(NOW + 3_600)
        self.stub_refresh(
            "codex", quota.CodexUsage(CODEX_OK.weekly, NOW, "pro", (credit,))
        )
        resolve = quota._provider_usage_module

        def resolve_selected(name):
            self.assertEqual(name, "antigravity_usage")
            return resolve(name)

        excluded = [
            (quota, "_grok_login_exists"),
            (quota.glm_usage, "key_available"),
            (quota.kimi_usage, "key_available"),
            (quota.cursor_usage, "key_available"),
            (quota.gemini_app_usage, "usage_report"),
            (quota.gemini_app_usage, "format_report"),
            (quota, "_load_attempt"),
            (Path, "home"),
            (Path, "stat"),
            (Path, "open"),
            (quota.os, "open"),
            (quota.subprocess, "Popen"),
        ]
        for provider in ("grok", "glm", "kimi", "cursor"):
            excluded.extend(
                (quota, name)
                for name in (
                    f"_refresh_{provider}",
                    f"query_{provider}",
                    f"load_{provider}_cache",
                )
            )
        keys = ["antigravity", "antigravity_claude", "claude", "codex"]
        with contextlib.ExitStack() as stack:
            resolver = stack.enter_context(
                mock.patch.object(
                    quota, "_provider_usage_module", side_effect=resolve_selected
                )
            )
            spies = [
                stack.enter_context(
                    mock.patch.object(obj, name, side_effect=AssertionError(name))
                )
                for obj, name in excluded
            ]
            first = self.run_usage(["--json", "--providers", *keys])
            second = self.run_usage(
                ["--json", "--refresh", "--providers", *reversed(keys), *keys]
            )

        self.assertEqual(first, second)
        code, out = first
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(set(payload), {"providers"})
        self.assertEqual(set(payload["providers"]), set(keys))
        codex = payload["providers"]["codex"]
        self.assertEqual(codex["available_reset_credits"], 1)
        self.assertEqual(codex["next_reset_credit_expires_at"], credit.expires_at)
        self.assertEqual(codex["reset_credits"][0]["expires_at"], credit.expires_at)
        for provider in ("codex", "claude", "antigravity"):
            self.assertEqual(self.calls[provider], [False, True])
        self.assertEqual(resolver.call_args_list, [mock.call("antigravity_usage")] * 2)
        for spy in spies:
            spy.assert_not_called()

    def test_antigravity_rows_are_independently_selectable(self) -> None:
        third_party_only = quota.AntigravityUsage(
            None, NOW, ANTIGRAVITY_CLAUDE.third_party
        )
        cases = (
            (ANTIGRAVITY_CLAUDE, {"antigravity": 90}, 0),
            (ANTIGRAVITY_CLAUDE, {"antigravity_claude": 60}, 0),
            (third_party_only, {"antigravity_claude": 60}, 0),
            (ANTIGRAVITY_CLAUDE, {"antigravity": 90, "antigravity_claude": 60}, 0),
            (ANTIGRAVITY_OK, {"antigravity_claude": None}, 1),
        )
        for usage, expected, status in cases:
            with self.subTest(usage=usage, expected=expected):
                self.calls["antigravity"].clear()
                self.stub_refresh("antigravity", usage)
                with mock.patch.object(
                    quota.antigravity_usage, "probe_available", return_value=True
                ) as probe:
                    code, out = self.run_usage(["--json", "--providers", *expected])

                self.assertEqual(code, status)
                self.assertEqual(
                    {
                        name: row["remaining_percent"]
                        for name, row in json.loads(out)["providers"].items()
                    },
                    expected,
                )
                probe.assert_called_once_with()
                self.assertEqual(self.calls["antigravity"], [False])
        for name, calls in self.calls.items():
            if name != "antigravity":
                self.assertEqual(calls, [], name)

    def test_scope_preserves_evidence_and_uses_only_selected_rows_for_status(self) -> None:
        exhausted = quota.AntigravityUsage(None, NOW, window(100, 0, -1, 18_000))
        self.stub_refresh("antigravity", exhausted, error="cached fallback", stale=True)
        self.stub_refresh("claude", None, error="Claude offline")
        argv = ["--json", "--providers", "antigravity_claude", "claude"]

        code, out = self.run_usage(argv)
        self.assertEqual(code, 0)
        expected = {
            "antigravity_claude": {
                "remaining_percent": 0,
                "resets_at": NOW - 1,
                "stale": True,
                "error": "cached fallback",
            },
            "claude": {
                "remaining_percent": None,
                "resets_at": None,
                "stale": False,
                "error": "Claude offline",
            },
        }
        self.assertEqual(json.loads(out), {"providers": expected})

        self.stub_refresh("antigravity", None, error="Antigravity offline")
        code, out = self.run_usage(argv)
        self.assertEqual(code, 1)
        expected["antigravity_claude"] = {
            "remaining_percent": None,
            "resets_at": None,
            "stale": False,
            "error": "Antigravity offline",
        }
        self.assertEqual(json.loads(out), {"providers": expected})
        self.assertEqual(self.calls["codex"], [])

    def test_invalid_scope_is_rejected_before_runtime(self) -> None:
        cases = (
            (["--providers"], "expected at least one argument"),
            (["--providers", ""], "invalid choice"),
            (["--providers", "codex", "gemini_app"], "invalid choice"),
            (["--plan", "--providers", "codex"], "not allowed with argument --plan"),
        )
        with mock.patch.object(quota, "_run_usage", side_effect=AssertionError) as run:
            for argv, diagnostic in cases:
                with self.subTest(argv=argv):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        self.assertEqual(self.run_usage(argv), (2, ""))
                    self.assertIn(diagnostic, stderr.getvalue())

        run.assert_not_called()

    def test_unfiltered_usage_still_reads_every_source_and_the_web_app(self) -> None:
        self.stub_refresh("antigravity", ANTIGRAVITY_CLAUDE)
        app_report = {"status": "available"}
        with mock.patch.object(
            quota.gemini_app_usage, "usage_report", return_value=app_report
        ) as report:
            code, out = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(set(payload["providers"]), {*self.calls, "antigravity_claude"})
        self.assertEqual(payload["gemini_app"], app_report)
        self.assertEqual(self.calls, {name: [False] for name in self.calls})
        report.assert_called_once_with(Path(self.tmp.name), NOW, plan=False)


MAIN_PROFILE = ".claude-account6"
WEEK = quota.ROUTE_WINDOW_SECONDS
# Observed at NOW with half a week left: an exactly representable 50.0 percent.
HALF_WEEK_RESET = NOW + WEEK // 2
# A JSON integer too large for a float (float() raises OverflowError).
OVERSIZED_INT = int("1" * 401)


def pace_cache(utilization, observed_at, resets_at):
    return {"utilization": utilization, "resets_at": resets_at}


class ClaudeMainPaceTests(HermeticUsageTests):
    """``--plan`` adds the main Claude account's weekly pace, read-only."""

    def setUp(self) -> None:
        super().setUp()
        self.state = Path(self.tmp.name)
        self.profile = self.state / "profiles" / MAIN_PROFILE

    def seed(
        self,
        *,
        overall=None,
        fable=None,
        observed_at=NOW,
        resets_at=None,
        profile_dir=None,
        scope="Fable",
        raw_overall=None,
        raw_fable=None,
        clear=False,
    ) -> Path:
        """Write native-shaped caches; ``None`` leaves a side unwritten."""
        if resets_at is None:
            resets_at = observed_at + WEEK // 2
        target = self.profile if profile_dir is None else profile_dir
        target.mkdir(parents=True, exist_ok=True)
        statusline = target / "claude-statusline.json"
        scoped = target / "claude-scoped-limit.json"
        if clear:
            for path in (statusline, scoped):
                path.unlink(missing_ok=True)
        if raw_overall is not None:
            self.write_json(statusline, raw_overall)
        elif overall is not None:
            self.write_json(
                statusline,
                {
                    "captured_at": observed_at,
                    "seven_day": pace_cache(overall, observed_at, resets_at),
                },
            )
        if raw_fable is not None:
            self.write_json(scoped, raw_fable)
        elif fable is not None:
            self.write_json(
                scoped,
                {
                    "scope": scope,
                    "fetched_at": observed_at,
                    "utilization": fable,
                    "resets_at": resets_at,
                },
            )
        return target

    @staticmethod
    def write_json(path: Path, payload) -> None:
        path.write_text(json.dumps(payload), encoding="utf-8")

    def run_plan(self, *argv):
        code, out = self.run_usage(["--plan", *argv])
        self.assertEqual(code, 0)
        return out

    def pace_json(self, *argv) -> dict:
        return json.loads(self.run_plan("--json", *argv))["claude_main_pace"]

    def assert_pace_line(self, out: str, overall: str, fable: str) -> None:
        self.assertIn(f"Main Claude weekly pace: overall {overall}; Fable {fable}", out)

    # -- valid readings -------------------------------------------------

    def test_both_caches_valid_text_and_json(self) -> None:
        self.seed(overall=60, fable=30)

        out = self.run_plan()

        self.assert_pace_line(
            out, "60% used, pace +10.0 pts", "30% used, pace -20.0 pts"
        )
        # No secondary Claude profiles exist by default, so neither claude-pick
        # routing nor a secondary reset can be advised.
        self.assertNotIn("through claude-pick", out)
        self.assertNotIn("until a secondary reset", out)
        self.assertNotIn("overall is ahead of Fable", out)
        self.assertIn(
            "Fable is lagging its weekly pace: work down ready, verifiable, "
            "zero-debt Fable jobs while the surplus guardrails hold",
            out,
        )
        # Pace lines sit between the provider rows and the old recommendation.
        self.assertLess(
            out.index("Cursor monthly (Cu)"), out.index("Main Claude weekly")
        )
        self.assertLess(
            out.index("Main Claude weekly"),
            out.index("Fable is lagging its weekly pace"),
        )
        self.assertTrue(
            out.rstrip().endswith(
                "surplus Codex weekly (Cx): work down the ready, verifiable job list; "
                "do not create work for quota alone"
            )
        )
        self.assertNotIn("free", out.lower())

        pace = self.pace_json()

        self.assertEqual(
            set(pace), {"overall", "fable", "overall_ahead_of_fable", "fable_lagging"}
        )
        self.assertEqual(
            pace["overall"],
            {
                "utilization": 60.0,
                "elapsed_percent": 50.0,
                "pace_points": 10.0,
                "observed_at": NOW,
                "resets_at": HALF_WEEK_RESET,
            },
        )
        self.assertEqual(pace["fable"]["pace_points"], -20.0)
        self.assertIs(pace["overall_ahead_of_fable"], True)
        self.assertIs(pace["fable_lagging"], True)

    def test_elapsed_percent_is_measured_at_observation_not_now(self) -> None:
        # Observed an hour ago with exactly half the week elapsed then. Measuring
        # at ``now`` instead would give 50.0 + 3600 / WEEK * 100 percent.
        observed = NOW - 3_600
        self.seed(
            overall=50,
            fable=50,
            observed_at=observed,
            resets_at=observed + WEEK // 2,
        )

        pace = self.pace_json()

        self.assertEqual(pace["overall"]["elapsed_percent"], 50.0)
        self.assertEqual(pace["overall"]["pace_points"], 0.0)
        self.assertEqual(pace["fable"]["pace_points"], 0.0)
        self.assertIs(pace["overall_ahead_of_fable"], False)
        self.assertIs(pace["fable_lagging"], False)

    def test_each_side_is_independently_useful(self) -> None:
        self.seed(overall=40)

        self.assert_pace_line(self.run_plan(), "40% used, pace -10.0 pts", "n/a")
        pace = self.pace_json()
        self.assertIsNotNone(pace["overall"])
        self.assertIsNone(pace["fable"])
        self.assertIsNone(pace["overall_ahead_of_fable"])
        self.assertIsNone(pace["fable_lagging"])

        self.seed(fable=20, clear=True)

        self.assert_pace_line(self.run_plan(), "n/a", "20% used, pace -30.0 pts")
        out = self.run_plan()
        self.assertIn("Fable is lagging its weekly pace", out)
        self.assertNotIn("ahead of Fable", out)
        pace = self.pace_json()
        self.assertIsNone(pace["overall"])
        self.assertIs(pace["fable_lagging"], True)
        self.assertIsNone(pace["overall_ahead_of_fable"])

    def test_equal_utilization_is_not_ahead(self) -> None:
        self.seed(overall=50, fable=50)

        out = self.run_plan()

        self.assert_pace_line(out, "50% used, pace +0.0 pts", "50% used, pace +0.0 pts")
        self.assertNotIn("ahead of Fable", out)
        self.assertNotIn("lagging", out)
        self.assertIs(self.pace_json()["overall_ahead_of_fable"], False)

    def test_exact_lag_threshold_is_not_lagging(self) -> None:
        self.seed(overall=60, fable=35)

        self.assertEqual(self.pace_json()["fable"]["pace_points"], -15.0)
        self.assertIs(self.pace_json()["fable_lagging"], False)
        self.assertNotIn("lagging", self.run_plan())

        self.seed(overall=60, fable=35.0 - 1e-9)

        self.assertIs(self.pace_json()["fable_lagging"], True)
        self.assertIn("Fable is lagging", self.run_plan())

    def test_reset_mismatch_keeps_both_sides_but_no_comparison(self) -> None:
        self.seed(overall=60, fable=30, resets_at=NOW + WEEK // 2)
        self.seed(
            raw_fable={
                "scope": "Fable",
                "fetched_at": NOW - 60,
                "utilization": 30,
                "resets_at": NOW + WEEK // 2 + 1,
            }
        )

        pace = self.pace_json()

        self.assertIsNotNone(pace["overall"])
        self.assertIsNotNone(pace["fable"])
        self.assertIsNone(pace["overall_ahead_of_fable"])
        self.assertIs(pace["fable_lagging"], True)
        out = self.run_plan()
        self.assertIn("Main Claude weekly pace:", out)
        self.assertNotIn("ahead of Fable", out)

    def test_raw_values_drive_flags_without_rounding(self) -> None:
        # 35.0000001 prints as 35% but is strictly above the threshold.
        self.seed(overall=61, fable=35.0000001)

        out = self.run_plan()

        self.assertIn("Fable 35% used, pace -15.0 pts", out)
        self.assertIs(self.pace_json()["fable_lagging"], False)

    # -- profile binding --------------------------------------------------

    def test_ignores_caller_profile_env_and_root_caches(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed(overall=99, fable=99, profile_dir=self.state)
        other = self.seed(
            overall=11,
            fable=11,
            profile_dir=self.state / "profiles" / ".claude-account3",
        )
        self.assertIsNotNone(other)

        with mock.patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere/.claude-account3"}
        ):
            pace = self.pace_json()

        self.assertEqual(pace["overall"]["utilization"], 60.0)
        self.assertEqual(pace["fable"]["utilization"], 30.0)

    def test_direct_main_profile_state_dir_is_used(self) -> None:
        self.seed(overall=60, fable=30)
        direct = self.profile

        with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(direct)}):
            pace = self.pace_json()

        self.assertEqual(pace["overall"]["utilization"], 60.0)
        self.assertIs(pace["fable_lagging"], True)

    def test_other_direct_profile_state_dirs_are_unavailable(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed(
            overall=60,
            fable=30,
            profile_dir=self.state / "profiles" / ".claude-account3",
        )
        self.seed(overall=60, fable=30, profile_dir=self.state / "profile-abc123")

        for direct in (
            self.state / "profiles" / ".claude-account3",
            self.state / "profile-abc123",
            self.state / "profiles",
        ):
            with (
                self.subTest(direct=direct),
                mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(direct)}),
            ):
                pace = self.pace_json()

                self.assertIsNone(pace["overall"])
                self.assertIsNone(pace["fable"])
                self.assert_pace_line(self.run_plan(), "n/a", "n/a")

    def test_no_fallback_when_profile_dir_missing(self) -> None:
        self.seed(overall=60, fable=30, profile_dir=self.state)

        pace = self.pace_json()

        self.assertEqual(
            pace,
            {
                "overall": None,
                "fable": None,
                "overall_ahead_of_fable": None,
                "fable_lagging": None,
            },
        )
        self.assert_pace_line(self.run_plan(), "n/a", "n/a")

    def test_symlinked_profiles_profile_and_cache_entries_are_refused(self) -> None:
        other = self.state / "elsewhere" / MAIN_PROFILE
        statusline = self.profile / "claude-statusline.json"
        scoped = self.profile / "claude-scoped-limit.json"
        variants = {
            "profiles_dir": (False, False),
            "profile_dir": (False, False),
            "statusline_file": (False, True),
            "scoped_file": (True, False),
        }
        for label, (expect_overall, expect_fable) in variants.items():
            with self.subTest(label=label):
                shutil.rmtree(self.state)
                self.state.mkdir()
                # A decoy holding valid caches behind the planted link, plus
                # root-level caches that must never serve as a fallback.
                self.seed(overall=60, fable=30, profile_dir=other)
                self.seed(overall=60, fable=30, profile_dir=self.state)
                if label == "profiles_dir":
                    os.symlink(self.state / "elsewhere", self.state / "profiles")
                elif label == "profile_dir":
                    self.profile.parent.mkdir()
                    os.symlink(other, self.profile)
                else:
                    self.seed(fable=30) if label == "statusline_file" else self.seed(
                        overall=60
                    )
                    target = statusline if label == "statusline_file" else scoped
                    target.unlink(missing_ok=True)
                    os.symlink(other / target.name, target)

                pace = self.pace_json()

                self.assertEqual(pace["overall"] is not None, expect_overall, label)
                self.assertEqual(pace["fable"] is not None, expect_fable, label)
                self.assertIsNone(pace["overall_ahead_of_fable"], label)

    def test_symlinked_direct_main_profile_state_dir_is_refused(self) -> None:
        self.seed(overall=60, fable=30)
        link = self.state / "link"
        os.symlink(self.state / "profiles", link)

        with mock.patch.dict(
            os.environ, {"HERDR_PLUGIN_STATE_DIR": str(link / MAIN_PROFILE)}
        ):
            pace = self.pace_json()

        self.assertIsNone(pace["overall"])

    def test_nonregular_cache_files_are_refused_without_hanging(self) -> None:
        self.seed(overall=60, fable=30)
        os.unlink(self.profile / "claude-statusline.json")
        os.mkfifo(self.profile / "claude-statusline.json")
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)

        pace = self.pace_json()

        signal.alarm(0)
        self.assertIsNone(pace["overall"])
        self.assertIsNotNone(pace["fable"])

    # -- validation --------------------------------------------------------

    def invalid_overall_documents(self) -> dict:
        valid = pace_cache(60, NOW - 60, HALF_WEEK_RESET)
        cases: dict = {
            "not_json": b"{not json",
            "invalid_utf8": b"\xff\xfe\x00",
            "not_object": b"[]",
            "no_captured_at": {"seven_day": valid},
            "no_seven_day": {"captured_at": NOW - 60},
            "seven_day_not_object": {"captured_at": NOW - 60, "seven_day": 60},
            "no_utilization": {
                "captured_at": NOW - 60,
                "seven_day": {"resets_at": HALF_WEEK_RESET},
            },
            "no_resets": {"captured_at": NOW - 60, "seven_day": {"utilization": 60}},
            "bool_utilization": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(True, NOW - 60, HALF_WEEK_RESET),
            },
            "bool_captured_at": {"captured_at": True, "seven_day": valid},
            "bool_resets": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(60, NOW - 60, True),
            },
            "string_utilization": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache("60", NOW - 60, HALF_WEEK_RESET),
            },
            "none_utilization": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(None, NOW - 60, HALF_WEEK_RESET),
            },
            "fractional_captured_at": {"captured_at": NOW - 60.5, "seven_day": valid},
        }
        for value in (float("nan"), float("inf"), float("-inf"), -0.5, 100.5):
            cases[f"utilization_{value}"] = {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(value, NOW - 60, HALF_WEEK_RESET),
            }
        for value in (float("nan"), float("inf"), float("-inf"), 0, -1):
            cases[f"captured_at_{value}"] = {"captured_at": value, "seven_day": valid}
        for value in (float("nan"), float("inf"), float("-inf"), 0, -1, 1.5):
            cases[f"resets_{value}"] = {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(60, NOW - 60, value),
            }
        stale = NOW - quota.CLAUDE_PACE_MAX_AGE_SECS - 1
        cases["stale"] = {
            "captured_at": stale,
            "seven_day": pace_cache(60, stale, stale + 3 * 86_400),
        }
        too_far_ahead = NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS + 1
        cases["future_beyond_tolerance"] = {
            "captured_at": too_far_ahead,
            "seven_day": pace_cache(60, too_far_ahead, too_far_ahead + 3 * 86_400),
        }
        cases["reset_already_passed"] = {
            "captured_at": NOW - 60,
            "seven_day": pace_cache(60, NOW - 60, NOW),
        }
        cases["reset_before_observation"] = {
            "captured_at": NOW - 60,
            "seven_day": pace_cache(60, NOW - 60, NOW - 120),
        }
        cases["reset_beyond_seven_days"] = {
            "captured_at": NOW - 60,
            "seven_day": pace_cache(60, NOW - 60, NOW - 60 + WEEK + 1),
        }
        # JSON integers too large for a float: math.isfinite/float() overflow.
        huge = OVERSIZED_INT
        for field in ("utilization", "resets_at"):
            window = pace_cache(60, NOW - 60, HALF_WEEK_RESET)
            window[field] = huge
            cases[f"huge_int_{field}"] = {"captured_at": NOW - 60, "seven_day": window}
        cases["huge_int_captured_at"] = {
            "captured_at": huge,
            "seven_day": pace_cache(60, NOW - 60, HALF_WEEK_RESET),
        }
        cases["negative_huge_int_captured_at"] = {
            "captured_at": -huge,
            "seven_day": pace_cache(60, NOW - 60, HALF_WEEK_RESET),
        }
        return cases

    def test_invalid_overall_readings_fail_soft(self) -> None:
        self.seed(fable=30)
        for label, document in self.invalid_overall_documents().items():
            with self.subTest(label=label):
                if isinstance(document, bytes):
                    (self.profile / "claude-statusline.json").write_bytes(document)
                else:
                    self.write_json(self.profile / "claude-statusline.json", document)

                pace = self.pace_json()

                self.assertIsNone(pace["overall"], label)
                self.assertIsNone(pace["overall_ahead_of_fable"], label)
                self.assertEqual(pace["fable"]["utilization"], 30.0, label)

    def test_invalid_fable_readings_fail_soft(self) -> None:
        self.seed(overall=60)
        valid = {
            "scope": "Fable",
            "fetched_at": NOW - 60,
            "utilization": 30,
            "resets_at": HALF_WEEK_RESET,
        }
        cases: dict = dict(self.invalid_overall_documents())
        for document in list(cases.values()):
            if isinstance(document, dict) and "seven_day" in document:
                window = document["seven_day"]
                if isinstance(window, dict):
                    cases[f"fable_{len(cases)}"] = {
                        "scope": "Fable",
                        "fetched_at": document.get("captured_at"),
                        "utilization": window.get("utilization"),
                        "resets_at": window.get("resets_at"),
                    }
        cases["wrong_scope"] = {**valid, "scope": "Sonnet"}
        cases["scope_missing"] = {k: v for k, v in valid.items() if k != "scope"}
        cases["scope_bool"] = {**valid, "scope": True}
        cases["bool_utilization"] = {**valid, "utilization": False}
        cases["inf_utilization"] = {**valid, "utilization": float("inf")}
        cases["neg_inf_utilization"] = {**valid, "utilization": float("-inf")}
        cases["nan_utilization"] = {**valid, "utilization": float("nan")}
        cases["over_100"] = {**valid, "utilization": 100.5}
        cases["negative"] = {**valid, "utilization": -1}
        cases["bool_fetched_at"] = {**valid, "fetched_at": True}
        cases["stale"] = {
            **valid,
            "fetched_at": NOW - quota.CLAUDE_PACE_MAX_AGE_SECS - 1,
        }
        for field in ("utilization", "fetched_at", "resets_at"):
            cases[f"huge_int_{field}"] = {**valid, field: OVERSIZED_INT}
        cases["negative_huge_int_fetched_at"] = {
            **valid,
            "fetched_at": -OVERSIZED_INT,
        }
        cases["future"] = {
            **valid,
            "fetched_at": NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS + 1,
        }
        cases["reset_passed"] = {**valid, "resets_at": NOW - 1}
        cases["reset_before_observation"] = {**valid, "resets_at": NOW - 120}
        for label, document in cases.items():
            with self.subTest(label=label):
                if isinstance(document, bytes):
                    (self.profile / "claude-scoped-limit.json").write_bytes(document)
                else:
                    self.write_json(self.profile / "claude-scoped-limit.json", document)

                pace = self.pace_json()

                self.assertIsNone(pace["fable"], label)
                self.assertIsNone(pace["overall_ahead_of_fable"], label)
                self.assertIsNone(pace["fable_lagging"], label)
                self.assertEqual(pace["overall"]["utilization"], 60.0, label)

    def test_oversized_integers_in_either_native_reader_never_stop_the_planner(
        self,
    ) -> None:
        """401-digit JSON ints overflow float(); each reader must fail soft."""
        huge = OVERSIZED_INT
        statusline_valid = {
            "captured_at": NOW,
            "seven_day": pace_cache(60, NOW, HALF_WEEK_RESET),
        }
        scoped_valid = {
            "scope": "Fable",
            "fetched_at": NOW,
            "utilization": 30,
            "resets_at": HALF_WEEK_RESET,
        }
        statusline_cases = {
            "utilization": {
                **statusline_valid,
                "seven_day": pace_cache(huge, NOW, HALF_WEEK_RESET),
            },
            "captured_at": {**statusline_valid, "captured_at": huge},
            "resets_at": {
                **statusline_valid,
                "seven_day": pace_cache(60, NOW, huge),
            },
        }
        scoped_cases = {
            "utilization": {**scoped_valid, "utilization": huge},
            "fetched_at": {**scoped_valid, "fetched_at": huge},
            "resets_at": {**scoped_valid, "resets_at": huge},
        }
        for label, document in statusline_cases.items():
            with self.subTest(reader="statusline", field=label):
                self.seed(overall=60, fable=30, clear=True)
                self.write_json(self.profile / "claude-statusline.json", document)

                out = self.run_plan()
                pace = json.loads(self.run_plan("--json"))["claude_main_pace"]

                self.assertIn("Codex weekly (Cx) 75%", out)
                self.assertIn("Claude weekly (Cl) 91%", out)
                self.assert_pace_line(out, "n/a", "30% used, pace -20.0 pts")
                self.assertTrue(
                    out.rstrip().endswith("do not create work for quota alone")
                )
                self.assertIsNone(pace["overall"])
                self.assertEqual(pace["fable"]["utilization"], 30.0)
                self.assertIsNone(pace["overall_ahead_of_fable"])
                self.assertIs(pace["fable_lagging"], True)

        for label, document in scoped_cases.items():
            with self.subTest(reader="scoped", field=label):
                self.seed(overall=60, fable=30, clear=True)
                self.write_json(self.profile / "claude-scoped-limit.json", document)

                out = self.run_plan()
                pace = json.loads(self.run_plan("--json"))["claude_main_pace"]

                self.assertIn("Codex weekly (Cx) 75%", out)
                self.assertIn("Claude weekly (Cl) 91%", out)
                self.assert_pace_line(out, "60% used, pace +10.0 pts", "n/a")
                self.assertIsNone(pace["fable"])
                self.assertEqual(pace["overall"]["utilization"], 60.0)
                self.assertIsNone(pace["overall_ahead_of_fable"])
                self.assertIsNone(pace["fable_lagging"])

    def test_pace_reader_exception_keeps_rows_recommendation_and_exit_code(
        self,
    ) -> None:
        self.seed(overall=60, fable=30)
        boom = mock.patch.object(
            quota, "read_claude_main_pace", side_effect=RuntimeError("reader bug")
        )
        boom.start()
        self.addCleanup(boom.stop)

        code, out = self.run_usage(["--plan"])
        _, encoded = self.run_usage(["--plan", "--json"])

        self.assertEqual(code, 0)
        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assert_pace_line(out, "n/a", "n/a")
        self.assertTrue(out.rstrip().endswith("do not create work for quota alone"))
        self.assertEqual(
            json.loads(encoded)["claude_main_pace"],
            {
                "overall": None,
                "fable": None,
                "overall_ahead_of_fable": None,
                "fable_lagging": None,
            },
        )

    def test_boundaries_are_accepted(self) -> None:
        edge = NOW - quota.CLAUDE_PACE_MAX_AGE_SECS
        ahead = NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS
        self.seed(overall=0, fable=100.0, observed_at=edge, resets_at=edge + WEEK)
        pace = self.pace_json()
        self.assertEqual(pace["overall"]["utilization"], 0.0)
        self.assertEqual(pace["fable"]["utilization"], 100.0)

        self.seed(overall=100, fable=0, observed_at=ahead, resets_at=ahead + WEEK)
        pace = self.pace_json()
        self.assertIsNotNone(pace["overall"])
        self.assertIsNotNone(pace["fable"])
        self.assertEqual(pace["overall"]["elapsed_percent"], 0.0)

    def test_oversized_cache_is_refused(self) -> None:
        self.seed(overall=60, fable=30)
        path = self.profile / "claude-statusline.json"
        padding = "x" * quota.CLAUDE_PACE_CACHE_MAX_BYTES
        self.write_json(
            path,
            {
                "captured_at": NOW - 60,
                "seven_day": {"utilization": 60, "resets_at": HALF_WEEK_RESET},
                "pad": padding,
            },
        )
        self.assertGreater(path.stat().st_size, quota.CLAUDE_PACE_CACHE_MAX_BYTES)
        self.assertIsNone(self.pace_json()["overall"])

        self.write_json(
            path,
            {
                "captured_at": NOW - 60,
                "seven_day": {"utilization": 60, "resets_at": HALF_WEEK_RESET},
            },
        )
        self.assertIsNotNone(self.pace_json()["overall"])

    # -- preserved semantics -------------------------------------------------

    def test_non_plan_output_has_no_pace(self) -> None:
        self.seed(overall=60, fable=30)

        _, plain = self.run_usage([])
        _, encoded = self.run_usage(["--json"])
        _, refreshed = self.run_usage(["--refresh", "--json"])

        self.assertNotIn("Main Claude", plain)
        self.assertNotIn("claude_main_pace", encoded)
        self.assertNotIn("claude_main_pace", refreshed)
        self.assertNotIn("state", json.loads(encoded)["providers"]["codex"])

    def test_pace_does_not_change_exit_codes_or_provider_rows(self) -> None:
        self.seed(overall=60, fable=30)
        for name in self.refresh_mocks:
            self.stub_refresh(name, None, error=f"{name} unavailable")

        code, out = self.run_usage(["--plan"])

        self.assertEqual(code, 1)
        self.assertIn("Claude weekly (Cl) n/a [unknown] (claude unavailable)", out)
        self.assertIn("Main Claude weekly pace: overall 60% used", out)
        self.assertTrue(
            out.rstrip().endswith(
                "quota state unavailable; do not make a quota-driven decision"
            )
        )

    def test_pace_reading_never_refreshes_or_queries(self) -> None:
        self.seed(overall=60, fable=30)

        with (
            mock.patch.object(
                quota, "query_claude", side_effect=AssertionError("network reached")
            ),
            mock.patch.object(
                quota, "refresh", side_effect=AssertionError("refresh reached")
            ),
        ):
            self.run_usage(["--plan"])
            self.run_usage(["--plan", "--refresh"])

        self.assertEqual(self.calls["codex"], [False, True])

    # -- Fable anomaly visibility ----------------------------------------------

    @staticmethod
    def anomaly_snapshot(**overrides):
        return {
            "start_ts": NOW - 3 * 3_600 - 15 * 60,
            "end_ts": NOW - 2 * 3_600 - 15 * 60,
            "resets_at": HALF_WEEK_RESET,
            "observed_delta_pct": 12.0,
            "expected_delta_pct": 0.0,
            "unexplained_delta_pct": 12.0,
            "rate_ratio": None,
            **overrides,
        }

    def assert_no_fable_anomaly(self) -> None:
        self.assertNotIn("Fable burn anomaly:", self.run_plan())
        self.assertNotIn("fable_anomaly", json.loads(self.run_plan("--json")))

    def test_plan_reports_last_anomaly_even_after_a_quiet_interval(self) -> None:
        self.seed(overall=60, fable=30)
        snapshot = self.anomaly_snapshot()
        self.write_json(
            self.profile / "fable-reconcile.json",
            {"anomaly": False, "observed_delta_pct": 0.0, "last_anomaly": snapshot},
        )

        lines = self.run_plan().splitlines()
        pace_index = next(
            i
            for i, line in enumerate(lines)
            if line.startswith("Main Claude weekly pace:")
        )
        self.assertEqual(
            lines[pace_index + 1],
            "Fable burn anomaly: +12.0 pts vs 0.0 pts local (+12.0 pts unexplained, 2h15m ago)",
        )
        self.assertEqual(
            sum(line.startswith("Fable burn anomaly:") for line in lines), 1
        )
        self.assertNotIn("overall is ahead of Fable", lines)
        self.assertTrue(
            lines[pace_index + 2].startswith("Fable is lagging its weekly pace:")
        )
        self.assertTrue(lines[-1].endswith("do not create work for quota alone"))

        payload = json.loads(self.run_plan("--json"))
        self.assertEqual(
            payload["fable_anomaly"], {**snapshot, "age_seconds": 2 * 3_600 + 15 * 60}
        )
        self.assertEqual(
            set(payload["claude_main_pace"]),
            {"overall", "fable", "overall_ahead_of_fable", "fable_lagging"},
        )

    def test_plan_anomaly_age_and_reset_jitter_boundaries(self) -> None:
        self.seed(overall=60, fable=30)
        for age, label in (
            (-60, "<1m"),
            (59, "<1m"),
            (60, "1m"),
            (7200, "2h"),
            (86400, "24h"),
        ):
            with self.subTest(age=age):
                self.write_json(
                    self.profile / "fable-reconcile.json",
                    {
                        "last_anomaly": self.anomaly_snapshot(
                            start_ts=NOW - age - 3600,
                            end_ts=NOW - age,
                            resets_at=HALF_WEEK_RESET + 3600,
                            expected_delta_pct=3,
                            unexplained_delta_pct=9,
                            rate_ratio=4,
                        )
                    },
                )

                self.assertIn(f"(+9.0 pts unexplained, {label} ago)", self.run_plan())
                anomaly = json.loads(self.run_plan("--json"))["fable_anomaly"]
                self.assertEqual(anomaly["age_seconds"], max(0, age))
                self.assertEqual(anomaly["rate_ratio"], 4.0)

    def test_plan_anomaly_falls_back_to_legacy_anomalous_document(self) -> None:
        self.seed(overall=60)
        path = self.profile / "fable-reconcile.json"
        legacy = self.anomaly_snapshot(anomaly=True)
        for document in (legacy, {**legacy, "last_anomaly": None}):
            with self.subTest(document=document):
                self.write_json(path, document)
                self.assertIn("Fable burn anomaly:", self.run_plan())
                self.assertIn("fable_anomaly", json.loads(self.run_plan("--json")))

        for invalid in ({}, "invalid"):
            self.write_json(path, {**legacy, "last_anomaly": invalid})
            self.assert_no_fable_anomaly()

    def test_plan_omits_absent_null_corrupt_and_linked_anomalies(self) -> None:
        self.seed(overall=60, fable=30)
        path = self.profile / "fable-reconcile.json"
        self.assert_no_fable_anomaly()

        self.write_json(path, {"anomaly": False, "last_anomaly": None})
        self.assert_no_fable_anomaly()
        path.write_text("{", encoding="utf-8")
        self.assert_no_fable_anomaly()

        target = path.with_name("other.json")
        self.write_json(target, {"last_anomaly": self.anomaly_snapshot()})
        path.unlink()
        path.symlink_to(target)
        self.assert_no_fable_anomaly()

    def test_plan_omits_stale_wrong_week_and_invalid_anomalies(self) -> None:
        self.seed(overall=60, fable=30)
        path = self.profile / "fable-reconcile.json"
        cases = (
            ("too_old", {"start_ts": NOW - 90000, "end_ts": NOW - 86401}),
            ("too_far_ahead", {"end_ts": NOW + 61}),
            ("reset_passed", {"resets_at": NOW}),
            ("wrong_week", {"resets_at": HALF_WEEK_RESET - 3601}),
            ("epoch_bool", {"start_ts": True}),
            ("epoch_zero", {"start_ts": 0}),
            ("epoch_negative", {"start_ts": -1}),
            ("bad_order", {"start_ts": self.anomaly_snapshot()["end_ts"]}),
            ("oversized_epoch", {"resets_at": OVERSIZED_INT}),
            ("delta_nan", {"observed_delta_pct": float("nan")}),
            ("delta_not_positive", {"observed_delta_pct": 0}),
            ("delta_oversized", {"expected_delta_pct": OVERSIZED_INT}),
            ("delta_negative", {"expected_delta_pct": -1}),
            ("delta_string", {"unexplained_delta_pct": "12"}),
            ("rate_bool", {"rate_ratio": True}),
        )
        for label, overrides in cases:
            with self.subTest(label=label):
                self.write_json(
                    path, {"last_anomaly": self.anomaly_snapshot(**overrides)}
                )
                self.assert_no_fable_anomaly()
                if label == "oversized_epoch":
                    self.assertIsNone(quota.read_fable_anomaly(self.state, NOW))

    def test_non_plan_output_never_reads_or_reports_fable_anomaly(self) -> None:
        self.seed(overall=60, fable=30)
        self.write_json(
            self.profile / "fable-reconcile.json",
            {"last_anomaly": self.anomaly_snapshot()},
        )
        with mock.patch.object(
            quota, "read_fable_anomaly", wraps=quota.read_fable_anomaly
        ) as reader:
            code, plain = self.run_usage([])
            json_code, encoded = self.run_usage(["--json"])

        self.assertEqual((code, json_code), (0, 0))
        reader.assert_not_called()
        self.assertNotIn("Fable burn anomaly:", plain)
        self.assertNotIn("fable_anomaly", json.loads(encoded))

    def test_fable_anomaly_reader_exception_keeps_plan_and_exit_code(self) -> None:
        self.seed(overall=60, fable=30)
        with mock.patch.object(
            quota, "read_fable_anomaly", side_effect=RuntimeError("reader bug")
        ):
            out = self.run_plan()
            payload = json.loads(self.run_plan("--json"))

        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assert_pace_line(
            out, "60% used, pace +10.0 pts", "30% used, pace -20.0 pts"
        )
        self.assertTrue(out.rstrip().endswith("do not create work for quota alone"))
        self.assertNotIn("Fable burn anomaly:", out)
        self.assertNotIn("fable_anomaly", payload)
        self.assertIn("codex", payload["providers"])
        self.assertEqual(payload["claude_main_pace"]["fable"]["utilization"], 30.0)
        self.assertTrue(
            payload["recommendation"].endswith("do not create work for quota alone")
        )

    # -- secondary routing guidance -------------------------------------------

    exhausted_line = (
        "overall is ahead of Fable, but all secondary Claude accounts are exhausted: "
        "keep work on main Claude or another admitted provider until a secondary reset"
    )
    # The last secondary Claude profiles were retired on 2026-12-03, so
    # ``CLAUDE_SECONDARY_PROFILES`` is empty by default. Restore them around each
    # exhaustion test so that logic stays fully covered.
    retired_secondary_profiles = (".claude-account2", ".claude-account5")

    def use_retired_secondaries(self):
        return mock.patch.object(
            quota, "CLAUDE_SECONDARY_PROFILES", self.retired_secondary_profiles
        )

    def seed_secondary(
        self,
        profile: str,
        weekly: float,
        *,
        filename: str = "claude-pick-cache.json",
        captured_at: int = NOW,
        weekly_reset: int = HALF_WEEK_RESET,
        five_hour: dict | None = None,
    ) -> Path:
        directory = self.profile.parent / profile
        directory.mkdir(parents=True, exist_ok=True)
        cache = directory / filename
        self.write_json(
            cache,
            {
                "captured_at": captured_at,
                "seven_day": {"utilization": weekly, "resets_at": weekly_reset},
                "five_hour": five_hour,
            },
        )
        return cache

    def assert_secondary_routing(self, *, exhausted: bool) -> None:
        out = self.run_plan()
        if exhausted:
            self.assertIn(self.exhausted_line, out.splitlines())
            self.assertNotIn("through claude-pick", out)
        else:
            self.assertIn(
                "overall is ahead of Fable: route non-advisor Opus build workers, "
                "helpers, and handovers through claude-pick",
                out.splitlines(),
            )
            self.assertNotIn(self.exhausted_line, out)
        self.assertIn("Fable is lagging its weekly pace", out)

    def test_both_secondaries_exhausted_changes_only_text_guidance(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(".claude-account5", 100)

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=True)
            pace = self.pace_json()
        self.assertEqual(
            set(pace), {"overall", "fable", "overall_ahead_of_fable", "fable_lagging"}
        )
        self.assertIs(pace["overall_ahead_of_fable"], True)

    def test_mixed_secondary_sources_and_windows_can_prove_exhaustion(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(
            ".claude-account2",
            40,
            filename="claude-statusline.json",
            five_hour={"utilization": 99, "resets_at": NOW + 3_600},
        )
        self.seed_secondary(".claude-account5", 100)

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=True)

    def test_healthy_secondary_preserves_routing(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(".claude-account5", 50)

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=False)

    def test_missing_secondary_preserves_routing(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=False)

    def test_expired_secondary_weekly_window_cannot_prove_exhaustion(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(
            ".claude-account5",
            100,
            weekly_reset=NOW,
            five_hour={"utilization": 100, "resets_at": NOW + 3_600},
        )

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=False)

    def test_expired_secondary_five_hour_window_does_not_count(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(
            ".claude-account5", 40, five_hour={"utilization": 100, "resets_at": NOW}
        )

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=False)

    def test_newest_live_secondary_cache_overrides_older_exhaustion(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(
            ".claude-account5",
            100,
            filename="claude-statusline.json",
            captured_at=NOW - 60,
        )
        self.seed_secondary(".claude-account5", 20)

        with self.use_retired_secondaries():
            self.assert_secondary_routing(exhausted=False)

    def test_direct_main_profile_uses_sibling_caches_at_threshold(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 98, captured_at=NOW - 86_400)
        self.seed_secondary(".claude-account5", 98)
        self.seed_secondary(
            ".claude-account5",
            20,
            filename="claude-statusline.json",
            captured_at=NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS + 1,
        )

        with (
            self.use_retired_secondaries(),
            mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(self.profile)}),
        ):
            self.assert_secondary_routing(exhausted=True)

    def test_exhausted_secondaries_do_not_add_guidance_when_overall_is_not_ahead(
        self,
    ) -> None:
        self.seed(overall=30, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(".claude-account5", 100)

        with self.use_retired_secondaries():
            self.assertIs(self.pace_json()["overall_ahead_of_fable"], False)
            self.assertNotIn("overall is ahead of Fable", self.run_plan())

    def test_symlinked_secondary_profile_cannot_prove_exhaustion(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        directory = self.seed_secondary(".claude-account5", 100).parent
        decoy = directory.rename(self.state / "decoy-profile")
        directory.symlink_to(decoy, target_is_directory=True)

        with self.use_retired_secondaries():
            self.assertFalse(quota.all_secondary_claude_exhausted(self.state, NOW))
            self.assert_secondary_routing(exhausted=False)

    def test_symlinked_secondary_cache_cannot_prove_exhaustion(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        cache = self.seed_secondary(".claude-account5", 100)
        decoy = cache.rename(self.state / "decoy.json")
        cache.symlink_to(decoy)

        with self.use_retired_secondaries():
            self.assertFalse(quota.all_secondary_claude_exhausted(self.state, NOW))
            self.assert_secondary_routing(exhausted=False)

    # -- retired secondary profiles (default) ---------------------------------

    def test_default_has_no_secondary_profiles(self) -> None:
        self.assertEqual(quota.CLAUDE_SECONDARY_PROFILES, ())
        self.assertEqual(quota.CLAUDE_MAIN_PROFILE_DIRNAME, ".claude-account6")

    def test_retired_secondaries_exhausted_caches_do_not_change_default_guidance(
        self,
    ) -> None:
        self.seed(overall=60, fable=30)
        self.seed_secondary(".claude-account2", 100)
        self.seed_secondary(".claude-account5", 100)

        self.assertFalse(quota.all_secondary_claude_exhausted(self.state, NOW))
        out = self.run_plan()
        self.assertNotIn("through claude-pick", out)
        self.assertNotIn(self.exhausted_line, out)
        self.assertNotIn("overall is ahead of Fable", out)
        self.assertIn("Fable is lagging its weekly pace", out)
        self.assertIs(self.pace_json()["overall_ahead_of_fable"], True)

    def test_pace_lines_omit_secondary_guidance_only_without_profiles(self) -> None:
        pace = quota.ClaudeMainPace(
            overall=quota.ClaudePaceReading(
                utilization=60.0,
                elapsed_percent=50.0,
                pace_points=10.0,
                observed_at=NOW,
                resets_at=HALF_WEEK_RESET,
            ),
            fable=quota.ClaudePaceReading(
                utilization=30.0,
                elapsed_percent=50.0,
                pace_points=-20.0,
                observed_at=NOW,
                resets_at=HALF_WEEK_RESET,
            ),
        )

        # ``overall_ahead_of_fable`` and ``fable_lagging`` are derived properties.
        self.assertIs(pace.overall_ahead_of_fable, True)
        self.assertIs(pace.fable_lagging, True)
        default_lines = quota._claude_main_pace_lines(pace, secondary_exhausted=True)
        self.assertEqual(
            default_lines,
            [
                (
                    "Main Claude weekly pace: overall 60% used, pace +10.0 pts; "
                    "Fable 30% used, pace -20.0 pts"
                ),
                (
                    "Fable is lagging its weekly pace: work down ready, verifiable, "
                    "zero-debt Fable jobs while the surplus guardrails hold"
                ),
            ],
        )
        with self.use_retired_secondaries():
            healthy = "\n".join(quota._claude_main_pace_lines(pace))
            exhausted = "\n".join(
                quota._claude_main_pace_lines(pace, secondary_exhausted=True)
            )
        self.assertIn("through claude-pick", healthy)
        self.assertNotIn("until a secondary reset", healthy)
        self.assertIn(self.exhausted_line, exhausted)
        self.assertNotIn("through claude-pick", exhausted)


if __name__ == "__main__":
    unittest.main()


def test_usage_help_and_invalid_flag_leave_provider_modules_unloaded() -> None:
    import subprocess
    import sys

    probe = """\
import sys
import herdr_model_lanes as quota

providers = {'antigravity_usage', 'cursor_usage', 'gemini_app_usage',
             'glm_usage', 'kimi_usage'}
assert not providers.intersection(sys.modules), providers.intersection(sys.modules)
code = quota.main(['ag', 'usage', sys.argv[1]])
assert not providers.intersection(sys.modules), providers.intersection(sys.modules)
raise SystemExit(code)
"""
    usage_line = (
        b"usage: ag usage [-h] [--json] [--refresh]\n"
        b"                [--plan | --providers PROVIDER [PROVIDER ...]]\n"
    )
    help_text = b"""usage: ag usage [-h] [--json] [--refresh]
                [--plan | --providers PROVIDER [PROVIDER ...]]

Print one row per configured provider with remaining percentage and reset
time. Providers: Codex, Claude, Grok, GLM, Antigravity, Kimi Code, Cursor. A
failed provider shows n/a with its error; the exit code is nonzero only if
every provider fails. --plan marks each row unknown, conserve, on_pace, or
surplus. For surplus, work down the ready, verifiable job list; do not create
work for quota alone. Capacity is not demand.

options:
  -h, --help            show this help message and exit
  --json                Emit a stable machine-readable object instead of rows
  --refresh             Bypass each reader's cache and query the provider now
  --plan                Add planning states and a quota-capacity
                        recommendation
  --providers PROVIDER [PROVIDER ...]
                        Read only the selected quota rows, without the Gemini
                        web app. Choices: codex, claude, grok, glm,
                        antigravity, antigravity_claude, kimi, cursor
"""
    for flag, code, stdout, stderr in (
        ("--help", 0, help_text, b""),
        (
            "--bogus",
            2,
            b"",
            usage_line + b"ag usage: error: unrecognized arguments: --bogus\n",
        ),
    ):
        result = subprocess.run(
            [sys.executable, "-B", "-c", probe, flag],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "COLUMNS": "80"},
            capture_output=True,
            check=False,
        )
        assert result.returncode == code, result.stderr
        assert result.stdout == stdout
        assert result.stderr == stderr
