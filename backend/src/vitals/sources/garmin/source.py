"""Executing a plan: Garmin → bronze, with the bookkeeping that makes it observable.

The shape of a run is deliberately boring. Load connection state (including any
cooldown a previous process earned), open a `sync_run`, walk the plan, write every
response to bronze, fetch detail for activities we have not seen, persist any refreshed
tokens, and close the run with a status the UI can render.

What it does *not* do is give up on the first error. A single endpoint failing — Garmin
retires one, a day 404s — degrades that endpoint, not the run: the rest of the window
still lands in bronze, and the run closes as `partial`. Only a rate limit, an auth
failure or the circuit breaker stop everything, because those are the three cases where
continuing makes things worse.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals.db.models import GARMIN_TOKENS, RawPayload, SourceConnection, SyncRun
from vitals.ingest import coverage, files
from vitals.ingest.raw_store import RawRecord, RawStore, StoreResult
from vitals.logging import get_logger
from vitals.security.vault import CredentialVault
from vitals.sources.base import DEGRADED, FAILED, PARTIAL, SUCCESS, SyncOutcome
from vitals.sources.garmin.client import (
    ActivityDownloadFormat,
    GarminClient,
    GarminError,
    NeedsReauth,
    RateLimited,
)
from vitals.sources.garmin.endpoints import (
    ACTIVITY_DETAIL,
    ActivityDetail,
    dates_inside,
    split_dated,
)
from vitals.sources.garmin.governor import (
    BudgetExhausted,
    CircuitOpen,
    GovernorState,
    RateGovernor,
    RateLimits,
)
from vitals.sources.garmin.plan import (
    PlannedCall,
    plan_backfill,
    plan_incremental,
    plan_repair,
)

log = get_logger(__name__)

SOURCE = "garmin"

# The original recording, one request per activity, and the reason there is a cap.
#
# A summary endpoint returns a year in one call; a FIT file is one call per activity
# forever. Someone with five years of daily training has a couple of thousand of them,
# which at the governor's twenty requests a minute is nearly two hours of a container
# staying awake — on a plan where staying awake is the bill. So a run takes a slice and
# the next run takes the next one. The history arrives over a fortnight of ordinary
# syncs instead of one very expensive afternoon, and nothing is lost by waiting: these
# files do not expire, and the dashboard never needed them to render.
FIT_KIND = "fit"
FIT_PER_RUN = 25

# How far back the repair pass treats a hole as urgent; older days wait their turn.
REPAIR_DAYS = 30
# Exercise sets get corrected by hand in Garmin Connect after the workout, unlike
# everything else about an activity, so recent ones are read again.
SETS_RECHECK_DAYS = 3
# After the breaker opens, how long before one run may test whether Garmin is back.
# Without this it never closes: only a success resets it, and nothing may try.
BREAKER_RETRY = timedelta(hours=1)


ClientFactory = Callable[[str, RateGovernor], Awaitable[GarminClient]]


@dataclass
class _Progress:
    requests: int = 0
    result: StoreResult = StoreResult()
    failures: list[str] = field(default_factory=list)


AfterPlan = Callable[[GarminClient, uuid.UUID, _Progress], Awaitable[None]]


class GarminSource:
    """The pull source. One instance per (user, sync run)."""

    name = SOURCE

    def __init__(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        vault: CredentialVault,
        client_factory: ClientFactory,
        limits: RateLimits | None = None,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._session = session
        self._user_id = user_id
        self._vault = vault
        self._client_factory = client_factory
        self._limits = limits or RateLimits()
        self._today = today
        self._store = RawStore(session, user_id=user_id, source=SOURCE)

    async def incremental(self, *, days: int = 7) -> SyncOutcome:
        return await self._run(plan_incremental(today=self._today(), days=days), kind="incremental")

    async def backfill(self, *, start: date, end: date) -> SyncOutcome:
        return await self._run(plan_backfill(start=start, end=end), kind="backfill")

    async def repair(
        self, *, max_requests: int, since: date | None = None, details: bool = True
    ) -> SyncOutcome:
        """Fill holes: the last month first, then history, then unseen activity detail.

        Safe to run as often as you like. When nothing is missing it plans nothing and
        makes no request, not even the one that resumes the session.
        """
        report = await self.coverage(since=since)
        plan = plan_repair(
            report.gaps, today=self._today(), limit=max_requests, recent_days=REPAIR_DAYS
        )
        room = max_requests - sum(call.cost for call in plan)
        wanted = (
            [(detail, pair) for detail in report.details for pair in detail.wanted][:room]
            if details
            else []
        )
        if not plan and not wanted:
            return SyncOutcome(status=SUCCESS)

        async def fill_details(client: GarminClient, run_id: uuid.UUID, p: _Progress) -> None:
            by_name = {d.name: d for d in ACTIVITY_DETAIL}
            for held, (activity_id, day) in wanted:
                if held.name == FIT_KIND:
                    await self._download_recordings(client, [(activity_id, day)], progress=p)
                else:
                    await self._fetch_detail(
                        client, by_name[held.name], activity_id, day, run_id=run_id, progress=p
                    )

        return await self._run(plan, kind="repair", after=fill_details)

    async def today(self) -> SyncOutcome:
        """Today's activities and their exercise sets, for someone waiting on a screen.

        A handful of requests rather than a sync's few dozen: everything else about the
        day arrives with the next scheduled run. Yesterday is included for a session
        that ended after midnight.
        """
        end = self._today()
        start = end - timedelta(days=1)
        call = PlannedCall(
            "activities",
            "get_activities_by_date",
            (start.isoformat(), end.isoformat()),
            window=(start, end),
        )
        return await self._run([call], kind="today", sets_only=True)

    async def activity(self, activity_id: str, day: date, kind: str | None) -> SyncOutcome:
        """The rest of one activity, for someone who has just opened it.

        History's detail arrives a slice per run, so an old activity may be a summary
        and nothing else. Whatever was asked about before is not asked again.
        """
        missing = await coverage.missing_details(
            self._session, user_id=self._user_id, activity_id=activity_id, kind=kind
        )
        if not missing:
            return SyncOutcome(status=SUCCESS)

        async def fill(client: GarminClient, run_id: uuid.UUID, p: _Progress) -> None:
            for detail in missing:
                await self._fetch_detail(
                    client, detail, activity_id, day, run_id=run_id, progress=p
                )

        return await self._run([], kind="activity", after=fill)

    async def on_watch(self, do: Callable[[GarminClient], Awaitable[None]]) -> SyncOutcome:
        """Something the person asked to have changed at Garmin, under the same limits."""

        async def act(client: GarminClient, _run: uuid.UUID, _p: _Progress) -> None:
            await do(client)

        return await self._run([], kind="watch", after=act)

    async def coverage(self, *, since: date | None = None) -> coverage.Coverage:
        """What exists, up to yesterday: today is always unfinished."""
        until = self._today() - timedelta(days=1)
        if since is None:
            since = await coverage.first_day(self._session, user_id=self._user_id)
        if since is None:
            since = until - timedelta(days=REPAIR_DAYS - 1)
        return await coverage.load(
            self._session, user_id=self._user_id, since=min(since, until), until=until
        )

    # ── the run ────────────────────────────────────────────────────────────────

    async def _run(
        self,
        plan: list[PlannedCall],
        *,
        kind: str,
        after: AfterPlan | None = None,
        sets_only: bool = False,
    ) -> SyncOutcome:
        connection = await self._connection()
        threshold = self._limits.failure_threshold
        last = connection.last_attempt_at
        if connection.consecutive_failures >= threshold and (
            last is None or datetime.now(UTC) - last >= BREAKER_RETRY
        ):
            # Half-open: enough room for one call. If that fails too, it opens again.
            connection.consecutive_failures = threshold - 1
        governor = RateGovernor(
            limits=self._limits,
            state=GovernorState(
                consecutive_failures=connection.consecutive_failures,
                cooldown_until=connection.cooldown_until,
            ),
        )

        run = SyncRun(user_id=self._user_id, source=SOURCE, status="running")
        self._session.add(run)
        connection.last_attempt_at = datetime.now(UTC)
        await self._session.commit()

        log.info("garmin.sync_started", run_id=str(run.id), kind=kind, planned_calls=len(plan))
        outcome = await self._execute(
            plan,
            run_id=run.id,
            governor=governor,
            connection=connection,
            after=after,
            sets_only=sets_only,
        )

        run.status = outcome.status
        run.requests_made = outcome.requests
        run.error = outcome.detail
        run.finished_at = datetime.now(UTC)
        connection.consecutive_failures = governor.state.consecutive_failures
        connection.cooldown_until = governor.state.cooldown_until
        if outcome.ok:
            connection.last_success_at = run.finished_at
        await self._session.commit()

        log.info(
            "garmin.sync_finished",
            run_id=str(run.id),
            status=outcome.status,
            requests=outcome.requests,
            stored=outcome.stored,
            unchanged=outcome.unchanged,
        )
        return outcome

    async def _execute(
        self,
        plan: list[PlannedCall],
        *,
        run_id: uuid.UUID,
        governor: RateGovernor,
        connection: SourceConnection,
        after: AfterPlan | None = None,
        sets_only: bool = False,
    ) -> SyncOutcome:
        try:
            # Before connecting, not after: resuming a session is itself a network
            # call, and a run in cooldown should not spend even that.
            governor.check_ready()
        except CircuitOpen as exc:
            return await self._halt(connection, "degraded", DEGRADED, str(exc), governor)

        tokens = await self._vault.get(self._user_id, GARMIN_TOKENS)
        if not tokens:
            return await self._halt(
                connection,
                "needs_reauth",
                FAILED,
                "no stored Garmin tokens; run `vitals garmin login` locally",
                governor,
            )

        try:
            client = await self._client_factory(tokens, governor)
        except NeedsReauth as exc:
            return await self._halt(connection, "needs_reauth", FAILED, str(exc), governor)
        except (RateLimited, GarminError) as exc:
            return await self._halt(connection, "degraded", FAILED, str(exc), governor)

        progress = _Progress()
        stopped: str | None = None

        try:
            for call in plan:
                await self._execute_call(client, call, run_id=run_id, progress=progress)
            await self._sync_activities(
                client, plan, run_id=run_id, progress=progress, sets_only=sets_only
            )
            if after is not None:
                await after(client, run_id, progress)
        except NeedsReauth as exc:
            stopped = str(exc)
            connection.status = "needs_reauth"
        except (RateLimited, CircuitOpen, BudgetExhausted) as exc:
            # Not a failure of this run so much as a decision to stop making it worse.
            stopped = str(exc)
            connection.status = "degraded"
        finally:
            progress.requests = governor.requests_made
            await self._persist_tokens(client)

        return await self._finish(connection, progress, stopped, governor)

    async def _execute_call(
        self,
        client: GarminClient,
        call: PlannedCall,
        *,
        run_id: uuid.UUID,
        progress: _Progress,
    ) -> None:
        try:
            extra = {"cost": call.cost} if call.cost > 1 else {}
            payload = await client.call(call.method, *call.args, **call.kwargs, **extra)
        except (NeedsReauth, RateLimited):
            # The two that mean stop: the credentials are bad, or Garmin has asked
            # us to back off. Carrying on past either is how an account gets locked.
            raise
        except GarminError as exc:
            # One endpoint failing is not the run failing: the rest of the window is
            # still worth having, and bronze makes the missing piece re-fetchable.
            log.warning("garmin.endpoint_failed", endpoint=call.endpoint, error=str(exc))
            await self._mark_failed(call)
            if not call.optional:
                progress.failures.append(f"{call.endpoint}: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 - see below
            # Anything the library throws that is not one of ours.
            #
            # This is not defensive programming for its own sake. `get_race_predictions`
            # accepts either no arguments or all three, and a range without `_type`
            # raises a plain `ValueError` — which escaped the connector entirely and
            # killed the cron process, so *every* endpoint after it in the plan went
            # unfetched and the service sat in CRASHED. An unofficial API wrapper can
            # raise anything; one endpoint's surprise must cost that endpoint, not the
            # run and not the day's data.
            log.error(
                "garmin.endpoint_crashed",
                endpoint=call.endpoint,
                method=call.method,
                error=f"{type(exc).__name__}: {exc}",
            )
            await self._mark_failed(call)
            progress.failures.append(f"{call.endpoint}: {type(exc).__name__}: {exc}")
            return

        if payload is None or payload == [] or payload == {}:
            await self._mark_answered(call, set(), stored_by_day=True)
            return

        records = self._records_for(call, payload)
        progress.result += await self._store.store(records, sync_run_id=run_id)

        by_day = call.calendar_date is not None or len(records) > 1
        if by_day:
            days = {r.calendar_date for r in records if r.calendar_date is not None}
        else:
            days = dates_inside(payload)
        await self._mark_answered(call, days, stored_by_day=by_day)

    async def _mark_answered(
        self, call: PlannedCall, days: set[date], *, stored_by_day: bool
    ) -> None:
        """Remember which days of a finished call had nothing in them."""
        if call.spec is None or call.window is None or call.endpoint not in coverage.DAY_ENDPOINTS:
            return
        await coverage.mark(
            self._session,
            user_id=self._user_id,
            endpoint=call.endpoint,
            outcomes=coverage.outcomes_for(call.window, days, stored_by_day),
        )

    async def _mark_failed(self, call: PlannedCall) -> None:
        if call.spec is None or call.window is None or call.endpoint not in coverage.DAY_ENDPOINTS:
            return
        start, end = call.window
        await coverage.mark(
            self._session,
            user_id=self._user_id,
            endpoint=call.endpoint,
            outcomes=[
                (start + timedelta(days=n), None, "error") for n in range((end - start).days + 1)
            ],
        )

    def _records_for(self, call: PlannedCall, payload: Any) -> list[RawRecord]:
        """Explode one response into bronze rows, one per day where possible.

        Per-day rows are what make the trailing re-fetch cheap: a week-long response
        stored as a single blob would produce a new row every time any day in it
        changed, instead of one row for the day that actually changed.
        """
        if call.calendar_date is not None:
            return [RawRecord(call.endpoint, payload, calendar_date=call.calendar_date)]

        if call.spec is not None and call.window is None:
            # A snapshot of the account, about no day in particular.
            return [RawRecord(call.endpoint, payload)]

        whole = call.spec is not None and call.spec.whole
        dated = None if whole else split_dated(payload)
        if dated is not None and call.spec is not None and call.spec.group_days:
            grouped: dict[date, list[Any]] = {}
            for day, item in dated:
                grouped.setdefault(day, []).append(item)
            dated = list(grouped.items())
        if dated is not None:
            return [RawRecord(call.endpoint, item, calendar_date=day) for day, item in dated]

        # Unrecognised shape: keep it whole, filed under the window's end. Nothing is
        # lost — bronze is verbatim, and the normalizers are where payloads are interpreted.
        fallback = call.window[1] if call.window else None
        return [RawRecord(call.endpoint, payload, calendar_date=fallback)]

    async def _sync_activities(
        self,
        client: GarminClient,
        plan: list[PlannedCall],
        *,
        run_id: uuid.UUID,
        progress: _Progress,
        sets_only: bool = False,
    ) -> None:
        """Fetch detail for activities bronze has not seen before.

        Activity detail is immutable once recorded, so "already in bronze" is a
        sufficient reason to skip it — which is what keeps a daily run at a few dozen
        requests instead of re-fetching every activity in the trailing window.
        """
        if not any(call.endpoint == "activities" for call in plan):
            return

        summaries = await self._activity_summaries(run_id)
        fresh_since = self._today() - timedelta(days=SETS_RECHECK_DAYS)
        for detail in ACTIVITY_DETAIL:
            if sets_only and detail.name != "activity_exercise_sets":
                continue
            known = await coverage.answered_entities(
                self._session, user_id=self._user_id, endpoint=detail.name
            )
            for activity_id, day, kind in summaries:
                recheck = (
                    detail.name == "activity_exercise_sets"
                    and day is not None
                    and day >= fresh_since
                )
                if detail.applies_to(kind) and (recheck or activity_id not in known):
                    await self._fetch_detail(
                        client, detail, activity_id, day, run_id=run_id, progress=progress
                    )

        if sets_only:
            return
        await self._download_recordings(
            client, [(key, day) for key, day, _ in summaries], progress=progress
        )

    async def _fetch_detail(
        self,
        client: GarminClient,
        detail: ActivityDetail,
        activity_id: str,
        day: date | None,
        *,
        run_id: uuid.UUID,
        progress: _Progress,
    ) -> None:
        """One kind of detail for one activity, remembering an empty or failed answer."""
        try:
            payload = await client.call(detail.method, activity_id)
        except GarminError as exc:
            if isinstance(exc, NeedsReauth | RateLimited):
                raise
            log.warning(
                "garmin.activity_failed",
                activity_id=activity_id,
                detail=detail.name,
                error=str(exc),
            )
            if not detail.optional:
                progress.failures.append(f"{detail.name} {activity_id}: {exc}")
            await self._mark_entity(detail.name, activity_id, "error")
            return
        if payload is None or payload == [] or payload == {}:
            await self._mark_entity(detail.name, activity_id, "empty")
            return
        progress.result += await self._store.store(
            [RawRecord(detail.name, payload, calendar_date=day, entity_key=activity_id)],
            sync_run_id=run_id,
        )

    async def _mark_entity(self, endpoint: str, activity_id: str, outcome: str) -> None:
        await coverage.mark(
            self._session,
            user_id=self._user_id,
            endpoint=endpoint,
            outcomes=[(None, activity_id, outcome)],
        )

    async def _download_recordings(
        self,
        client: GarminClient,
        summaries: list[tuple[str, date | None]],
        *,
        progress: _Progress,
    ) -> None:
        """Pull the FIT file for activities that do not have one yet.

        Deliberately a separate pass from the JSON detail above, rather than another
        endpoint in that loop. The JSON loop skips an activity whose summary is already
        in bronze — which is right for JSON and wrong here, because every activity
        recorded before this feature existed has the summary and no recording. Sharing
        that skip would have meant the entire back catalogue was never downloaded, and
        nothing would ever have reported it: the dashboard would look identical.

        A failure here is logged and dropped. The recording is an enrichment; an
        activity without one is complete in every way the score and the dashboard care
        about, and letting a corrupt file stop a sync would trade something valuable
        for something optional.
        """
        have = await files.known_keys(
            self._session, user_id=self._user_id, source=SOURCE, kind=FIT_KIND
        )
        wanted = [(key, day) for key, day in summaries if key not in have][:FIT_PER_RUN]
        if not wanted:
            return

        stored = 0
        for activity_id, day in wanted:
            try:
                blob = await client.call(
                    "download_activity",
                    activity_id,
                    dl_fmt=ActivityDownloadFormat.ORIGINAL,
                )
            except (NeedsReauth, RateLimited):
                raise
            except Exception as exc:  # noqa: BLE001 - an enrichment never fails a sync
                log.warning("garmin.fit_failed", activity_id=activity_id, error=str(exc))
                progress.failures.append(f"fit {activity_id}: {exc}")
                await self._mark_entity(FIT_KIND, activity_id, "error")
                continue

            if not isinstance(blob, bytes | bytearray) or not blob:
                await self._mark_entity(FIT_KIND, activity_id, "empty")
                continue

            result = await files.put(
                self._session,
                user_id=self._user_id,
                source=SOURCE,
                kind=FIT_KIND,
                entity_key=activity_id,
                content=bytes(blob),
                calendar_date=day,
            )
            if result.fresh:
                stored += 1

        log.info(
            "garmin.recordings_stored",
            stored=stored,
            attempted=len(wanted),
            remaining=max(0, len(summaries) - len(have) - len(wanted)),
        )

    async def _activity_summaries(
        self, run_id: uuid.UUID
    ) -> list[tuple[str, date | None, str | None]]:
        """Activity ids, days and types from the summaries this run was given."""
        result = await self._session.execute(
            select(RawPayload.payload, RawPayload.calendar_date).where(
                RawPayload.user_id == self._user_id,
                RawPayload.source == SOURCE,
                RawPayload.endpoint == "activities",
                # Seen by this run, not first stored by it. A summary that has not
                # changed keeps the run id that first stored it, and filtering on that
                # is how activities past the download cap were never looked at again.
                RawPayload.last_seen_at
                >= select(SyncRun.started_at).where(SyncRun.id == run_id).scalar_subquery(),
            )
        )
        summaries: dict[str, tuple[str, date | None, str | None]] = {}
        for payload, day in result.all():
            for item in payload if isinstance(payload, list) else [payload]:
                if not isinstance(item, dict):
                    continue
                activity_id = item.get("activityId")
                if activity_id is not None:
                    kind = item.get("activityType")
                    key = kind.get("typeKey") if isinstance(kind, dict) else None
                    summaries[str(activity_id)] = (str(activity_id), day, key)
        return list(summaries.values())

    # ── state transitions ──────────────────────────────────────────────────────

    async def _persist_tokens(self, client: GarminClient) -> None:
        """Capture the DI-token refresh the library performed in memory.

        With an inline-JSON tokenstore the library has nowhere to write a refreshed
        token, so if we do not read it back here it dies with the process — and the
        next run logs in through SSO from a datacenter IP.
        """
        try:
            tokens = client.export_tokens()
        except Exception as exc:  # noqa: BLE001 - never fail a run over bookkeeping
            log.warning("garmin.token_export_failed", error=str(exc))
            return
        if await self._vault.put(self._user_id, GARMIN_TOKENS, tokens):
            log.info("garmin.tokens_refreshed")

    async def _halt(
        self,
        connection: SourceConnection,
        status: str,
        run_status: str,
        detail: str,
        governor: RateGovernor,
    ) -> SyncOutcome:
        connection.status = status
        connection.status_detail = detail
        await self._session.commit()
        log.error("garmin.sync_halted", status=status, detail=detail)
        return SyncOutcome(status=run_status, requests=governor.requests_made, detail=detail)

    async def _finish(
        self,
        connection: SourceConnection,
        progress: _Progress,
        stopped: str | None,
        governor: RateGovernor,
    ) -> SyncOutcome:
        if stopped is not None:
            detail = stopped
            status = PARTIAL if progress.result.stored else DEGRADED
        elif progress.failures:
            detail = "; ".join(progress.failures[:5])
            status = PARTIAL
            connection.status = "active"
        else:
            detail = None
            status = SUCCESS
            connection.status = "active"

        connection.status_detail = detail
        await self._session.commit()
        return SyncOutcome(
            status=status,
            requests=progress.requests or governor.requests_made,
            stored=progress.result.stored,
            unchanged=progress.result.unchanged,
            detail=detail,
        )

    async def _connection(self) -> SourceConnection:
        result = await self._session.execute(
            select(SourceConnection).where(
                SourceConnection.user_id == self._user_id, SourceConnection.source == SOURCE
            )
        )
        connection = result.scalar_one_or_none()
        if connection is None:
            connection = SourceConnection(user_id=self._user_id, source=SOURCE, status="active")
            self._session.add(connection)
            await self._session.commit()
        return connection
