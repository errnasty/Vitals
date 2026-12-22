"""Turning uploads into the numbers on screen, after a batch and once a sync."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from vitals.analytics import recompute
from vitals.db.models import DerivedDaily
from vitals.gym.log import import_garmin as import_gym
from vitals.profile.fit import refresh as fit_profile
from vitals.score import score as score_day
from vitals.sources.files import store
from vitals.sources.healthkit import store as healthkit

# Fitness fades whether or not anyone uploads, so the last few days are always redone.
RECENT = timedelta(days=7)


async def rebuild(session: AsyncSession, *, user_id: uuid.UUID) -> date:
    """Bring everything above the uploads up to date. Hands back the first day redone.

    A daily score comes only with Apple Health: readiness is made of sleep and recovery,
    which no activity file holds.
    """
    waiting = await healthkit.waiting(session, user_id=user_id)
    changed = min(
        (day for day in (await store.prepare(session, user_id=user_id), waiting) if day),
        default=None,
    )
    since = datetime.now(UTC).date() - RECENT
    if changed is not None:
        await import_gym(session, user_id=user_id, since=changed)
        since = min(since, changed)
        # A deleted activity can leave days nothing would write over. One transaction
        # with the rewrite, so no screen sees the gap.
        await session.execute(
            delete(DerivedDaily).where(
                DerivedDaily.user_id == user_id, DerivedDaily.calendar_date >= since
            )
        )
    await recompute(session, user_id=user_id, start=since)
    if changed is not None:
        await fit_profile(session, user_id=user_id)
    await session.commit()
    if await healthkit.connection(session, user_id) is not None:
        await score_day(session, user_id=user_id, start=since)
        if waiting is not None:
            await healthkit.settled(session, user_id=user_id, since=waiting)
    return since
