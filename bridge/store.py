import hashlib
import json
import logging
import math
import sqlite3
import time
from collections.abc import Iterable, Iterator
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from . import attachments
from .attachments import AttachmentRejected
from .domain import TASK_STATES, Account, InboundMessage, RoleBinding
from .identity import ImProfile
from .policy import ResourceDecision, current_access
from .schedule import (
    current_decision, dispatch_scope_current, first_conflict, parallel_paths as resource_parallel_paths,
    stored_message,
)

log = logging.getLogger(__name__)
ACTIVE_TASKS = "state IN ('running','cancelling','uncertain')"

SCHEMA = f"""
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
    outcome TEXT NOT NULL CHECK(outcome IN ('started', 'allow', 'block', 'error')),
    reviewer_code TEXT, reviewer_name TEXT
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
    parallel_paths TEXT,
    state TEXT NOT NULL DEFAULT 'queued', submitted INTEGER NOT NULL DEFAULT 0,
    result TEXT, detail TEXT, FOREIGN KEY(account_id, chat_type, chat_id)
        REFERENCES chats(account_id, chat_type, chat_id)
);
CREATE INDEX IF NOT EXISTS tasks_chat ON tasks(account_id, chat_type, chat_id, state, seq);
CREATE INDEX IF NOT EXISTS tasks_session ON tasks(session_id, seq);
CREATE INDEX IF NOT EXISTS tasks_active ON tasks(account_id, seq) WHERE {ACTIVE_TASKS};
CREATE INDEX IF NOT EXISTS tasks_queued ON tasks(account_id, session_id, seq) WHERE state='queued';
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
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    name TEXT NOT NULL, path TEXT NOT NULL, registered_at REAL NOT NULL,
    mime TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN
        ('pending','uploading','sending','sent','failed','unconfirmed','cancelled')), detail TEXT,
    media TEXT NOT NULL CHECK(media IN ('image','file')), size INTEGER NOT NULL,
    sha256 TEXT NOT NULL, origin TEXT NOT NULL, origin_dev INTEGER NOT NULL, origin_ino INTEGER NOT NULL,
    origin_mtime_ns INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
    sent_at REAL, updated_at REAL NOT NULL, stop INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS attachments_version ON attachments(task_id, path, sha256);
CREATE INDEX IF NOT EXISTS attachments_task ON attachments(task_id, registered_at, id);
CREATE INDEX IF NOT EXISTS attachments_due ON attachments(status, due);
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, task_type TEXT NOT NULL,
    started_at REAL NOT NULL, finished_at REAL, detail_json TEXT,
    status TEXT NOT NULL CHECK(status IN ('running','completed','error'))
);
CREATE INDEX IF NOT EXISTS scheduled_tasks_started ON scheduled_tasks(started_at DESC, id DESC);
"""

# 定时任务执行记录（scheduled_tasks，每次执行一行）：详情 JSON 的上限。逐项列表由任务自己限量，这里再兜底。
SCHEDULED_DETAIL_MAX_BYTES = 16 * 1024
SCHEDULED_TEXT_MAX = 500
# 上次运行遗留的执行中记录：进程已不在执行它，结果无从得知。
SCHEDULED_INTERRUPTED = "服务重启时这项任务仍记为执行中，实际结果无法确认"


