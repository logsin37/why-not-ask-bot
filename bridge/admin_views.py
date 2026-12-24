"""Read-only JSON endpoints for the management UI: bots, records and system settings.

配置本身存状态库，由 admin_config 的接口维护，这里只读。审核记录按写入时的原样读出：
列表展示审核器（code/name），模型接入只在单条详情里给出。
"""

import asyncio
import logging
import sqlite3

from aiohttp import web

from . import admin_queue
from .admin_attachments import AttachmentFiles, attachment_filters
from .admin_records import MAX_PAGE_SIZE, Records, REVIEW_OUTCOMES
from .inbound_records import INBOUND_STATUSES, INBOUND_TYPES


log = logging.getLogger(__name__)


def pagination(request):
    def number(key, default, maximum):
        value = request.query.get(key, default)
        if not value.isascii() or not value.isdecimal() or len(value) > len(str(maximum)):
            raise ValueError(f"{key} 必须是 1 至 {maximum} 之间的整数。")
        result = int(value)
        if not 1 <= result <= maximum:
            raise ValueError(f"{key} 必须是 1 至 {maximum} 之间的整数。")
        return result

    return number("page", "1", 1_000_000_000), number("page_size", "20", MAX_PAGE_SIZE)


def paginate(items, page, size):
    offset = (page - 1) * size
    return {"items": items[offset:offset + size], "total": len(items), "page": page, "page_size": size}


def filters(request, *names):
    values = {name: request.query.get(name) or None for name in names}
    if any(value and len(value) > 512 for value in values.values()):
        raise ValueError("筛选值过长。")
    for name, choices in (("outcome", (*REVIEW_OUTCOMES, "started")), ("chat_type", ("single", "group")),
                          ("type", INBOUND_TYPES), ("status", INBOUND_STATUSES)):
        if values.get(name) is not None and values[name] not in choices:
            raise ValueError(f"不支持的筛选值：{name}。")
    return values


def bot_row(account, status):
    """account 是配置仓储返回的账号行（camelCase）；这里沿用 bots 接口的 snake_case 字段名。"""
    if not account["enabled"]:
        connection = "disabled"
    elif status["connected"].get(account["code"]):
        connection = "connected"
    elif status["running"]:
        connection = "disconnected"
    else:
        connection = "stopped"
    return {"id": account["code"], "channel": account["channel"], "bot_id": account["botId"],
            "enabled": account["enabled"], "has_secret": account["hasSecret"], "connection": connection}


