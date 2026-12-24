"""系统管理 → 定时任务记录：执行记录的存储与重启恢复、只读管理台 API 和页面路由。"""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from bridge import admin
from bridge.admin_records import SCHEDULED_TASK_FIELDS, Records
from bridge.main import state_directory
from bridge.store import SCHEDULED_DETAIL_MAX_BYTES, SCHEDULED_INTERRUPTED, SCHEDULED_TEXT_MAX, Store, scheduled_detail
import support

BASE = 1_800_000_000.0
CLEANUP = {"scanned": 3, "cleaned": 2, "replaced": 1, "unchecked": 0, "delete_failed": 1,
           "deferred": [{"id": "a-0123456789abcdef", "reason": "delete_failed", "error": "PermissionError"}]}


def add_run(store, task_id, task_type, started, *, status, finished=None, detail=None):
    store.db.execute("""
        INSERT INTO scheduled_tasks(task_id,task_type,started_at,finished_at,status,detail_json) VALUES (?,?,?,?,?,?)
    """, (task_id, task_type, started, finished, status, detail if detail is None or isinstance(detail, str)
          else json.dumps(detail, ensure_ascii=False)))
    return store.db.execute("SELECT id FROM scheduled_tasks WHERE task_id=?", (task_id,)).fetchone()["id"]


def runs(store):
    return [dict(row) for row in store.db.execute("SELECT * FROM scheduled_tasks ORDER BY id")]


@pytest.fixture
def store(tmp_path):
    path = tmp_path.resolve() / "bridge.sqlite"
    with closing(Store(path)) as store:
        yield store


def test_run_is_running_until_finished_and_restart_marks_leftover_as_error(tmp_path):
    path = tmp_path.resolve() / "bridge.sqlite"
    with closing(Store(path)) as store:
        done = store.scheduled_task_start("attachment_cleanup")
        assert done.startswith("st-") and len(done) == 3 + 16
        running = runs(store)[0]
        assert (running["status"], running["finished_at"], running["detail_json"]) == ("running", None, None)
        assert abs(running["started_at"] - time.time()) < 60

        assert store.scheduled_task_finish(done, "completed", CLEANUP) is True
        finished = runs(store)[0]
        assert finished["status"] == "completed" and finished["finished_at"] >= finished["started_at"]
        assert json.loads(finished["detail_json"]) == CLEANUP
        # 已收尾的记录不会被重复收尾覆盖；结束状态只接受 completed / error。
        assert store.scheduled_task_finish(done, "error", {"error": "late"}) is False
        assert runs(store)[0]["status"] == "completed"
        with pytest.raises(ValueError):
            store.scheduled_task_finish(done, "running")
        assert store.scheduled_task_finish("st-missing", "completed", None) is False
        leftover = store.scheduled_task_start("attachment_cleanup")
        store.register([], recover=False)  # 只登记账号的入口（如权限管理）不做恢复
        assert [row["status"] for row in runs(store)] == ["completed", "running"]

    # 执行中进程消失：重启后的新进程在 register 里把它记为错误，而不是一直显示执行中。
    with closing(Store(path)) as restarted:
        restarted.register([])
        completed, recovered = runs(restarted)
    assert completed["status"] == "completed" and json.loads(completed["detail_json"]) == CLEANUP
    assert (recovered["task_id"], recovered["status"]) == (leftover, "error")
    assert recovered["finished_at"] >= recovered["started_at"]
    assert json.loads(recovered["detail_json"]) == {"error": SCHEDULED_INTERRUPTED, "interrupted": True}


