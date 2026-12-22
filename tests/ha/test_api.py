"""VigorClient against a fake modem on localhost.

The fake speaks the web API as protocol.py describes it: form posts to
/cgi-bin/webproc.cgi, a session cookie from the login, a fresh CSRF token in
every answer that writes must send back. Status answers are the real,
redacted responses in tests/fixtures/. The session comes from create_client,
so the cookie jar is the one the integration uses.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from string import Formatter
from typing import Any
from unittest.mock import Mock, patch

from aiohttp import ClientConnectorCertificateError, web
from aiohttp.test_utils import TestServer
import pytest

from homeassistant.core import HomeAssistant

import custom_components.draytek_vigor
from custom_components.draytek_vigor import create_client
from custom_components.draytek_vigor.api import CannotConnect, InvalidAuth, VigorClient, VigorError
from custom_components.draytek_vigor.protocol import (
    CSRF_HEADER,
    DASHBOARD_PID,
    DSL_PID,
    PATH,
    REBOOT_PID,
    REBOOT_WITH_CURRENT,
    decode,
    encode,
)

FIXTURES = Path(__file__).parents[1] / "fixtures"
STRINGS = Path(custom_components.draytek_vigor.__file__).with_name("strings.json")
LOGIN = ("event", "552")
LOGOUT = ("event", "553")
DSL = (DSL_PID, "501")
DASHBOARD = (DASHBOARD_PID, "501")
REBOOT_READ = (REBOOT_PID, "501")
REBOOT = (REBOOT_PID, "555")
# Made up, not captured: the form offers factory defaults on purpose, the
# client must still send the current configuration.
REBOOT_RECORD = {"Name": "Reboot", "Reboot_With": "Factory Default Configuration", "Reboot_Schedule": [False]}


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def _assert_shown(err: VigorError, key: str, **placeholders: str) -> None:
    """The error has a text for the user, and that text gets just the values it needs."""
    assert (err.translation_key, err.placeholders) == (key, placeholders)
    text = json.loads(STRINGS.read_text(encoding="utf-8"))["exceptions"][key]["message"]
    assert {name for _, name, _, _ in Formatter().parse(text) if name is not None} == set(placeholders)


@dataclass
class Call:
    pid: str
    op: str
    ct: dict[str, Any]
    header_token: str | None
    form_token: str | None
    cookie: str | None


class FakeModem:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.sessions: set[str] = set()
        self.logins = 0
        self.tokens = 0
        # How a request without a valid session is answered.
        self.expired = "rid"
        # Fixed answers per pid, whatever the session.
        self.answers: dict[str, Any] = {}
        self.reboot_answer: Any = {"rid": "0006@1POP_REBOOTING"}
        self.host = ""

    @property
    def requests(self) -> list[tuple[str, str]]:
        return [(call.pid, call.op) for call in self.calls]

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post(PATH, self._handle)
        return app

    def _token(self) -> str:
        return f"token-{self.tokens}"

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        form = await request.post()
        pid, op = str(form["pid"]), str(form["op"])
        token = form.get("_token")
        cookie = request.cookies.get("SESSION")
        self.calls.append(
            Call(pid, op, decode(str(form["ct"])), request.headers.get(CSRF_HEADER), None if token is None else str(token), cookie)
        )
        self.tokens += 1
        headers = {CSRF_HEADER: self._token()}

        if (pid, op) == LOGIN:
            [login] = self.calls[-1].ct["ct"]
            if (login["Name"], login["Password"]) != ("admin", hashlib.sha512(b"secret").hexdigest()):
                return self._json({"rid": "0001"}, headers)
            self.logins += 1
            session = f"s{self.logins}"
            self.sessions.add(session)
            response = self._json({"rid": "0000"}, headers)
            response.set_cookie("SESSION", session)
            return response
        if (pid, op) == LOGOUT:
            self.sessions.discard(cookie or "")
            return self._json({"rid": "0000"}, headers)
        if cookie not in self.sessions:
            return self._expired(headers)
        if pid in self.answers:
            return self._answer(self.answers[pid], headers)
        if (pid, op) == DSL:
            return self._json(_fixture("dsl_status_showtime_fw5.json"), headers)
        if (pid, op) == DASHBOARD:
            return self._json(_fixture("dashboard_fw5_2_9.json"), headers)
        if (pid, op) == REBOOT_READ:
            return self._json({"rid": "0000", "ct": [{REBOOT_PID: [REBOOT_RECORD]}]}, headers)
        if (pid, op) == REBOOT:
            if not token or token != request.headers.get(CSRF_HEADER) or token != f"token-{self.tokens - 1}":
                return self._json({"rid": "2033"}, headers)  # "Login Timeout", as the modem says
            self.sessions.clear()
            return self._answer(self.reboot_answer, headers)
        return self._json({"rid": "9999"}, headers)

    def _expired(self, headers: dict[str, str]) -> web.StreamResponse:
        if self.expired == "redirect":
            raise web.HTTPFound("/login.html", headers=headers)
        if self.expired == "html":
            return web.Response(text="<html>login</html>", content_type="text/html", headers=headers)
        if self.expired == "empty":
            return self._json({"rid": "0000", "ct": []}, headers)
        return self._json({"rid": "2033"}, headers)

    def _answer(self, answer: Any, headers: dict[str, str]) -> web.StreamResponse:
        if isinstance(answer, str):
            return web.Response(text=answer, headers=headers)
        return self._json(answer, headers)

    @staticmethod
    def _json(data: dict[str, Any], headers: dict[str, str]) -> web.Response:
        return web.Response(text=encode(data), headers=headers)


@pytest.fixture(autouse=True)
def allow_sockets(socket_enabled: None) -> None:
    """The fake modem listens on 127.0.0.1, which needs real sockets."""


@pytest.fixture
async def modem() -> AsyncGenerator[FakeModem]:
    modem = FakeModem()
    server = TestServer(modem.app(), host="127.0.0.1")
    await server.start_server()
    modem.host = f"127.0.0.1:{server.port}"
    yield modem
    await server.close()


def _client(hass: HomeAssistant, host: str, password: str = "secret") -> VigorClient:
    data = {"host": host, "ssl": False, "username": "admin", "password": password}
    return create_client(hass, data, auto_cleanup=False)


@pytest.fixture
async def client(hass: HomeAssistant, modem: FakeModem) -> AsyncGenerator[VigorClient]:
    client = _client(hass, modem.host)
    yield client
    await client.async_close()


async def test_status_logs_in_once(client: VigorClient, modem: FakeModem) -> None:
    dsl, system = await client.async_get_status()
    assert (dsl.status, dsl.mode, dsl.profile) == ("Showtime", "VDSL2", "17a")
    assert system is not None and system.model == "Vigor167"

    await client.async_get_status()
    assert modem.requests == [LOGIN, DSL, DASHBOARD, DSL, DASHBOARD]
    # The cookie from the login sticks, although the modem is addressed by IP.
    assert [call.cookie for call in modem.calls] == [None, "s1", "s1", "s1", "s1"]


async def test_latest_csrf_token_goes_back(client: VigorClient, modem: FakeModem) -> None:
    await client.async_get_status()
    login, dsl, dashboard = modem.calls
    assert (login.header_token, login.form_token) == (None, None)
    assert dsl.header_token == dsl.form_token == "token-1"
    assert dashboard.header_token == dashboard.form_token == "token-2"


@pytest.mark.parametrize("expired", ["rid", "redirect", "html", "empty"])
async def test_dead_session_logs_in_again(client: VigorClient, modem: FakeModem, expired: str) -> None:
    """A modem restart or session timeout answers in several ways; each gets one new login."""
    await client.async_get_dsl_status()
    modem.sessions.clear()
    modem.expired = expired

    dsl = await client.async_get_dsl_status()
    assert dsl.status == "Showtime"
    # The old session is logged out first, so sessions do not pile up on the modem.
    assert modem.requests == [LOGIN, DSL, DSL, LOGOUT, LOGIN, DSL]
    assert modem.calls[-1].cookie == "s2"


async def test_explicit_login(client: VigorClient, modem: FakeModem) -> None:
    await client.async_login()
    await client.async_get_dsl_status()
    assert modem.requests == [LOGIN, DSL]


async def test_wrong_password(hass: HomeAssistant, modem: FakeModem) -> None:
    client = _client(hass, modem.host, password="wrong")
    with pytest.raises(InvalidAuth, match="rid 0001") as err:
        await client.async_get_status()
    _assert_shown(err.value, "login_rejected", code="0001")
    # Not logged in: closing sends no logout.
    await client.async_close()
    assert modem.requests == [LOGIN]


async def test_unreachable(hass: HomeAssistant) -> None:
    client = _client(hass, "127.0.0.1:1")
    with pytest.raises(CannotConnect, match="127.0.0.1:1") as err:
        await client.async_get_status()
    _assert_shown(err.value, "cannot_connect", url="http://127.0.0.1:1")
    await client.async_close()


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (TimeoutError(), "timeout"),
        (ClientConnectorCertificateError(Mock(), Exception("self-signed")), "certificate_rejected"),
    ],
)
async def test_connection_errors_are_told_apart(client: VigorClient, modem: FakeModem, error, key: str) -> None:
    with patch.object(client._session, "post", side_effect=error), pytest.raises(CannotConnect) as err:
        await client.async_get_status()
    _assert_shown(err.value, key, url=f"http://{modem.host}")


async def test_answer_is_not_the_api(client: VigorClient, modem: FakeModem) -> None:
    """Something else answers at the address, or the modem redirects to HTTPS."""
    modem.answers[DSL_PID] = "<html>"
    with pytest.raises(CannotConnect, match="unexpected answer") as err:
        await client.async_get_dsl_status()
    _assert_shown(err.value, "unexpected_answer", status="200")


async def test_answer_rejected_after_login(client: VigorClient, modem: FakeModem) -> None:
    modem.answers[DSL_PID] = {"rid": "2010"}
    with pytest.raises(CannotConnect, match="failed after login") as err:
        await client.async_get_dsl_status()
    _assert_shown(err.value, "request_refused", page=DSL_PID, code="2010")
    assert modem.requests == [LOGIN, DSL]


async def test_unparsable_answer_after_login(client: VigorClient, modem: FakeModem) -> None:
    modem.answers[DSL_PID] = {"rid": "0000", "ct": []}
    with pytest.raises(CannotConnect, match="Setting") as err:
        await client.async_get_dsl_status()
    _assert_shown(err.value, "missing_data", page=DSL_PID)


@pytest.mark.parametrize("answer", [{"rid": "2010_1"}, {"rid": "0000", "ct": [[]]}, "<html>"])
async def test_dashboard_is_best_effort(client: VigorClient, modem: FakeModem, answer: Any) -> None:
    """No dashboard: the line values still come, and no new login is tried."""
    modem.answers[DASHBOARD_PID] = answer
    dsl, system = await client.async_get_status()
    assert dsl.status == "Showtime"
    assert system is None
    assert modem.requests == [LOGIN, DSL, DASHBOARD]


async def test_reboot(client: VigorClient, modem: FakeModem) -> None:
    await client.async_reboot()
    assert modem.requests == [LOGIN, REBOOT_READ, REBOOT]
    reboot = modem.calls[-1]
    # A write needs the latest token as header and form field.
    assert reboot.header_token == reboot.form_token == "token-2"
    [form] = reboot.ct["ct"][0][REBOOT_PID]
    assert form["name"] == "Reboot"
    assert form["data"] == {**REBOOT_RECORD, "Reboot_With": REBOOT_WITH_CURRENT}

    # The session died with the reboot: the next poll logs in without logging out.
    await client.async_get_dsl_status()
    assert modem.requests[3:] == [LOGIN, DSL]


async def test_reboot_rejected_keeps_the_session(client: VigorClient, modem: FakeModem) -> None:
    modem.reboot_answer = {"rid": "2033"}
    with pytest.raises(CannotConnect, match="reboot not accepted") as err:
        await client.async_reboot()
    _assert_shown(err.value, "reboot_refused", code="2033")
    modem.sessions.add("s1")  # the fake drops sessions on a reboot request
    await client.async_get_dsl_status()
    assert modem.requests == [LOGIN, REBOOT_READ, REBOOT, DSL]


async def test_reboot_without_clean_answer(
    client: VigorClient, modem: FakeModem, caplog: pytest.LogCaptureFixture
) -> None:
    """A modem going down may answer garbage; the request went out, so it counts."""
    modem.reboot_answer = "<html>"
    await client.async_reboot()
    assert "assuming it was accepted" in caplog.text
    await client.async_get_dsl_status()
    assert modem.requests == [LOGIN, REBOOT_READ, REBOOT, LOGIN, DSL]


async def test_logout(client: VigorClient, modem: FakeModem) -> None:
    await client.async_get_dsl_status()
    await client.async_logout()
    await client.async_logout()
    assert modem.requests == [LOGIN, DSL, LOGOUT]
    assert modem.calls[-1].ct["ct"] == [{"Username": "admin"}]
    assert modem.sessions == set()


async def test_failed_logout_is_ignored(hass: HomeAssistant, modem: FakeModem) -> None:
    server = TestServer(web.Application(), host="127.0.0.1")
    await server.start_server()
    client = _client(hass, modem.host)
    await client.async_get_dsl_status()
    # The modem went away: the logout fails quietly and the session is forgotten.
    client._url = f"http://127.0.0.1:{server.port}{PATH}"
    await server.close()
    await client.async_close()
    assert modem.requests == [LOGIN, DSL]
