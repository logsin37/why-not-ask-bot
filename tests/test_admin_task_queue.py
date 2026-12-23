"""只读管理台任务队列 API 回归：鉴权、分页、只读、列表投影与精确排队诊断。"""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bridge import admin
from bridge.config import AdminConfig
from bridge.main import state_directory
from bridge.store import Store
from test_admin_records import add_account, add_chat, add_task


TOKEN = {"Authorization": "Bearer fixture-token"}
ACCOUNT = "wecom-a"
BASE = 1_800_000_000.0

_IDS = [*(f"t-{n:016x}" for n in range(1, 9)), "t-ffffffffffffffff"]
(T_FIFO_RUN, T_FIFO_WAIT, T_FIFO_HEAD, T_FIFO_SECOND,
 T_PATH_RUN, T_PATH_OVERLAP, T_PATH_SIBLING, T_DONE, MISSING) = _IDS

QUEUED_RUNNING = {
    T_FIFO_RUN, T_FIFO_WAIT, T_FIFO_HEAD, T_FIFO_SECOND,
    T_PATH_RUN, T_PATH_OVERLAP, T_PATH_SIBLING,
}
SECRET_MARKERS = ("CONFIG_SECRET", "CLASSIFIER_SECRET", "OWNER_SECRET", "INBOX_SECRET", "SENDER_SECRET")
PRIVATE_COLUMNS = {"owner", "payload", "sender_id", "decision", "target_scope",
                   "write_paths", "prompt_id", "result", "detail"}

CHATS = (
    ("single", "user-fifo", "ses-fifo"),
    ("single", "user-queue", "ses-queue"),
    ("single", "user-path", "ses-path"),
    ("group", "group-overlap", "ses-overlap"),
    ("single", "user-sibling", "ses-sibling"),
)
USERS = {"user-fifo": "张三", "user-queue": "李四", "user-path": "王五", "user-sibling": "赵六"}
GROUPS = {"group-overlap": "项目群"}

# (seq, id, state, session_id, chat_type, chat_id, resource_keys)
TASKS = (
    (1, T_FIFO_RUN, "running", "ses-fifo", "single", "user-fifo", ()),
    (2, T_FIFO_WAIT, "queued", "ses-fifo", "single", "user-fifo", ()),
    (3, T_FIFO_HEAD, "queued", "ses-queue", "single", "user-queue", ()),
    (4, T_FIFO_SECOND, "queued", "ses-queue", "single", "user-queue", ()),
    (5, T_PATH_RUN, "running", "ses-path", "single", "user-path", ("nested",)),
    (6, T_PATH_OVERLAP, "queued", "ses-overlap", "group", "group-overlap", ("parent",)),
    (7, T_PATH_SIBLING, "queued", "ses-sibling", "single", "user-sibling", ("sibling",)),
    (8, T_DONE, "succeeded", "ses-path", "single", "user-path", ()),
)

def config_for(home):
    work = home / "work"
    resources = {
        "nested": {"kind": "path", "description": "子目录", "path": str(work / "alpha/nested"), "modes": ["read", "write"]},
        "parent": {"kind": "path", "description": "父目录", "path": str(work / "alpha"), "modes": ["read", "write"]},
        "sibling": {"kind": "path", "description": "相似前缀不重叠", "path": str(work / "alpha-other"), "modes": ["read", "write"]},
    }
    return {
        "accounts": [{
            "id": ACCOUNT, "bot_id": "fixture-bot", "secret": "CONFIG_SECRET", "enabled": True,
            "access": {"resources": resources,
                       "roles": {"worker": {"resources": list(resources)}},
                       "default_role": "worker"},
        }],
        "classifier": {"api_key": "CLASSIFIER_SECRET"},
    }

@pytest.fixture
def seeded(tmp_path):
    home = tmp_path.resolve()
    manager = admin.Manager(home)
    manager.path.write_text(json.dumps(config_for(home), ensure_ascii=False), encoding="utf-8")
    config = manager.validate_config(manager.raw())
    resources = {key: item.model_dump(mode="json")
                 for key, item in config.accounts[0].access.resources.items()}
    db_path = state_directory(home) / "bridge.sqlite"
    with closing(Store(db_path)) as store, store.db:
        add_account(store, ACCOUNT)
        for chat_type, chat_id, session_id in CHATS:
            add_chat(store, ACCOUNT, chat_type, chat_id, session_id, owner="OWNER_SECRET")
        store.db.executemany(
            "INSERT INTO im_users VALUES (?,?,?,?,?,?,?,?)",
            [(ACCOUNT, chat_id, name, None, "[]", None, 1, 1) for chat_id, name in USERS.items()],
        )
        store.db.executemany(
            "INSERT INTO chat_names VALUES (?,?,?,?)",
            [(ACCOUNT, "group", chat_id, name) for chat_id, name in GROUPS.items()],
        )
        for seq, task_id, state, session_id, chat_type, chat_id, keys in TASKS:
            add_task(store, seq, task_id, account_id=ACCOUNT, chat_type=chat_type, chat_id=chat_id,
                     session_id=session_id, received=BASE + seq, state=state,
                     payload=json.dumps({"text": "INBOX_SECRET"}))
            store.db.execute("UPDATE tasks SET sender_id='SENDER_SECRET', submitted=? WHERE id=?",
                             (int(state != "queued"), task_id))
            if keys:
                store.db.execute(
                    "UPDATE tasks SET decision=?, target_scope=?, write_paths=? WHERE id=?",
                    (json.dumps({"resources": list(keys), "reason_code": "configured"}),
                     json.dumps({key: resources[key] for key in keys}, ensure_ascii=False),
                     json.dumps(sorted({resources[key]["path"] for key in keys}), ensure_ascii=False),
                     task_id),
                )
    return home, manager, db_path

