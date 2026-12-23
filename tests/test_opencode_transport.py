"""Prompt attachments too large for `opencode api --data` go to the registered local service."""

import asyncio
import base64
import copy
import json

from pathlib import Path

import httpx
import pytest

from bridge import opencode
from bridge.opencode import OpenCode, OpenCodeError, OpenCodeUncertain


SESSION = "ses_transport"
MESSAGE = "msg_transport"
DIRECTORY = "/tmp/opencode/transport-workspace"
MODEL = {"providerID": "fixture", "id": "model"}
BINDING = {"sessionID": SESSION, "owner": "owner-fixture", "directory": DIRECTORY}
VERSION = "2.6.6"
PID = 4242
# Fixtures only: no real registration file is read anywhere in this module.
PASSWORD = "fixture-password-not-a-real-one"
REGISTRATION = {"id": "service-fixture", "version": VERSION, "url": "http://0.0.0.0:4096", "pid": PID,
                "password": PASSWORD}
MISSING = object()
INFO = "/api/info"
SESSION_PATH = f"/api/session/{SESSION}"
PROMPT_PATH = f"{SESSION_PATH}/prompt"
REAL_CLIENT = httpx.AsyncClient


def basic(password):
    return "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()


def data_uri(size):
    return "data:image/png;base64," + "A" * size


def large_files():
    return [{"uri": data_uri(opencode._ARGV_LIMIT), "name": "image-1.png"}]


def small_files():
    return [{"uri": data_uri(1024), "name": "image-1.png"}]


def session_row(**changes):
    row = {"id": SESSION, "agent": "build", "location": {"directory": DIRECTORY},
           "metadata": {"wnab": dict(BINDING)}, "model": MODEL, "permissions": []}
    row.update(changes)
    return row


def receipt(body):
    """What the V2 prompt endpoint answers for a stored user message."""
    return {"id": body["id"], "sessionID": SESSION, "type": "user", "payload": {
        "text": body["text"], "metadata": body["metadata"],
        "files": [{"mime": "image/png", "data": "stored-fixture"} for _ in body.get("files", [])]}}


def registration_env(state, info):
    """Write ``info`` as the registration under ``state``; return the environment the CLI gets."""
    path = state / "opencode" / "service.json"
    path.parent.mkdir(parents=True)
    if info is not None:
        info = {key: value for key, value in info.items() if value is not MISSING} if isinstance(info, dict) else info
        path.write_text(info if isinstance(info, str) else json.dumps(info), encoding="utf-8")
    return {"XDG_STATE_HOME": str(state), "HOME": str(state)}


def paths(requests):
    return [(request.method, request.url.path) for request in requests]


class FakeProcess:
    returncode = 0

    def __init__(self, body):
        self.stdout = json.dumps(body).encode()

    async def communicate(self):
        return self.stdout, b""


class FakeCLI:
    """Stands in for ``opencode api``: records every argv and serves the session read and prompt."""

    def __init__(self, session):
        self.session = session
        self.calls = []

    async def __call__(self, *args, stdin=None, stdout=None, stderr=None, env=None):
        self.calls.append(args)
        method, path = args[2], args[3]
        if (method, path) == ("get", SESSION_PATH):
            return FakeProcess({"data": self.session})
        if (method, path) == ("post", PROMPT_PATH):
            return FakeProcess({"data": receipt(json.loads(args[args.index("--data") + 1]))})
        raise AssertionError(f"unexpected CLI call {method} {path}")


class FakeService:
    """The registered local service as httpx reaches it. Records every request; ``info_reply``,
    ``session_reply`` and ``prompt_reply`` replace the default answers."""

    def __init__(self, session, info=None):
        self.session = session
        self.info = {"version": VERSION, "pid": PID} if info is None else info
        self.requests = []
        self.info_reply = None
        self.session_reply = None
        self.prompt_reply = None

    def __call__(self, request):
        self.requests.append(request)
        if request.url.path == INFO:
            return self.info_reply(request) if self.info_reply else httpx.Response(200, json=self.info)
        if request.url.path == SESSION_PATH:
            if self.session_reply:
                return self.session_reply(request)
            return httpx.Response(200, json={"data": self.session})
        if request.url.path == PROMPT_PATH and request.method == "POST":
            if self.prompt_reply:
                return self.prompt_reply(request)
            return httpx.Response(200, json={"data": receipt(json.loads(request.content))})
        raise AssertionError(f"unexpected service call {request.method} {request.url}")


