import asyncio
import json
import re
import struct
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from zipfile import ZipFile

import pytest
from aiohttp import encode_basic_auth
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError

from bridge import admin
from bridge.config import AdminConfig
from bridge.main import state_directory, state_lock
from bridge.review import DEFAULT_REVIEW_PROMPT, REVIEW_PROTOCOL
from bridge.store import Store
from start import manager_url


def test_web_token_auth_read_only_config_and_pagination(tmp_path):
    async def scenario():
        manager = admin.Manager(tmp_path.resolve())
        raw = {
            "accounts": [{"id": "wecom-demo", "bot_id": "test-bot", "secret": "test-bot-secret", "enabled": True,
                          "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}},
                         {"id": "wecom-disabled", "bot_id": "another-bot", "secret_env": "legacy-secret",
                          "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}}],
            "classifier": {"api_key": "test-classifier-key"},
        }
        manager.path.write_text(json.dumps(raw), encoding="utf-8")
        before = manager.path.read_bytes()
        headers = {"Authorization": "Bearer isolated-token"}
        async with TestClient(TestServer(admin.application(manager, "isolated-token", AdminConfig()))) as browser:
            paths = ("status", "dashboard", "bots", "reviewers", "reviews", "sessions", "system-settings", "record-filters",
                     "scheduled-tasks")
            for path in paths:
                assert (await browser.get("/api/" + path)).status == 401
                assert (await browser.get("/api/" + path, headers={**headers, "Host": "example.test"})).status == 403
                result = await browser.get("/api/" + path, headers=headers)
                assert result.status == 200
                text = await result.text()
                assert not any(secret in text for secret in ("test-bot-secret", "test-classifier-key", "legacy-secret"))
            settings = await (await browser.get("/api/system-settings", headers=headers)).json()
            assert settings["config"]["classifier"]["has_key"]
            assert settings["config"]["accounts"][0]["has_secret"]
            bots = await (await browser.get("/api/bots?page=2&page_size=1", headers=headers)).json()
            assert bots["total"] == 2 and bots["items"][0]["connection"] == "disabled"
            bot = await (await browser.get("/api/bots/wecom-demo", headers=headers)).json()
            assert bot["connection"] == "stopped" and "secret" not in bot
            for query in ("page=0", "page=-1", "page=1.5", "page_size=101", "outcome=invalid"):
                assert (await browser.get("/api/reviews?" + query, headers=headers)).status == 400
            for path in ("bots/missing", "reviewers/missing", "reviews/1", "sessions/missing", "scheduled-tasks/1"):
                assert (await browser.get("/api/" + path, headers=headers)).status == 404
            for verb in ("save", "start", "stop", "exit", "login", "wecom", "classifier", "opencode"):
                assert (await browser.post("/api/" + verb, json={}, headers=headers)).status == 404
            assert (await browser.post("/api/bots", json={}, headers=headers)).status == 405
            assert manager.path.read_bytes() == before
            assert not (tmp_path / "state/bridge.sqlite").exists()

    asyncio.run(scenario())


def test_markdown_preview_reads_only_configured_file_and_effective_prompt(tmp_path):
    home = tmp_path.resolve()
    manager = admin.Manager(home)
    path = home / "style.md"
    private = manager.path.with_name("private.md")
    private.write_text("private data", encoding="utf-8")
    raw = {"accounts": [{"id": "wecom-a", "bot_id": "fixture-bot",
                         "default_reply_style_markdown_path": str(path),
                         "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}}]}
    manager.path.write_text(json.dumps(raw), encoding="utf-8")
    token = {"Authorization": "Bearer preview-token"}
    style = "/api/bots/wecom-a/reply-style"
    prompt = "/api/reviewers/default/prompt"

    async def scenario():
        async with TestClient(TestServer(admin.application(manager, "preview-token", AdminConfig()))) as browser:
            for route in (style, prompt):
                assert (await browser.get(route)).status == 401
            assert (await browser.get(style, headers=token)).status == 404
            path.write_bytes(b"\xef\xbb\xbf# Style\r\n\r\n**Example**\r\n")
            response = await browser.get(style, params={"path": str(private)}, headers=token)
            assert await response.json() == {"path": path.as_posix(), "markdown": "# Style\r\n\r\n**Example**\r\n"}
            path.write_bytes(b"\xff")
            assert (await browser.get(style, headers=token)).status == 400

            response = await browser.get(prompt, headers=token)
            assert await response.json() == {"source": "builtin", "markdown": DEFAULT_REVIEW_PROMPT}
            raw["classifier"] = {"prompt": "# Custom rules\n\n- First rule"}
            manager.path.write_text(json.dumps(raw), encoding="utf-8")
            response = await browser.get(prompt, headers=token)
            assert await response.json() == {"source": "custom", "markdown": f"{REVIEW_PROTOCOL}\n\n{raw['classifier']['prompt']}"}
            assert (await browser.get("/api/reviewers/unknown/prompt", headers=token)).status == 404

    asyncio.run(scenario())


def test_web_basic_auth_protects_page_and_api(tmp_path):
    manager = admin.Manager(tmp_path.resolve())
    password = "fixture-password:with-colon"
    auth_header = {"Authorization": encode_basic_auth("bridge-user", password)}
    raw = {"admin": {"port": 8765, "username": "bridge-user", "password": password,
                     "public_origin": "https://bridge.example.test:8443"}, "accounts": []}
    manager.path.write_text(json.dumps(raw), encoding="utf-8")

    async def scenario():
        app = admin.application(manager, "unused-token", manager.validate_config(manager.raw()).admin)
        async with TestClient(TestServer(app)) as browser:
            for path in ("/", "/assets/anything.js", "/api/status", "/api/system-settings", "/unknown"):
                challenge = await browser.get(path)
                assert challenge.status == 401
                assert challenge.headers["WWW-Authenticate"] == admin.BASIC_CHALLENGE
                assert challenge.headers["Cache-Control"] == "no-store"
            for header in ("Bearer unused-token", "Basic !!!", encode_basic_auth("wrong", password)):
                assert (await browser.get("/", headers={"Authorization": header})).status == 401
            page = await browser.get("/", headers=auth_header)
            assert page.status == 200
            assert 'name="bridge-auth" content="basic"' in await page.text()
            assert (await browser.get("/api/system-settings", headers={
                "Authorization": encode_basic_auth("bridge-user", "wrong-password")
            })).status == 401
            settings = await browser.get("/api/system-settings", headers=auth_header)
            assert settings.status == 200
            assert password not in await settings.text()
            assert "password" not in (await settings.json())["config"]["admin"]
            csp = page.headers["Content-Security-Policy"]
            nonce = (await page.text()).split('name="bridge-csp-nonce" content="')[1].split('"')[0]
            assert f"'nonce-{nonce}'" in csp and "__BRIDGE_CSP_NONCE__" not in await page.text()
            assert "script-src 'unsafe-inline'" not in csp

            proxy_headers = {"Host": "bridge.example.test:8443", "Origin": "https://bridge.example.test:8443"}
            assert (await browser.get("/", headers={"Host": proxy_headers["Host"]})).status == 401
            assert (await browser.get("/", headers={"Host": "other.example.test", **auth_header})).status == 403
            assert (await browser.get("/api/status", headers={**proxy_headers, **auth_header})).status == 200
            assert (await browser.get("/api/status", headers={
                **auth_header, "Host": "other.example.test", "X-Forwarded-Host": proxy_headers["Host"],
            })).status == 403
            for route in ("/bots", "/reviewers", "/reviews", "/sessions", "/system-settings", "/scheduled-tasks"):
                assert (await browser.get(route, headers=auth_header)).status == 200
            # 旧版顶级 /settings 已并入系统管理，不再提供，也不会落到别的页面。
            assert (await browser.get("/settings", headers=auth_header)).status == 404
            for url in re.findall(r'(?:src|href)="(/assets/[^\"]+)"', await page.text()):
                assert (await browser.get(url)).status == 401
                asset = await browser.get(url, headers=auth_header)
                assert asset.status == 200
                assert (await asset.read())
            assert (await browser.get("/assets/../admin.py", headers=auth_header)).status == 404

            run = tmp_path / "run"
            run.mkdir()
            admin.atomic_write(run / "admin.json", lambda handle: json.dump({"port": browser.server.port, "auth": "basic"}, handle))
            assert await asyncio.to_thread(manager_url, tmp_path) == f"http://127.0.0.1:{browser.server.port}/"

    asyncio.run(scenario())


def test_logo_route_serves_published_sizes_behind_basic_auth(tmp_path):
    manager = admin.Manager(tmp_path.resolve())
    password = "fixture-password"
    auth_header = {"Authorization": encode_basic_auth("bridge-user", password)}
    raw = {"admin": {"port": 8765, "username": "bridge-user", "password": password,
                     "public_origin": "https://bridge.example.test:8443"}, "accounts": []}
    manager.path.write_text(json.dumps(raw), encoding="utf-8")

    async def scenario():
        app = admin.application(manager, "unused-token", manager.validate_config(manager.raw()).admin)
        async with TestClient(TestServer(app)) as browser:
            challenge = await browser.get("/logo-32.png")
            assert challenge.status == 401 and challenge.headers["WWW-Authenticate"] == admin.BASIC_CHALLENGE
            served = set()
            for size in admin.LOGO_SIZES:
                response = await browser.get(f"/logo-{size}.png", headers=auth_header)
                assert response.status == 200 and response.content_type == "image/png"
                body = await response.read()
                assert body[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", body[16:24]) == (size, size)
                assert body == (admin.ASSETS / f"logo-{size}.png").read_bytes()
                served.add(body)
            assert len(served) == len(admin.LOGO_SIZES)  # Every size branch serves its own image.
            for name in ("logo-0.png", "logo-1.png", "logo-100.png", "logo-1024.png", "logo-032.png",
                         "logo-32x.png", "logo-abc.png", "logo-32.PNG"):
                assert (await browser.get("/" + name, headers=auth_header)).status == 404

    asyncio.run(scenario())


@pytest.mark.parametrize("values", [{"password": ""}, {"password": "  "}, {"password": "secret\n"},
                                    {"username": "admin:user"}, {"username": " "}, {"port": 65536},
                                    {"port": 8765, "public_origin": "https://bridge.example.test"},
                                    {"password": "fixture", "public_origin": "https://bridge.example.test"},
                                    {"port": 8765, "password": "fixture", "public_origin": "http://bridge.example.test"},
                                    {"port": 8765, "password": "fixture", "public_origin": "https://bridge.example.test/path"}])
def test_invalid_admin_config(values):
    with pytest.raises(ValidationError):
        AdminConfig.model_validate(values)


def test_state_lock_excludes_second_instance(tmp_path):
    with state_lock(tmp_path.resolve()):
        with pytest.raises(ValueError, match="已有桥接进程"):
            with state_lock(tmp_path.resolve()):
                pytest.fail("重复获得状态锁")
    with state_lock(tmp_path.resolve()):
        pass


def test_read_only_database_failure_is_visible_without_exposing_details(tmp_path):
    async def scenario():
        manager = admin.Manager(tmp_path.resolve())
        state = tmp_path / "state"
        state.mkdir()
        path = state / "bridge.sqlite"
        path.write_bytes(b"corrupted-state-fixture")
        async with TestClient(TestServer(admin.application(manager, "fixture-token", AdminConfig()))) as browser:
            for route in ("dashboard", "reviews", "inbound", "sessions", "scheduled-tasks"):
                result = await browser.get("/api/" + route, headers={"Authorization": "Bearer fixture-token"})
                assert result.status == 500
                assert "DatabaseError" in (await result.json())["error"]
            assert path.read_bytes() == b"corrupted-state-fixture"

    asyncio.run(scenario())


def test_record_api_routes_return_historical_details_and_filters(tmp_path):
    home = tmp_path.resolve()
    manager = admin.Manager(home)
    manager.path.write_text(json.dumps({
        "accounts": [{"id": "wecom-a", "bot_id": "fixture-bot", "secret": "fixture-secret", "enabled": True,
                      "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}}],
        "classifier": {"model": "historical-model", "api_key": "fixture-key"},
    }), encoding="utf-8")
    config = manager.validate_config(manager.raw())
    with closing(Store(state_directory(home) / "bridge.sqlite")) as store, store.db:
        store.register(config.accounts)
        now = 1_800_000_000.0
        store.db.execute("INSERT INTO inbox(seq,account_id,message_id,chat_type,chat_id,payload,received) VALUES (1,?,?,?,?,?,?)",
                         ("wecom-a", "fixture-message", "single", "fixture-user", '{"text":"private payload"}', now))
        store.db.execute("INSERT INTO chats VALUES (?,?,?,?,?,?)",
                         ("wecom-a", "single", "fixture-user", "chat-key", "sesfixture", "PRIVATE_OWNER"))
        store.db.execute("""
            INSERT INTO tasks(seq,id,account_id,chat_type,chat_id,sender_id,decision,model,prompt_id,session_id,
                              request_text,target_scope,write_paths,state,submitted,result,detail)
            VALUES (1,'t-fixture','wecom-a','single','fixture-user','private-sender','{}','execution-model',
                    'private-prompt','sesfixture','Summarize the fixture','{}','[]','succeeded',1,'Fixture result','ok')
        """)
        store.db.execute("""
            INSERT INTO outbox(inbox_seq,kind,task_id,text,reply_ref,status)
            VALUES (1,'final','t-fixture','PRIVATE_OUTBOX','PRIVATE_REPLY','failed')
        """)
        store.db.execute("""
            INSERT INTO review_calls(inbox_seq,model,prompt_sha256,request_options,started,elapsed_ms,http_status,
                                     finish_reason,usage_json,reason_code,response_json,outcome)
            VALUES (1,'historical-model','prompt-hash','{"model":"historical-model"}',?,45,200,'stop',
                    '{"total_tokens":8,"extra":"PRIVATE_USAGE"}','safe',
                    '{"verdict":"allow","reason_code":"safe","extra":"PRIVATE_RESPONSE"}','allow')
        """, (now,))

    async def scenario():
        headers = {"Authorization": "Bearer fixture-token"}
        async with TestClient(TestServer(admin.application(manager, "fixture-token", AdminConfig()))) as browser:
            latest = await (await browser.get("/api/reviewers/default", headers=headers)).json()
            assert latest["model"] == "historical-model" and latest["last_call"]["model"] == "historical-model"
            options = await (await browser.get("/api/record-filters", headers=headers)).json()
            assert options == {"accounts": [{"id": "wecom-a", "channel": "wecom"}], "models": ["historical-model"]}

            reviews = await (await browser.get("/api/reviews?model=historical-model", headers=headers)).json()
            assert reviews["total"] == 1 and reviews["items"][0]["account_id"] == "wecom-a"
            detail = await (await browser.get("/api/reviews/1", headers=headers)).json()
            assert detail["response"] == {"verdict": "allow", "reason_code": "safe"}
            assert detail["usage"] == {"total_tokens": 8}

            inbound = await (await browser.get("/api/inbound?status=error&account_id=wecom-a", headers=headers)).json()
            assert inbound["total"] == 1
            entry = inbound["items"][0]
            assert entry["type"] == "conversation" and entry["message_id"] == "fixture-message"
            assert {step["key"]: step["status"] for step in entry["steps"]} == {
                "identity": "success", "review": "success", "dispatch": "success", "harness": "success", "reply": "error",
            }
            assert (await browser.get("/api/inbound", headers={"Authorization": "Bearer bad"})).status == 401
            assert (await browser.get("/api/inbound?type=unsupported", headers=headers)).status == 400

            sessions = await (await browser.get("/api/sessions?account_id=wecom-a", headers=headers)).json()
            assert sessions["total"] == 1 and sessions["items"][0]["session_id"] == "sesfixture"
            session = await (await browser.get("/api/sessions/sesfixture?page=1&page_size=10", headers=headers)).json()
            assert session["workspace_path"] == str(home / "conversations/wecom-a/chat-key")
            assert session["tasks"]["items"][0]["id"] == "t-fixture"
            assert session["tasks"]["items"][0]["deliveries"] == [{"kind": "final", "status": "failed"}]

            payloads = [detail, session, latest, options, inbound,
                        await (await browser.get("/api/system-settings", headers=headers)).json()]
            for payload in payloads:
                encoded = json.dumps(payload)
                for secret in ("fixture-secret", "fixture-key", "PRIVATE_OWNER", "PRIVATE_OUTBOX", "PRIVATE_REPLY",
                               "PRIVATE_USAGE", "PRIVATE_RESPONSE", "private payload", "private-sender", "private-prompt"):
                    assert secret not in encoded
            assert (await browser.get("/api/reviews/1", headers={"Authorization": "Bearer bad"})).status == 401

    asyncio.run(scenario())


def test_inbound_api_task_command_filter_keeps_chat_type(tmp_path):
    from test_admin_records import add_account, add_message

    home = tmp_path.resolve()
    manager = admin.Manager(home)
    manager.path.write_text(json.dumps({
        "accounts": [{"id": "wecom-a", "bot_id": "fixture-bot", "secret": "fixture-secret", "enabled": True,
                      "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}}],
        "classifier": {"api_key": "fixture-key"},
    }), encoding="utf-8")
    db_path = state_directory(home) / "bridge.sqlite"
    with closing(Store(db_path)) as store, store.db:
        add_account(store, "wecom-a")
        for seq, chat_type, chat_id, payload, reason in (
            (1, "group", "group-1", {"task_command": True, "text": "/任务 t-0000000000000001"}, "query"),
            (2, "single", "user-1", {"task_command": True, "text": "/结果 t-0000000000000001"}, "query"),
            (3, "group", "group-1", {"text": "/继续 t-0000000000000001 新要求"}, "accepted"),
            (4, "single", "user-1", {"text": "普通会话"}, "review_blocked"),
        ):
            add_message(store, seq, "wecom-a", 1_800_000_000 + seq, chat_type=chat_type, chat_id=chat_id,
                        payload=json.dumps(payload, ensure_ascii=False))
            store.db.execute("UPDATE inbox SET processed=1, reason=? WHERE seq=?", (reason, seq))
            store.db.execute("INSERT INTO inbound_steps VALUES (?,?,?,NULL)", (seq, "identity", "success"))
            store.db.execute("INSERT INTO outbox(inbox_seq,kind,text,reply_ref,status) VALUES (?,'reply','ok',NULL,'sent')", (seq,))
        for seq in (1, 2):
            store.db.execute("INSERT INTO inbound_steps VALUES (?,?,?,NULL)", (seq, "command_parse", "success"))
            store.db.execute("INSERT INTO inbound_steps VALUES (?,?,?,NULL)", (seq, "command_execute", "success"))

    headers = {"Authorization": "Bearer fixture-token"}

    async def scenario():
        async with TestClient(TestServer(admin.application(manager, "fixture-token", AdminConfig()))) as browser:
            commands = await (await browser.get("/api/inbound?type=task_command", headers=headers)).json()
            assert [item["seq"] for item in commands["items"]] == [2, 1]
            group = await (await browser.get(
                "/api/inbound?type=task_command&chat_type=group", headers=headers)).json()
            assert [item["seq"] for item in group["items"]] == [1]
            single = await (await browser.get(
                "/api/inbound?type=task_command&chat_type=single", headers=headers)).json()
            assert [item["seq"] for item in single["items"]] == [2]
            conversations = await (await browser.get(
                "/api/inbound?type=conversation", headers=headers)).json()
            assert [item["seq"] for item in conversations["items"]] == [4, 3]

    asyncio.run(scenario())


def test_worker_start_stop_and_resume_keep_config(tmp_path, monkeypatch):
    class OpenCode:
        async def inspect(self):
            return "2.5.1", [{"providerID": "local", "modelID": "test"}]

    class Worker:
        async def run(self, channels, stopping):
            await stopping.wait()

    @asynccontextmanager
    async def runtime(*_):
        yield Worker(), {}

    async def scenario():
        monkeypatch.setattr(admin, "opencode_client", lambda _: OpenCode())
        monkeypatch.setattr(admin, "bridge_runtime", runtime)
        manager = admin.Manager(tmp_path.resolve())
        manager.path.write_text(json.dumps({"accounts": [{"id": "wecom-a", "bot_id": "fixture-bot", "secret": "fixture-secret", "enabled": True,
                       "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}}],
                       "classifier": {"api_key": "fixture-key"},
                       "opencode": {"default_model": "local/test"}}), encoding="utf-8")
        await manager.resume()
        assert manager.worker is None  # Saving never activates a Bot.
        await manager.resume(start_bridge=True)
        assert manager.worker is not None
        assert (manager.home / "state/bridge.sqlite").is_file()
        assert not manager.resume_flag.exists()
        manager.resume_flag.write_text("enabled\n")  # Preserve an existing v0.3 run preference.
        await manager.stop()  # Exiting the manager preserves the user's run preference.
        assert manager.worker is None
        await manager.resume()
        assert manager.worker is not None
        await manager.stop()
        manager.resume_flag.unlink()
        await manager.resume()
        assert manager.worker is None

    asyncio.run(scenario())


def test_data_root_defaults_to_home_and_can_be_set_independently(tmp_path):
    home = tmp_path / "app"
    work = tmp_path / "work"
    manager = admin.Manager(home)
    assert manager.validate_config(manager.raw()).root == home
    admin.atomic_write(manager.path, lambda file: file.write(f"accounts: []\ndata_root: {json.dumps(str(work))}\n"))
    config = admin.load_config(manager.path, home=home)
    assert config.home == home and config.root == work


def test_source_zip_contains_web_assets_and_no_runtime_files(tmp_path):
    script = Path(__file__).resolve().parents[1] / "build_zip.py"
    result = subprocess.run([sys.executable, str(script), "--output-dir", str(tmp_path)],
                            check=True, text=True, capture_output=True)
    with ZipFile(result.stdout.strip()) as archive:
        files = {name.split("/", 1)[1] for name in archive.namelist()}
        assert {"start.py", "requirements.lock", "bridge/web/dist/index.html", "webui/package-lock.json",
                "README.md", "AGENTS.md", "AI_INSTALL.md", "LICENSE", "deploy/wnab.service",
                "bridge/web/dist/THIRD_PARTY_LICENSES.md"} <= files
        for size in admin.LOGO_SIZES:
            assert {f"webui/public/logo-{size}.png", f"bridge/web/dist/logo-{size}.png"} <= files
        assert any(name.startswith("bridge/web/dist/assets/") and name.endswith(".js") for name in files)
        html = next(name for name in archive.namelist() if name.endswith("bridge/web/dist/index.html"))
        for path in re.findall(r'(?:src|href)="(/assets/[^\"]+)"', archive.read(html).decode()):
            assert "bridge/web/dist" + path in files
        assert "config/accounts.yaml" not in files
        assert not any(name.startswith((".git/", ".venv/")) or ".sqlite" in name or "node_modules/" in name for name in files)
        assert archive.testzip() is None