def test_last_started_uses_all_history_statuses_by_type_not_finished_at(store):
    assert store.scheduled_task_last_started("attachment_cleanup") is None
    add_run(store, "st-0000000000000011", "attachment_cleanup", BASE, status="completed",
            finished=BASE + 5000)
    add_run(store, "st-0000000000000012", "attachment_cleanup", BASE + 10, status="error",
            finished=BASE + 11)
    add_run(store, "st-0000000000000013", "other_task", BASE + 9999, status="completed",
            finished=BASE + 10000)
    assert store.scheduled_task_last_started("attachment_cleanup") == BASE + 10
    assert store.scheduled_task_last_started("other_task") == BASE + 9999

    # 执行中遗留记录在启动恢复时改成 error、finished_at 写恢复时刻，但仍按原 started_at 计时。
    old_started = time.time() - 3600
    add_run(store, "st-0000000000000014", "recovered_task", old_started, status="running")
    store.db.commit()
    store.register([])
    row = next(item for item in runs(store) if item["task_id"] == "st-0000000000000014")
    assert row["status"] == "error" and row["started_at"] == old_started
    assert row["finished_at"] is not None and row["finished_at"] > old_started
    assert store.scheduled_task_last_started("recovered_task") == old_started


def test_run_detail_is_stable_bounded_json():
    assert scheduled_detail(None) is None
    assert scheduled_detail({"b": 1, "a": [1, {"c": None}]}) == '{"a":[1,{"c":null}],"b":1}'
    # 长字符串截断；无法序列化的值只留类型名（repr 可能带路径）；NaN 不是合法 JSON，转成文字。
    text = scheduled_detail({"long": "x" * (SCHEDULED_TEXT_MAX + 20), "path": Path("/private/home/file"),
                             "secret": object(), "nan": float("nan")})
    detail = json.loads(text)
    assert len(detail["long"]) == SCHEDULED_TEXT_MAX + 1 and detail["long"].endswith("…")
    assert detail == {"long": detail["long"], "path": "PosixPath", "secret": "object", "nan": "nan"}
    assert "/private" not in text
    # 整体超限时换成说明，存下的仍是完整 JSON 且不超上限。
    huge = scheduled_detail({"rows": [{"id": f"a-{n:016x}", "error": "e" * SCHEDULED_TEXT_MAX} for n in range(200)]})
    assert len(huge.encode()) <= SCHEDULED_DETAIL_MAX_BYTES
    assert json.loads(huge)["truncated"] is True


def test_records_list_newest_first_and_detail_decodes_json(store, tmp_path):
    first = add_run(store, "st-0000000000000001", "attachment_cleanup", BASE, status="completed",
                    finished=BASE + 1, detail=CLEANUP)
    second = add_run(store, "st-0000000000000002", "attachment_cleanup", BASE + 10, status="error",
                     finished=BASE + 11, detail={"error": "执行异常：ValueError", "scanned": 0})
    third = add_run(store, "st-0000000000000003", "attachment_cleanup", BASE + 10, status="running")
    broken = add_run(store, "st-0000000000000004", "attachment_cleanup", BASE - 5, status="completed",
                     finished=BASE - 4, detail="{not json")
    store.db.commit()  # 管理台另开只读连接，先提交才能读到
    records = Records(tmp_path.resolve() / "bridge.sqlite")

    page = records.scheduled_tasks(1, 20)
    assert [(item["id"], item["task_id"]) for item in page["items"]] == [
        (third, "st-0000000000000003"), (second, "st-0000000000000002"),
        (first, "st-0000000000000001"), (broken, "st-0000000000000004")]
    assert set(page["items"][0]) == set(SCHEDULED_TASK_FIELDS) and page["total"] == 4  # 列表不带详情
    assert page["items"][0]["finished_at"] is None and page["items"][2]["status"] == "completed"
    assert [item["id"] for item in records.scheduled_tasks(2, 3)["items"]] == [broken]

    detail = records.scheduled_task(first)
    assert detail == {"id": first, "task_id": "st-0000000000000001", "task_type": "attachment_cleanup",
                      "started_at": BASE, "finished_at": BASE + 1, "status": "completed", "detail": CLEANUP}
    assert records.scheduled_task(second)["detail"] == {"error": "执行异常：ValueError", "scanned": 0}
    assert records.scheduled_task(third)["detail"] is None
    assert records.scheduled_task(broken)["detail"] is None  # 损坏的详情读作没有，不让详情页报错
    assert records.scheduled_task(999) is None


