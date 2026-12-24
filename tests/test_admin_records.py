import json
import sqlite3
from datetime import datetime, time, timedelta

import pytest

from bridge.admin_records import Records
from bridge.domain import InboundMessage
from bridge.store import Store

REVIEW_KEYS = {"id", "started", "channel", "account_id", "reviewer_code", "reviewer_name", "outcome",
               "elapsed_ms", "inbox_seq", "reason_code"}
# 模型接入属于技术详情：列表不带，单条详情里有。
REVIEW_DETAIL_KEYS = REVIEW_KEYS | {"model", "http_status", "finish_reason", "usage",
                                    "request_options", "request_payload", "response", "provider_response"}
SESSION_KEYS = {"session_id", "channel", "account_id", "chat_type", "chat_id", "chat_name",
                "task_count", "last_activity"}
TASK_KEYS = {"id", "received", "state", "model", "request_text", "result", "detail", "deliveries"}


@pytest.fixture
def seeded_store(tmp_path):
    path = tmp_path.resolve() / "bridge.sqlite"
    store = Store(path)
    try:
        yield store, path
    finally:
        store.close()


def add_account(store, account_id, channel="wecom"):
    store.db.execute("INSERT INTO accounts(id,channel,bot_id) VALUES (?,?,?)",
                     (account_id, channel, f"bot-{account_id}"))


def add_message(store, seq, account_id, received, *, chat_type="single", chat_id="chat", payload="{}"):
    store.db.execute("""
        INSERT INTO inbox(seq,account_id,message_id,chat_type,chat_id,payload,received)
        VALUES (?,?,?,?,?,?,?)
    """, (seq, account_id, f"msg-{account_id}-{seq}", chat_type, chat_id, payload, received))


def add_review(store, call_id, inbox_seq, *, started, model="model-a", outcome="allow",
               reason_code=None, request_options=None, response_json=None, usage_json=None,
                reviewer_code=None, reviewer_name=None):
    reason_code = reason_code or {"allow": "safe", "block": "other_policy", "error": None}[outcome]
    request_options = request_options if request_options is not None else {
        "model": model, "response_format": {"type": "json_object"}, "timeout_seconds": 5,
    }
    response_json = response_json if response_json is not None else (
        {"verdict": outcome, "reason_code": reason_code} if outcome in {"allow", "block"} else None
    )
    store.db.execute("""
        INSERT INTO review_calls(id,inbox_seq,model,prompt_sha256,request_options,started,
                                 elapsed_ms,http_status,finish_reason,usage_json,reason_code,
                                 response_json,outcome,reviewer_code,reviewer_name)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        call_id, inbox_seq, model, f"sha-{call_id}",
        json.dumps(request_options) if isinstance(request_options, dict) else request_options,
        started, 12, 200, "stop",
        json.dumps(usage_json) if isinstance(usage_json, dict) else usage_json,
        reason_code,
        json.dumps(response_json) if isinstance(response_json, dict) else response_json,
        outcome, reviewer_code, reviewer_name,
    ))


def add_chat(store, account_id, chat_type, chat_id, session_id, owner="owner"):
    store.db.execute("INSERT INTO chats VALUES (?,?,?,?,?,?)",
                     (account_id, chat_type, chat_id, f"key-{session_id}", session_id, owner))


def add_task(store, seq, task_id, *, account_id, chat_type, chat_id, session_id, received,
             model="model-a", state="succeeded", payload="{}", result=None, detail=None):
    add_message(store, seq, account_id, received, chat_type=chat_type, chat_id=chat_id, payload=payload)
    store.db.execute("""
        INSERT INTO tasks(seq,id,account_id,chat_type,chat_id,sender_id,decision,model,prompt_id,
                          session_id,parent_id,request_text,target_scope,write_paths,state,
                          submitted,result,detail)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (seq, task_id, account_id, chat_type, chat_id, "sender", "{}", model, f"prompt-{task_id}",
          session_id, None, f"request-{task_id}", "{}", "[]", state, 1, result, detail))


def add_delivery(store, seq, inbox_seq, kind, task_id, status):
    store.db.execute("""
        INSERT INTO outbox(seq,inbox_seq,kind,task_id,text,reply_ref,status)
        VALUES (?,?,?,?,?,?,?)
    """, (seq, inbox_seq, kind, task_id, "outbox body", "reply-ref", status))


