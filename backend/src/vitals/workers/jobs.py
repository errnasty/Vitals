"""Jobs invoked by the Railway `sync` cron service.

Deliberately a separate entrypoint from the API: the sync job needs nothing but a
database URL and the encryption key, so it can be relocated to a home machine
unchanged if Garmin ever blocks datacenter IPs.

Railway's cron skips a tick when the previous run is still going rather than stacking
runs on top of each other, which is exactly the semantic a rate-limited scraper wants —
and the reason there is no in-process scheduler anywhere in this codebase.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock
from vitals.ai.brief import generate as write_brief
from vitals.analytics import recompute as recompute_gold
from vitals.coach.experiments import evaluate as evaluate_experiment
from vitals.config import get_settings
from vitals.db.models import Activity, AppUser, GymWorkout, RawPayload
from vitals.db.session import dispose_engine, get_sessionmaker
from vitals.gym.log import import_garmin as import_gym
from vitals.ingest.pipeline import (
    build_garmin_source,
    run_backfill,
    run_incremental,
    sync_targets,
)
from vitals.insights.engine import refresh as refresh_insights
from vitals.logging import get_logger
from vitals.normalize import normalize as normalize_silver
from vitals.normalize.recordings import rebuild as rebuild_recordings
from vitals.profile.fit import refresh as fit_profile
from vitals.score import score as score_day
from vitals.sources.base import DEGRADED, FAILED, PARTIAL, SUCCESS, SyncOutcome
from vitals.sources.files import store as uploads
from vitals.sources.files.rebuild import rebuild as rebuild_uploads

log = get_logger(__name__)


async def run_sync(
    source: str = "garmin", *, days: int = 7, email: str | None = None, normalize: bool = True
) -> SyncOutcome:
    """Incremental sync, then rebuild silver, gold and the score over the same window.

    All four belong together: a sync that fills bronze and leaves the layers above it
    behind means the dashboard keeps serving last week's numbers with no error
    anywhere to explain why. Every recompute is idempotent and cheap next to the
    network round trips the sync just made, so the cron does the lot by default.
    """
    if source != "garmin":
        raise ValueError(f"unknown source {source!r}")

    async with get_sessionmaker()() as session:
        users = [user.id for user in await sync_targets(session, email=email)]

    settings = get_settings()
    outcomes: dict[uuid.UUID, SyncOutcome] = {}
    for index, user_id in enumerate(users):
        if index:
            # Several Garmin logins from one address, back to back, looks like what it
            # is. Spacing them costs a minute and nobody is waiting.
            await asyncio.sleep(settings.user_gap_seconds)
        outcomes[user_id] = await _sync_one(user_id, days=days, normalize=normalize)

    # Everybody's recent days come before anybody's history: the first person's backfill
    # must not stand between the third person and last night's sleep.
    share = max(1, len(users))
    for user_id in users:
        if not outcomes[user_id].ok:
            continue
        async with get_sessionmaker()() as session:
            await _resume_backfill(session, user_id=user_id, share=share)
            await _repair(session, user_id=user_id, share=share)

    await _refresh_uploads(email=email)
    return _combine(list(outcomes.values()))


async def _sync_one(user_id: uuid.UUID, *, days: int, normalize: bool) -> SyncOutcome:
    """One person's sync. Whatever goes wrong stays theirs."""
    try:
        async with get_sessionmaker()() as session:
            user = await session.get(AppUser, user_id)
            if user is None:
                return SyncOutcome(status=FAILED, detail="the account no longer exists")
            timezone = user.timezone
            outcome = await run_incremental(session, user=user, days=days)
            if normalize and outcome.ok:
                await _refresh_derived(session, user_id=user_id, timezone=timezone, days=days)
    except Exception as exc:  # noqa: BLE001 - one account's bug is not everyone's outage
        log.error("sync.user_failed", user_id=str(user_id), error=f"{type(exc).__name__}: {exc}")
        return SyncOutcome(status=FAILED, detail=f"{type(exc).__name__}: {exc}")
    log.info("sync.user_finished", user_id=str(user_id), status=outcome.status)
    return outcome


