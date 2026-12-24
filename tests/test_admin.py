import asyncio
import json
import logging
import re
import sqlite3
import struct
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from zipfile import ZipFile

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError

from bridge import admin
from bridge import admin_records
from bridge import config_models as inputs
from bridge.settings import Settings
from bridge.main import state_directory, state_lock
from bridge.repository import Repository
from bridge.store import Store
from start import manager_url
import support


def test_web_token_auth_read_only_config_and_pagination(tmp_path):
    async def scenario():
        manager = support.manager_for(tmp_path)
        repository = manager.repository()
        support.seed(repository, code="wecom-demo", bot_id="test-bot", secret="test-bot-secret")
        support.seed(repository, code="wecom-disabled", bot_id="another-bot", enabled=False)
        support.review(repository, api_key="test-classifier-key")
        before = manager.path.read_bytes()
        async with support.client(manager) as browser:
            headers = browser.auth
            paths = ("status", "dashboard", "bots", "reviews", "sessions", "system-settings", "record-filters",
                     "scheduled-tasks", "models", "prompts", "intent-reviewers", "accounts", "resources", "roles",
                     "config-guide/human", "config-guide/ai")
            for path in paths:
                assert (await browser.get("/api/" + path)).status == 401
                assert (await browser.get("/api/" + path, headers={**headers, "Host": "example.test"})).status == 403
                result = await browser.get("/api/" + path, headers=headers)
                assert result.status == 200
                text = await result.text()
                assert not any(secret in text for secret in ("test-bot-secret", "test-classifier-key", support.TEST_KEY))
            settings = await (await browser.get("/api/system-settings", headers=headers)).json()
            assert settings["config"]["parallel_tasks"] == 4 and "encryption_key" not in settings["config"]
            accounts = await (await browser.get("/api/accounts", headers=headers)).json()
            assert accounts["total"] == 2 and accounts["items"][0]["hasSecret"] and "secret" not in accounts["items"][0]
            models = await (await browser.get("/api/models", headers=headers)).json()
            assert models["items"][0]["hasApiKey"] and "apiKey" not in models["items"][0]
            bots = await (await browser.get("/api/bots?page=2&page_size=1", headers=headers)).json()
            assert bots["total"] == 2 and bots["items"][0]["connection"] == "disabled"
            bot = await (await browser.get("/api/bots/wecom-demo", headers=headers)).json()
            assert bot["connection"] == "stopped" and "secret" not in bot
            for query in ("page=0", "page=-1", "page=1.5", "page_size=101", "outcome=invalid"):
                assert (await browser.get("/api/reviews?" + query, headers=headers)).status == 400
            for path in ("bots/missing", "reviews/1", "sessions/missing", "scheduled-tasks/1",
                         "accounts/missing", "models/missing", "roles/missing", "resources/missing", "prompts/missing",
                         # 旧版只读接口已移除：回复风格不再读文件，审核器改由配置接口管理。
                         "bots/wecom-demo/reply-style", "reviewers/default/prompt"):
                assert (await browser.get("/api/" + path, headers=headers)).status == 404
            for verb in ("save", "start", "stop", "exit", "login", "wecom"):
                assert (await browser.post("/api/" + verb, json={}, headers=headers)).status == 404
            assert (await browser.post("/api/bots", json={}, headers=headers)).status == 405
            assert manager.path.read_bytes() == before  # 读接口不改启动配置

    asyncio.run(scenario())