def _bounded(value):
    """详情里的长字符串截断、非有限浮点转成文字；其余结构原样递归。"""
    if isinstance(value, str):
        return value if len(value) <= SCHEDULED_TEXT_MAX else value[:SCHEDULED_TEXT_MAX] + "…"
    if isinstance(value, dict):
        return {str(key): _bounded(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bounded(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def scheduled_detail(value) -> str | None:
    """定时任务详情 -> 稳定的 JSON 文本：键排序、紧凑、长字符串截断。

    超过字节上限时整体换成一段说明而不是截半截 JSON；无法序列化的值只留类型名，不写 repr（可能带路径）。
    """
    if value is None:
        return None
    text = json.dumps(_bounded(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=lambda item: type(item).__name__)
    if len(text.encode()) > SCHEDULED_DETAIL_MAX_BYTES:
        text = json.dumps({"truncated": True, "reason": "详情超过记录上限，未保存", "bytes": len(text.encode())},
                          ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text


def role_binding(grant_json: str) -> RoleBinding:
    """Decode a stored session binding; rows without a usable role deny the session."""
    try:
        data = json.loads(grant_json)
        if isinstance(data, dict) and "role" in data:
            return RoleBinding.model_validate(data)
    except ValueError:  # Invalid JSON and pydantic errors both mean the row cannot grant anything.
        pass
    return RoleBinding(role=None)


def queue_blockers(connection: sqlite3.Connection, task_id: str) -> list[dict]:
    """Report the same session and path reservations used by the scheduler.

    Read-only admin connections can inspect an old database before worker migration.
    """
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    candidate = cursor.execute("SELECT * FROM tasks WHERE id=? AND state='queued'", (task_id,)).fetchone()
    if candidate is None:
        return []
    legacy = "parallel_paths" not in candidate.keys()
    preceding = _earlier_queued(cursor, candidate).fetchall()
    active = _active_reservations(cursor, legacy=legacy)
    return list(_blocking_entries(candidate, sorted(preceding + active, key=lambda row: row["seq"])))


def _earlier_queued(cursor: sqlite3.Cursor, candidate: sqlite3.Row) -> sqlite3.Cursor:
    return cursor.execute("""
        SELECT id,seq,session_id,state FROM tasks
        WHERE account_id=? AND session_id=? AND state='queued' AND seq<?
    """, (candidate["account_id"], candidate["session_id"], candidate["seq"]))


def _active_reservations(cursor: sqlite3.Cursor, *, legacy: bool = False) -> list[sqlite3.Row]:
    parallel_column = "NULL AS parallel_paths" if legacy else "parallel_paths"
    return cursor.execute(f"""
        SELECT id,seq,session_id,state,write_paths,{parallel_column} FROM tasks WHERE {ACTIVE_TASKS}
    """).fetchall()


def _blocking_entries(candidate: sqlite3.Row, others: Iterable[sqlite3.Row]) -> Iterator[dict]:
    candidate_paths = json.loads(candidate["write_paths"])
    parallel = candidate["parallel_paths"] if "parallel_paths" in candidate.keys() else None
    candidate_parallel = json.loads(parallel) if parallel is not None else None
    for other in others:
        entry = {"task_id": other["id"], "state": other["state"]}
        if other["session_id"] == candidate["session_id"]:
            yield {"kind": "session", **entry, "path": None, "blocking_path": None}
        elif candidate_paths:
            parallel = other["parallel_paths"]
            other_parallel = json.loads(parallel) if parallel is not None else None
            conflict = first_conflict(candidate_paths, candidate_parallel, json.loads(other["write_paths"]), other_parallel)
            if conflict:
                yield {"kind": "path", **entry, "path": conflict[0], "blocking_path": conflict[1]}


# /任务、/结果 回复里附件各状态的名称； uploading 与 pending 同为待投递。
ATTACHMENT_SUMMARY = {"sent": "已投递", "pending": "待投递", "uploading": "待投递", "sending": "发送中",
                      "cancelled": "已取消", "failed": "发送失败", "unconfirmed": "发送未确认"}
# attachments.status='cancelled' 时写入的 detail 常量。入站投影按“用户请求取消”区分真实的取消：
# cancel、cancel_won 以及 unsent 模板是 /取消 的结果，其余三种是任务自身没有成功送达结果。
ATTACHMENT_DETAIL = {
    "cancel": "结果通知已取消，附件未投递",            # 任务已结束时 /取消：尚未开始的附件停下
    "cancel_won": "任务执行先于取消结束，附件未投递，已取消",  # 执行中 /取消，但执行先于中断成功结束
    "unsent": "已请求取消，{reason}，已取消",          # 发送中 /取消，最终帧明确没有发出
    "task_cancelled": "任务已取消，附件未投递",
    "task_failed": "任务执行失败，附件未投递",
    "not_notified": "任务结果未通知，附件未投递",
}


# 控制命令（/任务、/结果、/取消）执行完成的入站节点结果；解析节点 command_parse 见 command_executing。
COMMAND_EXECUTED = ("command_execute", "success", None)


def attachment_stop_text(stopped: int, sending: int) -> str:
    """/取消 回复里关于附件的一句：确定停下的件数与仍在发送、保留实际结果的件数分开说明。"""
    parts = []
    if stopped:
        parts.append(f"已停止发送剩余 {stopped} 个附件")
    if sending:
        parts.append(f"{sending} 个附件正在发送，保留实际结果")
    return "，".join(parts) + "。" if parts else ""


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        # 附件表的取消标记：早期建表没有这一列，重复启动时补上。
        if "stop" not in {row[1] for row in self.db.execute("PRAGMA table_info(attachments)")}:
            with self.db:
                self.db.execute("ALTER TABLE attachments ADD COLUMN stop INTEGER NOT NULL DEFAULT 0")
        if "parallel_paths" not in {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}:
            with self.db:
                self.db.execute("ALTER TABLE tasks ADD COLUMN parallel_paths TEXT")
        # 审核记录的审核器 code/name：早期建表没有这两列，重复启动时补上；已有记录保持为空。
        for name in ("reviewer_code", "reviewer_name"):
            if name not in {row[1] for row in self.db.execute("PRAGMA table_info(review_calls)")}:
                with self.db:
                    self.db.execute(f"ALTER TABLE review_calls ADD COLUMN {name} TEXT")
        # 挂上配置仓储（Repository.attach）后配置存关系表、权限每次从状态库读取；未挂时沿用账号自带的 access。
        self.repository = None

    def close(self):
        self.db.close()

    def register(self, accounts: list[Account], *, recover: bool = True):
        with self.db:
            if self.repository is None:
                # 账号来自配置文件时在这里登记；状态库管理配置时账号行由配置接口维护，不再插入。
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
                # 重启前留在传输中的附件：上传中断可以重试，最终帧可能已交给平台的不重发。
                now = time.time()
                self.db.execute("""
                    UPDATE attachments SET status='pending', detail='服务重启时上传中断，等待重试', updated_at=?
                    WHERE status='uploading'
                """, (now,))
                self.db.execute("""
                    UPDATE attachments SET status='unconfirmed',
                        detail='服务重启时发送中断，实际送达状态不明，未重发', updated_at=?
                    WHERE status='sending'
                """, (now,))
                self._recover_scheduled_tasks(now)
        if recover:
            self._refresh_queued_schedule(accounts)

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
        if not message.task_command:
            payload.pop("task_command")  # Keep the existing payload format for ordinary messages.
        if rejection:
            # Rejected callbacks are records only: no text, quotes, reply token or media credentials.
            payload = {"message_type": message.message_type}
            if message.task_command and not message.callback_rejection:
                payload["task_command"] = True  # 准入拒绝只保留命令分类，不留正文。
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

    def command_executing(self, seq: int) -> None:
        """控制命令的格式与参数校验通过、开始执行：解析结果与执行中标记在同一事务写入。

        只对尚未处理的入站生效，已完成的记录不会被再次改写成执行中。执行期间抛出的异常由 fail_inbound
        记在正在执行的 command_execute 上；结束时各处理路径在关闭入站的同一事务把 command_execute 改成
        最终结果（COMMAND_EXECUTED 或拒绝）。
        """
        with self.db:
            if not self.db.execute("SELECT 1 FROM inbox WHERE seq=? AND processed=0", (seq,)).fetchone():
                return
            self._inbound_step(seq, "command_parse", "success")
            self._inbound_step(seq, "command_execute", "running")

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

    def begin_review(self, inbox_seq: int | None, model: str, prompt_sha256: str, options: dict, *, payload: dict,
                     reviewer_code: str | None = None, reviewer_name: str | None = None) -> int:
        """开始一次审核并固定这次使用的审核器；之后改名或把会话改绑到别的审核器都不改这条记录。"""
        with self.db:
            result = self.db.execute("""
                INSERT INTO review_calls(inbox_seq,model,prompt_sha256,request_options,started,outcome,
                                         reviewer_code,reviewer_name)
                VALUES (?,?,?,?,?,'started',?,?)
            """, (inbox_seq, model, prompt_sha256, json.dumps(options), time.time(), reviewer_code, reviewer_name))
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
                    task_id: str | None = None, *, failure: tuple[str, str, str] | None = None,
                    steps: Iterable[tuple[str, str, str | None]] = ()):
        """steps 是随入站关闭在同一事务写入的节点结果（如命令执行成功），与 failure 的三元组同形。"""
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
            for step in steps:
                self._inbound_step(seq, *step)

    def register_chat(self, key: tuple[str, str, str]):
        """会话行：已登记时沿用原 chat_key、session_id 与 owner，未登记时生成并写入；调用方负责事务。

        chat_key、session_id 与 owner 的生成规则只在这里：受理任务（accept）与首条消息之前的角色指定
        （Repository.set_chat_role）共用，同一个平台会话前后拿到的是同一行、同一个 session_id。
        """
        chat_key = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
        self.db.execute("INSERT INTO chats VALUES (?,?,?,?,?,?) ON CONFLICT(account_id,chat_type,chat_id) DO NOTHING",
                        (*key, chat_key, "ses" + uuid4().hex, uuid4().hex))
        return self.chat(key)

    def accept(self, seq: int, message: InboundMessage, decision: ResourceDecision, model: str, parent_id: str | None,
               write_paths: list[str], target_scope: dict, *, images: list[str] | None = None,
               parallel_paths: list[str] | None = None):
        with self.db:
            row = self.db.execute("UPDATE inbox SET processed=1, reason='accepted' WHERE seq=? AND processed=0", (seq,))
            if not row.rowcount:
                return None
            task_id = self._reserve_task(seq, message)
            chat = self.register_chat(message.chat)
            self.db.execute("""
                INSERT INTO tasks(seq,id,account_id,chat_type,chat_id,sender_id,decision,model,prompt_id,session_id,parent_id,request_text,target_scope,write_paths,parallel_paths)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (seq, task_id, *message.chat, message.sender_id, decision.model_dump_json(), model,
                  "msg_" + uuid4().hex, chat["session_id"], parent_id, message.text,
                  json.dumps(target_scope, ensure_ascii=False), json.dumps(write_paths),
                  json.dumps(parallel_paths, ensure_ascii=False) if parallel_paths is not None else None))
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

    def workspace_directory(self, session_id: str) -> Path | None:
        """会话首次执行时记下的工作目录；没有记录或记录不是绝对路径时返回 None。"""
        row = self.db.execute("SELECT directory FROM session_workspaces WHERE session_id=?", (session_id,)).fetchone()
        if row is None or not isinstance(row["directory"], str):
            return None
        path = Path(row["directory"])
        return path if path.is_absolute() else None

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

    def _refresh_queued_schedule(self, accounts: list[Account]) -> None:
        # Running tasks without a submit have already been moved back to queued.
        by_id = {account.id: account for account in accounts}
        tasks = self.db.execute("""
            SELECT t.*,i.payload FROM tasks t JOIN inbox i USING(seq)
            WHERE t.state='queued' ORDER BY t.seq
        """).fetchall()
        with self.db:
            for task in tasks:
                account = by_id.get(task["account_id"])
                if account is None:
                    continue
                message = stored_message(task)
                # 权限取自同一份快照（状态库管理配置时账号自带的 access 是空的）；历史快照里的
                # skill-<Skill ID> 先对应到现行目录里的资源，再按同一判定重算预约。
                access = None if message is None else current_access(account, message, self)
                decision = None if access is None else current_decision(account, message, task, self, access=access)
                if message is None:
                    reason = "invalid_payload"
                elif decision is None:
                    reason = "invalid_decision"
                elif not dispatch_scope_current(account, message, task, decision, self, access=access):
                    reason = "scope_changed_or_invalid"
                else:
                    paths = resource_parallel_paths(account, decision, access=access)
                    self.db.execute("UPDATE tasks SET parallel_paths=? WHERE id=? AND state='queued'",
                                    (json.dumps(paths, ensure_ascii=False), task["id"]))
                    continue
                log.warning("跳过队列预约重算，保留原预约 task=%s reason=%s", task["id"], reason)

    def runnable(self, account_id: str, task_id: str | None = None):
        cursor = self.db.cursor()
        id_filter = "AND t.id=?" if task_id is not None else ""
        args = (account_id, task_id) if task_id is not None else (account_id,)
        candidates = cursor.execute(f"""
            SELECT t.*,i.payload FROM tasks t JOIN inbox i USING(seq)
            WHERE t.account_id=? AND t.state='queued' {id_filter} AND NOT EXISTS (
                SELECT 1 FROM tasks s WHERE s.account_id=t.account_id AND s.session_id=t.session_id
                AND s.state='queued' AND s.seq<t.seq
            ) ORDER BY t.seq
        """, args).fetchall()
        if not candidates:
            return []
        active = _active_reservations(cursor)
        return [task for task in candidates if next(_blocking_entries(task, active), None) is None]

    def recoverable(self, account_id: str):
        return self.db.execute(f"""
            SELECT t.*,i.payload FROM tasks t JOIN inbox i USING(seq)
            WHERE t.account_id=? AND {ACTIVE_TASKS} ORDER BY t.seq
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
            self._inbound_step(seq, *COMMAND_EXECUTED)
            self._outbox(seq, "reply", response, message.reply_ref)
        return stopped

    def cancel(self, seq: int, message: InboundMessage, task) -> bool:
        with self.db:
            return self._cancel_task(seq, message, task)

    def _cancel_attachments(self, task_id: str, detail: str) -> tuple[int, int]:
        """任务已不再需要结果通知：尚未交给平台的附件不再发送。返回 (本次改为已取消的件数, 仍在发送的件数)。

        正在上传的那一件直接记为已取消；已进入发送的那一件不能撤回，只打上取消标记，最终帧确定没有
        发出时按已取消收尾而不是重试。
        """
        now = time.time()
        cancelled = self.db.execute("""
            UPDATE attachments SET status='cancelled', detail=?, updated_at=?, stop=0
            WHERE task_id=? AND status IN ('pending','uploading')
        """, (detail, now, task_id)).rowcount
        sending = self.db.execute("UPDATE attachments SET stop=1, updated_at=? WHERE task_id=? AND status='sending'",
                                  (now, task_id)).rowcount
        return cancelled, sending

    def attachment_summary(self, task_id: str) -> str:
        """/任务、/结果 回复里在册附件的简短统计：按状态分组，只列非零的组；没有附件时返回空串。"""
        counts = {label: 0 for label in ATTACHMENT_SUMMARY.values()}
        for row in self.db.execute("SELECT status, COUNT(*) AS total FROM attachments WHERE task_id=? GROUP BY status",
                                   (task_id,)):
            counts[ATTACHMENT_SUMMARY.get(row["status"], row["status"])] = (
                counts.get(ATTACHMENT_SUMMARY.get(row["status"], row["status"]), 0) + row["total"])
        parts = [f"{label} {count}" for label, count in counts.items() if count]
        return f"附件 {sum(counts.values())} 件：" + "，".join(parts) + "。" if parts else ""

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
                stopped, sending = self._cancel_attachments(task["id"], ATTACHMENT_DETAIL["cancel"])
                response += attachment_stop_text(stopped, sending)
        self.db.execute("UPDATE inbox SET processed=1, reason='cancel' WHERE seq=?", (seq,))
        self._inbound_step(seq, *COMMAND_EXECUTED)
        self._outbox(seq, "reply", response, message.reply_ref)
        return state == "running" and not submitted

    def finish(self, task, state: str, status_text: str, *, result: str | None = None, detail: str | None = None,
               notify: bool = True, dispatch_rejection: str | None = None):
        with self.db:
            before = self.db.execute("SELECT state FROM tasks WHERE id=?", (task["id"],)).fetchone()["state"]
            self.db.execute("UPDATE tasks SET state=?, result=?, detail=? WHERE id=?", (state, result, detail, task["id"]))
            if dispatch_rejection:
                status = "cancelled" if state == "cancelled" else "rejected"
                self._inbound_step(task["seq"], "dispatch", status, dispatch_rejection)
            if state == "succeeded" and not notify:
                self._inbound_step(task["seq"], "reply", "rejected", "access_denied")
            if state in {"succeeded", "failed", "cancelled"}:
                self.db.execute("DELETE FROM inbox_images WHERE inbox_seq=?", (task["seq"],))
            # 附件只在任务成功、结果会通知且没有人请求取消时等待投递；其余情形在同一个事务里标记为不再发送。
            # 执行先于中断结束时任务仍记成功并回传文本，但已请求取消的附件不会因此恢复。
            if state == "succeeded" and not notify:
                self._cancel_attachments(task["id"], ATTACHMENT_DETAIL["not_notified"])
            elif state == "succeeded" and before == "cancelling":
                self._cancel_attachments(task["id"], ATTACHMENT_DETAIL["cancel_won"])
            elif state in {"failed", "cancelled"}:
                self._cancel_attachments(task["id"], ATTACHMENT_DETAIL["task_cancelled" if state == "cancelled"
                                                                     else "task_failed"])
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

    # ------------------------------------------------------------------ 附件 ----
    def register_attachment(self, task_id: str, columns: dict) -> tuple[str, bool]:
        """登记与任务完成、取消在同一写边界：只有仍在执行且已提交给 OpenCode 的任务能登记。

        已提交以 mark_submitted 为准：OpenCode 不等客户端回执就开始执行，此后任务尚未结束时登记都有效。
        同一任务、同一路径、同一内容重复登记是幂等的：返回 (已有附件 ID, False)，登记时间不刷新。
        同一路径已是另一内容时拒绝，避免向用户发送同名的新旧两个版本。不满足时抛 AttachmentRejected。
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.db.execute("SELECT state, submitted FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task is None or task["state"] != "running" or not task["submitted"]:
                raise AttachmentRejected("任务已结束、正在取消或尚未开始执行，不能登记附件")
            existing = self.db.execute("SELECT id, size, sha256 FROM attachments WHERE task_id=? AND path=?",
                                       (task_id, columns["path"])).fetchone()
            if existing is not None:
                if (existing["sha256"], existing["size"]) == (columns["sha256"], columns["size"]):
                    return existing["id"], False
                raise AttachmentRejected(f"{columns['name']} 此前已登记了另一个版本（{existing['id']}）。"
                                         "同一任务内每个路径只登记一个版本；要发送修改后的内容，请另存为其他文件名再登记。")
            count = self.db.execute("SELECT COUNT(*) FROM attachments WHERE task_id=?", (task_id,)).fetchone()[0]
            if count >= attachments.MAX_PER_TASK:
                raise AttachmentRejected(f"每个任务最多登记 {attachments.MAX_PER_TASK} 个附件")
            self.db.execute("""
                INSERT INTO attachments(id,task_id,name,path,registered_at,mime,media,size,sha256,origin,
                    origin_dev,origin_ino,origin_mtime_ns,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (columns["id"], task_id, columns["name"], columns["path"], time.time(), columns["mime"],
                  columns["media"], columns["size"], columns["sha256"], columns["origin"], columns["origin_dev"],
                  columns["origin_ino"], columns["origin_mtime_ns"], time.time()))
            return columns["id"], True

    def next_attachment(self, account_id: str, now: float | None = None):
        """下一件可以投递的附件：任务已成功，最终文本已发出、被拒绝或未确认，这一件待投递且已到重试时间。"""
        return self.db.execute("""
            SELECT x.*, i.account_id, i.chat_type, i.chat_id, i.payload, o.status AS final_status
            FROM attachments x
            JOIN tasks t ON t.id = x.task_id
            JOIN inbox i ON i.seq = t.seq
            JOIN outbox o ON o.inbox_seq = t.seq AND o.kind = 'final'
            WHERE i.account_id=? AND x.status='pending' AND x.due<=? AND t.state='succeeded'
              AND o.status IN ('sent','failed','unconfirmed')
            ORDER BY x.registered_at, x.id LIMIT 1
        """, (account_id, time.time() if now is None else now)).fetchone()

    def attachment_enter(self, attachment_id: str, status: str, *, expected: str) -> bool:
        """附件状态的条件迁移，只在当前状态等于 expected 时生效；开始一次尝试时计入 attempts 并清掉取消标记。"""
        with self.db:
            row = self.db.execute("""
                UPDATE attachments SET status=?, updated_at=?,
                    attempts=attempts+?, stop=CASE WHEN ?='uploading' THEN 0 ELSE stop END
                WHERE id=? AND status=?
            """, (status, time.time(), int(status == "uploading"), status, attachment_id, expected))
        return bool(row.rowcount)

    def attachment_result(self, attachment_id: str, status: str, *, detail: str | None = None, delay: float = 0,
                          expected: str | None = None) -> bool:
        """记录这一件附件本次尝试的实际结果并清掉取消标记。

        给出 expected 时只在状态仍是 expected 时生效：尝试期间被取消的附件不会被改回待投递或错误。
        """
        with self.db:
            row = self.db.execute(f"""
                UPDATE attachments SET status=?, detail=?, due=?, sent_at=?, updated_at=?, stop=0
                WHERE id=?{' AND status=?' if expected else ''}
            """, (status, detail, time.time() + delay, time.time() if status == "sent" else None,
                  time.time(), attachment_id, *([expected] if expected else [])))
        return bool(row.rowcount)

    def attachment_unsent(self, attachment_id: str, *, detail: str, delay: float = 0,
                          exhausted: str | None = None) -> str:
        """最终帧确定没有发出，只对仍在发送中的那一行生效，返回写入的状态。

        发送期间被请求取消的记为已取消，detail 带“已取消”，供入站投影识别真实的取消；
        否则回到待投递并在 delay 秒后重试，重试次数用尽时按 exhausted 记为错误。
        """
        now = time.time()
        with self.db:
            row = self.db.execute("""
                UPDATE attachments SET status='cancelled', detail=?, updated_at=?, stop=0
                WHERE id=? AND status='sending' AND stop=1 RETURNING status
            """, (ATTACHMENT_DETAIL["unsent"].format(reason=detail), now, attachment_id)).fetchone()
            if row is None:
                row = self.db.execute("""
                    UPDATE attachments SET status=?, detail=?, due=?, updated_at=?, stop=0
                    WHERE id=? AND status='sending' RETURNING status
                """, ("failed" if exhausted else "pending", exhausted or detail, now + delay, now,
                      attachment_id)).fetchone()
        return row["status"] if row else ""

    def expired_attachments(self, before: float):
        """登记时间不晚于 before 的附件，即登记已满保留时长；不含仍在传输中的。按登记先后。"""
        return self.db.execute("""
            SELECT * FROM attachments WHERE registered_at<=? AND status NOT IN ('uploading','sending')
            ORDER BY registered_at, id
        """, (before,)).fetchall()

    def attachment_ids(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT id FROM attachments")}

    def attachment_note(self, attachment_id: str, detail: str) -> None:
        with self.db:
            self.db.execute("UPDATE attachments SET detail=?, updated_at=? WHERE id=?",
                            (detail[:500], time.time(), attachment_id))

    def delete_attachment(self, attachment_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM attachments WHERE id=?", (attachment_id,))

    # -------------------------------------------------------------- 定时任务 ----
    def scheduled_task_last_started(self, task_type: str) -> float | None:
        """该类型最近一次实际执行的开始时间；所有历史状态都是真实尝试，没有历史返回 None。"""
        row = self.db.execute(
            "SELECT MAX(started_at) FROM scheduled_tasks WHERE task_type=?", (task_type,)
        ).fetchone()
        return row[0] if row else None

    def scheduled_task_start(self, task_type: str) -> str:
        """定时任务开始执行：先记 running，结束后由 scheduled_task_finish 写最终状态和详情。"""
        task_id = "st-" + uuid4().hex[:16]
        with self.db:
            self.db.execute("""
                INSERT INTO scheduled_tasks(task_id,task_type,started_at,status) VALUES (?,?,?,'running')
            """, (task_id, task_type, time.time()))
        return task_id

    def scheduled_task_finish(self, task_id: str, status: str, detail=None) -> bool:
        """任务结束：写结束时间、最终状态和详情。只更新仍为 running 的那一条，重复收尾不覆盖已有结果。"""
        if status not in ("completed", "error"):
            raise ValueError("定时任务结束状态必须是 completed 或 error")
        with self.db:
            result = self.db.execute("""
                UPDATE scheduled_tasks SET finished_at=?, status=?, detail_json=?
                WHERE task_id=? AND status='running'
            """, (time.time(), status, scheduled_detail(detail), task_id))
        return bool(result.rowcount)

    def _recover_scheduled_tasks(self, now: float) -> None:
        """上次运行没收尾的定时任务记为错误：进程已不在执行它，结果无法确认，不能一直显示执行中。"""
        rows = self.db.execute("SELECT task_id, detail_json FROM scheduled_tasks WHERE status='running'").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail_json"]) if row["detail_json"] else {}
            except ValueError:
                detail = {}
            detail = dict(detail) if isinstance(detail, dict) else {}
            detail["error"] = SCHEDULED_INTERRUPTED
            detail["interrupted"] = True
            self.db.execute("""
                UPDATE scheduled_tasks SET finished_at=?, status='error', detail_json=? WHERE task_id=?
            """, (now, scheduled_detail(detail), row["task_id"]))
