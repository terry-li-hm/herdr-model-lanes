import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import herdr_model_lanes as lanes

START = 1_800_000_000
HOUR = 3600
WEEK = 168 * HOUR


def codex(directory, offset=0, left=80, reset=WEEK):
    usage = lanes.CodexUsage(
        lanes.QuotaWindow(100 - left, left, START + reset),
        START + offset,
        "private-plan",
    )
    lanes.save_codex_cache(directory / lanes.CODEX_CACHE_FILENAME, usage)


def gemini(directory, offset, pro=False):
    weekly = lanes.QuotaWindow(16, 84, START + WEEK)
    session = lanes.QuotaWindow(5, 95, START + 5 * HOUR, 5 * HOUR)
    usage = lanes.AntigravityUsage(
        session, START + offset, gemini_weekly=weekly, gemini_session=session
    )
    name = (
        lanes.ANTIGRAVITY_PRO_CACHE_FILENAME
        if pro
        else lanes.ANTIGRAVITY_CACHE_FILENAME
    )
    lanes.save_antigravity_cache(directory / name, usage)


@pytest.fixture
def command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lanes, "collect_usage", lambda *args, **kwargs: pytest.fail())

    def run(option="--history", now=START, code=0):
        assert lanes.usage_command([option, "--json"], now=now) == code
        output = capsys.readouterr()
        return json.loads(output.out) if code == 0 else output.err

    return run


def test_opt_in_no_queries_no_extension_and_no_cached_backfill(tmp_path, command):
    codex(tmp_path, -10)
    assert not (tmp_path / "quota-observation.jsonl").exists()
    assert command(code=1)
    command("--observe-week")
    path = tmp_path / "quota-observation.jsonl"
    assert path.stat().st_mode & 0o777 == 0o600
    assert command()["windows"] == {}
    assert command("--observe-week", START + HOUR)["ends_at"] == START + WEEK
    codex(tmp_path)
    before = path.read_bytes()
    codex(tmp_path, WEEK, 21, 2 * WEEK)
    assert path.read_bytes() == before
    assert b"private-plan" not in before
    assert not command(now=START + WEEK)["active"]


def test_segment_rates_and_refill_evidence(tmp_path, command):
    command("--observe-week")
    for offset, left, reset in [
        (0, 80, 6 * HOUR),
        (HOUR, 76, 6 * HOUR + 1),
        (HOUR, 76, 6 * HOUR + 1),
        (10, 12, 6 * HOUR),
        (2 * HOUR, 70, 6 * HOUR),
    ]:
        codex(tmp_path, offset, left, reset)
    report = command(now=START + 2 * HOUR)["windows"]["codex.weekly"]
    assert report["samples"] == 3
    assert report["points_per_hour"] == 5
    assert report["events"] == []
    codex(tmp_path, 3 * HOUR, 97, 9 * HOUR)
    codex(tmp_path, 4 * HOUR, 99, 9 * HOUR)
    codex(tmp_path, 10 * HOUR, 100, WEEK)
    report = command(now=START + 10 * HOUR)["windows"]["codex.weekly"]
    assert [event["kind"] for event in report["events"]] == [
        "possible_early_refill",
        "balance_rise",
        "window_crossed",
    ]
    assert report["points_per_hour"] is None
    assert report["events"][0]["from_at"] == START + 2 * HOUR
    assert report["events"][0]["to_at"] == START + 3 * HOUR
    assert report["observed_drop_points"] == 10
    assert report["measured_seconds"] == 2 * HOUR


def test_missing_intervals_break_the_rate(tmp_path, command):
    command("--observe-week")
    codex(tmp_path)
    codex(tmp_path, HOUR, 77)
    assert command(now=START + 8 * HOUR)["windows"]["codex.weekly"]["stale"]
    codex(tmp_path, 9 * HOUR, 44)
    report = command(now=START + 9 * HOUR)["windows"]["codex.weekly"]
    assert report["points_per_hour"] is None
    assert report["max_gap_seconds"] == 8 * HOUR
    assert report["observed_drop_points"] == 3
    assert report["measured_seconds"] == HOUR


def test_independent_writers_and_windows(tmp_path, command):
    command("--observe-week")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(gemini, tmp_path, 10, pro) for pro in (False, True)]
        futures.append(pool.submit(codex, tmp_path))
        for future in futures:
            future.result()
    windows = command(now=START + 10)["windows"]
    assert {key: row["remaining_percent"] for key, row in windows.items()} == {
        "codex.weekly": 80,
        "antigravity.weekly": 84,
        "antigravity.session": 95,
        "antigravity_pro.weekly": 84,
        "antigravity_pro.session": 95,
    }


def test_changed_deadline_and_missing_windows(tmp_path, command):
    command("--observe-week")
    codex(tmp_path)
    codex(tmp_path, HOUR, 11, WEEK + HOUR)
    lanes.save_antigravity_cache(
        tmp_path / lanes.ANTIGRAVITY_CACHE_FILENAME,
        lanes.AntigravityUsage(None, START + HOUR),
    )
    data = command(now=START + HOUR)["windows"]
    assert list(data) == ["codex.weekly"]
    weekly = data["codex.weekly"]
    assert weekly["events"][0]["kind"] == "deadline_changed"
    assert weekly["points_per_hour"] is None
    assert weekly["observed_drop_points"] == 0


def test_idle_session_rolls_without_emitting_repeated_changes(tmp_path, command):
    command("--observe-week")
    for offset, left, until_reset in [
        (0, 100, 5 * HOUR + 4),
        (77, 100, 5 * HOUR + 4),
        (200, 100, 3 * HOUR),
        (400, 90, 4 * HOUR),
    ]:
        timestamp = START + offset
        session = lanes.QuotaWindow(100 - left, left, timestamp + until_reset, 5 * HOUR)
        lanes.save_antigravity_cache(
            tmp_path / lanes.ANTIGRAVITY_PRO_CACHE_FILENAME,
            lanes.AntigravityUsage(session, timestamp, gemini_session=session),
        )
    report = command(now=START + 400)["windows"]["antigravity_pro.session"]
    assert report["samples"] == 4
    assert [event["to_at"] for event in report["events"]] == [
        START + 200,
        START + 400,
    ]


def test_bad_header_and_refresh_rejection(tmp_path, command):
    path = tmp_path / "quota-observation.jsonl"
    path.write_text("bad header")
    path.chmod(0o600)
    assert command(code=1)
    codex(tmp_path)
    assert path.read_text() == "bad header"
    assert lanes.usage_command(["--history", "--refresh"]) == 2


def test_redirected_log_does_not_block_live_quota(tmp_path, command):
    path = tmp_path / "quota-observation.jsonl"
    other = tmp_path / "other"
    other.write_text("not a log")
    path.symlink_to(other)
    assert command("--observe-week", code=1)
    codex(tmp_path)
    assert other.read_text() == "not a log"
    assert (
        lanes.load_codex_cache(tmp_path / lanes.CODEX_CACHE_FILENAME).fetched_at
        == START
    )
    assert command(code=1)
