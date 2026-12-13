"""Decide weekly cache refreshes from timestamps, without I/O or a clock."""

from dataclasses import dataclass


@dataclass(frozen=True)
class WeeklyRefreshDecision:
    effective_now: int
    use_cached_balance: bool
    discard_expired_balance: bool
    should_refresh: bool
    stale_from_attempt: bool


def week_has_ended(resets_at: int | None, now: int) -> bool:
    return resets_at is not None and resets_at <= now


def decide_weekly_refresh(
    *,
    now: int,
    fetched_at: int | None,
    resets_at: int | None,
    attempted_at: int | None,
    attempt_unconfirmed: bool,
    force: bool,
    refresh_interval: int,
    cache_ttl: int,
) -> WeeklyRefreshDecision:
    """Use normalized times; a reset can outlive its cached balance."""
    # A caller may have sampled now before waiting for the lock. Do not undo
    # a rollover observed by the recorded attempt or move that record backward.
    effective_now = now if attempted_at is None else max(now, attempted_at)
    expired = fetched_at is not None and effective_now - fetched_at > cache_ttl
    ended = week_has_ended(resets_at, effective_now)
    if expired or ended:
        fetched_at = None
    # A prior-week attempt cannot delay the first refresh in the new week.
    if (
        ended
        and resets_at is not None
        and attempted_at is not None
        and attempted_at < resets_at
    ):
        attempted_at = None

    recent_balance = (
        fetched_at is not None and effective_now - fetched_at < refresh_interval
    )
    recent_attempt = (
        attempted_at is not None and effective_now - attempted_at < refresh_interval
    )
    stale_from_attempt = (
        fetched_at is not None
        and attempted_at is not None
        and (attempt_unconfirmed or attempted_at > fetched_at)
    )
    return WeeklyRefreshDecision(
        effective_now=effective_now,
        use_cached_balance=fetched_at is not None,
        discard_expired_balance=expired,
        should_refresh=force or not (recent_balance or recent_attempt),
        stale_from_attempt=stale_from_attempt,
    )