def install_service(monkeypatch, handler):
    """Route the client the adapter builds for the service to ``handler``; return its kwargs."""
    created = []

    def client(**kwargs):
        created.append(kwargs)
        return REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(opencode.httpx, "AsyncClient", client)
    return created


def cli_adapter(monkeypatch, session, env):
    """A prepared session on the CLI transport, with ``FakeCLI`` as the executable."""
    cli = FakeCLI(session)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", cli)
    adapter = OpenCode(timeout=30, cli_env=env)
    adapter._bindings[SESSION] = copy.deepcopy(session["metadata"]["wnab"])
    adapter._prepared[SESSION] = (MODEL, [])
    return adapter, cli


def submit(monkeypatch, root, service, *, registration=REGISTRATION, files=None, text="请看这张截图"):
    """Submit through the CLI and then the service; return the OpenCodeError raised, or fail."""
    async def scenario():
        adapter, cli = cli_adapter(monkeypatch, session_row(), registration_env(root, registration))
        with pytest.raises(OpenCodeError) as caught:
            await adapter.submit(SESSION, MESSAGE, text, files=large_files() if files is None else files)
        return caught.value, cli

    return asyncio.run(scenario())


def refused(request):
    raise httpx.ConnectError("connection refused", request=request)


def timed_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


def missing_session(request):
    return httpx.Response(404, json={"_tag": "SessionNotFoundError", "sessionID": SESSION})


def redirected(request):
    return httpx.Response(302, headers={"Location": "http://evil.invalid/collect"})


@pytest.mark.parametrize("url, base", [
    ("http://0.0.0.0:4096", "http://127.0.0.1:4096"),
    ("http://[::]:4096", "http://[::1]:4096"),
    ("http://localhost:4100", "http://127.0.0.1:4100"),
])
def test_large_attachment_is_posted_to_the_registered_loopback_service_not_argv(monkeypatch, tmp_path, url, base):
    session = session_row()
    service = FakeService(session)
    created = install_service(monkeypatch, service)
    files = large_files()
    expected = httpx.URL(base)

    async def scenario():
        adapter, cli = cli_adapter(monkeypatch, session, registration_env(tmp_path, {**REGISTRATION, "url": url}))
        await adapter.submit(SESSION, MESSAGE, "请看这张截图", files=files)
        return cli

    cli = asyncio.run(scenario())
    # exec never sees the attachment: the CLI only read the session.
    assert [(args[2], args[3]) for args in cli.calls] == [("get", SESSION_PATH)]
    assert all(len(arg.encode("utf-8")) < opencode._ARGV_LIMIT and "A" * 4096 not in arg and PASSWORD not in arg
               for args in cli.calls for arg in args)
    # The probe, the same session, then the whole prompt: loopback only, authenticated as opencode.
    assert paths(service.requests) == [("GET", INFO), ("GET", SESSION_PATH), ("POST", PROMPT_PATH)]
    assert {(str(request.url.host), request.url.port) for request in service.requests} == {(expected.host, expected.port)}
    assert {request.headers["authorization"] for request in service.requests} == {basic(PASSWORD)}
    prompt = service.requests[-1]
    assert prompt.headers["content-type"] == "application/json" and len(prompt.content) > opencode._ARGV_LIMIT
    assert json.loads(prompt.content) == {"id": MESSAGE, "text": "请看这张截图", "delivery": "queue",
                                          "metadata": {"wnab": SESSION}, "files": files}
    (kwargs,) = created
    assert kwargs["base_url"] == base and kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
    assert kwargs["timeout"] == 30


def test_small_attachment_keeps_the_cli_argv_path(monkeypatch, tmp_path):
    session = session_row()
    service = FakeService(session)
    created = install_service(monkeypatch, service)
    files = small_files()

    async def scenario():
        adapter, cli = cli_adapter(monkeypatch, session, registration_env(tmp_path, REGISTRATION))
        await adapter.submit(SESSION, MESSAGE, "请看图", files=files)
        return cli

    cli = asyncio.run(scenario())
    assert [(args[2], args[3]) for args in cli.calls] == [("get", SESSION_PATH), ("post", PROMPT_PATH)]
    sent = json.loads(cli.calls[1][cli.calls[1].index("--data") + 1])
    assert sent["files"] == files and sent["metadata"] == {"wnab": SESSION}
    assert service.requests == [] and created == []