def test_web_pages_and_login_shell_are_public_while_api_needs_bearer(tmp_path):
    password = "fixture-password:with-colon"
    manager = support.manager_for(tmp_path, admin={
        "port": 8765, "username": "bridge-user", "password": password, "public_origin": "https://bridge.example.test:8443"})

    async def scenario():
        async with support.client(manager) as browser:
            auth_header = browser.auth
            for path in ("/", "/login", "/bots", "/reviews", "/sessions", "/system-settings", "/scheduled-tasks"):
                page = await browser.get(path)
                assert page.status == 200, path
                text = await page.text()
                assert "何不问智械" in text
                csp = page.headers["Content-Security-Policy"]
                nonce = text.split('name="bridge-csp-nonce" content="')[1].split('"')[0]
                assert f"'nonce-{nonce}'" in csp and "__BRIDGE_CSP_NONCE__" not in text
                assert "script-src 'unsafe-inline'" not in csp
            # 旧版顶级 /settings 已并入系统管理，不再提供，也不会落到别的页面；/reviewers 页面路由随旧只读接口一并移除。
            assert (await browser.get("/settings")).status == 404
            assert (await browser.get("/reviewers")).status == 404
            page = await browser.get("/login")
            for url in re.findall(r'(?:src|href)="(/assets/[^"]+)"', await page.text()):
                asset = await browser.get(url)
                assert asset.status == 200, url
                assert await asset.read()
            assert (await browser.get("/assets/../admin.py")).status == 404
            # 所有 API 默认要 Bearer；页面与资源不需要令牌，登录页也不需要。
            assert (await browser.get("/api/status")).status == 401
            assert (await browser.get("/api/status", headers={"Authorization": "Bearer wrong-token"})).status == 401
            assert (await browser.get("/api/status", headers=auth_header)).status == 200
            settings = await browser.get("/api/system-settings", headers=auth_header)
            assert settings.status == 200
            assert password not in await settings.text()
            assert "password" not in (await settings.json())["config"]["admin"]
            # Host 校验：只接受当前回环端口或配置的公网源；X-Forwarded-Host 不能伪造。
            proxy_headers = {"Host": "bridge.example.test:8443", "Origin": "https://bridge.example.test:8443"}
            assert (await browser.get("/api/status", headers={"Host": "other.example.test", **auth_header})).status == 403
            assert (await browser.get("/api/status", headers={
                **auth_header, "Host": "other.example.test", "X-Forwarded-Host": proxy_headers["Host"],
            })).status == 403
            assert (await browser.get("/api/status", headers={**auth_header, **{
                "Host": proxy_headers["Host"]}})).status == 200
            assert (await browser.get("/login", headers={"Host": "other.example.test"})).status == 403

    asyncio.run(scenario())


