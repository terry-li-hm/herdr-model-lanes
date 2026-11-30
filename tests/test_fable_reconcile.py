import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
from unittest import mock

import fable_reconcile as reconcile

START_TS = 1_795_478_400
HOUR = 3600
END_TS = START_TS + HOUR
WEEK = 7 * 24 * HOUR
CLI = Path(__file__).resolve().parents[1] / "fable_reconcile.py"


def _assistant(
    message_id=None,
    *,
    timestamp=START_TS + 1,
    model="claude-fable-5",
    input_tokens=5,
    cache_creation_tokens=0,
    cache_read_tokens=0,
    output_tokens=0,
):
    message = {
        "model": model,
        "usage": {
            "input_tokens": input_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "cache_read_input_tokens": cache_read_tokens,
            "output_tokens": output_tokens,
        },
    }
    if message_id is not None:
        message["id"] = message_id
    return {
        "type": "assistant",
        "timestamp": datetime.fromtimestamp(timestamp, UTC).isoformat(),
        "message": message,
    }


def _user(content, session_id="session"):
    return {"type": "user", "sessionId": session_id, "message": {"content": content}}


def _write_transcript(path, entries, *, mtime=END_TS):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        for entry in entries:
            line = entry if isinstance(entry, bytes) else json.dumps(entry).encode()
            handle.write(line + b"\n")
    os.utime(path, (mtime, mtime))
    return path


