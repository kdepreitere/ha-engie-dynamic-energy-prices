"""ENGIE Belgium API client: Auth0 login (PKCE + SMS/e-mail MFA) and EPEX prices.

The login flow is adapted from https://github.com/DaanVervacke/hass-engie-be
(Copyright (c) 2025-2026 Daan Vervacke, MIT licence), trimmed to what the
dynamic tariff sensors need.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

import aiohttp

from .const import (
    AUTH_BASE_URL,
    CLIENT_ID,
    EPEX_URL,
    MFA_METHOD_SMS,
    OAUTH_AUDIENCE,
    OAUTH_SCOPES,
    REDIRECT_URI,
    USER_AGENT_BROWSER,
    USER_AGENT_NATIVE,
)

_LOGGER = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 30


class EngieApiError(Exception):
    """Base error for the ENGIE API client."""


class EngieCommunicationError(EngieApiError):
    """Network problem, timeout or unexpected HTTP status."""


class EngieAuthError(EngieApiError):
    """Bad credentials, or the token chain is no longer valid."""


class EngieMfaError(EngieApiError):
    """The MFA code was rejected."""


class EpexNotPublishedError(EngieApiError):
    """ENGIE answers 404 when no prices exist yet for the requested window."""


@dataclass
class AuthFlowState:
    """State kept between the credentials step and the MFA-code step."""

    session: aiohttp.ClientSession
    login_state: str
    mfa_challenge_state: str
    code_verifier: str
    mfa_method: str


_BROWSER_HEADERS: dict[str, str] = {
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8,"
        "application/signed-exchange;v=b3;q=0.7"
    ),
    "User-Agent": USER_AGENT_BROWSER,
    "sec-ch-ua": '"Chromium";v="142", "Google Chrome";v="142", "Not_A Brand";v="99"',
    "sec-ch-ua-mobile": "?1",
    "sec-ch-ua-platform": '"Android"',
}

_TOKEN_HEADERS: dict[str, str] = {
    "Accept": "application/json",
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": USER_AGENT_NATIVE,
}

_STATE_RE = r"state=([a-zA-Z0-9_-]+)"
_CODE_RE = r"code=([a-zA-Z0-9_-]+)"


def _b64url(data: bytes) -> str:
    return urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _generate_pkce() -> tuple[str, str, str, str]:
    """Return (state, nonce, code_verifier, code_challenge)."""
    verifier = _b64url(os.urandom(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return os.urandom(16).hex(), os.urandom(16).hex(), verifier, challenge


def _find(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text)
    return match.group(1) if match else None


def _iso_ms_z(value: datetime) -> str:
    """ISO-8601 UTC with millisecond precision and a literal Z (the only shape ENGIE accepts)."""
    iso = value.astimezone(UTC).isoformat(timespec="milliseconds")
    return f"{iso.removesuffix('+00:00')}Z"


class EngieApiClient:
    """Holds the token pair, refreshes it, and fetches EPEX prices."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        self._session = session
        self.access_token = access_token
        self.refresh_token = refresh_token
        # ENGIE rotates the refresh token on every use: two concurrent
        # refreshes would spend the same token twice and kill the chain.
        self._token_lock = asyncio.Lock()

    # ------------------------------------------------------------ login
    @staticmethod
    async def async_start_login(
        username: str, password: str, mfa_method: str = MFA_METHOD_SMS
    ) -> AuthFlowState:
        """Submit username/password and trigger the SMS or e-mail code.

        Uses a private session so the Auth0 cookies never touch HA's shared one.
        """
        session = aiohttp.ClientSession()
        try:
            return await EngieApiClient._login_until_mfa(
                session, username, password, mfa_method
            )
        except BaseException:
            await session.close()
            raise

    @staticmethod
    async def async_finish_login(flow: AuthFlowState, code: str) -> tuple[str, str]:
        """Submit the MFA code and return (access_token, refresh_token).

        On EngieMfaError the flow stays open so the user can retry the code.
        """
        try:
            tokens = await EngieApiClient._login_after_mfa(flow, code.strip())
        except EngieMfaError:
            raise
        except BaseException:
            await flow.session.close()
            raise
        await flow.session.close()
        return tokens

    @staticmethod
    async def _login_until_mfa(
        session: aiohttp.ClientSession, username: str, password: str, mfa_method: str
    ) -> AuthFlowState:
        state, nonce, verifier, challenge = _generate_pkce()

        # 1. /authorize -> redirect to the universal login page.
        body = await _request(
            session, "GET", f"{AUTH_BASE_URL}/authorize",
            headers=_BROWSER_HEADERS,
            params={
                "redirect_uri": REDIRECT_URI,
                "client_id": CLIENT_ID,
                "response_type": "code",
                "ui_locales": "nl",
                "state": state,
                "nonce": nonce,
                "scope": OAUTH_SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "audience": OAUTH_AUDIENCE,
                "app_scheme": "be-engie-smart",
                "cancel_redirect": "be-engie-smart://cancel-registration-redirect",
            },
        )
        authorize_state = _find(body, _STATE_RE)
        if not authorize_state:
            raise EngieAuthError("Login page did not return a state")
        page = {"state": authorize_state, "ui_locales": "nl"}
        browser_flags = {
            "js-available": "true",
            "webauthn-available": "true",
            "is-brave": "false",
            "webauthn-platform-available": "true",
        }

        # 2-3. Username.
        await _request(session, "GET", f"{AUTH_BASE_URL}/u/login/identifier",
                       headers=_BROWSER_HEADERS, params=page)
        await _request(
            session, "POST", f"{AUTH_BASE_URL}/u/login/identifier",
            headers=_BROWSER_HEADERS, params=page,
            data={
                "state": authorize_state,
                "allow-passkeys": "true",
                "username": username,
                **browser_flags,
                "ulp-remember-me-present": "true",
                "ulp-remember-me": "on",
            },
        )

        # 4-5. Password.
        await _request(session, "GET", f"{AUTH_BASE_URL}/u/login/password",
                       headers=_BROWSER_HEADERS, params=page)
        body = await _request(
            session, "POST", f"{AUTH_BASE_URL}/u/login/password",
            headers=_BROWSER_HEADERS, params=page,
            data={
                "state": authorize_state,
                "username": username,
                "password": password,
                **browser_flags,
            },
            raise_on_error=False,
        )
        login_state = _find(body, _STATE_RE)
        if not login_state:
            raise EngieAuthError("Login rejected (wrong e-mail or password?)")

        # 6. Resume -> MFA challenge.
        body = await _request(session, "GET", f"{AUTH_BASE_URL}/authorize/resume",
                              headers=_BROWSER_HEADERS, params={"state": login_state})
        mfa_state = _find(body, _STATE_RE)
        if not mfa_state:
            raise EngieAuthError("No MFA challenge returned")
        mfa_page = {"state": mfa_state, "ui_locales": "nl"}

        # 7. Trigger the code (SMS is the default authenticator).
        if mfa_method == MFA_METHOD_SMS:
            await _request(session, "GET", f"{AUTH_BASE_URL}/u/mfa-sms-challenge",
                           headers=_BROWSER_HEADERS, params=mfa_page)
        else:
            await _request(session, "POST", f"{AUTH_BASE_URL}/u/mfa-sms-challenge",
                           headers=_BROWSER_HEADERS, params=mfa_page,
                           data={"state": mfa_state, "action": "pick-authenticator"})
            await _request(session, "GET", f"{AUTH_BASE_URL}/u/mfa-login-options",
                           headers=_BROWSER_HEADERS, params=mfa_page)
            await _request(session, "POST", f"{AUTH_BASE_URL}/u/mfa-login-options",
                           headers=_BROWSER_HEADERS, params=mfa_page,
                           data={"state": mfa_state, "action": "email::1"})
            await _request(session, "GET", f"{AUTH_BASE_URL}/u/mfa-email-challenge",
                           headers=_BROWSER_HEADERS, params=mfa_page)

        return AuthFlowState(
            session=session,
            login_state=login_state,
            mfa_challenge_state=mfa_state,
            code_verifier=verifier,
            mfa_method=mfa_method,
        )

    @staticmethod
    async def _login_after_mfa(flow: AuthFlowState, code: str) -> tuple[str, str]:
        session = flow.session
        mfa_page = {"state": flow.mfa_challenge_state, "ui_locales": "nl"}

        # 8. Submit the code. A wrong code re-serves the form without a redirect state.
        if flow.mfa_method == MFA_METHOD_SMS:
            url = f"{AUTH_BASE_URL}/u/mfa-sms-challenge"
            data = {"state": flow.mfa_challenge_state, "code": code}
        else:
            url = f"{AUTH_BASE_URL}/u/mfa-email-challenge"
            data = {"state": flow.mfa_challenge_state, "code": code, "action": "default"}
        body = await _request(session, "POST", url, headers=_BROWSER_HEADERS,
                              params=mfa_page, data=data, raise_on_error=False)
        if not _find(body, _STATE_RE):
            raise EngieMfaError("MFA code rejected")

        # 9. Resume: either straight to the app callback, or a passkey prompt first.
        resume = {"state": flow.login_state}
        body, headers = await _request(
            session, "GET", f"{AUTH_BASE_URL}/authorize/resume",
            headers=_BROWSER_HEADERS, params=resume, include_headers=True,
        )
        location = headers.get("Location", "")
        if location.startswith(REDIRECT_URI):
            auth_code = _find(location, _CODE_RE)
        else:
            # 10-12. Decline passkey enrolment, then resume again for the code.
            passkey_state = _find(body, _STATE_RE)
            if not passkey_state:
                raise EngieAuthError("Unexpected page after MFA")
            passkey_page = {"state": passkey_state, "ui_locales": "nl"}
            await _request(session, "GET", f"{AUTH_BASE_URL}/u/passkey-enrollment",
                           headers=_BROWSER_HEADERS, params=passkey_page)
            await _request(session, "POST", f"{AUTH_BASE_URL}/u/passkey-enrollment",
                           headers=_BROWSER_HEADERS, params=passkey_page,
                           data={"state": passkey_state,
                                 "action": "abort-passkey-enrollment"})
            body, headers = await _request(
                session, "GET", f"{AUTH_BASE_URL}/authorize/resume",
                headers=_BROWSER_HEADERS, params=resume, include_headers=True,
            )
            auth_code = _find(body, _CODE_RE) or _find(headers.get("Location", ""), _CODE_RE)
        if not auth_code:
            raise EngieAuthError("No authorization code returned")

        # 13. Exchange the code for tokens.
        result = await _request(
            session, "POST", f"{AUTH_BASE_URL}/oauth/token",
            headers=_TOKEN_HEADERS, json_response=True,
            data={
                "code": auth_code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
                "code_verifier": flow.code_verifier,
                "client_id": CLIENT_ID,
            },
        )
        return result["access_token"], result["refresh_token"]

    # ------------------------------------------------------------ tokens
    async def async_refresh_token(self) -> tuple[str, str]:
        """Rotate the token pair. Raises EngieAuthError when the chain is dead."""
        if not self.refresh_token:
            raise EngieAuthError("No refresh token stored")
        token_at_entry = self.refresh_token
        async with self._token_lock:
            if self.refresh_token != token_at_entry and self.access_token:
                # Someone else rotated while we waited.
                return self.access_token, self.refresh_token
            result = await _request(
                self._session, "POST", f"{AUTH_BASE_URL}/oauth/token",
                headers=_TOKEN_HEADERS, json_response=True,
                data={
                    "refresh_token": self.refresh_token,
                    "audience": OAUTH_AUDIENCE,
                    "grant_type": "refresh_token",
                    "scope": OAUTH_SCOPES,
                    "redirect_uri": REDIRECT_URI,
                    "client_id": CLIENT_ID,
                },
                auth_statuses=(HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED,
                               HTTPStatus.FORBIDDEN),
            )
            self.access_token = result["access_token"]
            self.refresh_token = result["refresh_token"]
            _LOGGER.debug(
                "Token refreshed (access expires in %ss, refresh in %ss)",
                result.get("expires_in"), result.get("refresh_token_expires_in"),
            )
            return self.access_token, self.refresh_token

    # ------------------------------------------------------------ prices
    async def async_get_epex_prices(
        self, start: datetime, end: datetime, granularity: str = "QUARTER_HOURLY"
    ) -> dict[str, Any]:
        """Fetch EPEX day-ahead prices for [start, end). Raises EpexNotPublishedError on 404."""
        return await _request(
            self._session, "GET", EPEX_URL,
            headers={
                "User-Agent": USER_AGENT_BROWSER,
                "Accept": "application/json, application/problem+json",
                "Authorization": f"Bearer {self.access_token}",
            },
            params={"from": _iso_ms_z(start), "to": _iso_ms_z(end),
                    "granularity": granularity},
            json_response=True,
            not_found_error=EpexNotPublishedError,
        )


