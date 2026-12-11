import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import ClassVar
from unittest import mock
from urllib.error import URLError

import antigravity_usage as helper
from antigravity_cli_source import parse_usage

SYNTHETIC_CSRF = "synthetic-csrf-token-for-tests"
FIXTURES = Path("tests/fixtures/antigravity")
NATIVE_FIXTURE = Path("tests/fixtures/agy-usage-native.json")
APP_PS = (
    "42389 /Applications/Antigravity.app/Contents/Resources/bin/language_server "
    f"--csrf_token {SYNTHETIC_CSRF} --app_data_dir antigravity --https_server_port 0\n"
)
IDE_PS = (
    "50001 /Applications/Antigravity IDE.app/language_server "
    f"--csrf_token {SYNTHETIC_CSRF} --app_data_dir antigravity-ide\n"
)
AGY_PS = "61001 /Users/terry/.local/bin/agy --print-timeout 10m0s\n"
PROFILED_AGY_PS = (
    "321 S /usr/local/bin/agy --gemini_dir=/synthetic/explicit-pro/.gemini\n"
)
LSOF = "language_ 42389 terry 7u IPv4 0x1 0t0 TCP 127.0.0.1:63842 (LISTEN)\n"


def setUpModule() -> None:
    """Legacy suites read an unselected HOME, never the launching operator's."""
    home = tempfile.TemporaryDirectory(prefix="herdr-legacy-home-")
    unittest.addModuleCleanup(home.cleanup)
    patcher = mock.patch.dict(os.environ, {"HOME": home.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit: int) -> bytes:
        return json.dumps(self.payload).encode()


class ParseTests(unittest.TestCase):
    def test_accepts_weekly_gemini_fixture(self) -> None:
        payload = json.loads(
            (FIXTURES / "quota-summary-weekly.json").read_text(encoding="utf-8")
        )

        window = helper.parse_quota_summary(payload)

        self.assertEqual(
            window,
            {
                "gemini": {
                    "used_percent": 58,
                    "remaining_percent": 42,
                    "resets_at": "2026-08-29T10:10:41Z",
                    "window_seconds": helper.WEEKLY_WINDOW_SECONDS,
                },
                "gemini_weekly": {
                    "used_percent": 58,
                    "remaining_percent": 42,
                    "resets_at": "2026-08-29T10:10:41Z",
                    "window_seconds": helper.WEEKLY_WINDOW_SECONDS,
                },
                "third_party": {
                    "used_percent": 0,
                    "remaining_percent": 100,
                    "resets_at": "2026-08-29T10:10:41Z",
                    "window_seconds": helper.WEEKLY_WINDOW_SECONDS,
                },
                "third_party_weekly": {
                    "used_percent": 0,
                    "remaining_percent": 100,
                    "resets_at": "2026-08-29T10:10:41Z",
                    "window_seconds": helper.WEEKLY_WINDOW_SECONDS,
                },
            },
        )

    def test_picks_most_constrained_gemini_bucket(self) -> None:
        payload = json.loads(
            (FIXTURES / "quota-summary-nested.json").read_text(encoding="utf-8")
        )

        window = helper.parse_quota_summary(payload)

        self.assertEqual(window["gemini"]["remaining_percent"], 80)
        self.assertEqual(
            window["gemini"]["window_seconds"], helper.FIVE_HOUR_WINDOW_SECONDS
        )
        self.assertEqual(window["gemini"]["resets_at"], "2026-08-22T14:10:41Z")
        self.assertNotIn("third_party", window)

    def test_picks_tightest_third_party_bucket(self) -> None:
        payload = {
            "response": {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "bucketId": "gemini-weekly",
                                "window": "weekly",
                                "remainingFraction": 0.42,
                                "resetTime": "2026-08-29T10:10:41Z",
                            }
                        ],
                    },
                    {
                        "displayName": "Claude and GPT models",
                        "buckets": [
                            {
                                "bucketId": "3p-weekly",
                                "window": "weekly",
                                "remainingFraction": 0.7,
                                "resetTime": "2026-08-29T10:10:41Z",
                            },
                            {
                                "bucketId": "3p-5h",
                                "window": "five_hour",
                                "remainingFraction": 0.5,
                                "resetTime": "2026-08-22T14:10:41Z",
                            },
                        ],
                    },
                ]
            }
        }

        window = helper.parse_quota_summary(payload)

        self.assertEqual(window["third_party"]["used_percent"], 50)
        self.assertEqual(window["third_party"]["remaining_percent"], 50)
        self.assertEqual(
            window["third_party"]["window_seconds"], helper.FIVE_HOUR_WINDOW_SECONDS
        )
        self.assertEqual(window["third_party"]["resets_at"], "2026-08-22T14:10:41Z")

    def test_keeps_the_tightest_bucket_per_pool_and_duration(self) -> None:
        weekly_reset = "2026-08-29T10:10:41Z"
        session_reset = "2026-08-22T14:10:41Z"
        expected = {}
        groups = []
        for name, pool, weekly, session in (
            ("Gemini Models", "gemini", 85, 70),
            ("Claude and GPT models", "third_party", 54, 63),
        ):
            buckets = []
            for suffix, label, remaining, reset, seconds in (
                (
                    "weekly",
                    "weekly",
                    weekly,
                    weekly_reset,
                    helper.WEEKLY_WINDOW_SECONDS,
                ),
                (
                    "session",
                    "5h",
                    session,
                    session_reset,
                    helper.FIVE_HOUR_WINDOW_SECONDS,
                ),
            ):
                buckets.extend(
                    {"window": label, "remainingFraction": fraction, "resetTime": reset}
                    for fraction in (0.98, remaining / 100)
                )
                expected[f"{pool}_{suffix}"] = {
                    "used_percent": 100 - remaining,
                    "remaining_percent": remaining,
                    "resets_at": reset,
                    "window_seconds": seconds,
                }
            groups.append({"displayName": name, "buckets": buckets})
        expected["gemini"] = expected["gemini_session"]
        expected["third_party"] = expected["third_party_weekly"]

        self.assertEqual(
            helper.parse_quota_summary({"response": {"groups": groups}}), expected
        )

    def test_third_party_group_detection(self) -> None:
        for name in (
            "Claude and GPT models",
            "Third-party models",
            "3P Pool",
            "Claude Opus and Sonnet",
            "gpt",
        ):
            self.assertTrue(helper._is_third_party_group(name), name)
        for name in ("Gemini Models", "Grok Models", "", None, 42):
            self.assertFalse(helper._is_third_party_group(name), name)

    def test_unreadable_third_party_reset_never_costs_the_gemini_window(self) -> None:
        payload = {
            "response": {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "bucketId": "gemini-weekly",
                                "remainingFraction": 0.42,
                                "resetTime": "2026-08-29T10:10:41Z",
                            }
                        ],
                    },
                    {
                        "displayName": "Claude and GPT models",
                        "buckets": [
                            {
                                "bucketId": "3p-weekly",
                                "remainingFraction": 0.5,
                                "resetTime": "not a timestamp",
                            }
                        ],
                    },
                ]
            }
        }

        window = helper.parse_quota_summary(payload)

        self.assertEqual(window["gemini"]["remaining_percent"], 42)
        self.assertNotIn("third_party", window)

    def test_rejects_missing_gemini_group(self) -> None:
        with self.assertRaisesRegex(helper.AntigravityUsageError, "Gemini"):
            helper.parse_quota_summary({"response": {"groups": []}})

    def test_rejects_out_of_range_fraction(self) -> None:
        payload = {
            "response": {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "bucketId": "gemini-weekly",
                                "remainingFraction": 1.5,
                                "resetTime": "2026-08-29T10:10:41Z",
                            }
                        ],
                    }
                ]
            }
        }
        with self.assertRaisesRegex(helper.AntigravityUsageError, "Gemini"):
            helper.parse_quota_summary(payload)