async def _refresh_uploads(*, email: str | None) -> None:
    """Move fitness on a day for people who upload, whether or not they have a watch too."""
    async with get_sessionmaker()() as session:
        users = [user.id for user in await uploads.people(session, email=email)]
    for user_id in users:
        try:
            async with get_sessionmaker()() as session:
                await rebuild_uploads(session, user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - one account's bug is not everyone's outage
            log.error(
                "sync.uploads_failed", user_id=str(user_id), error=f"{type(exc).__name__}: {exc}"
            )


def _combine(outcomes: list[SyncOutcome]) -> SyncOutcome:
    """One line for the cron: as bad as the worst account, so a failure is not hidden."""
    if len(outcomes) == 1:
        return outcomes[0]
    severity = (SUCCESS, PARTIAL, DEGRADED, FAILED)
    details = [
        f"account {number}: {outcome.detail or outcome.status}"
        for number, outcome in enumerate(outcomes, start=1)
        if outcome.status != SUCCESS
    ]
    return SyncOutcome(
        status=max((o.status for o in outcomes), key=severity.index),
        requests=sum(o.requests for o in outcomes),
        stored=sum(o.stored for o in outcomes),
        unchanged=sum(o.unchanged for o in outcomes),
        detail="; ".join(details) or None,
    )


async def _repair(session: AsyncSession, *, user_id: uuid.UUID, share: int = 1) -> None:
    """Fill holes in what is already held, then rebuild from the oldest day filled.

    Last, and capped, for the same reason the history pull is: it is the least urgent
    thing a run does. Once history is complete it costs a query and no requests.
    """
    from vitals.ingest import backfill

    try:
        user = await session.get(AppUser, user_id)
        source = build_garmin_source(
            session, user_id=user_id, timezone=user.timezone if user else None
        )
        before = datetime.now(UTC)
        outcome = await source.repair(max_requests=get_settings().repair_requests_per_run // share)
        if not outcome.requests:
            return
        log.info(
            "sync.repaired",
            status=outcome.status,
            requests=outcome.requests,
            stored=outcome.stored,
            detail=outcome.detail,
        )
        if outcome.stored:
            oldest = await session.scalar(
                select(func.min(RawPayload.calendar_date)).where(
                    RawPayload.user_id == user_id, RawPayload.first_seen_at >= before
                )
            )
            await backfill.rebuild(session, user_id=user_id, since=oldest)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.repair_failed", error=f"{type(exc).__name__}: {exc}")


async def _resume_backfill(session: AsyncSession, *, user_id: uuid.UUID, share: int = 1) -> None:
    """Carry on any history pull the connect-time run did not finish.

    A backfill is a cursor rather than an operation, so there is nothing to recover
    here — whatever is left is simply the next window. Runs after the incremental
    sync so today's data is never waiting behind 2019's, and never fails the sync:
    a stalled history pull is a thinner dashboard, not a broken one.
    """
    from vitals.ingest import backfill

    try:
        # An account that has never asked for history gets asked for here, so a
        # connection made before this existed still ends up with its archive.
        await backfill.ensure_requested(session, user_id=user_id)
        result = await backfill.run(
            session, user_id=user_id, budget_s=backfill.DEFAULT_BUDGET_S / share
        )
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.backfill_failed", error=f"{type(exc).__name__}: {exc}")
        return

    if result.chunks:
        log.info(
            "sync.backfill_advanced",
            chunks=result.chunks,
            requests=result.requests,
            done=result.done,
            reached=result.cursor.isoformat() if result.cursor else None,
        )


async def _refresh_derived(
    session: AsyncSession, *, user_id: uuid.UUID, timezone: str | None, days: int
) -> None:
    """Rebuild silver then gold for the synced window. Never fails the sync it follows.

    Bronze is already safely written by this point, and it is the copy that cannot be
    re-fetched. A normalizer or a formula blowing up must not turn a successful
    capture into a failed run — either recompute can be re-run by hand at any time.

    Each layer only runs if the one below it succeeded: a training load derived from
    a half-written silver layer, or a score composed from a half-written gold one,
    produces a number that looks fine and is wrong. The daily brief is last for the
    same reason and one more: it is the only step that can spend money, and it should
    never do so describing a layer that failed to build.
    """
    # One day wider than asked, because the day in UTC and the day here can differ.
    start = min(datetime.now(UTC).date(), clock.today(timezone)) - timedelta(days=days)
    try:
        silver = await normalize_silver(session, user_id=user_id, source="garmin", start=start)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.silver_failed", error=f"{type(exc).__name__}: {exc}")
        return

    log.info(
        "sync.silver_refreshed",
        payloads=silver.payloads,
        rows=silver.rows,
        since=start.isoformat(),
    )

    try:
        gym = await import_gym(session, user_id=user_id, since=start)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.gym_failed", error=f"{type(exc).__name__}: {exc}")
    else:
        log.info("sync.gym_refreshed", created=gym.created, updated=gym.updated)

    try:
        # Before gold, because the training-load model reads normalized power and
        # moving time from here when a recording exists.
        recorded = await rebuild_recordings(session, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - an enrichment never fails a sync
        log.error("sync.recordings_failed", error=f"{type(exc).__name__}: {exc}")
    else:
        if recorded.parsed or recorded.unreadable:
            log.info(
                "sync.recordings_rebuilt",
                parsed=recorded.parsed,
                unreadable=recorded.unreadable,
                orphaned=recorded.orphaned,
            )

    try:
        gold = await recompute_gold(session, user_id=user_id, start=start)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.gold_failed", error=f"{type(exc).__name__}: {exc}")
        return

    log.info("sync.gold_refreshed", days=gold.days, rows=gold.rows)

    try:
        scored = await score_day(session, user_id=user_id, start=start)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.score_failed", error=f"{type(exc).__name__}: {exc}")
        return

    log.info("sync.score_refreshed", scored=scored.scored, trusted=scored.trusted)

    try:
        brief = await write_brief(session, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.brief_failed", error=f"{type(exc).__name__}: {exc}")
        return

    if brief is not None:
        # Re-running a sync that changed nothing costs nothing: the brief is keyed on
        # a hash of the digest, so an unchanged day is served from storage rather
        # than rewritten. Only a run that actually moved a number pays for a call.
        log.info(
            "sync.brief_refreshed",
            source=brief.source,
            reused=brief.reused,
            attempts=brief.attempts,
            tokens=brief.prompt_tokens + brief.completion_tokens,
        )

    try:
        # Cheap to skip and expensive to run: the engine's first act is to count
        # tagged days, so an account with nothing logged costs one query. Only an
        # account that can actually support a test pays for the permutations.
        found = await refresh_insights(session, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.insights_failed", error=f"{type(exc).__name__}: {exc}")
        return

    log.info(
        "sync.insights_refreshed",
        tested=found.tested,
        found=found.found,
        tagged_days=found.tagged_days,
        skipped=found.skipped,
    )

    try:
        # Re-measured every sync rather than once: a maximum heart rate can only go
        # up, and a resting floor moves with fitness. Both are cheap — four queries
        # and some sorting — and a stale anchor silently skews every zone it defines.
        anchors = await fit_profile(session, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.profile_failed", error=f"{type(exc).__name__}: {exc}")
    else:
        log.info("sync.profile_fitted", fitted=anchors.fitted, skipped=anchors.skipped)

    try:
        # Closes an N-of-1 the day after its window ends. Doing it here rather than
        # on a screen load means the verdict exists whether or not anyone opens the
        # app, which matters for a question whose whole value is that it was asked
        # before the days happened.
        answered = await evaluate_experiment(session, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the sync
        log.error("sync.experiment_failed", error=f"{type(exc).__name__}: {exc}")
    else:
        if answered is not None:
            log.info("sync.experiment_evaluated", status=answered.status)


@dataclass(frozen=True, slots=True)
class Held:
    """What an account has after a rebuild: enough to see that it worked, no health data."""

    workouts: int
    activities: list[tuple[str | None, int]]


async def rebuild_all(*, since: date | None = None, email: str | None = None) -> list[Held]:
    """Rebuild every layer above bronze, for each connected account, and say what is held."""
    async with get_sessionmaker()() as session:
        users = [(user.id, user.timezone) for user in await sync_targets(session, email=email)]

    held = []
    for user_id, timezone in users:
        async with get_sessionmaker()() as session:
            oldest = since or await session.scalar(
                select(func.min(RawPayload.calendar_date)).where(RawPayload.user_id == user_id)
            )
            days = (clock.today(timezone) - oldest).days + 1 if oldest else 0
            await _refresh_derived(session, user_id=user_id, timezone=timezone, days=days)
            kinds = await session.execute(
                select(Activity.activity_type, func.count())
                .where(Activity.user_id == user_id)
                .group_by(Activity.activity_type)
                .order_by(func.count().desc())
            )
            workouts = await session.scalar(
                select(func.count()).select_from(GymWorkout).where(GymWorkout.user_id == user_id)
            )
            held.append(Held(workouts or 0, [(kind, count) for kind, count in kinds]))
    return held


async def run_history(*, start: date, end: date, email: str | None = None) -> SyncOutcome:
    """One-off history pull. Manual by design — never put this on a cron."""
    async with get_sessionmaker()() as session:
        return await run_backfill(session, start=start, end=end, email=email)


async def shutdown() -> None:
    await dispose_engine()