async def _request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    json_response: bool = False,
    include_headers: bool = False,
    raise_on_error: bool = True,
    auth_statuses: tuple[int, ...] = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN),
    not_found_error: type[EngieApiError] | None = None,
) -> Any:
    """One HTTP call with uniform error mapping. Redirects are never followed."""
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            async with session.request(
                method, url, headers=headers, params=params, data=data,
                allow_redirects=False,
            ) as resp:
                if raise_on_error:
                    if resp.status in auth_statuses:
                        raise EngieAuthError(f"{method} {url} -> HTTP {resp.status}")
                    if resp.status == HTTPStatus.NOT_FOUND and not_found_error:
                        raise not_found_error(f"{method} {url} -> HTTP 404")
                    if resp.status >= HTTPStatus.BAD_REQUEST:
                        raise EngieCommunicationError(f"{method} {url} -> HTTP {resp.status}")
                body = await resp.json(content_type=None) if json_response else await resp.text()
                if include_headers:
                    return body, dict(resp.headers)
                return body
    except EngieApiError:
        raise
    except TimeoutError as err:
        raise EngieCommunicationError(f"Timeout on {method} {url}") from err
    except (aiohttp.ClientError, ValueError) as err:
        raise EngieCommunicationError(f"{method} {url} failed: {err}") from err