def test_logo_route_serves_published_sizes(tmp_path):
    manager = support.manager_for(tmp_path)

    async def scenario():
        async with support.client(manager) as browser:
            served = set()
            for size in admin.LOGO_SIZES:
                response = await browser.get(f"/logo-{size}.png")
                assert response.status == 200 and response.content_type == "image/png"
                body = await response.read()
                assert body[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", body[16:24]) == (size, size)
                assert body == (admin.ASSETS / f"logo-{size}.png").read_bytes()
                served.add(body)
            assert len(served) == len(admin.LOGO_SIZES)  # Every size branch serves its own image.
            for name in ("logo-0.png", "logo-1.png", "logo-100.png", "logo-1024.png", "logo-032.png",
                         "logo-32x.png", "logo-abc.png", "logo-32.PNG"):
                assert (await browser.get("/" + name)).status == 404

    asyncio.run(scenario())


@pytest.mark.parametrize("values", [
    {}, {"username": None, "password": "secret"}, {"username": "admin", "password": None},
    {"username": "", "password": "secret"}, {"username": "admin", "password": ""},
    {"username": "admin", "password": "  "}, {"username": "admin", "password": "secret\n"},
    {"username": "admin:user", "password": "secret"}, {"username": " ", "password": "secret"},
    {"username": "admin", "password": "secret", "port": 0},
    {"username": "admin", "password": "secret", "port": 65536},
    {"username": "admin", "password": "secret", "public_origin": "http://bridge.example.test"},
    {"username": "admin", "password": "secret", "public_origin": "https://bridge.example.test/path"},
])
def test_invalid_settings_admin_config(tmp_path, values):
    with pytest.raises(ValueError):
        Settings.model_validate({"encryption_key": support.TEST_KEY, "admin": values},
                                context={"home": tmp_path.resolve()})


def test_settings_admin_port_defaults_to_8765_and_legacy_config_may_stay_empty(tmp_path):
    settings = Settings.model_validate(
        {"encryption_key": support.TEST_KEY, "admin": {"username": "admin", "password": "secret"}},
        context={"home": tmp_path.resolve()})
    assert settings.admin.port == 8765
    # 旧版 Config 只为启动迁移/兼容保留，admin 仍可为空。
    from bridge.config import Config
    legacy = Config.model_validate({"accounts": []}, context={"home": tmp_path.resolve()})
    assert legacy.admin.password is None


def test_state_lock_excludes_second_instance(tmp_path):
    with state_lock(tmp_path.resolve()):
        with pytest.raises(ValueError, match="已有桥接进程"):
            with state_lock(tmp_path.resolve()):
                pytest.fail("重复获得状态锁")
    with state_lock(tmp_path.resolve()):
        pass


def test_read_only_database_failure_is_visible_without_exposing_details(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    manager = support.manager_for(home)

    def broken(*_args, **_kwargs):
        raise sqlite3.DatabaseError("corrupted-state-fixture")

    async def scenario():
        # 登录本身依赖同一状态库：先正常登录，再让业务读取命中损坏的状态库，才能验证只读接口的报错映射。
        async with support.client(manager) as browser:
            monkeypatch.setattr(admin_records.Records, "_read", broken)
            monkeypatch.setattr(Repository, "accounts", broken)
            monkeypatch.setattr(Repository, "models", broken)
            for route in ("dashboard", "reviews", "inbound", "sessions", "scheduled-tasks", "models", "accounts"):
                result = await browser.get("/api/" + route, headers=browser.auth)
                assert result.status == 500, route
                text = await result.text()
                assert "DatabaseError" in text
                assert "corrupted-state-fixture" not in text

    asyncio.run(scenario())


def test_record_api_routes_return_historical_details_and_filters(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)
    repository = manager.repository()
    support.seed(repository)
    support.review(repository)
    with closing(Store(state_directory(home) / "bridge.sqlite")) as store, store.db:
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
        async with support.client(manager) as browser:
            headers = browser.auth
            options = await (await browser.get("/api/record-filters", headers=headers)).json()
            assert options == {"accounts": [{"id": "wecom-a", "channel": "wecom"}], "reviewers": []}

            # 升级前写入的审核记录没有记下审核器：列表里两项为空，也不提供按它筛选的选项。
            reviews = await (await browser.get("/api/reviews", headers=headers)).json()
            assert reviews["total"] == 1 and reviews["items"][0]["account_id"] == "wecom-a"
            assert reviews["items"][0]["reviewer_code"] is None and reviews["items"][0]["reviewer_name"] is None
            assert "model" not in reviews["items"][0]
            filtered = await (await browser.get("/api/reviews?reviewer_code=historical", headers=headers)).json()
            assert filtered["total"] == 0
            detail = await (await browser.get("/api/reviews/1", headers=headers)).json()
            assert detail["response"] == {"verdict": "allow", "reason_code": "safe"}
            assert detail["usage"] == {"total_tokens": 8}
            # 模型接入留在单条的技术详情里。
            assert detail["model"] == "historical-model" and detail["request_options"]["model"] == "historical-model"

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

            payloads = [detail, session, options, inbound,
                        await (await browser.get("/api/system-settings", headers=headers)).json(),
                        await (await browser.get("/api/accounts", headers=headers)).json(),
                        await (await browser.get("/api/models", headers=headers)).json()]
            for payload in payloads:
                encoded = json.dumps(payload)
                for secret in ("fixture-secret", "fixture-key", "PRIVATE_OWNER", "PRIVATE_OUTBOX", "PRIVATE_REPLY",
                               "PRIVATE_USAGE", "PRIVATE_RESPONSE", "private payload", "private-sender", "private-prompt",
                               support.TEST_KEY):
                    assert secret not in encoded
            assert (await browser.get("/api/reviews/1", headers={"Authorization": "Bearer bad"})).status == 401

    asyncio.run(scenario())


def test_inbound_api_task_command_filter_keeps_chat_type(tmp_path):
    from test_admin_records import add_message

    home = tmp_path.resolve()
    manager = support.manager_for(home)
    support.seed(manager.repository())
    db_path = state_directory(home) / "bridge.sqlite"
    with closing(Store(db_path)) as store, store.db:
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

    async def scenario():
        async with support.client(manager) as browser:
            headers = browser.auth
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
        manager = support.manager_for(tmp_path, opencode={"default_model": "local/test"})
        repository = manager.repository()
        support.seed(repository)
        support.review(repository)
        await manager.resume()
        assert manager.worker is None  # 配置保存后不会自动激活 Bot。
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
    assert support.settings_for(home).root == home
    settings = support.settings_for(home, data_root=str(work))
    assert settings.home == home and settings.root == work


def test_config_pages_open_the_app_on_hard_refresh(tmp_path):
    manager = support.manager_for(tmp_path)

    async def scenario():
        async with support.client(manager) as browser:
            # 配置页直接刷新地址栏：后端按页面路由返回应用，而不是 404；页面壳不要求 Bearer。
            for route in ("/login", "/models", "/prompts", "/intent-review", "/resources", "/roles",
                          "/configuration-guide"):
                response = await browser.get(route)
                assert response.status == 200, route
                assert "何不问智械" in await response.text()
            assert (await browser.get("/accounts")).status == 404  # 没有这个页面路由
            assert (await browser.get("/unknown")).status == 404

    asyncio.run(scenario())


def test_manager_initialize_opens_the_config_repository_at_startup(tmp_path, caplog):
    home = tmp_path.resolve()
    support.settings_for(home)  # 只准备启动配置文件：还不建状态库
    manager = admin.Manager(home)
    assert manager.settings is None and not (home / "state").exists()
    manager.initialize()  # 只启动管理台、还没打开任何页面：建库、迁移配置表和默认提示词都已就绪
    assert manager.settings.source_path == manager.path and (home / "state" / "bridge.sqlite").is_file()
    assert manager.repository().prompt("intent_review")["isDefault"]
    manager.close()

    # 状态库损坏时管理台照常启动：原因写日志，不抛出，配置接口在修复前返回错误。
    broken_home = tmp_path / "broken"
    broken = admin.Manager(broken_home)
    broken_home.chmod(0o700)
    broken.path.write_text(json.dumps({"encryption_key": support.TEST_KEY, "admin": {
        "username": support.ADMIN_USERNAME, "password": support.ADMIN_PASSWORD}}), encoding="utf-8")
    (broken_home / "state").mkdir(mode=0o700)
    (broken_home / "state" / "bridge.sqlite").write_bytes(b"corrupted-state-fixture")
    with caplog.at_level(logging.ERROR):
        broken.initialize()
    assert broken.settings is not None and broken._repository is None
    assert "配置仓储未能初始化" in caplog.text and "DatabaseError" in caplog.text
    assert (broken_home / "state" / "bridge.sqlite").read_bytes() == b"corrupted-state-fixture"


def test_preflight_validates_saved_config_without_touching_the_worker(tmp_path, monkeypatch):
    class OpenCode:
        def __init__(self, models):
            self.models = models

        async def inspect(self):
            return "2.5.1", self.models

    @asynccontextmanager
    async def runtime(*_):
        yield Worker(), {}

    class Worker:
        async def run(self, channels, stopping):
            await stopping.wait()

    monkeypatch.setattr(admin, "bridge_runtime", runtime)
    monkeypatch.setattr(admin, "opencode_client", lambda _: OpenCode([{"providerID": "local", "modelID": "test"}]))

    async def scenario():
        manager = support.manager_for(tmp_path, opencode={"default_model": "local/test"})
        repository = manager.repository()
        support.seed(repository)
        # 意图审核未配置：预检失败，不启动 worker，也不改动运行状态和错误说明。
        with pytest.raises(ValueError, match="意图审核"):
            await manager.preflight()
        assert manager.worker is None and manager.error == ""
        support.review(repository)
        runtime = await manager.preflight()
        assert manager.worker is None  # 预检只验证当前保存的配置，不启动
        assert [account.id for account in runtime.accounts] == ["wecom-a"] and set(runtime.secrets) == {"wecom-a"}
        # 把预检得到的 Runtime 交给 start：不再读第二遍配置，预检之后保存的账号改动留给下一次启动。
        repository.update_account("wecom-a", inputs.AccountUpdate(mention_prefix="@新名字"))
        await manager.start(runtime)
        assert manager.worker is not None and isinstance(manager.bridge, Worker)
        await manager.stop()
        assert manager.worker is None and manager.bridge is None
        # 执行模型不在 OpenCode 提供的列表里：预检失败。
        monkeypatch.setattr(admin, "opencode_client", lambda _: OpenCode([{"providerID": "local", "modelID": "other"}]))
        with pytest.raises(ValueError, match="未提供所选执行模型"):
            await manager.preflight()
        assert manager.worker is None and manager.error == ""
        # 不传 runtime 时 start 自己做预检。
        monkeypatch.setattr(admin, "opencode_client", lambda _: OpenCode([{"providerID": "local", "modelID": "test"}]))
        await manager.start()
        assert manager.worker is not None
        await manager.stop()

    asyncio.run(scenario())


def test_source_zip_contains_web_assets_and_no_runtime_files(tmp_path):
    import tomllib
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    prefix = f"{project['name']}-v{project['version']}/"
    script = root / "build_zip.py"
    result = subprocess.run([sys.executable, str(script), "--output-dir", str(tmp_path)],
                            check=True, text=True, capture_output=True)
    with ZipFile(result.stdout.strip()) as archive:
        assert all(name.startswith(prefix) for name in archive.namelist())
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
        # 登录背景：构建产物与 webui/src 源文件都必须随发布包走，且构建出的 webp 被页面代码引用。
        dist_webp = {path.relative_to(root).as_posix()
                     for path in (root / "bridge" / "web" / "dist").rglob("*.webp") if path.is_file()}
        src_webp = {path.relative_to(root).as_posix()
                    for path in (root / "webui" / "src").rglob("*.webp") if path.is_file()}
        assert dist_webp and src_webp
        assert dist_webp | src_webp <= files
        built_text = "\n".join(archive.read(prefix + name).decode("utf-8", "ignore")
                                for name in files if name.startswith("bridge/web/dist/assets/")
                                and name.endswith((".js", ".css")))
        assert all(Path(name).name in built_text for name in dist_webp)
        assert "config/accounts.yaml" not in files
        assert not any(name.startswith((".git/", ".venv/")) or ".sqlite" in name or "node_modules/" in name for name in files)
        assert archive.testzip() is None