def add_attachment(store, task_id, attachment_id, *, status, detail=None, stop=0):
    store.db.execute("""
        INSERT INTO attachments(id,task_id,name,path,registered_at,mime,status,detail,media,size,sha256,origin,
                                origin_dev,origin_ino,origin_mtime_ns,updated_at,stop)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (attachment_id, task_id, f"{attachment_id}.png", f"out/{attachment_id}.png", 10, "image/png", status, detail,
          "image", 8, "sha", "ORIGIN_SECRET", 1, 2, 3, 10, stop))


def accept_inbox(store, *seqs):
    store.db.executemany("UPDATE inbox SET processed=1, reason='accepted' WHERE seq=?", [(seq,) for seq in seqs])


def all_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_keys(item)


def test_reviews_list_the_reviewer_recorded_at_call_start_and_filter_by_it(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_account(store, "beta")
    add_message(store, 1, "alpha", 10)
    add_message(store, 2, "beta", 20)
    add_review(store, 1, 1, started=100, model="model-old", reviewer_code="default", reviewer_name="默认审核器")
    add_review(store, 2, 2, started=200, model="model-new", outcome="block", reviewer_code="strict",
               reviewer_name="严格审核器")
    add_review(store, 3, None, started=300, model="model-old", outcome="error")  # 升级前的记录：没有记下审核器
    store.db.commit()

    records = Records(path)
    page = records.reviews(1, 10)
    assert page == {
        "items": [
            {"id": 3, "started": 300.0, "channel": None, "account_id": None, "reviewer_code": None,
             "reviewer_name": None,
             "outcome": "error", "elapsed_ms": 12, "inbox_seq": None, "reason_code": None},
            {"id": 2, "started": 200.0, "channel": "wecom", "account_id": "beta", "reviewer_code": "strict",
             "reviewer_name": "严格审核器",
             "outcome": "block", "elapsed_ms": 12, "inbox_seq": 2, "reason_code": "other_policy"},
            {"id": 1, "started": 100.0, "channel": "wecom", "account_id": "alpha", "reviewer_code": "default",
             "reviewer_name": "默认审核器",
             "outcome": "allow", "elapsed_ms": 12, "inbox_seq": 1, "reason_code": "safe"},
        ],
        "total": 3,
        "page": 1,
        "page_size": 10,
    }
    assert [item["id"] for item in records.reviews(1, 10, channel="wecom")["items"]] == [2, 1]
    assert records.reviews(1, 10, channel="other")["total"] == 0
    assert [item["id"] for item in records.reviews(1, 10, account_id="alpha")["items"]] == [1]
    assert [item["id"] for item in records.reviews(1, 10, account_id="beta")["items"]] == [2]
    assert [item["id"] for item in records.reviews(1, 10, outcome="error")["items"]] == [3]
    assert [item["id"] for item in records.reviews(1, 10, reviewer_code="default")["items"]] == [1]
    assert [item["id"] for item in records.reviews(1, 10, reviewer_code="strict")["items"]] == [2]
    assert records.reviews(1, 10, reviewer_code="missing")["total"] == 0
    # 列表不带模型接入，模型只在单条详情里；没有记下审核器的旧记录两项都是空。
    assert all("model" not in item for item in page["items"])
    assert records.review(1)["model"] == "model-old" and records.review(1)["reviewer_code"] == "default"
    assert records.review(3)["account_id"] is None
    assert records.review(3)["reviewer_code"] is None and records.review(3)["reviewer_name"] is None
    assert records.filter_options() == {
        "accounts": [{"id": "alpha", "channel": "wecom"}, {"id": "beta", "channel": "wecom"}],
        "reviewers": [{"code": "strict", "name": "严格审核器"}, {"code": "default", "name": "默认审核器"}],
    }
    add_review(store, 4, 2, started=400, model="model-new", reviewer_code="strict", reviewer_name="审核器新名称")
    store.db.commit()
    assert records.filter_options()["reviewers"] == [
        {"code": "strict", "name": "审核器新名称"}, {"code": "default", "name": "默认审核器"},
    ]
    assert records.review(2)["reviewer_name"] == "严格审核器"


def test_reviews_timestamp_ties_page_stably_and_filters_use_parameters(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_account(store, "beta")
    add_message(store, 1, "alpha", 10)
    add_message(store, 2, "beta", 20)
    add_review(store, 1, 1, started=1000, model="model-a", outcome="allow", reviewer_code="default")
    add_review(store, 2, 2, started=1000, model="model-b", outcome="block", reviewer_code="strict")
    add_review(store, 3, None, started=1000, model="model-a", outcome="error", reviewer_code="default")
    add_review(store, 4, 1, started=1000, model="model-b", outcome="block", reviewer_code="strict")
    add_review(store, 5, 2, started=1000, model="model-a", outcome="allow", reviewer_code="default")
    store.db.commit()

    records = Records(path)
    assert [item["id"] for item in records.reviews(1, 2)["items"]] == [5, 4]
    assert [item["id"] for item in records.reviews(2, 2)["items"]] == [3, 2]
    assert [item["id"] for item in records.reviews(3, 2)["items"]] == [1]
    assert records.reviews(4, 2) == {"items": [], "total": 5, "page": 4, "page_size": 2}
    assert [item["id"] for item in records.reviews(1, 10, outcome="allow")["items"]] == [5, 1]
    assert [item["id"] for item in records.reviews(1, 10, reviewer_code="default")["items"]] == [5, 3, 1]
    assert [item["id"] for item in records.reviews(1, 10, reviewer_code="strict")["items"]] == [4, 2]
    assert [item["id"] for item in records.reviews(1, 10, reviewer_code="strict", outcome="allow")["items"]] == []
    assert [item["id"] for item in records.reviews(1, 10, account_id="alpha")["items"]] == [4, 1]
    assert [item["id"] for item in records.reviews(1, 10, channel="wecom")["items"]] == [5, 4, 2, 1]

    for filters in (
        {"reviewer_code": "default' OR 1=1 --"},
        {"account_id": "alpha' OR 1=1 --"},
        {"channel": "wecom' OR 1=1 --"},
        {"outcome": "allow' OR 1=1 --"},
    ):
        assert records.reviews(1, 10, **filters)["total"] == 0


def test_sessions_and_nested_tasks_paginate_with_per_task_deliveries(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_account(store, "beta")
    add_chat(store, "alpha", "single", "user-1", "ses-alpha")
    add_chat(store, "beta", "group", "group-1", "ses-beta")
    add_chat(store, "alpha", "single", "user-2", "ses-empty")
    store.remember_chat_name(("beta", "group", "group-1"), "项目讨论")
    with store.db:
        store.db.execute("INSERT INTO im_users VALUES (?,?,?,?,?,?,?,?)", ("alpha", "user-1", "张三", None, "[]", None, 1, 1))
    add_task(store, 10, "task-10", account_id="alpha", chat_type="single", chat_id="user-1",
             session_id="ses-alpha", received=100, state="cancelled")
    add_task(store, 11, "task-11", account_id="alpha", chat_type="single", chat_id="user-1",
             session_id="ses-alpha", received=200, state="running")
    add_task(store, 12, "task-12", account_id="alpha", chat_type="single", chat_id="user-1",
             session_id="ses-alpha", received=300, state="succeeded")
    add_task(store, 20, "task-20", account_id="beta", chat_type="group", chat_id="group-1",
             session_id="ses-beta", received=50, state="succeeded")
    add_delivery(store, 1, 12, "accepted", "task-12", "sent")
    add_delivery(store, 2, 12, "final", "task-12", "pending")
    add_delivery(store, 3, 11, "accepted", "task-11", "sent")
    add_delivery(store, 4, 11, "final", "task-11", "failed")
    store.db.commit()

    records = Records(path)
    sessions = records.sessions(1, 2)
    assert sessions["total"] == 3
    assert [item["session_id"] for item in sessions["items"]] == ["ses-alpha", "ses-beta"]
    assert sessions["items"][0] == {
        "session_id": "ses-alpha", "channel": "wecom", "account_id": "alpha",
        "chat_type": "single", "chat_id": "user-1", "chat_name": "张三", "task_count": 3, "last_activity": 300.0,
    }
    assert sessions["items"][1]["chat_name"] == "项目讨论"
    assert records.sessions(2, 2)["items"] == [{
        "session_id": "ses-empty", "channel": "wecom", "account_id": "alpha",
        "chat_type": "single", "chat_id": "user-2", "chat_name": None, "task_count": 0, "last_activity": None,
    }]
    assert [item["session_id"] for item in records.sessions(1, 10, account_id="alpha")["items"]] == [
        "ses-alpha", "ses-empty",
    ]
    assert [item["session_id"] for item in records.sessions(1, 10, chat_type="group")["items"]] == ["ses-beta"]
    assert records.sessions(1, 10, channel="other")["total"] == 0

    detail = records.session("ses-alpha", 1, 2, data_root=path.parent)
    assert set(detail) == SESSION_KEYS | {"tasks", "workspace_path", "workspace_path_source"}
    assert detail["workspace_path"] == str(path.parent / "conversations/alpha/key-ses-alpha")
    assert detail["workspace_path_source"] == "configured"
    store.remember_workspace("ses-alpha", path.parent / "original-workspace")
    recorded = records.session("ses-alpha", 1, 2, data_root=path.parent)
    assert recorded["workspace_path"] == str(path.parent / "original-workspace")
    assert recorded["workspace_path_source"] == "recorded"
    assert detail["task_count"] == 3 and detail["last_activity"] == 300.0
    assert detail["tasks"]["total"] == 3
    assert detail["tasks"]["page"] == 1 and detail["tasks"]["page_size"] == 2
    assert [item["id"] for item in detail["tasks"]["items"]] == ["task-12", "task-11"]
    assert [item["received"] for item in detail["tasks"]["items"]] == [300.0, 200.0]
    assert detail["tasks"]["items"][0] == {
        "id": "task-12", "received": 300.0, "state": "succeeded", "model": "model-a",
        "request_text": "request-task-12", "result": None, "detail": None,
        "deliveries": [{"kind": "accepted", "status": "sent"}, {"kind": "final", "status": "pending"}],
    }
    assert detail["tasks"]["items"][1]["deliveries"] == [
        {"kind": "accepted", "status": "sent"}, {"kind": "final", "status": "failed"},
    ]
    second_page = records.session("ses-alpha", 2, 2)
    assert [item["id"] for item in second_page["tasks"]["items"]] == ["task-10"]
    assert second_page["tasks"]["items"][0]["deliveries"] == []
    assert second_page["task_count"] == second_page["tasks"]["total"] == 3
    empty = records.session("ses-empty", 1, 10)
    assert empty["task_count"] == 0 and empty["last_activity"] is None
    assert empty["tasks"] == {"items": [], "total": 0, "page": 1, "page_size": 10}
    assert records.session("missing", 1, 10) is None


def test_missing_database_returns_empty_views_without_creating_files(tmp_path):
    path = tmp_path / "absent" / "bridge.sqlite"
    records = Records(path)

    assert records.reviews(1, 10) == {"items": [], "total": 0, "page": 1, "page_size": 10}
    assert records.review(1) is None
    assert records.sessions(1, 10) == {"items": [], "total": 0, "page": 1, "page_size": 10}
    assert records.inbound(1, 10) == {"items": [], "total": 0, "page": 1, "page_size": 10}
    assert records.session("missing", 1, 10) is None
    overview = records.overview()
    assert overview["today"] == {"allow": 0, "block": 0, "error": 0}
    assert overview["recent_errors"] == []
    assert len(overview["trend"]) == 7

    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_inbound_projects_pre_upgrade_failure_and_rejected_callback(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_message(store, 1, "alpha", 10, payload='{"has_images":true,"text":"PRIVATE"}')
    add_review(store, 1, 1, started=10, outcome="error", reason_code="http_error")
    store.db.execute("UPDATE review_calls SET http_status=400 WHERE id=1")
    store.close_inbox(1, "review_error", "PRIVATE REPLY", "PRIVATE REF")
    store.db.execute("UPDATE outbox SET status='sent'")
    add_message(store, 2, "alpha", 20, payload='{"message_type":"emotion"}')
    store.close_inbox(2, "unsupported_type")
    with store.db:
        store.db.execute("DROP TABLE inbound_steps")
        store.db.execute("DROP TABLE delivery_diagnostics")
        store.db.execute("DROP TABLE task_intake")

    records = Records(path)
    first = records.inbound(1, 1)
    assert first["total"] == 2
    unknown, = first["items"]
    assert (unknown["type"], unknown["status"], unknown["message_type"]) == ("unknown", "rejected", "emotion")
    assert [(step["key"], step["status"]) for step in unknown["steps"]] == [("unknown", "rejected")]
    error, = records.inbound(2, 1)["items"]
    assert records.inbound(1, 10, status="error")["items"] == [error]
    assert error["task_id"] is None and "PRIVATE" not in json.dumps(error)
    steps = {step["key"]: step for step in error["steps"]}
    assert steps["image"]["status"] == "success" and steps["reply"]["status"] == "success"
    assert (steps["review"]["status"], steps["review"]["http_status"], steps["review"]["review_id"]) == ("error", 400, 1)
    assert "dispatch" not in steps and "harness" not in steps


def test_inbound_filters_cancellation_at_intake_execution_and_delivery(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_chat(store, "alpha", "single", "chat", "ses-alpha")
    add_message(store, 1, "alpha", 10, payload='{"has_images":true}')
    store.db.execute("INSERT INTO task_intake VALUES (1,'intake-1','sender')")
    store.close_inbox(1, "cancelled", failure=("review", "cancelled", "cancelled"))

    for seq, state in ((2, "cancelling"), (3, "succeeded"), (4, "succeeded")):
        add_task(store, seq, f"task-{seq}", account_id="alpha", chat_type="single", chat_id="chat",
                 session_id="ses-alpha", received=10 + seq, state=state)
        store.inbound_step(seq, "dispatch", "success")
    add_delivery(store, 1, 3, "final", "task-3", "cancelled")
    add_delivery(store, 2, 4, "final", "task-4", "stop_retry")
    store.db.commit()

    records = Records(path)
    delivery, intake = records.inbound(1, 10, status="cancelled")["items"]
    assert intake["task_id"] == "intake-1"
    assert [(step["key"], step["status"]) for step in intake["steps"]] == [("review", "cancelled")]
    steps = {step["key"]: step["status"] for step in delivery["steps"]}
    assert delivery["seq"] == 3 and steps["harness"] == "success" and steps["reply"] == "cancelled"
    assert [row["seq"] for row in records.inbound(1, 10, status="cancelling")["items"]] == [4, 2]
    assert records.inbound(1, 10, status="rejected")["total"] == 0


def test_inbound_shows_user_cancelled_attachments_after_text_sent_and_keeps_harness_success(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_chat(store, "alpha", "single", "chat", "ses-alpha")
    command = InboundMessage("alpha", "cancel-command", "single", "chat", "sender", "/取消")
    for seq in range(1, 9):
        add_task(store, seq, f"task-{seq}", account_id="alpha", chat_type="single", chat_id="chat",
                 session_id="ses-alpha", received=10 + seq)
        store.inbound_step(seq, "dispatch", "success")
        add_attachment(store, f"task-{seq}", f"a-{seq}", status="pending")
        add_message(store, 100 + seq, "alpha", 500 + seq)  # /取消 命令自己的入站行
    accept_inbox(store, *range(1, 9))

    def task(seq):
        return store.db.execute("SELECT * FROM tasks WHERE id=?", (f"task-{seq}",)).fetchone()

    def sent(seq):
        store.db.execute("UPDATE outbox SET status='sent' WHERE task_id=? AND kind='final'", (f"task-{seq}",))

    # 以下 detail 全部由 store 的真实路径写入：正文已送达后 /取消（1、8），执行期间 /取消 但执行先成功结束（2），
    # 发送中只打取消标记（3），最终帧确定没发出（7），任务失败（4），结果未通知即授权失效（5），
    # 正文通知本身被取消（6，v0.4.7 语义）。
    for seq in (1, 2, 3, 6, 7, 8):
        store.finish(task(seq), "succeeded", "结果正文")
        if seq != 6:
            sent(seq)
    store.cancel(101, command, task(1))
    store.db.execute("UPDATE tasks SET state='cancelling' WHERE id='task-2'")
    store.finish(task(2), "succeeded", "结果正文")
    sent(2)
    store.db.execute("UPDATE attachments SET status='sending', stop=1 WHERE id IN ('a-3', 'a-7')")
    store.attachment_unsent("a-7", detail="未发出")
    store.finish(task(4), "failed", "执行失败")
    sent(4)
    store.finish(task(5), "succeeded", "结果正文", notify=False)
    store.cancel(106, command, task(6))
    store.cancel(108, command, task(8))
    # 清理过期副本只在 detail 后追加说明（service.cleanup 的写法），取消状态不能因此丢失。
    row = store.db.execute("SELECT * FROM attachments WHERE id='a-8'").fetchone()
    store.attachment_note("a-8", (f"{row['detail']}；" if row["detail"] else "") + "等待清理：删除失败（OSError）")
    store.db.commit()

    details = {row["id"]: (row["status"], row["detail"]) for row in store.db.execute("SELECT * FROM attachments")}
    assert all(details[f"a-{seq}"][0] == "cancelled" and "已取消" in details[f"a-{seq}"][1] for seq in (1, 2, 7, 8))
    assert details["a-8"][1].endswith("；等待清理：删除失败（OSError）") and details["a-8"][1] != details["a-1"][1]
    assert "已取消" not in details["a-4"][1] and "已取消" not in details["a-5"][1]

    records = Records(path)
    items = {item["seq"]: item for item in records.inbound(1, 20)["items"]}

    def steps(seq):
        return {step["key"]: (step["status"], step["detail"]) for step in items[seq]["steps"]}

    def listed(status):
        return [item["seq"] for item in records.inbound(1, 20, status=status)["items"] if item["seq"] < 100]

    for seq in (1, 2, 7, 8):
        assert items[seq]["status"] == "cancelled", seq
        assert steps(seq)["harness"] == ("success", None) and steps(seq)["dispatch"] == ("success", None)
        assert steps(seq)["reply"] == ("cancelled", "结果正文已送达；附件投递已取消。")
        assert "cancel" not in steps(seq)
    assert steps(1) == {"identity": ("success", None), "review": ("success", None), "harness": ("success", None),
                        "dispatch": ("success", None), "reply": ("cancelled", "结果正文已送达；附件投递已取消。")}
    # 正在发送的那一件只打了取消标记：取消中，正文回执仍如实说明。
    assert items[3]["status"] == "cancelling" and steps(3)["harness"] == ("success", None)
    assert steps(3)["reply"] == ("cancelling", "结果正文已送达；附件投递中，已请求取消。")
    assert items[4]["status"] == "error" and items[5]["status"] == "rejected"
    assert items[6]["status"] == "cancelled" and steps(6)["harness"] == ("success", None)
    assert steps(6)["reply"] == ("cancelled", "待发送的通知已取消，附件投递已取消。")
    assert listed("cancelled") == [8, 7, 6, 2, 1]
    assert listed("cancelling") == [3]
    assert listed("error") == [4] and listed("rejected") == [5]
    assert "attachment_stop" not in items[1] and "ORIGIN_SECRET" not in json.dumps(items[1])


def test_inbound_views_fall_back_when_attachments_table_is_missing(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_chat(store, "alpha", "single", "chat", "ses-alpha")
    add_task(store, 1, "task-1", account_id="alpha", chat_type="single", chat_id="chat", session_id="ses-alpha", received=10)
    add_task(store, 2, "task-2", account_id="alpha", chat_type="single", chat_id="chat", session_id="ses-alpha", received=20,
             state="cancelled")
    add_delivery(store, 1, 1, "final", "task-1", "sent")
    accept_inbox(store, 1, 2)
    store.db.execute("DROP TABLE attachments")  # v0.4.7 及更早的状态库
    store.db.commit()

    records = Records(path)
    page = records.inbound(1, 10)
    assert page["total"] == 2
    done, cancelled = page["items"][1], page["items"][0]
    assert (done["seq"], done["status"]) == (1, "completed")
    assert {step["key"]: step["status"] for step in done["steps"]} == {
        "identity": "success", "review": "success", "harness": "success", "dispatch": "success", "reply": "success"}
    assert (cancelled["seq"], cancelled["status"]) == (2, "cancelled")
    assert [item["seq"] for item in records.inbound(1, 10, status="completed")["items"]] == [1]
    assert [item["seq"] for item in records.inbound(1, 10, status="cancelled")["items"]] == [2]
    assert records.inbound(1, 10, status="cancelling")["total"] == 0


def test_overview_counts_seven_local_days_and_lists_review_errors(seeded_store):
    store, path = seeded_store
    today = datetime.now().date()
    midnight = datetime.combine(today, time.min).timestamp()
    week_start = datetime.combine(today - timedelta(days=6), time.min).timestamp()
    add_review(store, 1, None, started=week_start - 1, outcome="error")
    add_review(store, 2, None, started=week_start, outcome="block")
    add_review(store, 3, None, started=midnight - 1, outcome="allow")
    add_review(store, 4, None, started=midnight, outcome="error", reason_code="timeout",
               reviewer_code="strict", reviewer_name="严格审核器")
    store.db.commit()

    overview = Records(path).overview()
    assert overview["today"] == {"allow": 0, "block": 0, "error": 1}
    assert overview["trend"][0] == {"date": (today - timedelta(days=6)).isoformat(),
                                    "allow": 0, "block": 1, "error": 0}
    assert overview["trend"][-2]["allow"] == 1
    assert [row["id"] for row in overview["recent_errors"]] == [4, 1]
    # 最近错误里的每条审核也带审核器；升级前的记录没有记下，保持为空。
    assert (overview["recent_errors"][0]["reviewer_code"], overview["recent_errors"][0]["reviewer_name"]) == (
        "strict", "严格审核器")
    assert overview["recent_errors"][1]["reviewer_code"] is None
    assert overview["recent_errors"][1]["reviewer_name"] is None


def test_reviews_written_before_the_reviewer_columns_read_empty_and_new_calls_record_the_reviewer(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_message(store, 1, "alpha", 10)
    add_review(store, 1, 1, started=100)
    store.db.commit()
    with store.db:  # 加上审核器两列之前写入的状态库
        store.db.execute("ALTER TABLE review_calls DROP COLUMN reviewer_name")
        store.db.execute("ALTER TABLE review_calls DROP COLUMN reviewer_code")

    # 管理台可能先于桥接进程打开旧库：没有记下审核器的记录两项读作空，不按当前配置补一个上去。
    records = Records(path)
    assert [(item["id"], item["reviewer_code"], item["reviewer_name"]) for item in records.reviews(1, 10)["items"]] == [
        (1, None, None)]
    assert records.review(1)["reviewer_code"] is None and records.review(1)["model"] == "model-a"
    assert records.filter_options()["reviewers"] == []
    assert records.reviews(1, 10, reviewer_code="default")["total"] == 0

    # 桥接进程随后打开同一个库：补上两列，旧记录保持为空，之后开始的审核写下当时用的审核器。
    store.close()
    reopened = Store(path)
    reopened.begin_review(1, "model-b", "sha-2", {}, payload={}, reviewer_code="strict", reviewer_name="严格审核器")
    records = Records(path)
    assert [(item["id"], item["reviewer_code"], item["reviewer_name"]) for item in records.reviews(1, 10)["items"]] == [
        (2, "strict", "严格审核器"), (1, None, None)]
    assert records.filter_options()["reviewers"] == [{"code": "strict", "name": "严格审核器"}]
    assert [item["id"] for item in records.reviews(1, 10, reviewer_code="strict")["items"]] == [2]
    reopened.close()


def test_corrupt_database_raises_sqlite_error(tmp_path):
    path = tmp_path / "corrupt.sqlite"
    path.write_bytes(b"not a sqlite database")
    records = Records(path)

    with pytest.raises(sqlite3.DatabaseError):
        records.reviews(1, 10)
    with pytest.raises(sqlite3.DatabaseError):
        records.filter_options()
    path.unlink()
    sqlite3.connect(path).close()
    with pytest.raises(sqlite3.DatabaseError, match="基础表"):
        records.sessions(1, 20)


def test_old_inbox_command_rows_read_without_backfilling_task_command(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    payload = json.dumps({
        "account_id": "alpha", "message_id": "msg-alpha-1", "chat_type": "group",
        "chat_id": "group-1", "sender_id": "sender", "text": "/任务 t-0000000000000001",
    }, ensure_ascii=False)
    add_message(store, 1, "alpha", 10, chat_type="group", chat_id="group-1", payload=payload)
    store.db.execute("UPDATE inbox SET processed=1, reason='query' WHERE seq=1")
    store.db.execute("INSERT INTO outbox(inbox_seq,kind,text,reply_ref,status) VALUES (1,'reply','排队中。',NULL,'sent')")
    store.inbound_step(1, "identity", "success")
    store.inbound_step(1, "command", "success")
    store.db.commit()
    before = store.db.execute("SELECT payload FROM inbox WHERE seq=1").fetchone()[0]

    records = Records(path)
    item, = records.inbound(1, 10)["items"]
    assert item["seq"] == 1
    assert {step["key"]: step["status"] for step in item["steps"]} == {
        "identity": "success", "command": "success", "reply": "success",
    }
    records.inbound(1, 10, type="task_command")
    assert store.db.execute("SELECT payload FROM inbox WHERE seq=1").fetchone()[0] == before

    repaired = json.loads(before)
    repaired["task_command"] = True
    store.db.execute("UPDATE inbox SET payload=? WHERE seq=1", (json.dumps(repaired, ensure_ascii=False),))
    store.db.commit()
    assert [row["seq"] for row in records.inbound(1, 10, type="task_command")["items"]] == [1]


def test_old_database_without_review_calls_returns_empty_review_views(seeded_store):
    store, path = seeded_store
    store.db.execute("DROP TABLE review_payloads")
    store.db.execute("DROP TABLE review_calls")
    store.db.commit()

    records = Records(path)
    assert records.reviews(1, 10) == {"items": [], "total": 0, "page": 1, "page_size": 10}
    assert records.review(1) is None
    assert records.filter_options() == {"accounts": [], "reviewers": []}
    assert records.overview()["recent_errors"] == []
    assert records.overview()["today"] == {"allow": 0, "block": 0, "error": 0}


def test_public_views_do_not_expose_secrets_or_internal_fields(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_chat(store, "alpha", "single", "user-1", "ses-alpha", owner="OWNER_SECRET")
    add_task(store, 1, "task-1", account_id="alpha", chat_type="single", chat_id="user-1",
             session_id="ses-alpha", received=10, payload='{"text":"INBOX_SECRET"}',
             result="result", detail="detail")
    store.db.execute("""
        UPDATE tasks SET sender_id='SENDER_SECRET', decision='{"secret":"DECISION_SECRET"}',
                         target_scope='{"secret":"TARGET_SECRET"}', write_paths='["PATH_SECRET"]',
                         prompt_id='PROMPT_SECRET' WHERE id='task-1'
    """)
    add_delivery(store, 1, 1, "accepted", "task-1", "sent")
    store.db.execute("UPDATE outbox SET text='OUTBOX_SECRET', reply_ref='REPLY_SECRET'")
    store.db.execute("DROP TABLE review_payloads")  # The admin may open a pre-upgrade database before the worker runs.
    add_review(store, 1, 1, started=100, request_options={
        "model": "model-a",
        "response_format": {"type": "json_object"},
        "timeout_seconds": 5,
        "messages": [{"role": "system", "content": "OPTIONS_SECRET"}],
        "api_key": "KEY_SECRET",
    }, response_json={"verdict": "allow", "reason_code": "safe", "raw": "RESPONSE_SECRET"},
       usage_json={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "extra": "USAGE_SECRET"})
    store.db.commit()

    records = Records(path)
    page = records.reviews(1, 10)
    assert set(page["items"][0]) == REVIEW_KEYS
    detail = records.review(1)
    assert set(detail) == REVIEW_DETAIL_KEYS
    assert detail["request_options"] == {
        "model": "model-a", "response_format": {"type": "json_object"}, "timeout_seconds": 5,
    }
    assert detail["response"] == {"verdict": "allow", "reason_code": "safe"}
    assert detail["request_payload"] is None and detail["provider_response"] is None
    assert detail["usage"] == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}

    session = records.session("ses-alpha", 1, 10)
    assert set(session) == SESSION_KEYS | {"tasks", "workspace_path", "workspace_path_source"}
    assert set(session["tasks"]["items"][0]) == TASK_KEYS
    assert set(session["tasks"]["items"][0]["deliveries"][0]) == {"kind", "status"}

    dumped = json.dumps({"reviews": page, "review": detail, "session": session}, ensure_ascii=False)
    for secret in ("INBOX_SECRET", "OWNER_SECRET", "SENDER_SECRET", "DECISION_SECRET",
                   "TARGET_SECRET", "PATH_SECRET", "PROMPT_SECRET", "OUTBOX_SECRET",
                   "REPLY_SECRET", "OPTIONS_SECRET", "KEY_SECRET", "RESPONSE_SECRET", "USAGE_SECRET"):
        assert secret not in dumped
    internal = {"owner", "chat_key", "payload", "sender_id", "decision", "target_scope",
                "write_paths", "prompt_id", "reply_ref", "text", "due", "attempts"}
    assert internal.isdisjoint(all_keys(session))
    assert internal.isdisjoint(all_keys(page))
    assert internal.isdisjoint(all_keys(detail))