def register_views(app, manager, error_message):
    records = Records(manager.home / "state" / "bridge.sqlite")

    async def status(_):
        return manager.status()

    async def dashboard(_):
        accounts = manager.repository().accounts()
        state = manager.status()
        stats = {"total": len(accounts), "enabled": sum(item["enabled"] for item in accounts),
                 "online": sum(item["enabled"] and state["connected"].get(item["code"], False) for item in accounts)}
        return {**state, "bots": stats, **await asyncio.to_thread(records.overview)}

    async def record_filters(_):
        return await asyncio.to_thread(records.filter_options)

    async def bots(request):
        page, size = pagination(request)
        state = manager.status()
        return paginate([bot_row(item, state) for item in manager.repository().accounts()], page, size)

    async def bot(request):
        account = manager.repository().account(request.match_info["id"])
        if account is None:
            return None
        return {**account, "id": account["code"], **bot_row(account, manager.status())}

    async def reviews(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.reviews, page, size,
                                       **filters(request, "channel", "account_id", "outcome", "reviewer_code"))

    async def review(request):
        review_id = int(request.match_info["id"])
        return await asyncio.to_thread(records.review, review_id) if review_id < 2**63 else None

    async def sessions(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.sessions, page, size, accounts=session_config()[1],
                                        **filters(request, "channel", "account_id", "chat_type"))

    async def inbound(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.inbound, page, size,
                                       **filters(request, "channel", "account_id", "chat_type", "type", "status"))

    async def im_users(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.im_users, page, size,
                                       **filters(request, "channel", "account_id", "q"))

    files = AttachmentFiles(manager.home)

    async def attachments(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.attachments, page, size, accounts=session_config()[1],
                                       **attachment_filters(request))

    async def attachment_file(request):
        found = await asyncio.to_thread(records.attachment, request.match_info["id"], accounts=session_config()[1])
        if found is None:
            return None
        item, source = found
        return await files.serve(request, item, source)

    def session_config():
        if not (manager.home / "state" / "bridge.sqlite").is_file():
            return None, ()  # 还没有状态库：记录本来就为空，不为读记录而建库。
        try:
            return manager.settings.root, manager.repository().name_maps()
        except (OSError, ValueError, sqlite3.Error):
            # 修复配置或状态库期间，任务历史和已记录的工作区仍可查看，只是不回填会话名称。
            return None, ()

    async def session(request):
        page, size = pagination(request)
        data_root, accounts = session_config()
        return await asyncio.to_thread(records.session, request.match_info["id"], page, size,
                                       data_root=data_root, accounts=accounts)

    async def task_queue(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.task_queue, page, size, accounts=session_config()[1],
                                       **admin_queue.queue_filters(request))

    async def task_queue_entry(request):
        # 运行态（Bridge、Bot、执行槽）在事件循环线程上取快照，再交给工作线程读状态库。
        _, accounts = session_config()
        snapshot = admin_queue.runtime_state(manager, accounts)
        return await asyncio.to_thread(records.task_queue_entry, request.match_info["id"], runtime=snapshot,
                                       accounts=accounts)

    async def scheduled_tasks(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.scheduled_tasks, page, size)

    async def scheduled_task(request):
        run_id = int(request.match_info["id"])
        return await asyncio.to_thread(records.scheduled_task, run_id) if run_id < 2**63 else None

    async def settings(_):
        settings = manager.settings
        # encryption_key 与 admin.password 在模型里标记为不导出：这里和任何接口都不会回传它们。
        data = settings.model_dump(mode="json")
        data["admin"]["has_password"] = settings.admin.password is not None
        paths = {"home": manager.home, "data_root": settings.root, "config": manager.path,
                 "state": records.path, "logs": manager.home / "logs", "run": manager.home / "run"}
        return {"configured": manager.path.is_file(), "paths": {key: str(value) for key, value in paths.items()}, "config": data}

    def route(path, handler):
        async def respond(request):
            try:
                result = await handler(request)
            except ValueError as error:
                return web.json_response({"error": error_message(error)}, status=400)
            except (OSError, sqlite3.Error) as error:
                log.exception("管理端查询失败：%s", path)
                return web.json_response({"error": error_message(error)}, status=500)
            if result is None:
                return web.json_response({"error": "未找到这条记录。"}, status=404)
            # web.Response 与已 prepare 的 web.StreamResponse（附件字节流）都原样返回。
            if isinstance(result, web.StreamResponse):
                return result
            return web.json_response(result)

        app.router.add_get("/api/" + path, respond)

    for path, handler in (("status", status), ("dashboard", dashboard),
                          ("bots", bots), ("bots/{id}", bot),
                          ("record-filters", record_filters),
                          ("reviews", reviews), (r"reviews/{id:[0-9]{1,19}}", review),
                          ("inbound", inbound),
                          ("sessions", sessions), ("sessions/{id}", session), ("im-users", im_users),
                          ("task-queue", task_queue), ("task-queue/{id}", task_queue_entry),
                          ("attachments", attachments),
                          (r"attachments/{id:a-[0-9a-f]+}/{kind:preview|download}", attachment_file),
                          ("scheduled-tasks", scheduled_tasks), (r"scheduled-tasks/{id:[0-9]{1,19}}", scheduled_task),
                          ("system-settings", settings)):
        route(path, handler)
