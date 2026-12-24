"""Read-only projections of bridge records for the local admin."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path

from . import admin_attachments, admin_queue
from .inbound_records import INBOUND_SELECT, InboundFlow
from .service import session_workspace

REVIEW_FIELDS = ("id", "started", "channel", "account_id", "reviewer_code", "reviewer_name", "outcome",
                 "elapsed_ms", "inbox_seq", "reason_code")
# 模型接入属于技术详情，只在单条记录里给出；列表按审核器展示。
SESSION_FIELDS = ("session_id", "channel", "account_id", "chat_type", "chat_id",
                  "task_count", "last_activity")
REVIEW_OUTCOMES = ("allow", "block", "error")
TREND_DAYS = 7
RECENT_ERRORS = 10
MAX_PAGE_SIZE = 100
# 定时任务执行记录的列表字段；详情（detail_json 解码后的 detail）只在单条接口里给出。
SCHEDULED_TASK_FIELDS = ("id", "task_id", "task_type", "started_at", "finished_at", "status")

REVIEW_FROM = """
    FROM review_calls r
    LEFT JOIN inbox i ON i.seq = r.inbox_seq
    LEFT JOIN accounts a ON a.id = i.account_id
"""
SESSION_SELECT = """
    SELECT c.session_id, a.channel AS channel, c.account_id AS account_id,
           c.chat_type AS chat_type, c.chat_id AS chat_id, c.chat_key,
           COUNT(t.id) AS task_count, MAX(i.received) AS last_activity
    FROM chats c
    LEFT JOIN accounts a ON a.id = c.account_id
    LEFT JOIN tasks t ON t.session_id = c.session_id
    LEFT JOIN inbox i ON i.seq = t.seq
"""
SESSION_GROUP = " GROUP BY c.session_id, a.channel, c.account_id, c.chat_type, c.chat_id, c.chat_key"
SESSION_ORDER = " ORDER BY last_activity DESC, c.session_id DESC"
CHAT_COUNT = """
    SELECT COUNT(*) FROM chats c
    LEFT JOIN accounts a ON a.id = c.account_id
"""
TASK_SELECT = """
    SELECT t.id, t.seq, i.received AS received, t.state, t.model, t.request_text,
           t.result, t.detail
    FROM tasks t
    LEFT JOIN inbox i ON i.seq = t.seq
"""
IM_USER_FIELDS = ("channel", "account_id", "sender_id", "name", "alias", "departments",
                  "position", "verified_at", "refreshed_at")
IM_USER_SELECT = """
    SELECT a.channel AS channel, u.account_id AS account_id, u.sender_id AS sender_id,
           u.name AS name, u.alias AS alias, u.departments AS departments,
           u.position AS position, u.verified_at AS verified_at, u.refreshed_at AS refreshed_at
    FROM im_users u
    LEFT JOIN accounts a ON a.id = u.account_id
"""
IM_USER_FROM = """
    FROM im_users u
    LEFT JOIN accounts a ON a.id = u.account_id
"""
IM_USER_ORDER = " ORDER BY u.account_id, u.sender_id"
# Substring search over name, alias, sender ID and the decoded department names, so the
# match does not depend on how the JSON text was escaped. Invalid JSON reads as no departments.
IM_USER_SEARCH = r"""(
    u.name LIKE ? ESCAPE '\' OR u.alias LIKE ? ESCAPE '\' OR u.sender_id LIKE ? ESCAPE '\'
    OR EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(u.departments)
                                           THEN u.departments ELSE '[]' END) d
               WHERE d.value LIKE ? ESCAPE '\')
)"""


def _page(items, total, page, page_size):
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _bounds(page, page_size):
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), MAX_PAGE_SIZE)
    return page, page_size, (page - 1) * page_size


def _object(value):
    if value is None:
        return None
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _request_options(value):
    data = _object(value)
    if data is None:
        return None
    return {key: data[key] for key in ("model", "response_format", "timeout_seconds") if key in data}


def _response(value):
    data = _object(value)
    if data is None:
        return None
    response = {key: data[key] for key in ("verdict", "reason_code") if isinstance(data.get(key), str)}
    if data.get("verdict") == "block" and isinstance(data.get("reason"), str):
        response["reason"] = data["reason"]
    return response


def _usage(value):
    data = _object(value)
    if data is None:
        return None
    return {key: data[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens")
            if type(data.get(key)) is int and data[key] >= 0}


def _strings(value):
    """A stored JSON array of strings; anything else reads as empty instead of failing the page."""
    if value is None:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [item for item in data if isinstance(item, str)] if isinstance(data, list) else []


def _contains(value):
    """LIKE pattern for a literal substring: %, _ and the escape character lose their meaning."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _local_midnight(day):
    return datetime.combine(day, time.min).astimezone().timestamp()


