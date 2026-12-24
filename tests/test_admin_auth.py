"""管理台 1.1.0 认证合同：用户名密码登录、Bearer 令牌生命周期、元数据脱敏与 CLI 同源授权。"""

import asyncio
import hashlib
import json
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from aiohttp.test_utils import TestClient, TestServer

import support
from bridge import admin
from start import manager_url


def raw_client(manager):
    return TestClient(TestServer(admin.application(manager, manager.settings)))


SESSIONS_TABLE = "admin_sessions"
SESSION_COLUMNS = ("token_hash", "username", "source", "user_agent", "peer", "hostname",
                   "issued_at", "expires_at", "revoked_at")


def token_rows(home) -> list[dict]:
    path = home / "state" / "bridge.sqlite"
    assert path.is_file(), path
    with closing(sqlite3.connect(path)) as db:
        columns = tuple(row[1] for row in db.execute(f'PRAGMA table_info("{SESSIONS_TABLE}")'))
        assert columns == SESSION_COLUMNS
        db.row_factory = sqlite3.Row
        rows = db.execute(f'SELECT * FROM "{SESSIONS_TABLE}" ORDER BY issued_at, rowid').fetchall()
    return [dict(row) for row in rows]


def update_tokens(home, **values):
    assignments = ", ".join(f'"{column}"=?' for column in values)
    with closing(sqlite3.connect(home / "state" / "bridge.sqlite")) as db:
        db.execute(f'UPDATE "{SESSIONS_TABLE}" SET {assignments}', [*values.values()])
        db.commit()


def run_cli(home: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "bridge.main", "--home", str(home), *args],
                          cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True, timeout=30)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_login_issues_expiring_bearer_and_rejects_bad_credentials(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)

    async def scenario():
        async with raw_client(manager) as browser:
            response = await support.http_login(browser, manager)
            assert response.status == 200
            payload = await response.json()
            assert set(payload) == {"access_token", "expires_at"}
            token, expires_at = payload["access_token"], payload["expires_at"]
            assert isinstance(token, str) and token.strip() == token and "\n" not in token and len(token) >= 32
            assert isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool)
            now = time.time()
            assert now + 23 * 3600 <= expires_at <= now + 25 * 3600  # Unix 秒，有效期约 24 小时

            # 只用少量错误凭据验证合同，不依赖登录限流的阈值或实现细节。
            for body in ({"username": manager.settings.admin.username, "password": "wrong-password"},
                         {"username": "wrong-user", "password": support.ADMIN_PASSWORD}):
                bad = await browser.post("/api/auth/login", json=body)
                assert bad.status == 401, body
                text = await bad.text()
                assert token not in text and support.ADMIN_PASSWORD not in text
            # 错误凭据不会签发可用令牌：仍只有成功登录的那一行。
            assert len(token_rows(home)) == 1

    asyncio.run(scenario())


def test_login_rejects_missing_credentials_fields(tmp_path):
    manager = support.manager_for(tmp_path)

    async def scenario():
        async with raw_client(manager) as browser:
            for body in ({"username": manager.settings.admin.username}, {}):
                response = await browser.post("/api/auth/login", json=body)
                assert response.status in (400, 401), body
            # 缺字段的请求不会签发令牌。
            assert token_rows(manager.home) == []

    asyncio.run(scenario())


def test_login_rejects_non_unicode_scalar_username_without_server_error(tmp_path):
    manager = support.manager_for(tmp_path)

    async def scenario():
        async with raw_client(manager) as browser:
            response = await browser.post(
                "/api/auth/login", data=b'{"username":"\\ud800","password":"fixture-admin-password"}',
                headers={"Content-Type": "application/json"})
            assert response.status in (400, 401)
            assert token_rows(manager.home) == []

    asyncio.run(scenario())


