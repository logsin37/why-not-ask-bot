import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from zipfile import ZipFile

import pytest
from aiohttp import encode_basic_auth
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError

from bridge import admin
from bridge.config import AdminConfig
from bridge.main import state_lock
from start import manager_url


def test_web_auth_and_config_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "configure_login", lambda *_: False)

    async def scenario():
        manager = admin.Manager(tmp_path.resolve(), asyncio.Event())
        changes = {
            "account": {"id": "wecom-demo", "bot_id": "test-bot", "secret": "test-bot-secret", "enabled": True},
            "classifier": {"api_key": "test-classifier-key"},
        }
        headers = {"Authorization": "Bearer isolated-token"}
        async with TestClient(TestServer(admin.application(manager, "isolated-token", [], AdminConfig()))) as browser:
            origin = str(browser.make_url("/")).rstrip("/")
            assert (await browser.get("/api/settings")).status == 401
            assert (await browser.get("/api/settings", headers={**headers, "Host": "example.test"})).status == 403
            assert (await browser.post("/api/save", json=changes, headers={**headers, "Origin": "https://example.test"})).status == 403
            assert not manager.path.exists()
            headers["Origin"] = origin
            assert (await browser.post("/api/save", json=changes, headers=headers)).status == 200
            config = await (await browser.get("/api/settings", headers=headers)).json()
            assert config["accounts"][0]["has_secret"] and config["classifier"]["has_key"]
            assert "test-bot-secret" not in json.dumps(config) and "test-classifier-key" not in json.dumps(config)

            update = {"account": {**changes["account"], "enabled": False, "secret": ""}}
            assert (await browser.post("/api/save", json=update, headers=headers)).status == 200
            raw = manager.raw()
            assert raw["accounts"][0]["secret"] == "test-bot-secret"
            assert raw["accounts"][0]["access"]["default_role"] == "chat"
            assert raw["accounts"][0]["access"]["roles"]["chat"]["resources"] == []
            if os.name != "nt":
                assert manager.path.stat().st_mode & 0o077 == 0

            update["account"]["bot_id"] = "replacement"
            assert (await browser.post("/api/save", json=update, headers=headers)).status == 400
            assert manager.raw() == raw

    asyncio.run(scenario())


def test_web_basic_auth_protects_page_and_api(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "configure_login", lambda *_: False)
    manager = admin.Manager(tmp_path.resolve(), asyncio.Event())
    password = "fixture-password:with-colon"
    auth_header = {"Authorization": encode_basic_auth("bridge-user", password)}
    raw = {"admin": {"port": 8765, "username": "bridge-user", "password": password,
                     "public_origin": "https://bridge.example.test:8443"}, "accounts": []}
    manager.path.write_text(json.dumps(raw), encoding="utf-8")

    async def scenario():
        app = admin.application(manager, "unused-token", [], manager.validate_config(manager.raw()).admin)
        async with TestClient(TestServer(app)) as browser:
            for path in ("/", "/app.js", "/style.css", "/api/status", "/api/settings", "/unknown"):
                challenge = await browser.get(path)
                assert challenge.status == 401
                assert challenge.headers["WWW-Authenticate"] == admin.BASIC_CHALLENGE
                assert challenge.headers["Cache-Control"] == "no-store"
            for header in ("Bearer unused-token", "Basic !!!", encode_basic_auth("wrong", password)):
                assert (await browser.get("/", headers={"Authorization": header})).status == 401
            page = await browser.get("/", headers=auth_header)
            assert page.status == 200
            assert 'name="bridge-auth" content="basic"' in await page.text()
            assert (await browser.get("/api/settings", headers={
                "Authorization": encode_basic_auth("bridge-user", "wrong-password")
            })).status == 401
            settings = await browser.get("/api/settings", headers=auth_header)
            assert settings.status == 200
            assert password not in await settings.text()
            assert "admin" not in await settings.json()
            origin = str(browser.make_url("/")).rstrip("/")
            bad_origin = await browser.post("/api/save", json={"account": {}},
                                            headers={**auth_header, "Origin": "https://attacker.example"})
            assert bad_origin.status == 403
            wrong_content_type = await browser.post("/api/save", data='{"account": {}}',
                                                    headers={**auth_header, "Origin": origin,
                                                             "Content-Type": "text/plain"})
            assert wrong_content_type.status == 415

            proxy_headers = {"Host": "bridge.example.test:8443", "Origin": "https://bridge.example.test:8443"}
            assert (await browser.get("/", headers={"Host": proxy_headers["Host"]})).status == 401
            assert (await browser.get("/", headers={"Host": "other.example.test", **auth_header})).status == 403
            assert (await browser.post("/api/save", json={}, headers={
                **proxy_headers, **auth_header, "Origin": "http://bridge.example.test:8443",
            })).status == 403
            saved = await browser.post("/api/save", json={"opencode": {"cli": "fixture-opencode"}},
                                       headers={**proxy_headers, **auth_header})
            assert saved.status == 200
            assert manager.raw()["admin"] == raw["admin"]
            assert manager.raw()["opencode"]["cli"] == "fixture-opencode"
            proxy_headers["Origin"] = "https://attacker.example"
            proxy_headers["X-Forwarded-Host"] = "attacker.example"
            assert (await browser.post("/api/save", json={}, headers={**proxy_headers, **auth_header})).status == 403
            proxy_headers.pop("Origin")
            assert (await browser.post("/api/save", json={}, headers={**proxy_headers, **auth_header})).status == 403

            run = tmp_path / "run"
            run.mkdir()
            admin.atomic_write(run / "admin.json", lambda handle: json.dump({"port": browser.server.port, "auth": "basic"}, handle))
            assert await asyncio.to_thread(manager_url, tmp_path) == f"http://127.0.0.1:{browser.server.port}/"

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
        manager = admin.Manager(tmp_path.resolve(), asyncio.Event())
        manager.save({"account": {"id": "wecom-a", "bot_id": "fixture-bot", "secret": "fixture-secret", "enabled": True},
                      "classifier": {"api_key": "fixture-key"},
                      "opencode": {"default_model": "local/test"}})
        await manager.resume()
        assert manager.worker is None  # Saving never activates a Bot.
        await manager.start(remember=True)
        assert manager.worker is not None
        assert (manager.home / "state/bridge.sqlite").is_file()
        await manager.stop()  # Exiting the manager preserves the user's run preference.
        assert manager.worker is None
        await manager.resume()
        assert manager.worker is not None
        await manager.stop(remember=True)
        await manager.resume()
        assert manager.worker is None

    asyncio.run(scenario())


def test_data_root_defaults_to_home_and_can_be_set_independently(tmp_path):
    home = tmp_path / "app"
    work = tmp_path / "work"
    manager = admin.Manager(home, asyncio.Event())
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
        assert {"start.py", "requirements.lock", "bridge/web/index.html", "bridge/web/app.js"} <= files
        assert "config/accounts.yaml" not in files
        assert not any(name.startswith((".git/", ".venv/")) or ".sqlite" in name for name in files)
        assert archive.testzip() is None
