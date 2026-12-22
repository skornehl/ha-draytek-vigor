"""Async client for the Vigor web API."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any, TypeVar

import aiohttp

from .protocol import (
    CSRF_HEADER,
    DASHBOARD_OP,
    DASHBOARD_PID,
    DASHBOARD_QUERY,
    DSL_OP,
    DSL_PID,
    DSL_QUERY,
    EVENT_PID,
    LOGIN_OP,
    LOGIN_PID,
    LOGOUT_OP,
    PATH,
    REBOOT_OP,
    REBOOT_PID,
    REBOOT_QUERY,
    REBOOT_READ_OP,
    DslStatus,
    ProtocolError,
    SystemStatus,
    decode,
    encode,
    is_ok,
    is_reboot_accepted,
    login_payload,
    logout_payload,
    parse_dashboard,
    parse_dsl_status,
    parse_reboot_record,
    reboot_payload,
)

_LOGGER = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=15)
# Logout is best effort; never hold up unload or a re-login for long.
LOGOUT_TIMEOUT = aiohttp.ClientTimeout(total=5)
T = TypeVar("T")


class VigorError(Exception):
    """Base error.

    Home Assistant shows the text behind translation_key ("exceptions" in
    strings.json) in the user's language; message is for the log only.
    """

    def __init__(self, message: str, translation_key: str, placeholders: dict[str, str]) -> None:
        super().__init__(message)
        self.translation_key = translation_key
        self.placeholders = placeholders


class CannotConnect(VigorError):
    """Router not reachable or answered garbage."""


class BadResponse(CannotConnect):
    """The answer was not prefix-padded base64 (redirect, HTML page)."""


class InvalidAuth(VigorError):
    """Login rejected."""


def _code(data: dict[str, Any]) -> dict[str, str]:
    """Placeholder with the modem's result code (rid)."""
    return {"code": str(data.get("rid", "-"))}


