import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from zipfile import ZipFile

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bridge import admin
from bridge.main import state_lock


def test_web_auth_and_config_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "configure_login", lambda *_: False)

    async def scenario():
        manager = admin.Manager(tmp_path.resolve(), asyncio.Event())
        changes = {
            "account": {"id": "wecom-demo", "bot_id": "test-bot", "secret": "test-bot-secret", "enabled": True},
            "classifier": {"api_key": "test-classifier-key"},
        }
        headers = {"Authorization": "Bearer isolated-token"}
        async with TestClient(TestServer(admin.application(manager, "isolated-token", []))) as browser:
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
                      "opencode": {"default_model": "local/test", "complex_model": "local/test"}})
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