class DiscoveryTests(unittest.TestCase):
    def test_discovers_app_language_server_and_skips_ide(self) -> None:
        servers = helper.discover_servers(
            ps_output=APP_PS + IDE_PS,
            lsof_for_pid=lambda _pid: LSOF,
        )

        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0].kind, "app")
        self.assertEqual(servers[0].port, 63842)
        self.assertEqual(servers[0].csrf_token, SYNTHETIC_CSRF)

    def test_discovers_running_agy_without_csrf(self) -> None:
        servers = helper.discover_servers(
            ps_output=AGY_PS,
            lsof_for_pid=lambda _pid: LSOF,
        )

        self.assertEqual(servers[0].kind, "cli")
        self.assertIsNone(servers[0].csrf_token)

    def test_discovery_skips_both_cli_profile_forms_before_lsof(self) -> None:
        lsof_for_pid = mock.Mock(return_value=LSOF)
        servers = helper.discover_servers(
            ps_output=(
                PROFILED_AGY_PS
                + "322 S /usr/local/bin/agy --gemini_dir /synthetic/explicit-pro/.gemini\n"
                + AGY_PS
                + APP_PS
            ),
            lsof_for_pid=lsof_for_pid,
        )

        self.assertEqual(
            lsof_for_pid.call_args_list, [mock.call(61001), mock.call(42389)]
        )
        self.assertEqual([server.kind for server in servers], ["app", "cli"])

    @mock.patch.object(helper, "_native_launcher_available", return_value=False)
    def test_legacy_probe_accepts_app_but_not_ide_or_profiled_cli(
        self, _native_available: mock.Mock
    ) -> None:
        self.assertTrue(
            helper.probe_available(ps_output=APP_PS, lsof_for_pid=lambda _pid: LSOF)
        )
        self.assertFalse(
            helper.probe_available(
                ps_output=IDE_PS + PROFILED_AGY_PS, lsof_for_pid=lambda _pid: LSOF
            )
        )

    def test_probe_prefers_executable_launcher_and_discovers_when_unusable(
        self,
    ) -> None:
        home = tempfile.TemporaryDirectory(prefix="herdr-native-home-")
        self.addCleanup(home.cleanup)
        launcher = Path(home.name) / ".local" / "bin" / "agy"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/bin/sh\nexit 2\n", encoding="ascii")
        launcher.chmod(0o755)
        with (
            mock.patch.dict(os.environ, {"HOME": home.name}),
            mock.patch.object(
                helper, "discover_servers", wraps=helper.discover_servers
            ) as discover,
        ):
            # An executable launcher counts even if there are no running servers.
            self.assertTrue(helper.probe_available(ps_output=""))
            discover.assert_not_called()
            # A launcher the user cannot run is no launcher at all.
            launcher.chmod(0o644)
            self.assertTrue(
                helper.probe_available(ps_output=APP_PS, lsof_for_pid=lambda _pid: LSOF)
            )
            self.assertFalse(helper.probe_available(ps_output=""))
            self.assertEqual(discover.call_count, 2)

    @mock.patch.object(helper, "_native_launcher_available", return_value=False)
    def test_legacy_probe_is_false_without_launcher_or_server(
        self, _native_available: mock.Mock
    ) -> None:
        self.assertFalse(
            helper.probe_available(
                ps_output=APP_PS + IDE_PS, lsof_for_pid=lambda _pid: ""
            )
        )
        self.assertFalse(helper.probe_available(ps_output=""))

    def test_skips_app_server_without_csrf(self) -> None:
        line = (
            "42389 /Applications/Antigravity.app/bin/language_server "
            "--app_data_dir antigravity\n"
        )
        servers = helper.discover_servers(
            ps_output=line, lsof_for_pid=lambda _pid: LSOF
        )
        self.assertEqual(servers, [])