class VigorClient:
    """One logged-in web session.

    The session must use a cookie jar with unsafe=True: aiohttp drops cookies
    set by plain IP hosts otherwise, and the login would never stick.
    """

    def __init__(
        self, session: aiohttp.ClientSession, host: str, username: str, password: str, use_https: bool = False
    ) -> None:
        self._session = session
        self._base_url = f"{'https' if use_https else 'http'}://{host}"
        self._url = f"{self._base_url}{PATH}"
        self._username = username
        self._password = password
        self._csrf = ""
        self._logged_in = False
        self._lock = asyncio.Lock()

    async def _post(
        self, pid: str, op: str, payload: dict[str, Any], timeout: aiohttp.ClientTimeout = TIMEOUT
    ) -> dict[str, Any]:
        form = {"pid": pid, "op": op, "ct": encode(payload)}
        headers = {}
        if self._csrf:
            form["_token"] = headers[CSRF_HEADER] = self._csrf
        try:
            async with self._session.post(
                self._url, data=form, headers=headers, timeout=timeout, allow_redirects=False
            ) as resp:
                body = await resp.text(errors="replace")
                if token := resp.headers.get(CSRF_HEADER):
                    self._csrf = token
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            if isinstance(err, TimeoutError):
                key = "timeout"
            elif isinstance(err, aiohttp.ClientConnectorCertificateError):
                key = "certificate_rejected"
            else:
                key = "cannot_connect"
            raise CannotConnect(
                f"{self._url}: {err!r}", translation_key=key, placeholders={"url": self._base_url}
            ) from err
        try:
            return decode(body)
        except ProtocolError as err:
            # Expired session (redirect/login page) or "Force HTTPS" switched on.
            raise BadResponse(
                f"unexpected answer (HTTP {resp.status}): {err}",
                translation_key="unexpected_answer",
                placeholders={"status": str(resp.status)},
            ) from err

    def _forget_session(self) -> None:
        self._csrf = ""
        self._logged_in = False
        self._session.cookie_jar.clear()

    async def _logout_unlocked(self) -> None:
        """End the current web session (best effort), then forget it locally."""
        if self._logged_in:
            try:
                await self._post(EVENT_PID, LOGOUT_OP, logout_payload(self._username), LOGOUT_TIMEOUT)
            except VigorError as err:
                _LOGGER.debug("Logout failed: %s", err)
        self._forget_session()

    async def _login_unlocked(self) -> None:
        # Log the old session out first, so re-logins do not pile up sessions
        # on the modem (it allows only a few at once).
        await self._logout_unlocked()
        data = await self._post(LOGIN_PID, LOGIN_OP, login_payload(self._username, self._password))
        if not is_ok(data):
            # The rid does not say why (wrong password, too many sessions, lockout).
            raise InvalidAuth(
                f"login rejected (rid {data.get('rid')})", translation_key="login_rejected", placeholders=_code(data)
            )
        self._logged_in = True

    async def async_login(self) -> None:
        async with self._lock:
            await self._login_unlocked()

    async def _request_unlocked(
        self, pid: str, op: str, payload: dict[str, Any], parse: Callable[[dict[str, Any]], T]
    ) -> T:
        """Post and parse; log in again once if the session looks dead.

        A dead session may answer with a rid other than 0000, with a redirect or
        HTML page, or with an empty ct - all of these trigger one fresh login.
        """
        if self._logged_in:
            try:
                data = await self._post(pid, op, payload)
                if is_ok(data):
                    return parse(data)
                _LOGGER.debug("%s answered rid %s, logging in again", pid, data.get("rid"))
            except (BadResponse, ProtocolError) as err:
                _LOGGER.debug("%s failed (%s), logging in again", pid, err)
        await self._login_unlocked()
        data = await self._post(pid, op, payload)
        if not is_ok(data):
            raise CannotConnect(
                f"{pid} failed after login (rid {data.get('rid')})",
                translation_key="request_refused",
                placeholders={"page": pid, **_code(data)},
            )
        try:
            return parse(data)
        except ProtocolError as err:
            raise CannotConnect(
                f"{pid}: {err}", translation_key="missing_data", placeholders={"page": pid}
            ) from err

    async def async_get_dsl_status(self) -> DslStatus:
        async with self._lock:
            return await self._request_unlocked(DSL_PID, DSL_OP, DSL_QUERY, parse_dsl_status)

    async def async_get_status(self) -> tuple[DslStatus, SystemStatus | None]:
        """DSL status, then the dashboard on the same session.

        The dashboard is best effort: a firmware without it (or a hiccup) must
        not take the line values down, and its failure must not trigger a
        re-login on every poll, so it gets one plain request and None on error.
        """
        async with self._lock:
            dsl = await self._request_unlocked(DSL_PID, DSL_OP, DSL_QUERY, parse_dsl_status)
            try:
                data = await self._post(DASHBOARD_PID, DASHBOARD_OP, DASHBOARD_QUERY)
                if is_ok(data):
                    return dsl, parse_dashboard(data)
                _LOGGER.debug("Dashboard answered rid %s", data.get("rid"))
            except (CannotConnect, ProtocolError) as err:
                _LOGGER.debug("Dashboard failed: %s", err)
            return dsl, None

    async def async_reboot(self) -> None:
        """Reboot the modem with its current configuration (about 70 s offline).

        DSL drops and resyncs; in bridge mode the router behind it dials in
        again on its own. Reading the form and sending it back happen under one
        lock, so a poll cannot swap the session in between.
        """
        async with self._lock:
            record = await self._request_unlocked(REBOOT_PID, REBOOT_READ_OP, REBOOT_QUERY, parse_reboot_record)
            try:
                data = await self._post(REBOOT_PID, REBOOT_OP, reboot_payload(record))
            except CannotConnect as err:
                # The request went out; a modem that resets the connection or
                # answers garbage while going down has most likely accepted it.
                _LOGGER.warning("No clean answer to the reboot request, assuming it was accepted: %s", err)
                self._forget_session()
                return
            if not is_reboot_accepted(data):
                # Session is still valid; keep it.
                raise CannotConnect(
                    f"reboot not accepted (rid {data.get('rid')})",
                    translation_key="reboot_refused",
                    placeholders=_code(data),
                )
            self._forget_session()

    async def async_logout(self) -> None:
        """End the web session, so it does not count against the modem's limit."""
        async with self._lock:
            await self._logout_unlocked()

    async def async_close(self) -> None:
        """Log out and release a session created with auto_cleanup=False."""
        await self.async_logout()
        self._session.detach()