class Records:
    """Open short-lived read-only connections so callers can use a worker thread."""

    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _read(self):
        try:
            self.path.stat()
        except FileNotFoundError:
            yield None
            return
        connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN")
            # The pre-audit schema already had accounts and chats.
            if not self._has_table(connection, "accounts") or not self._has_table(connection, "chats"):
                raise sqlite3.DatabaseError("状态库缺少桥接器基础表")
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _has_table(connection, name):
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    def _has_attachments(self, connection):
        """状态库尚未迁移到附件表（或列不齐）时，附件视图为空而不是报错。"""
        if not self._has_table(connection, "attachments"):
            return False
        names = {row["name"] for row in connection.execute("PRAGMA table_info(attachments)")}
        return {"id", "task_id", "name", "path", "registered_at", "mime", "status", "detail", "media", "size"} <= names

    def _review_select(self, connection):
        """审核器 code/name 两列是后来加的：管理台可能先于桥接进程打开旧库，缺列时读作空。

        没有记下审核器的旧记录保持为空，不按当前配置补一个审核器上去。
        """
        reviewers = ("r.reviewer_code, r.reviewer_name" if self._has_reviewers(connection)
                     else "NULL AS reviewer_code, NULL AS reviewer_name")
        return f"""
            SELECT r.id, r.started, a.channel AS channel, i.account_id AS account_id,
                   r.model, r.outcome, r.elapsed_ms, r.inbox_seq, r.reason_code,
                   r.http_status, r.finish_reason, r.usage_json, r.request_options,
                   r.response_json, {reviewers}
            {REVIEW_FROM}
        """

    @staticmethod
    def _has_reviewers(connection):
        names = {row[1] for row in connection.execute("PRAGMA table_info(review_calls)")}
        return {"reviewer_code", "reviewer_name"} <= names

    def _review_where(self, connection, channel, account_id, outcome, reviewer_code):
        clauses, args = [], []
        for column, value in (("a.channel", channel), ("i.account_id", account_id), ("r.outcome", outcome)):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(value)
        if reviewer_code is not None:
            if self._has_reviewers(connection):
                clauses.append("r.reviewer_code = ?")
                args.append(reviewer_code)
            else:
                clauses.append("0")  # 旧库没有记下审核器：按审核器筛选不会命中任何记录
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), args

    def _session_where(self, channel, account_id, chat_type):
        clauses, args = [], []
        for column, value in (("a.channel", channel), ("c.account_id", account_id),
                              ("c.chat_type", chat_type)):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(value)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), args

    @staticmethod
    def _review_row(row):
        return {field: row[field] for field in REVIEW_FIELDS}

    @staticmethod
    def _session_row(row):
        return {field: row[field] for field in SESSION_FIELDS}

    def _session_names(self, connection, items, accounts):
        has_users = self._has_table(connection, "im_users")
        has_names = self._has_table(connection, "chat_names")
        configured = {account.id: account for account in accounts}
        for item in items:
            account_id, chat_type, chat_id = (item[key] for key in ("account_id", "chat_type", "chat_id"))
            account = configured.get(account_id)
            name = None
            if chat_type == "single" and has_users:
                name = connection.execute("SELECT name FROM im_users WHERE account_id=? AND sender_id=?",
                                          (account_id, chat_id)).fetchone()
            elif chat_type == "group" and has_names:
                name = connection.execute("SELECT name FROM chat_names WHERE account_id=? AND chat_type=? AND chat_id=?",
                                          (account_id, chat_type, chat_id)).fetchone()
            fallback = (account.group_names if chat_type == "group" else account.user_names) if account else {}
            item["chat_name"] = name["name"] if name else fallback.get(chat_id)

    @staticmethod
    def _im_user_row(row):
        item = {field: row[field] for field in IM_USER_FIELDS}
        item["departments"] = _strings(row["departments"])
        return item

    def _im_user_where(self, channel, account_id, query):
        clauses, args = [], []
        for column, value in (("a.channel", channel), ("u.account_id", account_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(value)
        if query:
            clauses.append(IM_USER_SEARCH)
            args.extend([_contains(query)] * 4)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), args

    @staticmethod
    def _deliveries(connection, task_ids):
        deliveries = {task_id: [] for task_id in task_ids}
        if not task_ids:
            return deliveries
        placeholders = ",".join("?" for _ in task_ids)
        rows = connection.execute(
            f"SELECT task_id, kind, status FROM outbox WHERE task_id IN ({placeholders}) ORDER BY seq",
            task_ids,
        ).fetchall()
        for row in rows:
            deliveries[row["task_id"]].append({"kind": row["kind"], "status": row["status"]})
        return deliveries

    def reviews(self, page, page_size, *, channel=None, account_id=None, outcome=None, reviewer_code=None):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            if connection is None or not self._has_table(connection, "review_calls"):
                return _page([], 0, page, page_size)
            where, args = self._review_where(connection, channel, account_id, outcome, reviewer_code)
            total = connection.execute("SELECT COUNT(*)" + REVIEW_FROM + where, args).fetchone()[0]
            rows = connection.execute(
                self._review_select(connection) + where + " ORDER BY r.started DESC, r.id DESC LIMIT ? OFFSET ?",
                (*args, page_size, offset),
            ).fetchall()
        return _page([self._review_row(row) for row in rows], total, page, page_size)

    def review(self, review_id: int):
        with self._read() as connection:
            if connection is None or not self._has_table(connection, "review_calls"):
                return None
            row = connection.execute(self._review_select(connection) + " WHERE r.id = ?", (review_id,)).fetchone()
            payloads = None
            if row is not None and self._has_table(connection, "review_payloads"):
                payloads = connection.execute(
                    "SELECT request_json, provider_response_json FROM review_payloads WHERE review_id = ?", (review_id,)
                ).fetchone()
        if row is None:
            return None
        detail = self._review_row(row)
        detail.update({
            "model": row["model"],
            "http_status": row["http_status"],
            "finish_reason": row["finish_reason"],
            "usage": _usage(row["usage_json"]),
            "request_options": _request_options(row["request_options"]),
            "request_payload": _object(payloads["request_json"]) if payloads else None,
            "response": _response(row["response_json"]),
            "provider_response": _object(payloads["provider_response_json"]) if payloads else None,
        })
        return detail

    def filter_options(self):
        with self._read() as connection:
            if connection is None:
                return {"accounts": [], "reviewers": []}
            accounts = connection.execute("SELECT id, channel FROM accounts ORDER BY channel, id").fetchall()
            reviewers = []
            if self._has_table(connection, "review_calls") and self._has_reviewers(connection):
                # 筛选按 code，每个 code 只列一次，名称取该审核器最近一次记录中的快照。
                reviewers = [{"code": row["reviewer_code"], "name": row["reviewer_name"]} for row in connection.execute("""
                    SELECT reviewer_code, reviewer_name FROM (
                        SELECT reviewer_code, reviewer_name, started, id,
                               ROW_NUMBER() OVER (PARTITION BY reviewer_code ORDER BY started DESC, id DESC) AS position
                        FROM review_calls WHERE reviewer_code IS NOT NULL
                    ) WHERE position=1 ORDER BY started DESC, id DESC
                """)]
            return {"accounts": [dict(row) for row in accounts], "reviewers": reviewers}

    def overview(self):
        today = datetime.now().astimezone().date()
        days = [today - timedelta(days=offset) for offset in range(TREND_DAYS - 1, -1, -1)]
        counts = {day: dict.fromkeys(REVIEW_OUTCOMES, 0) for day in days}
        trend = [{"date": day.isoformat(), **counts[day]} for day in days]
        empty = {"today": dict.fromkeys(REVIEW_OUTCOMES, 0), "trend": trend, "recent_errors": []}
        with self._read() as connection:
            if connection is None or not self._has_table(connection, "review_calls"):
                return empty
            rows = connection.execute(
                """
                SELECT date(started, 'unixepoch', 'localtime') AS day, outcome, COUNT(*) AS total FROM review_calls
                WHERE started >= ? AND started < ? AND outcome IN ('allow', 'block', 'error')
                GROUP BY day, outcome
                """,
                (_local_midnight(days[0]), _local_midnight(today + timedelta(days=1))),
            ).fetchall()
            for row in rows:
                day = datetime.fromisoformat(row["day"]).date()
                if day in counts:
                    counts[day][row["outcome"]] += row["total"]
            recent = connection.execute(
                self._review_select(connection) + " WHERE r.outcome = 'error' ORDER BY r.started DESC, r.id DESC LIMIT ?",
                (RECENT_ERRORS,),
            ).fetchall()
        return {
            "today": dict(counts[today]),
            "trend": [{"date": day.isoformat(), **counts[day]} for day in days],
            "recent_errors": [self._review_row(row) for row in recent],
        }

    def sessions(self, page, page_size, *, channel=None, account_id=None, chat_type=None, accounts=()):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            if connection is None:
                return _page([], 0, page, page_size)
            where, args = self._session_where(channel, account_id, chat_type)
            total = connection.execute(CHAT_COUNT + where, args).fetchone()[0]
            rows = connection.execute(
                SESSION_SELECT + where + SESSION_GROUP + SESSION_ORDER + " LIMIT ? OFFSET ?",
                (*args, page_size, offset),
            ).fetchall()
            items = [self._session_row(row) for row in rows]
            self._session_names(connection, items, accounts)
        return _page(items, total, page, page_size)

    def inbound(self, page, page_size, *, channel=None, account_id=None, chat_type=None, type=None, status=None):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            if connection is None or not self._has_table(connection, "inbox"):
                return _page([], 0, page, page_size)
            # The console can open an older state database before a worker has migrated it.
            logs = {
                "task_intake": "NULL AS inbox_seq, NULL AS id",
                "inbound_steps": "NULL AS inbox_seq, NULL AS step, NULL AS status, NULL AS detail",
                "delivery_diagnostics": "NULL AS outbox_seq, NULL AS detail",
                "review_calls": "NULL AS id, NULL AS inbox_seq, NULL AS outcome, NULL AS reason_code, "
                                "NULL AS http_status, NULL AS finish_reason",
                # 入站状态会看本任务附件是否被 /取消 停下；v0.4.7 及更早的状态库没有附件表。
                "attachments": "NULL AS task_id, NULL AS status, NULL AS detail, NULL AS stop",
            }
            ctes = [f"{table} AS (SELECT {empty} WHERE 0)" for table, empty in logs.items()
                    if not self._has_table(connection, table)]
            ctes.append(f"inbound AS ({INBOUND_SELECT})")
            prefix = "WITH " + ", ".join(ctes) + " "
            applied = {key: value for key, value in (("channel", channel), ("account_id", account_id),
                       ("chat_type", chat_type), ("type", type), ("status", status)) if value is not None}
            where = " WHERE " + " AND ".join(f"{key}=?" for key in applied) if applied else ""
            total = connection.execute(prefix + "SELECT COUNT(*) FROM inbound" + where, tuple(applied.values())).fetchone()[0]
            rows = connection.execute(prefix + "SELECT * FROM inbound" + where +
                                      " ORDER BY seq DESC LIMIT ? OFFSET ?", (*applied.values(), page_size, offset)).fetchall()
            steps = {row["seq"]: {} for row in rows}
            if steps and self._has_table(connection, "inbound_steps"):
                placeholders = ",".join("?" for _ in steps)
                for step in connection.execute(f"SELECT * FROM inbound_steps WHERE inbox_seq IN ({placeholders})", tuple(steps)):
                    InboundFlow(None, steps[step["inbox_seq"]]).set(step["step"], step["status"], step["detail"])
        return _page([InboundFlow(row, steps[row["seq"]]).project() for row in rows], total, page, page_size)

    def im_users(self, page, page_size, *, channel=None, account_id=None, q=None):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            # Databases written before the table existed have nothing to list.
            if connection is None or not self._has_table(connection, "im_users"):
                return _page([], 0, page, page_size)
            where, args = self._im_user_where(channel, account_id, q.strip() if q else None)
            total = connection.execute("SELECT COUNT(*)" + IM_USER_FROM + where, args).fetchone()[0]
            rows = connection.execute(
                IM_USER_SELECT + where + IM_USER_ORDER + " LIMIT ? OFFSET ?",
                (*args, page_size, offset),
            ).fetchall()
        return _page([self._im_user_row(row) for row in rows], total, page, page_size)

    def attachments(self, page, page_size, *, channel=None, account_id=None, status=None, chat_type=None, accounts=()):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            if connection is None or not self._has_attachments(connection):
                return _page([], 0, page, page_size)
            rows, total = admin_attachments.attachment_rows(
                connection, page_size, offset, channel=channel, account_id=account_id, status=status, chat_type=chat_type)
            items = [admin_attachments.attachment_item(row) for row in rows]
            self._session_names(connection, items, accounts)
        return _page(items, total, page, page_size)

    def attachment(self, attachment_id: str, *, accounts=()):
        """单个附件的 API 行，以及 open_staged 需要的最小登记列；不存在时返回 None。"""
        with self._read() as connection:
            if connection is None or not self._has_attachments(connection):
                return None
            row = admin_attachments.attachment_row(connection, attachment_id)
            if row is None:
                return None
            item = admin_attachments.attachment_item(row)
            self._session_names(connection, [item], accounts)
        return item, admin_attachments.attachment_source(row)

    def _queue_items(self, connection, rows, accounts):
        """任务队列行 -> API 行，并按会话列表的同一规则回填会话名称。"""
        items = [admin_queue.queue_item(row) for row in rows]
        self._session_names(connection, items, accounts)
        return items

    def task_queue(self, page, page_size, *, accounts=(), **filters):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            if connection is None:
                return _page([], 0, page, page_size)
            rows, total = admin_queue.queue_rows(connection, page_size, offset, **filters)
            items = self._queue_items(connection, rows, accounts)
        return _page(items, total, page, page_size)

    def task_queue_entry(self, task_id, *, runtime, accounts=()):
        """仍在队列中的一条任务及其排队诊断；不存在或状态已变（离开队列）时返回 None。"""
        with self._read() as connection:
            if connection is None:
                return None
            row = admin_queue.queue_row(connection, task_id)
            if row is None:
                return None
            item = self._queue_items(connection, [row], accounts)[0]
            item["queue"] = admin_queue.queue_diagnosis(connection, task_id, item["account_id"], runtime)
        return item

    def scheduled_tasks(self, page, page_size):
        """定时任务执行记录，按开始时间倒序；列表不带详情，详情见 scheduled_task。"""
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            # v0.5.0 及更早的状态库没有这张表（桥接 worker 启动时才建）：按没有记录处理。
            if connection is None or not self._has_table(connection, "scheduled_tasks"):
                return _page([], 0, page, page_size)
            total = connection.execute("SELECT COUNT(*) FROM scheduled_tasks").fetchone()[0]
            # 只取列表要显示的列；详情 JSON 可能很大，只在单条接口里读。
            rows = connection.execute(
                f"SELECT {', '.join(SCHEDULED_TASK_FIELDS)} FROM scheduled_tasks"
                " ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
                (page_size, offset),
            ).fetchall()
        return _page([self._scheduled_task_row(row) for row in rows], total, page, page_size)

    def scheduled_task(self, run_id):
        """一条定时任务执行记录及其解码后的详情；不存在（含旧库没有表）时返回 None。"""
        with self._read() as connection:
            if connection is None or not self._has_table(connection, "scheduled_tasks"):
                return None
            row = connection.execute("SELECT * FROM scheduled_tasks WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        detail = self._scheduled_task_row(row)
        # 存储的详情不是 JSON 对象（损坏或空）时读作没有详情，不让详情页报错。
        detail["detail"] = _object(row["detail_json"])
        return detail

    @staticmethod
    def _scheduled_task_row(row):
        return {field: row[field] for field in SCHEDULED_TASK_FIELDS}

    def session(self, session_id, page, page_size, *, data_root: Path | None = None, accounts=()):
        page, page_size, offset = _bounds(page, page_size)
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(
                SESSION_SELECT + " WHERE c.session_id = ?" + SESSION_GROUP, (session_id,)
            ).fetchone()
            if row is None:
                return None
            detail = self._session_row(row)
            self._session_names(connection, [detail], accounts)
            detail["workspace_path"] = None
            detail["workspace_path_source"] = None
            if self._has_table(connection, "session_workspaces"):
                workspace = connection.execute("SELECT directory FROM session_workspaces WHERE session_id=?", (session_id,)).fetchone()
                if workspace is not None:
                    detail["workspace_path"] = workspace["directory"]
                    detail["workspace_path_source"] = "recorded"
            if detail["workspace_path"] is None and data_root is not None:
                detail["workspace_path"] = str(session_workspace(data_root, row["account_id"], row["chat_key"]))
                detail["workspace_path_source"] = "configured"
            total = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE session_id = ?", (session_id,)
            ).fetchone()[0]
            tasks = connection.execute(
                TASK_SELECT + " WHERE t.session_id = ? ORDER BY i.received DESC, t.seq DESC LIMIT ? OFFSET ?",
                (session_id, page_size, offset),
            ).fetchall()
            deliveries = self._deliveries(connection, [task["id"] for task in tasks])
        detail["tasks"] = {
            "items": [{
                "id": task["id"],
                "received": task["received"],
                "state": task["state"],
                "model": task["model"],
                "request_text": task["request_text"],
                "result": task["result"],
                "detail": task["detail"],
                "deliveries": deliveries[task["id"]],
            } for task in tasks],
            "total": total,
            "page": page,
            "page_size": page_size,
        }
        return detail
