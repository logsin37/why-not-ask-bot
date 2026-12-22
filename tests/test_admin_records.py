import json
import sqlite3
from datetime import datetime, time, timedelta

import pytest

from bridge.admin_records import Records
from bridge.store import Store

REVIEW_KEYS = {"id", "started", "channel", "account_id", "model", "outcome",
               "elapsed_ms", "inbox_seq", "reason_code"}
REVIEW_DETAIL_KEYS = REVIEW_KEYS | {"http_status", "finish_reason", "usage",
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
               reason_code=None, request_options=None, response_json=None, usage_json=None):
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
                                 response_json,outcome)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        call_id, inbox_seq, model, f"sha-{call_id}",
        json.dumps(request_options) if isinstance(request_options, dict) else request_options,
        started, 12, 200, "stop",
        json.dumps(usage_json) if isinstance(usage_json, dict) else usage_json,
        reason_code,
        json.dumps(response_json) if isinstance(response_json, dict) else response_json,
        outcome,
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


def all_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_keys(item)


def test_reviews_attribute_accounts_and_latest_review_filters_model(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_account(store, "beta")
    add_message(store, 1, "alpha", 10)
    add_message(store, 2, "beta", 20)
    add_review(store, 1, 1, started=100, model="model-old")
    add_review(store, 2, 2, started=200, model="model-new", outcome="block")
    add_review(store, 3, None, started=300, model="model-old", outcome="error")
    store.db.commit()

    records = Records(path)
    page = records.reviews(1, 10)
    assert page == {
        "items": [
            {"id": 3, "started": 300.0, "channel": None, "account_id": None, "model": "model-old",
             "outcome": "error", "elapsed_ms": 12, "inbox_seq": None, "reason_code": None},
            {"id": 2, "started": 200.0, "channel": "wecom", "account_id": "beta", "model": "model-new",
             "outcome": "block", "elapsed_ms": 12, "inbox_seq": 2, "reason_code": "other_policy"},
            {"id": 1, "started": 100.0, "channel": "wecom", "account_id": "alpha", "model": "model-old",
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
    assert [item["id"] for item in records.reviews(1, 10, model="model-old")["items"]] == [3, 1]

    assert records.latest_review()["id"] == 3
    assert records.latest_review("model-old")["id"] == 3
    assert records.latest_review("model-new")["id"] == 2
    assert records.latest_review("missing") is None
    assert records.review(3)["account_id"] is None
    assert records.filter_options() == {
        "accounts": [{"id": "alpha", "channel": "wecom"}, {"id": "beta", "channel": "wecom"}],
        "models": ["model-new", "model-old"],
    }


def test_reviews_timestamp_ties_page_stably_and_filters_use_parameters(seeded_store):
    store, path = seeded_store
    add_account(store, "alpha")
    add_account(store, "beta")
    add_message(store, 1, "alpha", 10)
    add_message(store, 2, "beta", 20)
    add_review(store, 1, 1, started=1000, model="model-a", outcome="allow")
    add_review(store, 2, 2, started=1000, model="model-b", outcome="block")
    add_review(store, 3, None, started=1000, model="model-a", outcome="error")
    add_review(store, 4, 1, started=1000, model="model-b", outcome="block")
    add_review(store, 5, 2, started=1000, model="model-a", outcome="allow")
    store.db.commit()

    records = Records(path)
    assert [item["id"] for item in records.reviews(1, 2)["items"]] == [5, 4]
    assert [item["id"] for item in records.reviews(2, 2)["items"]] == [3, 2]
    assert [item["id"] for item in records.reviews(3, 2)["items"]] == [1]
    assert records.reviews(4, 2) == {"items": [], "total": 5, "page": 4, "page_size": 2}
    assert [item["id"] for item in records.reviews(1, 10, outcome="allow")["items"]] == [5, 1]
    assert [item["id"] for item in records.reviews(1, 10, model="model-a")["items"]] == [5, 3, 1]
    assert [item["id"] for item in records.reviews(1, 10, account_id="alpha")["items"]] == [4, 1]
    assert [item["id"] for item in records.reviews(1, 10, channel="wecom")["items"]] == [5, 4, 2, 1]

    for filters in (
        {"model": "model-a' OR 1=1 --"},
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
    assert records.latest_review() is None
    assert records.latest_review("model-a") is None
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


def test_overview_counts_seven_local_days_and_lists_review_errors(seeded_store):
    store, path = seeded_store
    today = datetime.now().date()
    midnight = datetime.combine(today, time.min).timestamp()
    week_start = datetime.combine(today - timedelta(days=6), time.min).timestamp()
    add_review(store, 1, None, started=week_start - 1, outcome="error")
    add_review(store, 2, None, started=week_start, outcome="block")
    add_review(store, 3, None, started=midnight - 1, outcome="allow")
    add_review(store, 4, None, started=midnight, outcome="error", reason_code="timeout")
    store.db.commit()

    overview = Records(path).overview()
    assert overview["today"] == {"allow": 0, "block": 0, "error": 1}
    assert overview["trend"][0] == {"date": (today - timedelta(days=6)).isoformat(),
                                    "allow": 0, "block": 1, "error": 0}
    assert overview["trend"][-2]["allow"] == 1
    assert [row["id"] for row in overview["recent_errors"]] == [4, 1]


def test_corrupt_database_raises_sqlite_error(tmp_path):
    path = tmp_path / "corrupt.sqlite"
    path.write_bytes(b"not a sqlite database")
    records = Records(path)

    with pytest.raises(sqlite3.DatabaseError):
        records.reviews(1, 10)
    with pytest.raises(sqlite3.DatabaseError):
        records.latest_review("model-a")
    path.unlink()
    sqlite3.connect(path).close()
    with pytest.raises(sqlite3.DatabaseError, match="基础表"):
        records.sessions(1, 20)


def test_old_database_without_review_calls_returns_empty_review_views(seeded_store):
    store, path = seeded_store
    store.db.execute("DROP TABLE review_payloads")
    store.db.execute("DROP TABLE review_calls")
    store.db.commit()

    records = Records(path)
    assert records.reviews(1, 10) == {"items": [], "total": 0, "page": 1, "page_size": 10}
    assert records.review(1) is None
    assert records.latest_review() is None
    assert records.latest_review("model-a") is None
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
