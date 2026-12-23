"""Read-only JSON endpoints for the management UI."""

import asyncio
import logging
import os
import sqlite3
import stat
from pathlib import Path

from aiohttp import web

from . import admin_queue
from .admin_attachments import AttachmentFiles, attachment_filters
from .admin_records import MAX_PAGE_SIZE, Records, REVIEW_OUTCOMES
from .inbound_records import INBOUND_STATUSES, INBOUND_TYPES
from .review import review_prompt
from .service import reply_style_metadata


log = logging.getLogger(__name__)
STYLE_PREVIEW_MAX_BYTES = 1024 * 1024


def read_style_preview(file_path: str) -> dict[str, str] | None:
    metadata = reply_style_metadata(file_path)
    if metadata is None:
        return None
    path = Path(file_path)

    def open_file(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    try:
        with open(path, "rb", opener=open_file) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path or not os.path.samestat(info, path.lstat()):
                return None
            content = handle.read(STYLE_PREVIEW_MAX_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if len(content) > STYLE_PREVIEW_MAX_BYTES:
        raise ValueError("回复风格文件超过 1 MiB，无法在管理台预览。")
    try:
        return {"path": metadata["path"], "markdown": content.decode("utf-8-sig")}
    except UnicodeError:
        raise ValueError("回复风格文件不是有效的 UTF-8 Markdown。") from None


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


def has_key(classifier):
    return bool(classifier.api_key or os.environ.get(classifier.key_env))


def has_secret(account):
    return account.secret is not None or account.secret_env is not None


def bot_row(account, status):
    if not account.enabled:
        connection = "disabled"
    elif status["connected"].get(account.id):
        connection = "connected"
    elif status["running"]:
        connection = "disconnected"
    else:
        connection = "stopped"
    return {"id": account.id, "channel": account.channel, "bot_id": account.bot_id,
            "enabled": account.enabled, "has_secret": has_secret(account), "connection": connection}


def register_views(app, manager, error_message):
    records = Records(manager.home / "state" / "bridge.sqlite")

    def config():
        return manager.validate_config(manager.raw())

    async def status(_):
        return manager.status()

    async def dashboard(_):
        accounts = config().accounts
        state = manager.status()
        stats = {"total": len(accounts), "enabled": sum(item.enabled for item in accounts),
                 "online": sum(item.enabled and state["connected"].get(item.id, False) for item in accounts)}
        return {**state, "bots": stats, **await asyncio.to_thread(records.overview)}

    async def record_filters(_):
        return await asyncio.to_thread(records.filter_options)

    async def bots(request):
        page, size = pagination(request)
        state = manager.status()
        return paginate([bot_row(item, state) for item in config().accounts], page, size)

    async def bot(request):
        account_id = request.match_info["id"]
        account = next((item for item in config().accounts if item.id == account_id), None)
        if account is None:
            return None
        return {**account.model_dump(mode="json"), **bot_row(account, manager.status())}

    async def reply_style(request):
        account_id = request.match_info["id"]
        account = next((item for item in config().accounts if item.id == account_id), None)
        if account is None or account.default_reply_style_markdown_path is None:
            return web.json_response({"error": "机器人不存在或未配置回复风格文件。"}, status=404)
        result = await asyncio.to_thread(read_style_preview, account.default_reply_style_markdown_path)
        if result is None:
            return web.json_response({"error": "回复风格文件不存在或不是可预览的普通文件。"}, status=404)
        return result

    async def reviewer_row(settings):
        return {"id": "default", "name": "默认审核器", "model": settings.model, "base_url": settings.base_url,
                "has_key": has_key(settings), "last_call": await asyncio.to_thread(records.latest_review, settings.model)}

    async def reviewers(request):
        page, size = pagination(request)
        current = config().classifier
        return paginate([await reviewer_row(current)], page, size)

    async def reviewer(request):
        if request.match_info["id"] != "default":
            return None
        current = config().classifier
        return {**await reviewer_row(current), "timeout": current.timeout,
                "key_env": current.key_env, "custom_prompt": current.prompt is not None}

    async def reviewer_prompt(request):
        if request.match_info["id"] != "default":
            return None
        current = config().classifier
        return {"source": "custom" if current.prompt is not None else "builtin", "markdown": review_prompt(current)}

    async def reviews(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.reviews, page, size,
                                       **filters(request, "channel", "account_id", "outcome", "model"))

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
        try:
            current = config()
            return current.root, current.accounts
        except (OSError, ValueError):
            # The task history and recorded workspaces remain available while repairing YAML.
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
        settings = config()
        data = settings.model_dump(mode="json")
        data["admin"]["has_password"] = settings.admin.password is not None
        data["classifier"].update(has_key=has_key(settings.classifier), custom_prompt=settings.classifier.prompt is not None)
        for item, account in zip(data["accounts"], settings.accounts, strict=True):
            item["has_secret"] = has_secret(account)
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
                          ("bots", bots), ("bots/{id}", bot), ("reviewers", reviewers), ("reviewers/{id}", reviewer),
                          ("bots/{id}/reply-style", reply_style), ("reviewers/{id}/prompt", reviewer_prompt),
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
