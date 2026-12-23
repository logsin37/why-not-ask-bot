"""Bot → 任务队列：管理台只读投影与排队原因诊断。

HTTP 契约（管理台自有，前端只依赖这些）：
  GET /api/task-queue?page&page_size&state&channel&account_id&chat_type
      -> {items, total, page, page_size}，每行字段见 QUEUE_FIELDS，只列 tasks 里 queued / running 的任务；
  GET /api/task-queue/{task_id}
      -> 同一行字段外加 queue（排队诊断）；只查仍在队列中的任务，不存在或状态已变均为 404。

排队原因在请求时计算：阻塞任务直接取自调度共用的 bridge.store.queue_blockers，
Bridge / Bot / 执行槽取自管理端持有的运行态。这里只投影展示字段与诊断，不读取用户消息、
权限快照（decision / target_scope / write_paths）、owner、结果或配置凭据；状态库尚未迁移时的
兼容由 queue_blockers 自己决定。
"""

from .store import queue_blockers

QUEUE_FIELDS = ("id", "received", "state", "session_id", "channel", "account_id", "chat_type", "chat_name", "chat_id")
QUEUE_STATES = ("queued", "running")
BLOCKER_FIELDS = ("kind", "task_id", "state", "path", "blocking_path")

QUEUE_SELECT = """
    SELECT t.id, i.received AS received, t.state AS state, t.session_id AS session_id,
           a.channel AS channel, t.account_id AS account_id, t.chat_type AS chat_type, t.chat_id AS chat_id
"""
QUEUE_FROM = """
    FROM tasks t
    LEFT JOIN inbox i ON i.seq = t.seq
    LEFT JOIN accounts a ON a.id = t.account_id
"""
QUEUE_ORDER = " ORDER BY i.received DESC, t.seq DESC"


def queue_filters(request):
    values = {name: request.query.get(name) or None for name in ("state", "channel", "account_id", "chat_type")}
    if any(value and len(value) > 512 for value in values.values()):
        raise ValueError("筛选值过长。")
    for name, choices in (("state", QUEUE_STATES), ("chat_type", ("single", "group"))):
        if values[name] is not None and values[name] not in choices:
            raise ValueError(f"不支持的筛选值：{name}。")
    return values


def _where(state=None, channel=None, account_id=None, chat_type=None):
    # 列表只看任务表里的 queued / running；筛选值已由视图层校验。
    clauses, args = ["t.state IN ('queued', 'running')"], []
    for column, value in (("t.state", state), ("a.channel", channel),
                          ("t.account_id", account_id), ("t.chat_type", chat_type)):
        if value is not None:
            clauses.append(f"{column} = ?")
            args.append(value)
    return " WHERE " + " AND ".join(clauses), args


def queue_rows(connection, page_size, offset, **filters):
    """一页队列行与总数，按提交时间倒序。"""
    where, args = _where(**filters)
    total = connection.execute("SELECT COUNT(*)" + QUEUE_FROM + where, args).fetchone()[0]
    rows = connection.execute(
        QUEUE_SELECT + QUEUE_FROM + where + QUEUE_ORDER + " LIMIT ? OFFSET ?", (*args, page_size, offset)
    ).fetchall()
    return rows, total


def queue_row(connection, task_id):
    """仍在队列中的一条任务行；不存在或已离开队列时返回 None。"""
    return connection.execute(
        QUEUE_SELECT + QUEUE_FROM + " WHERE t.id = ? AND t.state = 'queued'", (task_id,)
    ).fetchone()


def queue_item(row):
    """任务行 -> API 行；会话名称由 Records 按现有规则回填。"""
    item = {field: row[field] for field in QUEUE_FIELDS if field != "chat_name"}
    item["chat_name"] = None
    return item


def runtime_state(manager, configured_accounts=()):
    """管理端持有的运行态快照，须在事件循环线程上读取。

    bridge_running 与 /status 一致；Bot 是否启用以运行中 Bridge 的配置为准，没有运行态时退回当前配置文件。
    执行槽按 Bridge 实际在跑的 worker 数计，不看状态库里的 uncertain 任务。
    """
    bridge = manager.bridge
    config = getattr(bridge, "config", None)
    accounts = getattr(config, "accounts", None) or configured_accounts
    running = manager.worker is not None
    workers = getattr(bridge, "active_workers", None) if running else None
    return {"bridge_running": running, "enabled": {account.id: account.enabled for account in accounts},
            "slots_used": len(workers) if isinstance(workers, (set, frozenset)) else None,
            "slots_total": getattr(config, "parallel_tasks", None)}


def diagnose(blockers, runtime):
    """按优先序列出全部成立的排队原因：先看有没有人在调度，再看阻塞任务，最后看执行槽。"""
    full = runtime["slots_used"] is not None and runtime["slots_used"] >= runtime["slots_total"]
    reasons = []
    if not runtime["bridge_running"]:
        reasons.append("bridge_stopped")
    if runtime["bot_enabled"] is False:
        reasons.append("bot_disabled")
    kinds = {entry["kind"] for entry in blockers}
    if "session" in kinds:
        reasons.append("session_blocked")
    if "path" in kinds:
        reasons.append("path_blocked")
    if full:
        reasons.append("slots_full")
    # 没有阻塞、Bot 已启用且执行槽有空位，才是在等调度循环的下一轮。
    if not reasons and not blockers and runtime["bot_enabled"] is True and not full and runtime["slots_used"] is not None:
        reasons.append("waiting_schedule")
    return reasons or ["unknown"]


def queue_diagnosis(connection, task_id, account_id, snapshot):
    """队列中任务的排队诊断：原因、阻塞任务和运行态，只含展示字段。"""
    blockers = [{field: entry.get(field) for field in BLOCKER_FIELDS} for entry in queue_blockers(connection, task_id)]
    runtime = {"bridge_running": snapshot["bridge_running"], "bot_enabled": snapshot["enabled"].get(account_id),
               "slots_used": snapshot["slots_used"], "slots_total": snapshot["slots_total"]}
    reasons = diagnose(blockers, runtime)
    return {"reason": reasons[0], "reasons": reasons, "blockers": blockers, "runtime": runtime}