def run_replay_proof(directory):
    """Run the real CLI against five consecutive, synthetic meter intervals."""
    projects_dir = directory / "projects"
    intervals_path = directory / "intervals.json"
    reset_ts = START_TS + 5 * HOUR
    readings = [3, 4, 16, 32, 44, 0]
    output_counts = [4_000, 6_000, 10_000, 13_000]
    intervals = []
    for index, (previous, current) in enumerate(pairwise(readings)):
        start_ts = START_TS + index * HOUR
        end_ts = start_ts + HOUR
        intervals.append(
            {
                "start_ts": start_ts,
                "end_ts": end_ts,
                "previous_utilization": previous,
                "current_utilization": current,
                "resets_at": reset_ts if current else reset_ts + WEEK,
            }
        )
        if current:
            session_id = f"interactive-{index + 1}"
            entries = [_user("Review a small change.", session_id)]
            entries.extend(
                _assistant(
                    f"msg-{turn}",
                    timestamp=start_ts + 60 * (turn + 1),
                    cache_creation_tokens=10_000,
                    cache_read_tokens=20_000,
                    output_tokens=output_counts[index],
                )
                for turn in range(10)
            )
            _write_transcript(
                projects_dir / "fixture-project" / f"{session_id}.jsonl",
                entries,
                mtime=end_ts,
            )
    intervals_path.write_text(json.dumps(intervals), encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--replay-intervals",
            str(intervals_path),
            "--projects-dir",
            str(projects_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.projects = Path(temporary.name) / "projects"

    def scan(self):
        return reconcile.scan_fable_transcripts(self.projects, START_TS, END_TS)

    def test_estimate_uses_all_calibrated_costs(self):
        self.assertEqual(reconcile.estimate_fable_pct(0, 0, 0), 0.0)
        self.assertAlmostEqual(reconcile.estimate_fable_pct(1_000_000, 0, 0), 0.659)
        self.assertAlmostEqual(reconcile.estimate_fable_pct(0, 1_000_000, 0), 0.029)
        self.assertAlmostEqual(reconcile.estimate_fable_pct(0, 0, 1_000_000), 12.928)
        self.assertAlmostEqual(
            reconcile.estimate_fable_pct(2_000_000, 3_000_000, 500_000), 7.869
        )

    def test_scans_recursively_and_counts_only_last_usage_per_message_per_file(self):
        project = self.projects / "project"
        _write_transcript(
            project / "parent.jsonl",
            [
                _assistant("shared-id", output_tokens=12_000),
                _assistant(
                    "shared-id",
                    timestamp=END_TS,
                    model="Claude-FABLE-5",
                    input_tokens=7,
                    cache_creation_tokens=20_000,
                    cache_read_tokens=100_000,
                    output_tokens=10_000,
                ),
                _assistant(timestamp=START_TS, output_tokens=4_000),
                _assistant(output_tokens=6_000),
                _assistant(model="claude-opus-4", output_tokens=100_000),
                _assistant(timestamp=START_TS - 0.01, output_tokens=100_000),
                _assistant(timestamp=END_TS + 0.01, output_tokens=100_000),
                _assistant("crosses-end", output_tokens=100_000),
                _assistant("crosses-end", timestamp=END_TS + 1, output_tokens=200_000),
            ],
        )
        _write_transcript(
            project / "parent" / "subagents" / "agent-01.jsonl",
            [_assistant("shared-id", output_tokens=30_000)],
        )
        result = self.scan()
        self.assertEqual(result["turns"], 4)
        self.assertEqual(result["input_tokens"], 22)
        self.assertEqual(result["cache_creation_tokens"], 20_000)
        self.assertEqual(result["cache_read_tokens"], 100_000)
        self.assertEqual(result["output_tokens"], 50_000)
        self.assertAlmostEqual(result["expected_delta_pct"], 0.66248)
        self.assertEqual(
            [session["session_id"] for session in result["top_sessions"]],
            ["agent-01", "parent"],
        )
        self.assertEqual(result["top_sessions"][1]["turns"], 3)

    def test_tolerates_missing_projects_and_skips_unreadable_stale_or_linked_files(
        self,
    ):
        empty = {
            "turns": 0,
            "input_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "expected_delta_pct": 0.0,
            "top_sessions": [],
        }
        self.assertEqual(self.scan(), empty)
        old = _write_transcript(
            self.projects / "old.jsonl",
            [_assistant()],
            mtime=START_TS - HOUR - 1,
        )
        unreadable = _write_transcript(
            self.projects / "unreadable.jsonl", [_assistant()]
        )
        _write_transcript(self.projects / "ignored.txt", [_assistant()])
        _write_transcript(
            self.projects / "cutoff.jsonl",
            [_assistant(output_tokens=1)],
            mtime=START_TS - HOUR,
        )
        (self.projects / "link.jsonl").symlink_to(old)
        real_open = Path.open
        opened = []

        def selective_open(path, *args, **kwargs):
            opened.append(path.name)
            if path == unreadable:
                raise PermissionError("synthetic unreadable transcript")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", selective_open):
            result = self.scan()
        self.assertEqual(opened, ["cutoff.jsonl", "unreadable.jsonl"])
        self.assertEqual(result["turns"], 1)
        self.assertEqual(result["output_tokens"], 1)

    def test_ignores_malformed_lines_and_fields_without_losing_valid_turns(self):
        invalid_timestamp = _assistant("bad-time", output_tokens=10)
        invalid_timestamp["timestamp"] = "not a timestamp"
        offset_timestamp = _assistant(
            "good",
            input_tokens=True,
            cache_creation_tokens=-1,
            cache_read_tokens="20",
            output_tokens=10,
        )
        utc_timestamp = datetime.fromisoformat(offset_timestamp["timestamp"])
        offset_timestamp["timestamp"] = utc_timestamp.astimezone(
            timezone(timedelta(hours=1))
        ).isoformat()
        _write_transcript(
            self.projects / "malformed.jsonl",
            [
                b"{",
                b"\xff\xfe\xff",
                None,
                [],
                {"type": "assistant", "message": []},
                invalid_timestamp,
                _assistant(model=17, output_tokens=10),
                offset_timestamp,
            ],
        )
        result = self.scan()
        self.assertEqual(result["turns"], 1)
        self.assertEqual(result["output_tokens"], 10)
        for field in ("input_tokens", "cache_creation_tokens", "cache_read_tokens"):
            self.assertEqual(result[field], 0)

    def test_uses_first_non_command_user_text_as_a_bounded_preview(self):
        preview = "Explain this\nchange: " + "example " * 30
        _write_transcript(
            self.projects / "filename.jsonl",
            [
                _user("/clear"),
                _user(
                    "<command-name>/help</command-name>\n<command-args></command-args>"
                ),
                _user([{"type": "tool_result", "content": "not a prompt"}]),
                _user([{"type": "text", "text": "<local-command-stdout>done"}]),
                _user([{"type": "text", "text": preview}, {"type": "image"}]),
                _user("Later text"),
                _assistant("turn", output_tokens=100),
            ],
        )
        session = self.scan()["top_sessions"][0]
        self.assertEqual(session["session_id"], "session")
        self.assertEqual(session["prompt_preview"], " ".join(preview.split())[:120])
        self.assertEqual(len(session["prompt_preview"]), 120)

    def test_limits_ranked_sessions_to_five_and_totals_include_others(self):
        for index in reversed(range(8)):
            _write_transcript(
                self.projects / f"session-{index}.jsonl",
                [_assistant(output_tokens=100 * (index // 2))],
            )
        result = self.scan()
        self.assertEqual(result["turns"], 8)
        self.assertEqual(result["output_tokens"], 1200)
        self.assertEqual(
            [session["session_id"] for session in result["top_sessions"]],
            ["session-6", "session-7", "session-4", "session-5", "session-2"],
        )


class WindowTests(unittest.TestCase):
    def verify_window(self, observed, expected, **overrides):
        totals = {
            "expected_delta_pct": expected,
            "turns": 2,
            "cache_creation_tokens": 100,
            "cache_read_tokens": 200,
            "output_tokens": 300,
            "top_sessions": [],
        }
        projects = Path("unused")
        with mock.patch.object(
            reconcile, "scan_fable_transcripts", return_value=totals
        ) as scan:
            result = reconcile.reconcile_window(
                projects, START_TS, END_TS, observed, **overrides
            )
        scan.assert_called_once_with(projects, START_TS, END_TS)
        self.assertEqual(result["turns"], 2)
        self.assertEqual(result["expected_delta_pct"], expected)
        self.assertNotIn("resets_at", result)
        self.assertNotIn("last_anomaly", result)
        return result

    def test_both_anomaly_paths_use_inclusive_thresholds(self):
        residual = self.verify_window(8.0, 5.0)
        self.assertTrue(residual["anomaly"])
        self.assertEqual(residual["unexplained_delta_pct"], 3.0)
        self.assertEqual(residual["rate_ratio"], 1.6)
        ratio = self.verify_window(3.0, 1.5)
        self.assertTrue(ratio["anomaly"])
        self.assertEqual(ratio["unexplained_delta_pct"], 1.5)
        self.assertEqual(ratio["rate_ratio"], 2.0)
        self.assertIn(
            "observed 3.000 pts, expected local 1.500 pts, unexplained 1.500 pts",
            ratio["summary"],
        )
        self.assertIn(
            "likely headless --no-session-persistence calls or off-host activity",
            ratio["summary"],
        )
        self.assertNotIn("\n", ratio["summary"])

    def test_floor_for_observed_delta_and_minimum_expected_for_ratio(self):
        small = self.verify_window(2.999, 0.25)
        self.assertFalse(small["anomaly"])
        self.assertEqual(small["rate_ratio"], 11.996)
        no_ratio = self.verify_window(3.0, 0.249)
        self.assertFalse(no_ratio["anomaly"])
        self.assertIsNone(no_ratio["rate_ratio"])
        self.assertNotIn("off-host", no_ratio["summary"])
        unexplained = self.verify_window(3.0, 0.0)
        self.assertTrue(unexplained["anomaly"])
        self.assertIsNone(unexplained["rate_ratio"])

    def test_rounds_residual_and_ratio_and_accepts_threshold_overrides(self):
        result = self.verify_window(
            5.1,
            2.67891,
            previous_utilization=3.1,
            current_utilization=8.2,
            min_unexplained_pts=2.5,
            min_rate_ratio=1.9,
        )
        self.assertTrue(result["anomaly"])
        self.assertEqual(result["unexplained_delta_pct"], 2.421)
        self.assertEqual(result["rate_ratio"], 1.904)
        self.assertEqual(result["previous_utilization"], 3.1)
        self.assertEqual(result["current_utilization"], 8.2)
        self.assertEqual(result["observed_delta_pct"], 5.1)
        self.assertFalse(self.verify_window(5.1, 2.67891)["anomaly"])


class RecordTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.projects = Path(temporary.name) / "projects"
        self.state = Path(temporary.name) / "state" / reconcile.RECONCILE_STATE_FILENAME
        self.previous = {
            "utilization": 4.0,
            "resets_at": START_TS + WEEK,
            "fetched_at": START_TS,
        }
        self.current = {"utilization": 16.0, "resets_at": START_TS + WEEK}

    def record(self, previous, current, fetched_at=END_TS, **overrides):
        return reconcile.record_reconciliation(
            previous,
            current,
            fetched_at=fetched_at,
            projects_dir=self.projects,
            state_path=self.state,
            **overrides,
        )

    def test_persists_the_comparable_window_as_private_json_even_without_projects(self):
        self.state.parent.mkdir()
        self.state.write_text("{}", encoding="utf-8")
        self.state.chmod(0o644)
        result = self.record(self.previous, self.current)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), result)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(set(self.state.parent.iterdir()), {self.state})
        self.assertEqual(result["observed_delta_pct"], 12.0)
        self.assertEqual(result["expected_delta_pct"], 0.0)
        self.assertTrue(result["anomaly"])

    def test_records_nonrecursive_anomaly_snapshot(self):
        result = self.record(self.previous, self.current)

        self.assertEqual(result["resets_at"], self.current["resets_at"])
        self.assertEqual(
            result["last_anomaly"],
            {
                "start_ts": START_TS,
                "end_ts": END_TS,
                "resets_at": self.current["resets_at"],
                "previous_utilization": 4.0,
                "current_utilization": 16.0,
                "observed_delta_pct": 12.0,
                "expected_delta_pct": 0.0,
                "unexplained_delta_pct": 12.0,
                "rate_ratio": None,
                "summary": result["summary"],
            },
        )

    def test_quiet_interval_preserves_last_anomaly_at_reset_jitter_boundary(self):
        spike = self.record(self.previous, self.current)
        for jitter in (0, HOUR, -HOUR):
            with self.subTest(jitter=jitter):
                reset = self.current["resets_at"] + jitter
                quiet = self.record(
                    {**self.current, "fetched_at": END_TS},
                    {**self.current, "resets_at": reset},
                    END_TS + HOUR,
                )

                self.assertEqual(quiet["observed_delta_pct"], 0.0)
                self.assertIs(quiet["anomaly"], False)
                self.assertEqual(quiet["start_ts"], END_TS)
                self.assertEqual(quiet["end_ts"], END_TS + HOUR)
                self.assertEqual(quiet["resets_at"], reset)
                self.assertEqual(quiet["last_anomaly"], spike["last_anomaly"])
                self.assertEqual(
                    json.loads(self.state.read_text(encoding="utf-8")), quiet
                )

    def test_newer_anomaly_replaces_previous_snapshot(self):
        first = self.record(self.previous, self.current)
        second = self.record(
            {**self.current, "fetched_at": END_TS},
            {**self.current, "utilization": 25.0},
            END_TS + HOUR,
        )

        self.assertIs(second["anomaly"], True)
        snapshot = second["last_anomaly"]
        self.assertEqual(snapshot, {key: second[key] for key in first["last_anomaly"]})
        self.assertEqual(snapshot["end_ts"], END_TS + HOUR)
        self.assertEqual(snapshot["observed_delta_pct"], 9.0)
        self.assertNotIn("last_anomaly", snapshot)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), second)

    def test_comparable_quiet_interval_in_new_week_clears_last_anomaly(self):
        self.record(self.previous, self.current)
        reset = self.current["resets_at"] + WEEK
        previous = {
            "resets_at": reset,
            "utilization": 0.0,
            "fetched_at": START_TS + WEEK,
        }
        quiet = self.record(previous, previous, END_TS + WEEK)

        self.assertIs(quiet["anomaly"], False)
        self.assertIsNone(quiet["last_anomaly"])
        self.assertEqual(quiet["resets_at"], reset)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), quiet)

    def test_unusable_prior_state_does_not_prevent_writing_quiet_interval(self):
        spike = self.record(self.previous, self.current)
        good_snapshot = spike["last_anomaly"]
        quiet = {**self.previous, "utilization": self.current["utilization"]}
        invalid = {
            "malformed": b"{",
            "non_utf8": b"\xff",
            "non_dict": b"[]",
            "incomplete_snapshot": json.dumps({"last_anomaly": {}}).encode(),
            "nonfinite_snapshot": json.dumps(
                {"last_anomaly": {**good_snapshot, "expected_delta_pct": float("nan")}}
            ).encode(),
            "oversized": json.dumps({"last_anomaly": good_snapshot}).encode()
            + b" " * (64 * 1024),
        }
        for label, payload in invalid.items():
            with self.subTest(label=label):
                self.state.write_bytes(payload)
                result = self.record(quiet, self.current)
                self.assertIs(result["anomaly"], False)
                self.assertIsNone(result["last_anomaly"])
                self.assertEqual(
                    json.loads(self.state.read_text(encoding="utf-8")), result
                )

    def test_linked_prior_state_is_replaced_without_reading_or_changing_target(self):
        spike = self.record(self.previous, self.current)
        target = self.state.with_name("other.json")
        self.state.rename(target)
        self.state.symlink_to(target)
        quiet = {**self.previous, "utilization": self.current["utilization"]}

        result = self.record(quiet, self.current)

        self.assertIsNone(result["last_anomaly"])
        self.assertFalse(self.state.is_symlink())
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), result)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), spike)

    def test_abs_reset_tolerance_includes_one_hour_and_equal_utilization(self):
        current = {"utilization": 4.0, "resets_at": self.previous["resets_at"] - HOUR}
        result = self.record(self.previous, current, min_unexplained_pts=30.0)
        self.assertIsNotNone(result)
        self.assertEqual(result["observed_delta_pct"], 0.0)
        self.assertFalse(result["anomaly"])

    def test_skips_noncomparable_readings_without_touching_previous_record(self):
        self.state.parent.mkdir()
        self.state.write_text("{}", encoding="utf-8")
        cases = [
            (None, self.current, END_TS),
            (self.previous, None, END_TS),
            ({}, self.current, END_TS),
            (self.previous, {}, END_TS),
            ({**self.previous, "fetched_at": "yesterday"}, self.current, END_TS),
            ({**self.previous, "utilization": True}, self.current, END_TS),
            (self.previous, {**self.current, "utilization": float("nan")}, END_TS),
            (self.previous, {**self.current, "resets_at": float("inf")}, END_TS),
            (self.previous, {**self.current, "utilization": 3.99}, END_TS),
            (
                self.previous,
                {**self.current, "resets_at": self.current["resets_at"] + HOUR + 1},
                END_TS,
            ),
            (
                self.previous,
                {**self.current, "resets_at": self.current["resets_at"] - HOUR - 1},
                END_TS,
            ),
            (self.previous, self.current, START_TS),
            (self.previous, self.current, START_TS - 1),
        ]
        with mock.patch.object(reconcile, "scan_fable_transcripts") as scan:
            for previous, current, fetched_at in cases:
                with self.subTest(
                    previous=previous, current=current, fetched_at=fetched_at
                ):
                    self.assertIsNone(self.record(previous, current, fetched_at))
        scan.assert_not_called()
        self.assertEqual(self.state.read_text(encoding="utf-8"), "{}")

    def test_failed_replace_keeps_previous_state_and_cleans_temporary_file(self):
        self.state.parent.mkdir()
        self.state.write_text("{}", encoding="utf-8")
        with (
            mock.patch.object(reconcile.os, "fsync", wraps=os.fsync) as fsync,
            mock.patch.object(
                reconcile.os, "replace", side_effect=OSError("no replace")
            ),
            self.assertRaises(OSError),
        ):
            self.record(self.previous, self.current)
        fsync.assert_called_once()
        self.assertEqual(self.state.read_text(encoding="utf-8"), "{}")
        self.assertEqual(set(self.state.parent.iterdir()), {self.state})