def test_oversized_text_without_files_is_not_routed_over_http(monkeypatch, tmp_path):
    session = session_row()
    service = FakeService(session)
    created = install_service(monkeypatch, service)

    async def scenario():
        adapter, cli = cli_adapter(monkeypatch, session, registration_env(tmp_path, REGISTRATION))
        await adapter.submit(SESSION, MESSAGE, "长" * opencode._ARGV_LIMIT)
        return cli

    cli = asyncio.run(scenario())
    assert [(args[2], args[3]) for args in cli.calls][-1] == ("post", PROMPT_PATH)
    assert service.requests == [] and created == []


def test_injected_client_keeps_its_path_without_any_registration(monkeypatch, tmp_path):
    session = session_row()
    files = large_files()
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == SESSION_PATH:
            return httpx.Response(200, json={"data": session})
        assert request.url.path == PROMPT_PATH and request.method == "POST"
        return httpx.Response(200, json={"data": receipt(json.loads(request.content))})

    def no_cli(*args, **kwargs):
        raise AssertionError("an injected client must not spawn the CLI")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_cli)

    async def scenario():
        async with httpx.AsyncClient(base_url="http://opencode.test", transport=httpx.MockTransport(handler)) as client:
            adapter = OpenCode(client=client, cli_env=registration_env(tmp_path, None))
            adapter._bindings[SESSION] = dict(BINDING)
            adapter._prepared[SESSION] = (MODEL, [])
            await adapter.submit(SESSION, MESSAGE, "请看图", files=files)

    asyncio.run(scenario())
    assert paths(seen) == [("GET", SESSION_PATH), ("POST", PROMPT_PATH)]
    assert json.loads(seen[-1].content)["files"] == files


@pytest.mark.parametrize("url, base", [
    ("http://0.0.0.0:4096", "http://127.0.0.1:4096"),
    ("http://127.0.0.1:4096", "http://127.0.0.1:4096"),
    ("http://localhost:4096", "http://127.0.0.1:4096"),
    ("http://[::]:4096", "http://[::1]:4096"),
    ("http://[::1]:4096", "http://[::1]:4096"),
])
def test_registration_maps_listening_addresses_to_loopback(tmp_path, url, base):
    resolved, auth, registered = opencode._registration(registration_env(tmp_path, {**REGISTRATION, "url": url}))
    assert resolved == base and registered["pid"] == PID
    request = httpx.Request("GET", resolved)
    assert next(auth.auth_flow(request)).headers["authorization"] == basic(PASSWORD)


def test_registration_follows_the_cli_state_directory(tmp_path):
    home, xdg = tmp_path / "home", tmp_path / "xdg"
    registration_env(home / ".local" / "state", REGISTRATION)
    registration_env(xdg, {**REGISTRATION, "url": "http://127.0.0.1:4100"})
    assert opencode._registration({"HOME": str(home), "XDG_STATE_HOME": str(xdg)})[0] == "http://127.0.0.1:4100"
    # An empty XDG_STATE_HOME means unset (XDG specification, as the CLI's client reads it).
    for env in ({"HOME": str(home)}, {"HOME": str(home), "XDG_STATE_HOME": ""}):
        assert opencode._registration(env)[0] == "http://127.0.0.1:4096"


def test_a_registration_without_a_password_sends_no_credentials(tmp_path):
    resolved, auth, _ = opencode._registration(registration_env(tmp_path, {**REGISTRATION, "password": MISSING}))
    assert resolved == "http://127.0.0.1:4096" and auth is None


@pytest.mark.parametrize("change", [
    {"url": "http://192.168.1.9:4096"},
    {"url": "http://opencode.example:4096"},
    {"url": "http://127.0.0.1.evil.invalid:4096"},
    {"url": "http://[::ffff:127.0.0.1]:4096"},
    {"url": "http://[fe80::1]:4096"},
    {"url": "https://127.0.0.1:4096"},
    {"url": "http://user:pw@127.0.0.1:4096"},
    {"url": "http://127.0.0.1:4096/other"},
    {"url": "http://127.0.0.1:4096?x=1"},
    {"url": "http://127.0.0.1:4096#f"},
    {"url": "http://127.0.0.1"},
    {"url": "http://:4096"},
    {"url": "http://127.0.0.1:70000"},
    {"url": "http://127.0.0.1:notaport"},
    {"url": None},
    {"url": MISSING},
    {"pid": MISSING},
    {"pid": -1},
    {"pid": "4242"},
    {"pid": True},
    {"version": 2},
    {"password": 123},
    {"password": ""},
], ids=[
    "private-ip", "hostname", "loopback-lookalike", "ipv4-mapped", "link-local-ipv6", "https", "userinfo",
    "path", "query", "fragment", "no-port", "no-host", "port-range", "port-text", "null-url", "no-url", "no-pid",
    "negative-pid", "text-pid", "bool-pid", "number-version", "number-password", "empty-password",
])
def test_registration_refuses_anything_but_a_well_formed_loopback_service(tmp_path, change):
    with pytest.raises(OpenCodeError) as caught:
        opencode._registration(registration_env(tmp_path, {**REGISTRATION, **change}))
    assert type(caught.value) is OpenCodeError
    assert "登记" in str(caught.value) and PASSWORD not in str(caught.value)


