import hashlib
import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .domain import TASK_STATES, Account, InboundMessage, RoleBinding
from .identity import ImProfile
from .policy import ResourceDecision

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL, bot_id TEXT NOT NULL,
    UNIQUE(channel, bot_id)
);
CREATE TABLE IF NOT EXISTS access_overrides (
    account_id TEXT NOT NULL REFERENCES accounts(id),
    scope TEXT NOT NULL CHECK(scope IN ('user', 'group')),
    external_id TEXT NOT NULL,
    grant_json TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY(account_id, scope, external_id)
);
CREATE TABLE IF NOT EXISTS inbox (
    seq INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    message_id TEXT NOT NULL, chat_type TEXT NOT NULL, chat_id TEXT NOT NULL,
    payload TEXT NOT NULL, received REAL NOT NULL, processed INTEGER NOT NULL DEFAULT 0,
    reason TEXT, UNIQUE(account_id, message_id)
);
CREATE TABLE IF NOT EXISTS inbox_images (
    inbox_seq INTEGER PRIMARY KEY REFERENCES inbox(seq), sources TEXT, files TEXT
);
CREATE TABLE IF NOT EXISTS task_intake (
    inbox_seq INTEGER PRIMARY KEY REFERENCES inbox(seq), id TEXT NOT NULL UNIQUE, sender_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbound_steps (
    inbox_seq INTEGER NOT NULL REFERENCES inbox(seq), step TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT, PRIMARY KEY(inbox_seq, step)
);
CREATE TABLE IF NOT EXISTS review_calls (
    id INTEGER PRIMARY KEY, inbox_seq INTEGER REFERENCES inbox(seq),
    model TEXT NOT NULL, prompt_sha256 TEXT NOT NULL, request_options TEXT NOT NULL,
    started REAL NOT NULL, elapsed_ms INTEGER, http_status INTEGER,
    finish_reason TEXT, usage_json TEXT, reason_code TEXT, response_json TEXT,
    outcome TEXT NOT NULL CHECK(outcome IN ('started', 'allow', 'block', 'error'))
);
CREATE INDEX IF NOT EXISTS review_calls_inbox ON review_calls(inbox_seq, id);
CREATE TABLE IF NOT EXISTS review_payloads (
    review_id INTEGER PRIMARY KEY REFERENCES review_calls(id),
    request_json TEXT NOT NULL, provider_response_json TEXT
);
CREATE TABLE IF NOT EXISTS chats (
    account_id TEXT NOT NULL REFERENCES accounts(id), chat_type TEXT NOT NULL,
    chat_id TEXT NOT NULL, chat_key TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL UNIQUE,
    owner TEXT NOT NULL, PRIMARY KEY(account_id, chat_type, chat_id)
);
CREATE TABLE IF NOT EXISTS session_workspaces (
    session_id TEXT PRIMARY KEY REFERENCES chats(session_id), directory TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_names (
    account_id TEXT NOT NULL REFERENCES accounts(id), chat_type TEXT NOT NULL,
    chat_id TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(account_id, chat_type, chat_id)
);
CREATE TABLE IF NOT EXISTS tasks (
    seq INTEGER PRIMARY KEY REFERENCES inbox(seq), id TEXT NOT NULL UNIQUE,
    account_id TEXT NOT NULL, chat_type TEXT NOT NULL, chat_id TEXT NOT NULL,
    sender_id TEXT NOT NULL, decision TEXT NOT NULL, model TEXT NOT NULL,
    prompt_id TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL REFERENCES chats(session_id),
    parent_id TEXT REFERENCES tasks(id), request_text TEXT NOT NULL, target_scope TEXT NOT NULL, write_paths TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued', submitted INTEGER NOT NULL DEFAULT 0,
    result TEXT, detail TEXT, FOREIGN KEY(account_id, chat_type, chat_id)
        REFERENCES chats(account_id, chat_type, chat_id)
);
CREATE INDEX IF NOT EXISTS tasks_chat ON tasks(account_id, chat_type, chat_id, state, seq);
CREATE INDEX IF NOT EXISTS tasks_session ON tasks(session_id, seq);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY, inbox_seq INTEGER NOT NULL REFERENCES inbox(seq),
    kind TEXT NOT NULL, task_id TEXT REFERENCES tasks(id), text TEXT NOT NULL,
    reply_ref TEXT, status TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(inbox_seq, kind)
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(status, inbox_seq, seq);
CREATE TABLE IF NOT EXISTS delivery_diagnostics (
    outbox_seq INTEGER PRIMARY KEY REFERENCES outbox(seq), detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_pending ON inbox(account_id, processed, seq);
CREATE TABLE IF NOT EXISTS im_users (
    account_id TEXT NOT NULL REFERENCES accounts(id), sender_id TEXT NOT NULL,
    name TEXT NOT NULL, alias TEXT, departments TEXT NOT NULL, position TEXT,
    verified_at REAL NOT NULL, refreshed_at REAL NOT NULL, PRIMARY KEY(account_id, sender_id)
);
"""


def role_binding(grant_json: str) -> RoleBinding:
    """Decode a stored session binding; rows without a usable role deny the session."""
    try:
        data = json.loads(grant_json)
        if isinstance(data, dict) and "role" in data:
            return RoleBinding.model_validate(data)
    except ValueError:  # Invalid JSON and pydantic errors both mean the row cannot grant anything.
        pass
    return RoleBinding(role=None)


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def register(self, accounts: list[Account], *, recover: bool = True):
        with self.db:
            for account in accounts:
                self.db.execute("INSERT INTO accounts VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                                (account.id, account.channel, account.bot_id))
                stored = self.db.execute("SELECT channel, bot_id FROM accounts WHERE id=?", (account.id,)).fetchone()
                if tuple(stored) != (account.channel, account.bot_id):
                    raise ValueError(f"{account.id}: 更换机器人需使用新的 account_id")
            if recover:
                self.db.execute("UPDATE outbox SET status='unconfirmed' WHERE status IN ('sending','stop_retry')")
                self.db.execute("UPDATE tasks SET state='queued' WHERE state='running' AND submitted=0")
                self.db.execute("DELETE FROM inbound_steps WHERE step='dispatch' AND status='running' AND inbox_seq IN (SELECT seq FROM tasks WHERE state='queued')")
                self.db.execute("DELETE FROM inbound_steps WHERE inbox_seq IN (SELECT seq FROM inbox WHERE processed=0)")

    def access_override(self, account_id: str, scope: str, external_id: str) -> RoleBinding | None:
        row = self.db.execute("""
            SELECT grant_json FROM access_overrides WHERE account_id=? AND scope=? AND external_id=?
        """, (account_id, scope, external_id)).fetchone()
        if row is None:
            return None
        return role_binding(row["grant_json"])

    def set_access_override(self, account_id: str, scope: str, external_id: str, binding: RoleBinding):
        if scope not in {"user", "group"}:
            raise ValueError("权限覆盖类型必须是 user 或 group")
        if not external_id or len(external_id) > 256 or any(ord(char) < 33 or ord(char) == 127 for char in external_id):
            raise ValueError("成员或群 ID 无效")
        with self.db:
            self.db.execute("""
                INSERT INTO access_overrides(account_id,scope,external_id,grant_json,updated) VALUES (?,?,?,?,?)
                ON CONFLICT(account_id,scope,external_id) DO UPDATE
                SET grant_json=excluded.grant_json,updated=excluded.updated
            """, (account_id, scope, external_id, binding.model_dump_json(), time.time()))

    def clear_access_override(self, account_id: str, scope: str, external_id: str) -> bool:
        with self.db:
            result = self.db.execute("""
                DELETE FROM access_overrides WHERE account_id=? AND scope=? AND external_id=?
            """, (account_id, scope, external_id))
        return bool(result.rowcount)

    def list_access_overrides(self, account_id: str):
        return self.db.execute("""
            SELECT scope,external_id,grant_json FROM access_overrides
            WHERE account_id=? ORDER BY scope,external_id
        """, (account_id,)).fetchall()

    def receive(self, message: InboundMessage, *, images: bool = True, rejection: str | None = None,
                task: bool = False, control: bool = False) -> bool:
        payload = asdict(message)
        sources = payload.pop("image_sources")
        payload.pop("callback_rejection")
        if not message.has_images:
            payload.pop("has_images")  # Keep the existing text-only payload format.
        if message.is_plain_text_message is None:
            payload.pop("is_plain_text_message")
        if message.identity_registered is None:
            payload.pop("identity_registered")
        if message.message_type is None:
            payload.pop("message_type")
        if not message.binding:
            payload.pop("binding")
        if rejection:
            # Rejected callbacks are records only: no text, quotes, reply token or media credentials.
            payload = {"message_type": message.message_type}
        with self.db:
            row = self.db.execute("""
                INSERT INTO inbox(account_id,message_id,chat_type,chat_id,payload,received,processed,reason)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(account_id,message_id) DO NOTHING
            """, (message.account_id, message.message_id, message.chat_type, message.chat_id,
                   json.dumps(payload, ensure_ascii=False), time.time(), int(rejection is not None),
                   rejection or ("task_control" if control else None)))
            # Unregistered senders only get the registration guide: keep their images out of the queue.
            if row.rowcount and not rejection and sources and images:
                self.db.execute("INSERT INTO inbox_images(inbox_seq,sources) VALUES (?,?)",
                                (row.lastrowid, json.dumps(sources)))
            if row.rowcount and task:
                self._reserve_task(row.lastrowid, message)
        return bool(row.rowcount)

    def _inbound_step(self, seq: int, step: str, status: str, detail: str | None = None):
        self.db.execute("""
            INSERT INTO inbound_steps VALUES (?,?,?,?) ON CONFLICT(inbox_seq,step) DO UPDATE
            SET status=excluded.status, detail=excluded.detail
        """, (seq, step, status, detail))

    def inbound_step(self, seq: int, step: str, status: str, detail: str | None = None):
        with self.db:
            self._inbound_step(seq, step, status, detail)

    def fail_inbound(self, seq: int, error: str):
        step = self.db.execute(
            "SELECT step FROM inbound_steps WHERE inbox_seq=? AND status='running'", (seq,)
        ).fetchone()
        binding = self.db.execute("SELECT 1 FROM inbound_steps WHERE inbox_seq=? AND step='format'", (seq,)).fetchone()
        fallback = "format" if binding else "identity"
        self.close_inbox(seq, "internal_error", failure=(step["step"] if step else fallback, "error", error))

    def im_user(self, account_id: str, sender_id: str):
        """已核实的企微身份；旧缓存长期有效，没有强制过期。"""
        return self.db.execute("SELECT * FROM im_users WHERE account_id=? AND sender_id=?",
                               (account_id, sender_id)).fetchone()

    def register_im_user(self, seq: int, message: InboundMessage, profile: ImProfile, response: str,
                         reason: str, *, reply_ref: str | None = None) -> None:
        """登记资料、入站完成和回执在同一事务提交；再次登记保留首次验证时间。"""
        now = time.time()
        with self.db:
            self.db.execute("""
                INSERT INTO im_users(account_id,sender_id,name,alias,departments,position,verified_at,refreshed_at)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(account_id,sender_id) DO UPDATE SET
                    name=excluded.name, alias=excluded.alias, departments=excluded.departments,
                    position=excluded.position, refreshed_at=excluded.refreshed_at
            """, (message.account_id, message.sender_id, profile.name, profile.alias,
                  json.dumps(profile.departments, ensure_ascii=False), profile.position, now, now))
            self.db.execute("UPDATE inbox SET processed=1, reason=? WHERE seq=?", (reason, seq))
            self.db.execute("DELETE FROM inbox_images WHERE inbox_seq=?", (seq,))
            self._inbound_step(seq, "bind", "success")
            self._outbox(seq, "reply", response, reply_ref)

    def image_sources(self, seq: int) -> list[dict[str, str]]:
        row = self.db.execute("SELECT sources FROM inbox_images WHERE inbox_seq=?", (seq,)).fetchone()
        return json.loads(row["sources"]) if row and row["sources"] else []

    def image_files(self, seq: int) -> list[str]:
        row = self.db.execute("SELECT files FROM inbox_images WHERE inbox_seq=?", (seq,)).fetchone()
        return json.loads(row["files"]) if row and row["files"] else []

    def pending_inbox(self, account_id: str, *, control: bool | None = None):
        return self.db.execute("""
            SELECT * FROM inbox WHERE account_id=? AND processed=0
              AND (? IS NULL OR (reason IS 'task_control')=?) ORDER BY seq LIMIT 100
        """, (account_id, control, control)).fetchall()

    def intake_cancelled(self, seq: int) -> bool:
        return self.db.execute("SELECT reason IS 'cancelled' FROM inbox WHERE seq=?", (seq,)).fetchone()[0]

    def begin_review(self, inbox_seq: int | None, model: str, prompt_sha256: str, options: dict, *, payload: dict) -> int:
        with self.db:
            result = self.db.execute("""
                INSERT INTO review_calls(inbox_seq,model,prompt_sha256,request_options,started,outcome)
                VALUES (?,?,?,?,?,'started')
            """, (inbox_seq, model, prompt_sha256, json.dumps(options), time.time()))
            call_id = result.lastrowid
            self.db.execute("INSERT INTO review_payloads(review_id, request_json) VALUES (?,?)",
                            (call_id, json.dumps(payload, ensure_ascii=False)))
        return call_id

    def finish_review(self, call_id: int, outcome: str, reason_code: str, elapsed_ms: int,
                      http_status: int | None, finish_reason: str | None, usage: dict | None, response_json: str | None,
                      *, provider_response: dict | None):
        with self.db:
            self.db.execute("""
                UPDATE review_calls SET outcome=?, reason_code=?, elapsed_ms=?, http_status=?,
                    finish_reason=?, usage_json=?, response_json=? WHERE id=?
            """, (outcome, reason_code, elapsed_ms, http_status, finish_reason,
                   json.dumps(usage) if usage is not None else None, response_json, call_id))
            if provider_response is not None:
                self.db.execute("UPDATE review_payloads SET provider_response_json=? WHERE review_id=?",
                                (json.dumps(provider_response), call_id))

    def _outbox(self, seq: int, kind: str, text: str, reply_ref: str | None = None, task_id: str | None = None):
        self.db.execute("INSERT INTO outbox(inbox_seq,kind,task_id,text,reply_ref) VALUES (?,?,?,?,?)",
                        (seq, kind, task_id, text, reply_ref))

    def _reserve_task(self, seq: int, message: InboundMessage) -> str:
        task = self.db.execute("SELECT id FROM task_intake WHERE inbox_seq=?", (seq,)).fetchone()
        if task is not None:
            return task["id"]
        task_id = "t-" + uuid4().hex[:16]
        self.db.execute("INSERT INTO task_intake VALUES (?,?,?)", (seq, task_id, message.sender_id))
        mention = "群聊先 @我，" if message.chat_type == "group" else ""
        receipt = f"已收到 {task_id}。\n\n{mention}复制下面一条命令发送：\n\n/任务 {task_id}\n\n/取消 {task_id}"
        self._outbox(seq, "accepted", receipt, message.reply_ref)
        return task_id

    def reserve_task(self, seq: int, message: InboundMessage) -> None:
        with self.db:
            self._reserve_task(seq, message)

    def close_inbox(self, seq: int, reason: str, response: str | None = None, reply_ref: str | None = None,
                    task_id: str | None = None, *, failure: tuple[str, str, str] | None = None):
        with self.db:
            row = self.db.execute("UPDATE inbox SET processed=1, reason=? WHERE seq=? AND processed=0", (reason, seq))
            if not row.rowcount:
                return
            self.db.execute("DELETE FROM inbox_images WHERE inbox_seq=?", (seq,))
            if response:
                if self.db.execute("SELECT 1 FROM task_intake WHERE inbox_seq=?", (seq,)).fetchone():
                    reply_ref = None  # 接收回执已占用此回调，后续处理结果主动推送。
                self._outbox(seq, "reply", response, reply_ref, task_id)
            if failure:
                self._inbound_step(seq, *failure)

    def accept(self, seq: int, message: InboundMessage, decision: ResourceDecision, model: str, parent_id: str | None,
               write_paths: list[str], target_scope: dict, *, images: list[str] | None = None):
        chat_key = hashlib.sha256(json.dumps(message.chat, ensure_ascii=False).encode()).hexdigest()
        with self.db:
            row = self.db.execute("UPDATE inbox SET processed=1, reason='accepted' WHERE seq=? AND processed=0", (seq,))
            if not row.rowcount:
                return None
            task_id = self._reserve_task(seq, message)
            self.db.execute("""
                INSERT INTO chats VALUES (?,?,?,?,?,?) ON CONFLICT(account_id,chat_type,chat_id) DO NOTHING
            """, (*message.chat, chat_key, "ses" + uuid4().hex, uuid4().hex))
            chat = self.chat(message.chat)
            self.db.execute("""
                INSERT INTO tasks(seq,id,account_id,chat_type,chat_id,sender_id,decision,model,prompt_id,session_id,parent_id,request_text,target_scope,write_paths)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (seq, task_id, *message.chat, message.sender_id, decision.model_dump_json(), model,
                  "msg_" + uuid4().hex, chat["session_id"], parent_id, message.text,
                  json.dumps(target_scope, ensure_ascii=False), json.dumps(write_paths)))
            self.db.execute("DELETE FROM inbound_steps WHERE inbox_seq=? AND step='dispatch' AND status='running'", (seq,))
            if images:
                self.db.execute("""
                    INSERT INTO inbox_images(inbox_seq,files) VALUES (?,?)
                    ON CONFLICT(inbox_seq) DO UPDATE SET sources=NULL, files=excluded.files
                """, (seq, json.dumps(images)))
            self.db.execute("UPDATE outbox SET task_id=? WHERE inbox_seq=? AND kind='accepted'", (task_id, seq))
        return task_id

    def chat(self, key: tuple[str, str, str]):
        return self.db.execute("SELECT * FROM chats WHERE account_id=? AND chat_type=? AND chat_id=?", key).fetchone()

    def remember_chat_name(self, key: tuple[str, str, str], name: str) -> None:
        with self.db:
            self.db.execute("""
                INSERT INTO chat_names VALUES (?,?,?,?) ON CONFLICT(account_id,chat_type,chat_id)
                DO UPDATE SET name=excluded.name WHERE name<>excluded.name
            """, (*key, name))

    def group_chats(self, account_id: str) -> list[str]:
        return [row["chat_id"] for row in self.db.execute(
            "SELECT chat_id FROM chats WHERE account_id=? AND chat_type='group'", (account_id,)
        )]

    def chat_name(self, key: tuple[str, str, str]) -> str | None:
        row = self.db.execute("SELECT name FROM chat_names WHERE account_id=? AND chat_type=? AND chat_id=?", key).fetchone()
        return row["name"] if row else None

    def remember_workspace(self, session_id: str, directory: Path) -> None:
        with self.db:
            self.db.execute("""
                INSERT INTO session_workspaces VALUES (?,?)
                ON CONFLICT(session_id) DO UPDATE SET directory=excluded.directory WHERE directory<>excluded.directory
            """, (session_id, str(directory)))

    def task_for(self, message: InboundMessage, task_id: str, *, delegate: bool = False, by_message: bool = False):
        field = "i.message_id" if by_message else "t.id"
        return self.db.execute(f"""
            SELECT t.*,i.payload FROM tasks t JOIN inbox i USING(seq)
            WHERE t.account_id=? AND t.chat_type=? AND t.chat_id=? AND {field}=? AND (t.sender_id=? OR ?)
        """, (*message.chat, task_id, message.sender_id, delegate)).fetchone()

    def intake_for(self, message: InboundMessage, task_id: str, *, delegate: bool = False, by_message: bool = False):
        field = "i.message_id" if by_message else "p.id"
        return self.db.execute(f"""
            SELECT p.id,i.seq,i.processed,i.reason,s.step,o.status AS delivery
            FROM task_intake p JOIN inbox i ON i.seq=p.inbox_seq
            LEFT JOIN inbound_steps s ON s.inbox_seq=i.seq AND s.status='running'
            LEFT JOIN outbox o ON o.inbox_seq=i.seq AND o.kind='reply'
            WHERE i.account_id=? AND i.chat_type=? AND i.chat_id=? AND {field}=? AND (p.sender_id=? OR ?)
              AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.seq=i.seq)
        """, (*message.chat, task_id, message.sender_id, delegate)).fetchone()

    def runnable(self, account_id: str, task_id: str | None = None):
        return self.db.execute("""
            SELECT t.*,i.payload FROM tasks t JOIN inbox i USING(seq)
            WHERE t.account_id=? AND (? IS NULL OR t.id=?) AND t.state='queued' AND NOT EXISTS (
                SELECT 1 FROM tasks s WHERE s.session_id=t.session_id AND (
                    s.state IN ('running','cancelling','uncertain') OR (s.state='queued' AND s.seq<t.seq)
                )
            ) AND NOT EXISTS (
                SELECT 1 FROM tasks s, json_each(s.write_paths) a, json_each(t.write_paths) b
                WHERE s.state IN ('running','cancelling','uncertain') AND (
                    a.value=b.value OR substr(a.value,1,length(b.value)+1)=b.value||'/'
                    OR substr(b.value,1,length(a.value)+1)=a.value||'/'
                )
            ) ORDER BY t.seq
        """, (account_id, task_id, task_id)).fetchall()

    def recoverable(self, account_id: str):
        return self.db.execute("""
            SELECT t.*,i.payload FROM tasks t JOIN inbox i USING(seq)
            WHERE t.account_id=? AND t.state IN ('running','cancelling','uncertain') ORDER BY t.seq
        """, (account_id,)).fetchall()

    def prior_scope(self, task):
        return self.db.execute("""
            SELECT DISTINCT decision,target_scope FROM tasks WHERE session_id=? AND seq<? AND submitted=1
        """, (task["session_id"], task["seq"])).fetchall()

    def mark_submitted(self, task_id: str) -> bool:
        # Commit before the network call so crash recovery treats a lost receipt as a possible submit.
        with self.db:
            row = self.db.execute("UPDATE tasks SET submitted=1 WHERE id=? AND state='running'", (task_id,))
        return bool(row.rowcount)

    def state(self, task_id: str) -> str:
        return self.db.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()["state"]

    def cancelling_before_submit(self, task_id: str) -> bool:
        row = self.db.execute("SELECT state='cancelling' AND submitted=0 FROM tasks WHERE id=?", (task_id,)).fetchone()
        return bool(row[0])

    def change(self, task_id: str, before: str, after: str) -> bool:
        with self.db:
            result = self.db.execute("UPDATE tasks SET state=? WHERE id=? AND state=?", (after, task_id, before))
        return bool(result.rowcount)

    def _cancel_delivery(self, seq: int, kind: str) -> str:
        row = self.db.execute("""
            UPDATE outbox SET status=CASE status WHEN 'pending' THEN 'cancelled' ELSE 'stop_retry' END
            WHERE inbox_seq=? AND kind=? AND status IN ('pending','sending','stop_retry') RETURNING status
        """, (seq, kind)).fetchone()
        if row is None:
            return ""
        if row["status"] == "cancelled":
            return "待发送的通知已取消。"
        return "通知正在发送，已停止后续重试。"

    def cancel_intake(self, seq: int, message: InboundMessage, task) -> bool:
        with self.db:
            stopped = self.db.execute("""
                UPDATE inbox SET processed=1, reason='cancelled'
                WHERE seq=? AND processed=0 AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.seq=inbox.seq)
            """, (task["seq"],)).rowcount == 1
            if stopped:
                current = self.db.execute("""
                    SELECT s.step FROM inbox i LEFT JOIN inbound_steps s
                      ON s.inbox_seq=i.seq AND s.status='running' WHERE i.seq=?
                """, (task["seq"],)).fetchone()
                self.db.execute("DELETE FROM inbox_images WHERE inbox_seq=?", (task["seq"],))
                if current["step"]:
                    self._inbound_step(task["seq"], current["step"], "cancelled", "cancelled")
                self._cancel_delivery(task["seq"], "accepted")
                response = f"{task['id']} 已取消。"
            else:
                accepted = self.db.execute("SELECT * FROM tasks WHERE seq=?", (task["seq"],)).fetchone()
                if accepted is not None:
                    return self._cancel_task(seq, message, accepted)
                reason = self.db.execute("SELECT reason FROM inbox WHERE seq=?", (task["seq"],)).fetchone()["reason"]
                if reason == "cancelled":
                    response = f"{task['id']} 已取消。"
                else:
                    delivery = self._cancel_delivery(task["seq"], "reply")
                    response = f"{task['id']} 已结束。" + (delivery or "没有待发送的通知。")
            self.db.execute("UPDATE inbox SET processed=1, reason='cancel' WHERE seq=?", (seq,))
            self._outbox(seq, "reply", response, message.reply_ref)
        return stopped

    def cancel(self, seq: int, message: InboundMessage, task) -> bool:
        with self.db:
            return self._cancel_task(seq, message, task)

    def _cancel_task(self, seq: int, message: InboundMessage, task) -> bool:
        state, submitted = self.db.execute("SELECT state,submitted FROM tasks WHERE id=?", (task["id"],)).fetchone()
        if state == "queued":
            self.db.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (task["id"],))
            self.db.execute("DELETE FROM inbox_images WHERE inbox_seq=?", (task["seq"],))
            self._cancel_delivery(task["seq"], "accepted")
            response = f"{task['id']} 已取消。"
        elif state in {"running", "uncertain"}:
            self.db.execute("UPDATE tasks SET state='cancelling' WHERE id=?", (task["id"],))
            response = f"已请求取消 {task['id']}，正在等待执行停止。\n\n/任务 {task['id']}"
        else:
            response = f"{task['id']} {TASK_STATES[state]}。"
            if state != "cancelling":
                response += self._cancel_delivery(task["seq"], "final")
        self.db.execute("UPDATE inbox SET processed=1, reason='cancel' WHERE seq=?", (seq,))
        self._outbox(seq, "reply", response, message.reply_ref)
        return state == "running" and not submitted

    def finish(self, task, state: str, status_text: str, *, result: str | None = None, detail: str | None = None,
               notify: bool = True, dispatch_rejection: str | None = None):
        with self.db:
            self.db.execute("UPDATE tasks SET state=?, result=?, detail=? WHERE id=?", (state, result, detail, task["id"]))
            if dispatch_rejection:
                status = "cancelled" if state == "cancelled" else "rejected"
                self._inbound_step(task["seq"], "dispatch", status, dispatch_rejection)
            if state == "succeeded" and not notify:
                self._inbound_step(task["seq"], "reply", "rejected", "access_denied")
            if state in {"succeeded", "failed", "cancelled"}:
                self.db.execute("DELETE FROM inbox_images WHERE inbox_seq=?", (task["seq"],))
            if notify:
                exists = self.db.execute("SELECT 1 FROM outbox WHERE inbox_seq=? AND kind='final'", (task["seq"],)).fetchone()
                if not exists:
                    self._outbox(task["seq"], "final", status_text, task_id=task["id"])

    def next_delivery(self, account_id: str):
        return self.db.execute("""
            SELECT o.*,i.account_id,i.chat_type,i.chat_id,i.payload,i.received FROM outbox o
            JOIN inbox i ON i.seq=o.inbox_seq
            WHERE i.account_id=? AND o.status='pending' AND o.due<=?
              AND NOT EXISTS (SELECT 1 FROM outbox p WHERE p.inbox_seq=o.inbox_seq
                 AND p.seq<o.seq AND p.status IN ('pending','sending','stop_retry'))
            ORDER BY o.seq LIMIT 1
        """, (account_id, time.time())).fetchone()

    def delivery(self, seq: int, status: str, *, delay: float = 0, drop_reply_ref: bool = False,
                 detail: str | None = None) -> str:
        with self.db:
            row = self.db.execute("""
                UPDATE outbox SET status=CASE WHEN status='stop_retry' AND ?='pending' THEN 'cancelled' ELSE ? END,
                    due=?, attempts=attempts+?,
                    reply_ref=CASE WHEN ? THEN NULL ELSE reply_ref END WHERE seq=?
                RETURNING status
            """, (status, status, time.time() + delay, int(status == "sending"), drop_reply_ref, seq)).fetchone()
            if detail:
                self.db.execute("INSERT OR REPLACE INTO delivery_diagnostics VALUES (?,?)", (seq, detail))
            else:
                self.db.execute("DELETE FROM delivery_diagnostics WHERE outbox_seq=?", (seq,))
        return row["status"]

    def delivery_status(self, task_id: str) -> str | None:
        row = self.db.execute("SELECT status FROM outbox WHERE task_id=? AND kind='final'", (task_id,)).fetchone()
        return row["status"] if row else None