class CliTests(unittest.TestCase):
    def run_cli(self, projects_dir, *args):
        return subprocess.run(
            [sys.executable, str(CLI), "--projects-dir", str(projects_dir), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_single_window_json_exit_status_and_text_output(self):
        with tempfile.TemporaryDirectory() as directory:
            projects = Path(directory) / "projects"
            window = ("--start-ts", str(START_TS), "--end-ts", str(END_TS))
            for observed, extra, expected_code, anomaly in (
                ("1", ("--fail-on-anomaly",), 0, False),
                ("12", (), 0, True),
                ("12", ("--fail-on-anomaly",), 1, True),
            ):
                with self.subTest(observed=observed, extra=extra):
                    result = self.run_cli(
                        projects,
                        *window,
                        "--observed-delta",
                        observed,
                        "--json",
                        *extra,
                    )
                    self.assertEqual(result.returncode, expected_code)
                    self.assertEqual(result.stderr, "")
                    self.assertIs(json.loads(result.stdout)["anomaly"], anomaly)
            result = self.run_cli(projects, *window, "--observed-delta", "1")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(len(result.stdout.splitlines()), 1)
            self.assertTrue(result.stdout.startswith("observed 1.000 pts"))

    def test_replays_normal_hour_spikes_and_weekly_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            replay = json.loads(run_replay_proof(Path(directory)))
        self.assertEqual(replay["anomaly_count"], 3)
        records = replay["records"]
        self.assertEqual(
            [record["anomaly"] for record in records], [False, True, True, True]
        )
        self.assertEqual(
            [record["observed_delta_pct"] for record in records], [1, 12, 16, 12]
        )
        self.assertEqual(
            [record["current_utilization"] for record in records], [4, 16, 32, 44]
        )
        for record, expected in zip(
            records, (0.58882, 0.84738, 1.3645, 1.75234), strict=True
        ):
            with self.subTest(record=record):
                self.assertAlmostEqual(record["expected_delta_pct"], expected)
                observed = record["observed_delta_pct"]
                self.assertEqual(
                    record["unexplained_delta_pct"], round(observed - expected, 3)
                )
                self.assertEqual(record["rate_ratio"], round(observed / expected, 3))

    def test_replay_uses_adjacent_reset_metadata_even_when_utilization_rises(self):
        intervals = [
            {
                "start_ts": START_TS + index * HOUR,
                "end_ts": END_TS + index * HOUR,
                "previous_utilization": 3 + index,
                "current_utilization": 4 + index,
                "resets_at": END_TS + (WEEK if index else 0),
            }
            for index in range(3)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "intervals.json"
            path.write_text(json.dumps(intervals), encoding="utf-8")
            result = self.run_cli(
                path.parent / "projects", "--replay-intervals", str(path), "--json"
            )
        self.assertEqual(result.returncode, 0)
        replay = json.loads(result.stdout)
        self.assertEqual(replay["anomaly_count"], 0)
        self.assertEqual(
            [record["current_utilization"] for record in replay["records"]], [4, 6]
        )

    def test_cli_rejects_malformed_arguments_and_replay_document(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "intervals.json"
            path.write_text('{"invalid": true}', encoding="utf-8")
            projects = path.parent / "projects"
            for args in (
                (),
                ("--start-ts", "10", "--end-ts", "1", "--observed-delta", "1"),
                ("--start-ts", "1", "--end-ts", "10", "--observed-delta", "nan"),
                ("--replay-intervals", str(path)),
                ("--replay-intervals", str(path), "--start-ts", "1"),
            ):
                with self.subTest(args=args):
                    result = self.run_cli(projects, *args)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("error:", result.stderr)
                    self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