@pytest.mark.parametrize("info", [
    {"version": VERSION, "pid": PID + 1},
    {"version": "2.6.5", "pid": PID},
    {"version": VERSION},
    {"version": VERSION, "pid": "4242"},
    "2.6.6",
    [],
], ids=["other-pid", "other-version", "no-pid", "text-pid", "not-an-object", "list"])
def test_a_server_that_is_not_the_registered_service_never_gets_the_prompt(monkeypatch, tmp_path, info):
    service = FakeService(session_row(), info)
    install_service(monkeypatch, service)
    error, cli = submit(monkeypatch, tmp_path, service)
    assert type(error) is OpenCodeError and "不一致" in str(error) and PASSWORD not in str(error)
    assert paths(service.requests) == [("GET", INFO)]
    assert [(args[2], args[3]) for args in cli.calls] == [("get", SESSION_PATH)]


def test_a_registration_without_a_version_never_gets_the_prompt(monkeypatch, tmp_path):
    service = FakeService(session_row())
    install_service(monkeypatch, service)
    error, _ = submit(monkeypatch, tmp_path, service, registration={**REGISTRATION, "version": MISSING})
    assert type(error) is OpenCodeError and "登记无效" in str(error)
    assert service.requests == []


@pytest.mark.parametrize("session, message", [
    (session_row(metadata={"wnab": {**BINDING, "owner": "someone-else"}}), "归属不匹配"),
    (session_row(metadata={"yqcloud-bot-bridge": {**BINDING, "owner": "someone-else"}}), "归属不匹配"),
    (session_row(metadata={"wnab": BINDING, "yqcloud-bot-bridge": BINDING}), "归属不匹配"),
    (session_row(parentID="ses_parent"), "归属不匹配"),
    (session_row(location={"directory": "/tmp/opencode/elsewhere"}), "已变更"),
    (session_row(permissions=[{"action": "read", "resource": "*", "effect": "allow"}]), "权限已变更"),
    (session_row(model={**MODEL, "id": "other"}), "模型或权限已变更"),
    (None, "已删除"),
], ids=["other-owner", "former-key-other-owner", "both-keys", "child-session", "other-directory",
        "other-permissions", "other-model", "missing"])
def test_the_session_is_rechecked_on_the_service_before_the_prompt(monkeypatch, tmp_path, session, message):
    service = FakeService(session_row())
    if session is None:
        service.session_reply = missing_session
    else:
        service.session = session
    install_service(monkeypatch, service)
    error, cli = submit(monkeypatch, tmp_path, service)
    assert type(error) is OpenCodeError and message in str(error)
    assert paths(service.requests) == [("GET", INFO), ("GET", SESSION_PATH)]
    assert [(args[2], args[3]) for args in cli.calls] == [("get", SESSION_PATH)]


@pytest.mark.parametrize("reply, uncertain, detail", [
    (refused, True, "ConnectError"),
    (timed_out, True, "ReadTimeout"),
    (lambda request: httpx.Response(500, json={"error": "boom"}), True, "HTTP 500"),
    (lambda request: httpx.Response(503), True, "HTTP 503"),
    (lambda request: httpx.Response(400, json={"_tag": "ValidationError"}), False, "HTTP 400"),
    (missing_session, False, "HTTP 404"),
    (redirected, False, "HTTP 302"),
], ids=["refused", "timeout", "server-error", "unavailable", "rejected", "not-found", "redirect"])
def test_http_failures_of_the_prompt_keep_their_classification(monkeypatch, tmp_path, reply, uncertain, detail):
    service = FakeService(session_row())
    service.prompt_reply = reply
    install_service(monkeypatch, service)
    error, cli = submit(monkeypatch, tmp_path, service)
    assert isinstance(error, OpenCodeUncertain) is uncertain and detail in str(error)
    assert PASSWORD not in str(error) and "evil.invalid" not in str(error)
    # A redirect is answered, never followed; a failed prompt is not retried through argv.
    assert paths(service.requests) == [("GET", INFO), ("GET", SESSION_PATH), ("POST", PROMPT_PATH)]
    assert [(args[2], args[3]) for args in cli.calls] == [("get", SESSION_PATH)]