class StoppedProcessTests(unittest.TestCase):
    """``ps -o pid=,stat=,command=`` listings skip stopped or zombie lines."""

    def test_stopped_and_zombie_agy_lines_are_skipped(self) -> None:
        lines = [
            "61001 Tl /Users/terry/.local/bin/agy --print-timeout 10m0s",
            "61002 T agy",
            "61003 Z /usr/local/bin/agy statusline",
            "61004 Z+ agy --print-timeout 10m0s",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertIsNone(helper.parse_language_server_line(line))

    def test_stopped_and_zombie_language_server_lines_are_skipped(self) -> None:
        command = APP_PS.strip().split(None, 1)[1]
        for stat in ("T", "Tl", "Z", "Z+"):
            with self.subTest(stat=stat):
                self.assertIsNone(
                    helper.parse_language_server_line(f"42389 {stat} {command}")
                )

    def test_running_state_lines_are_kept(self) -> None:
        for stat in ("Sl+", "S", "R+", "R"):
            with self.subTest(stat=stat):
                parsed = helper.parse_language_server_line(
                    f"61001 {stat} /Users/terry/.local/bin/agy --print-timeout 10m0s"
                )
                self.assertEqual(parsed, (61001, None, "cli"))
        command = APP_PS.strip().split(None, 1)[1]
        parsed = helper.parse_language_server_line(f"42389 Sl+ {command}")
        self.assertEqual(parsed, (42389, SYNTHETIC_CSRF, "app"))

    def test_legacy_two_field_lines_still_parse(self) -> None:
        self.assertEqual(
            helper.parse_language_server_line(AGY_PS), (61001, None, "cli")
        )
        self.assertEqual(
            helper.parse_language_server_line(APP_PS), (42389, SYNTHETIC_CSRF, "app")
        )
        self.assertIsNone(helper.parse_language_server_line(IDE_PS))

    def test_state_token_without_a_command_is_skipped(self) -> None:
        for line in ("61005 Z+", "61005 Tl", "61005"):
            with self.subTest(line=line):
                self.assertIsNone(helper.parse_language_server_line(line))

    def test_discovery_never_probes_a_stopped_process(self) -> None:
        probed: list[int] = []

        def lsof_for_pid(pid: int) -> str:
            probed.append(pid)
            return LSOF

        servers = helper.discover_servers(
            ps_output=(
                "61001 T /Users/terry/.local/bin/agy --print-timeout 10m0s\n"
                "61002 Z+ /Users/terry/.local/bin/agy --print-timeout 10m0s\n"
                "61003 Sl+ /Users/terry/.local/bin/agy --print-timeout 10m0s\n"
            ),
            lsof_for_pid=lsof_for_pid,
        )

        self.assertEqual([server.pid for server in servers], [61003])
        self.assertEqual(probed, [61003])


class FetchTests(unittest.TestCase):
    def test_posts_csrf_and_returns_normalized_window(self) -> None:
        payload = json.loads(
            (FIXTURES / "quota-summary-weekly.json").read_text(encoding="utf-8")
        )
        captured: dict[str, object] = {}

        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["csrf"] = next(
                (
                    value
                    for _name, value in request.header_items()
                    if "csrf" in _name.lower()
                ),
                None,
            )
            captured["timeout"] = timeout
            return FakeResponse(payload)

        server = helper.LocalServer(42389, 63842, SYNTHETIC_CSRF, "app")
        window = helper.fetch_quota(server, opener=opener)

        self.assertEqual(window["gemini"]["remaining_percent"], 42)
        self.assertIn("127.0.0.1:63842", str(captured["url"]))
        self.assertEqual(captured["csrf"], SYNTHETIC_CSRF)

    def test_errors_do_not_echo_csrf(self) -> None:
        def opener(request, timeout):
            raise URLError("timed out")

        server = helper.LocalServer(42389, 63842, SYNTHETIC_CSRF, "app")
        with self.assertRaises(helper.AntigravityUsageError) as raised:
            helper.fetch_quota(server, opener=opener)

        self.assertNotIn(SYNTHETIC_CSRF, str(raised.exception))

    def test_refuses_non_loopback_url(self) -> None:
        request = urllib.request.Request("https://example.invalid/quota")
        with self.assertRaisesRegex(helper.AntigravityUsageError, "non-loopback"):
            helper._open(request, 1)


class MainTests(unittest.TestCase):
    NATIVE_WINDOWS: ClassVar[dict] = {
        "gemini": {
            "used_percent": 2,
            "remaining_percent": 98,
            "resets_at": "2026-12-04T03:02:20Z",
            "window_seconds": 18_000,
        },
        "gemini_weekly": {
            "used_percent": 2,
            "remaining_percent": 98,
            "resets_at": "2026-12-10T08:06:45Z",
            "window_seconds": 604_800,
        },
        "gemini_session": {
            "used_percent": 2,
            "remaining_percent": 98,
            "resets_at": "2026-12-04T03:02:20Z",
            "window_seconds": 18_000,
        },
        "third_party": {
            "used_percent": 0,
            "remaining_percent": 100,
            "resets_at": None,
            "window_seconds": 604_800,
        },
        "third_party_weekly": {
            "used_percent": 0,
            "remaining_percent": 100,
            "resets_at": None,
            "window_seconds": 604_800,
        },
        "third_party_session": {
            "used_percent": 0,
            "remaining_percent": 100,
            "resets_at": None,
            "window_seconds": 18_000,
        },
    }

    def _native_windows(self) -> dict:
        captured = NATIVE_FIXTURE.read_text(encoding="utf-8")
        return parse_usage(json.loads(captured))

    def test_without_executable_launcher_app_or_unprofiled_cli_returns_quota(
        self,
    ) -> None:
        payload = json.loads(
            (FIXTURES / "quota-summary-weekly.json").read_text(encoding="utf-8")
        )
        for ps_output in (APP_PS, AGY_PS):
            with (
                self.subTest(ps_output=ps_output),
                mock.patch.object(
                    helper, "_native_launcher_available", return_value=False
                ),
                mock.patch.object(helper, "fetch_native_cli") as native,
                mock.patch.object(helper, "_run", side_effect=[ps_output, LSOF]),
                mock.patch.object(
                    helper, "_open", return_value=FakeResponse(payload)
                ) as local,
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
            ):
                self.assertEqual(helper.main(), 0)
                native.assert_not_called()
                local.assert_called_once()
                self.assertNotIn(SYNTHETIC_CSRF, stdout.getvalue())
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(
                    json.loads(stdout.getvalue()), helper.parse_quota_summary(payload)
                )

    def test_default_main_prints_native_cli_windows_without_local_fallback(
        self,
    ) -> None:
        with (
            mock.patch.object(helper, "_native_launcher_available", return_value=True),
            mock.patch.object(
                helper, "fetch_native_cli", return_value=self._native_windows()
            ) as native,
            mock.patch.object(
                helper,
                "fetch_from_local",
                side_effect=AssertionError("unexpected local server read"),
            ) as local,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = helper.main()

        self.assertEqual(rc, 0)
        native.assert_called_once_with()
        local.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertNotIn("source", payload)
        self.assertEqual(payload, self.NATIVE_WINDOWS)

    def test_valid_public_pro_marker_changes_nothing(self) -> None:
        # The deleted selector file is ignored: the reading carries no stamp.
        home = tempfile.TemporaryDirectory(prefix="herdr-marker-home-")
        self.addCleanup(home.cleanup)
        marker = (
            Path(home.name) / ".config" / "herdr-model-lanes" / "antigravity-public-pro"
        )
        marker.parent.mkdir(parents=True)
        marker.write_text("public-pro\n", encoding="ascii")
        marker.chmod(0o600)
        with (
            mock.patch.dict(os.environ, {"HOME": home.name}),
            mock.patch.object(helper, "_native_launcher_available", return_value=True),
            mock.patch.object(
                helper, "fetch_native_cli", return_value=self._native_windows()
            ) as native,
            mock.patch.object(
                helper,
                "fetch_from_local",
                side_effect=AssertionError("unexpected local server read"),
            ) as local,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = helper.main()

        self.assertEqual(rc, 0)
        native.assert_called_once_with()
        local.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertNotIn("source", payload)
        self.assertEqual(payload, self.NATIVE_WINDOWS)

    def test_installed_launcher_failures_do_not_probe_responding_local_servers(
        self,
    ) -> None:
        payload = json.loads(
            (FIXTURES / "quota-summary-weekly.json").read_text(encoding="utf-8")
        )
        detail = b"synthetic launcher detail"
        for result, message in (
            (subprocess.CompletedProcess([], 1, stdout=detail), "usage failed"),
            (subprocess.TimeoutExpired([], 9, output=detail), "timed out"),
            (
                subprocess.CompletedProcess([], 0, stdout=detail),
                "returned invalid JSON",
            ),
            (
                subprocess.CompletedProcess([], 0, stdout=b"{}"),
                "returned unexpected quota data",
            ),
        ):
            with (
                self.subTest(message=message),
                mock.patch.object(
                    helper, "_native_launcher_available", return_value=True
                ),
                mock.patch.object(subprocess, "run", side_effect=[result]) as native,
                mock.patch.object(
                    helper, "_run", side_effect=[PROFILED_AGY_PS + APP_PS, LSOF, LSOF]
                ) as discovery_command,
                mock.patch.object(
                    helper, "_open", return_value=FakeResponse(payload)
                ) as local,
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
            ):
                self.assertEqual(helper.main(), 1)
                native.assert_called_once()
                self.assertEqual(
                    native.call_args.args[0],
                    [str(Path.home() / helper.NATIVE_LAUNCHER), "usage", "--json"],
                )
                discovery_command.assert_not_called()
                local.assert_not_called()
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(
                    stderr.getvalue(),
                    f"antigravity usage error: Antigravity native CLI {message}\n",
                )

    def test_without_executable_launcher_reports_local_failure(self) -> None:
        with (
            mock.patch.object(helper, "_native_launcher_available", return_value=False),
            mock.patch.object(helper, "fetch_native_cli") as native,
            mock.patch.object(
                helper,
                "fetch_from_local",
                side_effect=helper.AntigravityUsageError(
                    "no local Antigravity quota server is running"
                ),
            ),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = helper.main()

        self.assertEqual(rc, 1)
        native.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(),
            "antigravity usage error: no local Antigravity quota server is running\n",
        )


class ProMainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.run_launcher = self.enterContext(mock.patch.object(subprocess, "run"))
        self.stdout = self.enterContext(
            mock.patch("sys.stdout", new_callable=io.StringIO)
        )
        self.stderr = self.enterContext(
            mock.patch("sys.stderr", new_callable=io.StringIO)
        )
        for name in (
            "_native_launcher_available",
            "fetch_from_local",
            "discover_servers",
        ):
            forbidden = self.enterContext(mock.patch.object(helper, name))
            self.addCleanup(forbidden.assert_not_called)

    def _assert_pro_unavailable(self) -> None:
        self.assertEqual(helper.main(["--profile", "pro"]), 1)
        self.run_launcher.assert_called_once()
        self.assertIn("--vivesca-profile=pro", self.run_launcher.call_args.args[0])
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(
            self.stderr.getvalue(),
            "antigravity usage error: Antigravity Gemini Pro quota unavailable\n",
        )

    def test_pro_native_failure_never_retries_or_uses_loopback(self) -> None:
        self.run_launcher.return_value = subprocess.CompletedProcess(
            [], 1, stdout=b"synthetic native error detail"
        )

        self._assert_pro_unavailable()

    def test_pro_requires_gemini_even_when_third_party_is_available(self) -> None:
        payload = json.loads(NATIVE_FIXTURE.read_text(encoding="utf-8"))
        groups = payload["command"]["data"]["groups"]
        groups[:] = [group for group in groups if group["name"] != "Gemini Models"]
        self.run_launcher.return_value = subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(payload).encode()
        )

        self._assert_pro_unavailable()

    def test_only_the_exact_pro_selector_is_accepted(self) -> None:
        invalid_args = (
            ["--profile"],
            ["--profile", "ordinary"],
            ["--profile=pro"],
            ["--profile", "pro", "--profile", "pro"],
            ["--profile", "pro", "synthetic unknown argument"],
        )
        for args in invalid_args:
            with self.subTest(args=args):
                self.assertEqual(helper.main(args), 2)
        self.run_launcher.assert_not_called()
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(
            self.stderr.getvalue(),
            "usage: antigravity_usage.py [--profile pro]\n" * len(invalid_args),
        )


if __name__ == "__main__":
    unittest.main()