def test_scheduled_task_api_and_system_pages(tmp_path):
    home = tmp_path.resolve()
    manager = support.manager_for(home)
    db_path = state_directory(home) / "bridge.sqlite"
    with closing(Store(db_path)) as store, store.db:
        # 全部用显式的开始时间控制顺序：按开始时间倒序为 运行中(未结束) → 2 → 1 → 0。
        ids = [add_run(store, f"st-{n:016x}", "attachment_cleanup", BASE + n, status="completed",
                       finished=BASE + n + 1, detail=CLEANUP) for n in range(3)]
        add_run(store, "st-ffffffffffffffff", "attachment_cleanup", BASE + 100, status="running")

    async def scenario():
        async with support.client(manager) as browser:
            for route in ("/api/scheduled-tasks", f"/api/scheduled-tasks/{ids[0]}"):
                assert (await browser.get(route)).status == 401
                assert (await browser.get(route, headers={**browser.auth, "Host": "example.test"})).status == 403
            first = await (await browser.get("/api/scheduled-tasks?page_size=2", headers=browser.auth)).json()
            assert [item["task_id"] for item in first["items"]] == ["st-ffffffffffffffff", f"st-{2:016x}"]
            page = await (await browser.get("/api/scheduled-tasks?page=2&page_size=2", headers=browser.auth)).json()
            assert (page["total"], page["page"], page["page_size"]) == (4, 2, 2)
            assert [item["task_id"] for item in page["items"]] == [f"st-{1:016x}", f"st-{0:016x}"]
            assert set(page["items"][0]) == set(SCHEDULED_TASK_FIELDS)
            detail = await (await browser.get(f"/api/scheduled-tasks/{ids[2]}", headers=browser.auth)).json()
            assert detail["status"] == "completed" and detail["detail"] == CLEANUP
            assert (await browser.get(f"/api/scheduled-tasks/{ids[2]}", headers={"Authorization": "Bearer bad"})).status == 401
            for route in ("/api/scheduled-tasks/999", "/api/scheduled-tasks/0", "/api/scheduled-tasks/abc",
                          "/api/scheduled-tasks/9223372036854775808", "/api/scheduled-tasks/99999999999999999999"):
                assert (await browser.get(route, headers=browser.auth)).status == 404
            assert (await browser.get("/api/scheduled-tasks?page=0", headers=browser.auth)).status == 400
            assert (await browser.get("/api/scheduled-tasks?page_size=101", headers=browser.auth)).status == 400
            for route in ("/api/scheduled-tasks", f"/api/scheduled-tasks/{ids[0]}"):
                assert (await browser.post(route, json={}, headers=browser.auth)).status == 405  # 只读：只有 GET
            for route in ("/system-settings", "/scheduled-tasks"):
                served = await browser.get(route, headers=browser.auth)
                assert served.status == 200 and "何不问智械" in await served.text()
            assert (await browser.get("/settings", headers=browser.auth)).status == 404

            # v0.5.0 及更早的状态库没有这张表：列表为空、详情未找到，管理台照常可用。
            with closing(sqlite3.connect(db_path)) as legacy, legacy:
                legacy.execute("DROP TABLE scheduled_tasks")
            assert await (await browser.get("/api/scheduled-tasks", headers=browser.auth)).json() == {
                "items": [], "total": 0, "page": 1, "page_size": 20}
            assert (await browser.get(f"/api/scheduled-tasks/{ids[0]}", headers=browser.auth)).status == 404
            # 桥接下次启动（新建 Store）自动补表。
            with closing(Store(db_path)):
                pass
            assert (await (await browser.get("/api/scheduled-tasks", headers=browser.auth)).json())["total"] == 0

    asyncio.run(scenario())
