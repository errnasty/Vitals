"""The gates that keep a public URL from being an open health-data endpoint."""

from __future__ import annotations

import pytest

from tests.support import EMAIL, external_settings, local_settings
from vitals.auth.errors import NotAllowed
from vitals.auth.policy import AuthNotReady, assert_auth_ready, check_allowed
from vitals.auth.verifier import TokenVerifier


async def _principal(**overrides: object):
    from tests.support import hs256

    return await TokenVerifier(local_settings()).verify(hs256(**overrides))


async def test_allowlisted_address_is_accepted() -> None:
    principal = await _principal()
    check_allowed(local_settings(allowed_emails=[EMAIL]), principal)


async def test_allowlist_is_case_insensitive() -> None:
    principal = await _principal(email="Owner@Example.com")
    check_allowed(local_settings(allowed_emails=["OWNER@example.COM"]), principal)


async def test_other_accounts_are_rejected() -> None:
    """The gate that holds however the token was issued, and whoever issued it."""
    principal = await _principal(email="stranger@example.com")
    with pytest.raises(NotAllowed):
        check_allowed(local_settings(allowed_emails=[EMAIL]), principal)


KEY = "k" * 32


@pytest.mark.parametrize(
    ("expected", "sent", "in_"),
    [
        (KEY, KEY, True),
        (KEY, "x" * 32, False),
        (KEY, None, False),
        (None, None, False),
        ("k", "k", False),
    ],
)
async def test_the_app_can_vouch_for_someone_with_the_service_key(
    monkeypatch: pytest.MonkeyPatch, expected: str | None, sent: str | None, in_: bool
) -> None:
    from fastapi.security import HTTPAuthorizationCredentials

    from tests.support import hs256
    from vitals.api import deps

    settings = local_settings(allowed_emails=[EMAIL], service_key=expected)
    monkeypatch.setattr(deps, "get_verifier", lambda: TokenVerifier(settings))
    bearer = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=hs256(email="friend@example.com")
    )
    if in_:
        principal = await deps.current_principal(bearer, settings, sent)
        assert principal.email == "friend@example.com"
    else:
        with pytest.raises(NotAllowed):
            await deps.current_principal(bearer, settings, sent)


async def test_token_without_an_email_is_rejected_when_an_allowlist_exists() -> None:
    principal = await _principal(email=None)
    with pytest.raises(NotAllowed):
        check_allowed(local_settings(allowed_emails=[EMAIL]), principal)


def test_allowlist_parses_a_comma_separated_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    from vitals.config import Settings

    monkeypatch.setenv("VITALS_ALLOWED_EMAILS", "One@Example.com, two@example.com")
    assert Settings().allowed_emails == ["one@example.com", "two@example.com"]


def test_local_may_run_with_nothing_configured() -> None:
    assert_auth_ready(local_settings(auth_jwt_secret=None))


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "VITALS_ALLOWED_EMAILS is empty"),
        (
            {"auth_jwt_secret": None, "allowed_emails": [EMAIL]},
            "neither VITALS_AUTH_JWT_SECRET",
        ),
        ({"auth_disabled": True, "allowed_emails": [EMAIL]}, "VITALS_AUTH_DISABLED"),
    ],
)
def test_production_refuses_to_start_when_misconfigured(
    overrides: dict[str, object], expected: str
) -> None:
    """Fail the deploy, rather than serve health data unprotected on a public URL."""
    settings = local_settings(environment="production", **overrides)
    with pytest.raises(AuthNotReady, match=expected):
        assert_auth_ready(settings)


def test_production_starts_when_self_issuing() -> None:
    """No external provider needed: a signing secret plus an allowlist is a valid deploy."""
    assert_auth_ready(local_settings(environment="production", allowed_emails=[EMAIL]))


def test_production_starts_behind_an_external_issuer() -> None:
    assert_auth_ready(external_settings(environment="production", allowed_emails=[EMAIL]))