def test_bearer_required_for_all_api_and_valid_for_web_login(tmp_path):
    manager = support.manager_for(tmp_path)

    async def scenario():
        async with raw_client(manager) as browser:
            for path in ("/api/status", "/api/models", "/api/accounts", "/api/sessions/x/role",
                         "/api/configuration-guide", "/api/auth/logout"):
                assert (await browser.get(path)).status == 401, path
                assert (await browser.get(path, headers={"Authorization": "Bearer invalid-token"})).status == 401
                assert (await browser.get(path, headers={"Authorization": "Basic YWRtaW46Zml4dHVyZQ=="})).status == 401
            login = await support.http_login(browser, manager)
            assert login.status == 200
            auth = {"Authorization": f"Bearer {(await login.json())['access_token']}"}
            assert (await browser.get("/api/status", headers=auth)).status == 200
            # 旧写请求规则继续生效：跨源和非 JSON 写入拒绝。
            for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                            {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
                response = await browser.post("/api/models", json={}, headers={**auth, **headers})
                assert response.status == 403, headers
            response = await browser.post("/api/models", data="{}", headers={**auth, "Content-Type": "text/plain"})
            assert response.status == 415

    asyncio.run(scenario())


def test_login_and_logout_reject_cross_origin_requests(tmp_path):
    manager = support.manager_for(tmp_path)

    async def scenario():
        async with raw_client(manager) as browser:
            request = await browser.post("/api/auth/login",
                                         json={"username": manager.settings.admin.username,
                                               "password": manager.settings.admin.password.get_secret_value()},
                                         headers={"Host": "other.example.test"})
            assert request.status == 403
            for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                            {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
                response = await browser.post("/api/auth/login",
                                              json={"username": manager.settings.admin.username,
                                                    "password": manager.settings.admin.password.get_secret_value()},
                                              headers=headers)
                assert response.status == 403, headers
            assert token_rows(manager.home) == []
            login = await support.http_login(browser, manager)
            auth = {"Authorization": f"Bearer {(await login.json())['access_token']}"}
            cross_logout = await browser.post("/api/auth/logout", json={},
                                              headers={**auth, "Origin": "https://evil.example"})
            assert cross_logout.status == 403
            assert (await browser.get("/api/status", headers=auth)).status == 200  # 被拒的跨源登出没有撤销令牌
            assert (await browser.post("/api/auth/logout", json={},
                                       headers={**auth, "Sec-Fetch-Site": "cross-site"})).status == 403
            assert len(token_rows(manager.home)) == 1

    asyncio.run(scenario())


def test_logout_revokes_only_the_current_token_and_tokens_survive_restart(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)

    async def scenario():
        async with raw_client(manager) as browser:
            first = (await (await support.http_login(browser, manager)).json())
            second = (await (await support.http_login(browser, manager)).json())
            assert first["access_token"] != second["access_token"]
            auth1 = {"Authorization": f"Bearer {first['access_token']}"}
            auth2 = {"Authorization": f"Bearer {second['access_token']}"}
            assert (await browser.get("/api/status", headers=auth1)).status == 200
            assert (await browser.get("/api/status", headers=auth2)).status == 200

            logged_out = await browser.post("/api/auth/logout", json={}, headers=auth1)
            assert logged_out.status == 204 and await logged_out.text() == ""
            assert (await browser.get("/api/status", headers=auth1)).status == 401
            assert (await browser.get("/api/status", headers=auth2)).status == 200
            assert (await browser.post("/api/auth/logout", json={}, headers=auth1)).status == 401
            assert (await browser.post("/api/auth/logout", json={}, headers=auth2)).status == 204
            assert (await browser.get("/api/status", headers=auth2)).status == 401
            assert (await browser.post("/api/auth/logout", json={})).status == 401

        # 重启：新管理台实例读同一 state/bridge.sqlite，未过期且未撤销的令牌仍有效。
        async with raw_client(manager) as browser:
            payload = await (await support.http_login(browser, manager)).json()
            auth = {"Authorization": f"Bearer {payload['access_token']}"}
            assert (await browser.get("/api/status", headers=auth)).status == 200
        manager2 = support.manager_for(home)
        async with raw_client(manager2) as browser:
            assert (await browser.get("/api/status", headers=auth)).status == 200
            assert (await browser.post("/api/auth/logout", json={}, headers=auth)).status == 204
        manager3 = support.manager_for(home)
        async with raw_client(manager3) as browser:
            assert (await browser.get("/api/status", headers=auth)).status == 401  # 撤销状态同样持久化

    asyncio.run(scenario())


def test_expired_token_is_rejected_without_sleeping(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)

    async def scenario():
        async with raw_client(manager) as browser:
            payload = await (await support.http_login(browser, manager)).json()
            auth = {"Authorization": f"Bearer {payload['access_token']}"}
            assert (await browser.get("/api/status", headers=auth)).status == 200
            update_tokens(home, expires_at=time.time() - 1)
            assert (await browser.get("/api/status", headers=auth)).status == 401
            assert (await browser.post("/api/models", json={}, headers=auth)).status == 401

    asyncio.run(scenario())


def test_token_metadata_is_hashed_without_plaintext_and_revocation_is_recorded(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)

    async def scenario():
        async with raw_client(manager) as browser:
            before = time.time()
            response = await support.http_login(
                browser, manager, headers={"User-Agent": "wnab-test-agent/1.0"})
            payload = await response.json()
            after = time.time()
            token = payload["access_token"]
            rows = token_rows(home)
            assert len(rows) == 1
            row = rows[0]
            expected_hash = hashlib.sha256(token.encode()).hexdigest()
            assert row["token_hash"] == expected_hash and token != row["token_hash"]
            assert row["username"] == manager.settings.admin.username
            assert row["source"] == "web"
            assert row["user_agent"] == "wnab-test-agent/1.0"
            assert row["peer"] == "127.0.0.1"
            assert row["hostname"] is None
            assert isinstance(row["issued_at"], int) and before - 5 <= row["issued_at"] <= after + 5
            assert isinstance(row["expires_at"], int) and row["expires_at"] == row["issued_at"] + 24 * 3600
            assert row["expires_at"] == payload["expires_at"]
            assert row["revoked_at"] is None
            # 状态目录里没有任何令牌明文，也没有把管理密码写进状态库。
            for path in (home / "state").rglob("*"):
                if path.is_file():
                    raw = path.read_bytes()
                    assert token.encode() not in raw and support.ADMIN_PASSWORD.encode() not in raw
            assert all(secret not in "\n".join(str(value) for value in row.values())
                       for secret in (token, support.ADMIN_PASSWORD))

            auth = {"Authorization": f"Bearer {token}"}
            revoked_before = int(time.time())
            assert (await browser.post("/api/auth/logout", json={}, headers=auth)).status == 204
            updated = token_rows(home)[0]
            assert isinstance(updated["revoked_at"], int)
            assert revoked_before <= updated["revoked_at"] <= int(time.time()) + 1

    asyncio.run(scenario())


def test_cli_get_token_shares_bearer_logic_and_requires_private_home(tmp_path):
    home = tmp_path.resolve() / "app"
    support.settings_for(home)

    result = run_cli(home, "--get-token")
    assert result.returncode == 0, result.stderr
    token = result.stdout.strip()
    assert token and "\n" not in token and " " not in token and token == result.stdout.rstrip("\n")
    assert support.ADMIN_PASSWORD not in result.stdout and support.ADMIN_PASSWORD not in result.stderr

    manager = support.manager_for(home)

    async def scenario():
        async with raw_client(manager) as browser:
            auth = {"Authorization": f"Bearer {token}"}
            assert (await browser.get("/api/status", headers=auth)).status == 200
            # 同一次授权逻辑：CLI 令牌与 Web 登录令牌一样被记录、能撤销。
            rows = token_rows(home)
            assert len(rows) == 1
            assert rows[0]["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
            assert rows[0]["source"] == "cli"
            assert rows[0]["username"] == manager.settings.admin.username
            assert rows[0]["user_agent"] == "wnab --get-token"
            assert rows[0]["peer"] == "local"
            assert rows[0]["hostname"] == socket.gethostname()
            assert rows[0]["revoked_at"] is None
            assert rows[0]["expires_at"] == rows[0]["issued_at"] + 24 * 3600
            web = (await (await support.http_login(browser, manager)).json())["access_token"]
            assert (await browser.get("/api/status", headers={"Authorization": f"Bearer {web}"})).status == 200
            assert (await browser.post("/api/auth/logout", json={}, headers=auth)).status == 204
            assert (await browser.get("/api/status", headers=auth)).status == 401
            assert len(token_rows(home)) == 2

    asyncio.run(scenario())

    # 非私有的应用目录不能作为本机免密授权来源。
    home.chmod(0o755)
    try:
        refused = run_cli(home, "--get-token")
        assert refused.returncode != 0
        assert refused.stdout.strip() == ""
    finally:
        home.chmod(0o700)


def test_auth_storage_failure_returns_503_instead_of_401(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)

    async def scenario():
        async with raw_client(manager) as browser:
            payload = await (await support.http_login(browser, manager)).json()
            auth = {"Authorization": f"Bearer {payload['access_token']}"}
            assert (await browser.get("/api/status", headers=auth)).status == 200
            db_path = home / "state" / "bridge.sqlite"
            moved = home / "state" / "bridge.sqlite.moved"
            db_path.rename(moved)
            try:
                for response in (
                    await browser.get("/api/status", headers=auth),
                    await browser.post("/api/auth/logout", json={}, headers=auth),
                    await support.http_login(browser, manager),
                ):
                    assert response.status == 503
                    body = await response.json()
                    assert body["error"] and "bridge.sqlite" not in body["error"]
                # 没有凭据仍是 401，不查会话表。
                assert (await browser.get("/api/status")).status == 401
            finally:
                moved.rename(db_path)

    asyncio.run(scenario())


def test_serve_writes_non_secret_endpoint_and_start_opens_a_clean_link(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "app"
    port = free_port()
    support.settings_for(home, admin={"port": port})
    stopping = asyncio.Event()
    monkeypatch.setattr(admin, "shutdown_event", lambda: stopping)

    async def scenario():
        serving = asyncio.create_task(admin.serve(home))
        endpoint = home / "run" / "admin.json"
        try:
            for _ in range(200):
                if endpoint.is_file():
                    break
                await asyncio.sleep(0.02)
            assert endpoint.is_file()
            info = json.loads(endpoint.read_text(encoding="utf-8"))
            assert set(info) == {"port", "instance"}
            assert info["port"] == port
            instance = info["instance"]
            assert isinstance(instance, str) and len(instance) >= 16
            # 探活端点不需要 Bearer，只回公开实例标识，不泄露凭据或配置。
            def probe_health():
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
                    return response.status, json.loads(response.read())
            status, body = await asyncio.to_thread(probe_health)
            assert status == 200 and body == {"instance": instance}
            assert support.ADMIN_PASSWORD not in json.dumps(body) and support.TEST_KEY not in json.dumps(body)
            # 启动器打开干净的登录地址，不带令牌片段。
            link = await asyncio.to_thread(manager_url, home)
            assert link == f"http://127.0.0.1:{port}/"
            assert "#" not in link and support.ADMIN_PASSWORD not in link
            # 通过真实 HTTP 登录后 API 可用；健康检查仍不要求认证。
            def status_without_auth():
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    opener.open(f"http://127.0.0.1:{port}/api/status", timeout=2)
                    return 200
                except urllib.error.HTTPError as error:
                    return error.code
            assert await asyncio.to_thread(status_without_auth) == 401
        finally:
            stopping.set()
            await serving
        assert not endpoint.exists()

    asyncio.run(scenario())