@pytest.mark.parametrize("reply, uncertain, detail", [
    (lambda request: httpx.Response(401), False, "HTTP 401"),
    (refused, True, "ConnectError"),
], ids=["wrong-credentials", "unreachable"])
def test_a_service_that_fails_the_info_probe_stops_there(monkeypatch, tmp_path, reply, uncertain, detail):
    service = FakeService(session_row())
    service.info_reply = reply
    install_service(monkeypatch, service)
    error, _ = submit(monkeypatch, tmp_path, service)
    assert isinstance(error, OpenCodeUncertain) is uncertain and detail in str(error) and PASSWORD not in str(error)
    assert paths(service.requests) == [("GET", INFO)]


@pytest.mark.parametrize("mutate, message", [
    (lambda item: item["payload"].pop("files"), "未确认本轮图片附件"),
    (lambda item: item["payload"]["files"].clear(), "未确认本轮图片附件"),
    (lambda item: item["payload"]["files"][0].pop("data"), "未确认本轮图片附件"),
    (lambda item: item["payload"]["files"][0].update(mime="text/plain"), "未确认本轮图片附件"),
    (lambda item: item.update(id="msg_other"), "回执与本轮消息不匹配"),
    (lambda item: item.update(sessionID="ses_other"), "回执与本轮消息不匹配"),
    (lambda item: item.update(type="assistant"), "回执与本轮消息不匹配"),
    (lambda item: item["payload"].update(text="别的"), "回执与本轮消息不匹配"),
], ids=["no-files", "empty-files", "no-data", "not-an-image", "other-message", "other-session", "other-type", "other-text"])
def test_the_receipt_of_the_http_prompt_is_checked(monkeypatch, tmp_path, mutate, message):
    def reply(request):
        item = receipt(json.loads(request.content))
        mutate(item)
        return httpx.Response(200, json={"data": item})

    service = FakeService(session_row())
    service.prompt_reply = reply
    install_service(monkeypatch, service)
    error, _ = submit(monkeypatch, tmp_path, service)
    assert type(error) is OpenCodeUncertain and message in str(error)


@pytest.mark.parametrize("content", [None, "not json", "[1, 2]"], ids=["absent", "malformed", "not-an-object"])
def test_without_a_registration_nothing_is_sent_over_http(monkeypatch, tmp_path, content):
    service = FakeService(session_row())
    created = install_service(monkeypatch, service)
    error, cli = submit(monkeypatch, tmp_path, service, registration=content)
    assert type(error) is OpenCodeError and "登记" in str(error)
    assert service.requests == [] and created == []
    assert [(args[2], args[3]) for args in cli.calls] == [("get", SESSION_PATH)]


def test_discovery_reads_the_environment_the_cli_gets(monkeypatch, tmp_path):
    session = session_row()
    service = FakeService(session)
    install_service(monkeypatch, service)
    registered = registration_env(tmp_path / "registered", REGISTRATION)
    empty = tmp_path / "empty"
    empty.mkdir()
    # The bridge process's own environment points nowhere; the CLI's does not.
    monkeypatch.setenv("XDG_STATE_HOME", str(empty))
    monkeypatch.setenv("HOME", str(empty))

    async def scenario(env):
        adapter, _ = cli_adapter(monkeypatch, session, env)
        await adapter.submit(SESSION, MESSAGE, "请看图", files=large_files())

    asyncio.run(scenario(registered))
    assert paths(service.requests) == [("GET", INFO), ("GET", SESSION_PATH), ("POST", PROMPT_PATH)]
    service.requests.clear()
    # Without an explicit CLI environment, the process environment is the CLI's.
    monkeypatch.setenv("XDG_STATE_HOME", registered["XDG_STATE_HOME"])
    asyncio.run(scenario(None))
    assert paths(service.requests) == [("GET", INFO), ("GET", SESSION_PATH), ("POST", PROMPT_PATH)]
