"""Read-only JSON endpoints for the management UI."""

import asyncio
import logging
import os
import sqlite3

from aiohttp import web

from .admin_records import MAX_PAGE_SIZE, Records, REVIEW_OUTCOMES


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
    for name, choices in (("outcome", (*REVIEW_OUTCOMES, "started")), ("chat_type", ("single", "group"))):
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

    async def reviews(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.reviews, page, size,
                                       **filters(request, "channel", "account_id", "outcome", "model"))

    async def review(request):
        review_id = int(request.match_info["id"])
        return await asyncio.to_thread(records.review, review_id) if review_id < 2**63 else None

    async def sessions(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.sessions, page, size,
                                       **filters(request, "channel", "account_id", "chat_type"))

    async def session(request):
        page, size = pagination(request)
        return await asyncio.to_thread(records.session, request.match_info["id"], page, size)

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
            return web.json_response(result)

        app.router.add_get("/api/" + path, respond)

    for path, handler in (("status", status), ("dashboard", dashboard),
                          ("bots", bots), ("bots/{id}", bot), ("reviewers", reviewers), ("reviewers/{id}", reviewer),
                          ("record-filters", record_filters),
                          ("reviews", reviews), (r"reviews/{id:[0-9]{1,19}}", review),
                          ("sessions", sessions), ("sessions/{id}", session), ("system-settings", settings)):
        route(path, handler)