def client(manager):
    return TestClient(TestServer(admin.application(manager, "fixture-token", AdminConfig())))

def assert_no_secrets(value):
    raw = json.dumps(value, ensure_ascii=False)
    for marker in SECRET_MARKERS:
        assert marker not in raw

def test_auth_read_only_and_missing_state(seeded, tmp_path):
    _, manager, db_path = seeded
    config_before = manager.path.read_bytes()

    async def scenario():
        async with client(manager) as browser:
            for route in ("/api/task-queue", f"/api/task-queue/{T_FIFO_WAIT}"):
                assert (await browser.get(route)).status == 401
                assert (await browser.get(route, headers={
                    "Authorization": "Bearer wrong",
                })).status == 401
                assert (await browser.get(route, headers={**TOKEN, "Host": "example.test"})).status == 403
                assert (await browser.get(route, headers=TOKEN)).status == 200
                assert (await browser.post(route, json={}, headers=TOKEN)).status == 405
            for bad in ("page=0", "page=1.5", "page_size=101"):
                response = await browser.get(f"/api/task-queue?{bad}", headers=TOKEN)
                assert response.status == 400 and (await response.json())["error"]

        empty_home = tmp_path / "empty"
        async with client(admin.Manager(empty_home)) as browser:
            response = await browser.get("/api/task-queue", headers=TOKEN)
            assert response.status == 200
            assert await response.json() == {"items": [], "total": 0, "page": 1, "page_size": 20}
        assert not (empty_home / "state").exists()

    asyncio.run(scenario())
    assert manager.path.read_bytes() == config_before
    with closing(sqlite3.connect(db_path)) as db:
        assert dict(db.execute("SELECT id,state FROM tasks")) == {
            task_id: state for _, task_id, state, *_ in TASKS
        }

def test_list_projects_queued_running_and_paginates(seeded):
    _, manager, _ = seeded

    async def scenario():
        async with client(manager) as browser:
            first = await (await browser.get("/api/task-queue", headers=TOKEN)).json()
            assert (first["page"], first["page_size"], first["total"]) == (1, 20, 7)
            assert {item["id"] for item in first["items"]} == QUEUED_RUNNING
            assert all(item["state"] in {"queued", "running"} for item in first["items"])
            items = {item["id"]: item for item in first["items"]}
            expected = {
                T_FIFO_WAIT: {
                    "id": T_FIFO_WAIT, "received": BASE + 2, "state": "queued",
                    "session_id": "ses-fifo", "channel": "wecom", "account_id": ACCOUNT,
                    "chat_type": "single", "chat_name": "张三", "chat_id": "user-fifo",
                },
                T_PATH_OVERLAP: {
                    "id": T_PATH_OVERLAP, "received": BASE + 6, "state": "queued",
                    "session_id": "ses-overlap", "channel": "wecom", "account_id": ACCOUNT,
                    "chat_type": "group", "chat_name": "项目群", "chat_id": "group-overlap",
                },
            }
            for task_id, fields in expected.items():
                for key, value in fields.items():
                    assert items[task_id].get(key) == value, (task_id, key)
            for item in first["items"]:
                assert PRIVATE_COLUMNS.isdisjoint(item)
            assert_no_secrets(first)

            collected = []
            for page in (1, 2, 3, 4):
                result = await (await browser.get(
                    f"/api/task-queue?page={page}&page_size=2", headers=TOKEN
                )).json()
                assert (result["total"], result["page"], result["page_size"]) == (7, page, 2)
                assert len(result["items"]) == (2 if page < 4 else 1)
                assert all(item["state"] in {"queued", "running"} for item in result["items"])
                collected.extend(item["id"] for item in result["items"])
            assert len(collected) == len(set(collected)) == 7
            assert set(collected) == QUEUED_RUNNING

    asyncio.run(scenario())

def test_detail_reports_exact_same_session_and_path_blockers(seeded):
    home, manager, _ = seeded
    parent_path = str(home / "work" / "alpha")

    async def scenario():
        async with client(manager) as browser:
            async def detail(task_id):
                response = await browser.get(f"/api/task-queue/{task_id}", headers=TOKEN)
                assert response.status == 200
                payload = await response.json()
                assert_no_secrets(payload)
                return json.dumps(payload, ensure_ascii=False)

            raw = await detail(T_FIFO_WAIT)
            assert T_FIFO_RUN in raw and T_FIFO_SECOND not in raw and T_FIFO_HEAD not in raw
            raw = await detail(T_FIFO_SECOND)
            assert T_FIFO_HEAD in raw and T_FIFO_WAIT not in raw and T_PATH_RUN not in raw
            raw = await detail(T_FIFO_HEAD)
            for blocker in (T_FIFO_RUN, T_FIFO_WAIT, T_FIFO_SECOND):
                assert blocker not in raw
            raw = await detail(T_PATH_OVERLAP)
            assert T_PATH_RUN in raw and T_PATH_SIBLING not in raw and parent_path in raw
            raw = await detail(T_PATH_SIBLING)
            assert T_PATH_RUN not in raw

    asyncio.run(scenario())

def test_detail_rejects_non_queued_and_unknown_tasks(seeded):
    _, manager, _ = seeded

    async def scenario():
        async with client(manager) as browser:
            # 非排队状态（含 running）与不存在的任务统一 404。
            for task_id in (T_FIFO_RUN, T_PATH_RUN, T_DONE, MISSING):
                response = await browser.get(f"/api/task-queue/{task_id}", headers=TOKEN)
                assert response.status == 404, task_id

    asyncio.run(scenario())
