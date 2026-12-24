"""配置管理 API：模型接入、提示词、意图审核、资源、角色、Bot 账号与会话角色。

全部挂在既有的 security 中间件之内：本机同源校验加管理台认证，写请求另做同源与 JSON 正文检查。
响应字段用 camelCase；密钥只收不发，任何响应里都没有 API Key、Bot Secret 或加密密钥。
"""

import logging
import sqlite3
from typing import Literal

from aiohttp import web
from pydantic import TypeAdapter, ValidationError

from . import config_models as inputs
from . import guide
from .domain import Key, PlatformID
from .repository import CREATE_ADAPTER, NotFound, Restricted, SPEC_ADAPTER

log = logging.getLogger(__name__)
CODE = "{code:[a-z][a-z0-9_-]{0,47}}"
SESSION = "{session_id:[A-Za-z0-9_-]{1,64}}"
# 账号里桥接启动时才读取的字段：保存后要（重新）启动桥接才生效。角色授权不在其中，每次使用时再读，保存后即时生效。
READ_AT_START = ("botId", "enabled", "hasSecret", "externalTenant", "mentionPrefix",
                 "taskDelegates", "userNames", "groupNames", "wecomIdentity")


class ChatRoleSet(inputs.ApiModel):
    """给会话指定角色，会话可以还没出现过：用账号、会话类型和平台会话 ID 定位。"""

    account_id: Key
    chat_type: Literal["single", "group"]
    chat_id: PlatformID
    role_code: Key | None


def validation_message(error: ValidationError) -> str:
    """校验错误的字段与说明；不带输入值，去掉 Pydantic 的固定前缀。"""
    parts = []
    for item in error.errors(include_input=False, include_context=False, include_url=False):
        message = item["msg"].removeprefix("Value error, ")
        parts.append(f"{'.'.join(map(str, item['loc']))}: {message}" if item["loc"] else message)
    return "；".join(parts)


async def read_json(request, model):
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise ValueError("请求正文不是有效的 JSON。") from None
    if not isinstance(data, dict):
        raise ValueError("请求正文必须是 JSON 对象。")
    if request.method == "PUT" and "code" in data:
        # 实体的 code 在路径里且不可修改：正文里带上时必须与路径一致，校验前去掉。
        if data.pop("code") != request.match_info.get("code"):
            raise ValueError("正文的 code 与路径不一致；code 创建后不能修改。")
    try:
        return model.validate_python(data) if isinstance(model, TypeAdapter) else model.model_validate(data)
    except ValidationError as error:
        raise ValueError(validation_message(error)) from None


def listing(items) -> dict:
    return {"items": items, "total": len(items)}


def register(app, manager, error_message) -> None:
    def repository():
        return manager.repository()

    def route(method, path, handler, *, model=None, status=200):
        async def respond(request):
            try:
                data = await read_json(request, model) if model is not None else None
                result = handler(request, data)
            except NotFound as error:
                return web.json_response({"error": str(error)}, status=404)
            except Restricted as error:
                return web.json_response({"error": str(error)}, status=409)
            except ValidationError as error:
                return web.json_response({"error": validation_message(error)}, status=400)
            except ValueError as error:
                return web.json_response({"error": str(error)}, status=400)
            except (OSError, sqlite3.Error) as error:
                log.exception("配置接口失败：%s /api/%s", method, path)
                return web.json_response({"error": error_message(error)}, status=500)
            if result is None:
                return web.json_response({"error": "未找到这条记录。"}, status=404)
            return web.json_response(result, status=status)

        app.router.add_route(method, "/api/" + path, respond)

    def code(request):
        return request.match_info["code"]

    def delete(action, *, guard=None):
        def handler(request, _):
            if guard is not None:
                guard(code(request))
            action(code(request))
            return {"code": code(request), "deleted": True}
        return handler

    def saved(action):
        # 对比保存前后的账号行：只有桥接启动时才读取的连接信息确实变了，才要重启；只改角色授权即时生效。
        def handler(request, data):
            before = repository().account(code(request))
            after = action(code(request), data)
            # 换新 Secret 前后 hasSecret 都是 true，行对比看不出来：正文里带了新 Secret 就算变了。
            rotated = "secret" in data.model_fields_set and data.secret is not None
            changed = rotated or before is None or any(before.get(key) != after.get(key) for key in READ_AT_START)
            return {**after, "connectionChanged": changed, "restartRequired": changed and manager.worker is not None}
        return handler

    def created(action):
        # 停用的新账号不参与运行：桥接在运行时，也只有新建的是启用账号才要重启后才会连上。
        def handler(_, data):
            account = action(data)
            return {**account, "connectionChanged": account["enabled"],
                    "restartRequired": account["enabled"] and manager.worker is not None}
        return handler

    def not_connected(account_id):
        """没有任务或会话历史不等于没在用：运行中的桥接按启动时读到的账号连着，删掉账号会留下指向已删除行的在线连接。"""
        if account_id in manager.channels:
            raise Restricted(f"账号 {account_id} 仍由运行中的桥接连着，不能删除；请先停用它并重启桥接。")

    def lazy(name):
        # 路由注册时不碰状态库：仓储在请求到来时才打开。
        return lambda *args: getattr(repository(), name)(*args)

    # 模型接入
    route("GET", "models", lambda _, __: listing(repository().models()))
    route("POST", "models", lambda _, data: repository().create_model(data), model=inputs.ModelCreate, status=201)
    route("GET", f"models/{CODE}", lambda request, _: repository().model(code(request)))
    route("PUT", f"models/{CODE}", lambda request, data: repository().update_model(code(request), data),
          model=inputs.ModelUpdate)
    route("DELETE", f"models/{CODE}", delete(lazy('delete_model')))

    # 提示词与意图审核
    route("GET", "prompts", lambda _, __: listing(repository().prompts()))
    route("POST", "prompts", lambda _, data: repository().create_prompt(data), model=inputs.PromptCreate, status=201)
    route("GET", f"prompts/{CODE}", lambda request, _: repository().prompt(code(request)))
    route("PUT", f"prompts/{CODE}", lambda request, data: repository().update_prompt(code(request), data),
          model=inputs.PromptUpdate)
    route("POST", f"prompts/{CODE}/restore", lambda request, _: repository().restore_prompt(code(request)))
    route("DELETE", f"prompts/{CODE}", delete(lazy('delete_prompt')))
    route("GET", "intent-reviewers", lambda _, __: listing(repository().reviewers()))
    route("POST", "intent-reviewers", lambda _, data: repository().create_reviewer(data),
          model=inputs.ReviewerCreate, status=201)
    route("GET", f"intent-reviewers/{CODE}", lambda request, _: repository().reviewer(code(request)))
    route("PUT", f"intent-reviewers/{CODE}", lambda request, data: repository().update_reviewer(code(request), data),
          model=inputs.ReviewerUpdate)
    route("DELETE", f"intent-reviewers/{CODE}", delete(lazy('delete_reviewer')))

    # 资源与角色
    route("GET", "resources", lambda _, __: repository().resources())
    route("POST", "resources", lambda _, data: repository().create_resource(data), model=CREATE_ADAPTER, status=201)
    route("GET", f"resources/{CODE}", lambda request, _: repository().resource(code(request)))
    route("PUT", f"resources/{CODE}", lambda request, data: repository().update_resource(code(request), data),
          model=SPEC_ADAPTER)
    route("DELETE", f"resources/{CODE}", delete(lazy('delete_resource')))
    route("GET", "roles", lambda _, __: listing(repository().roles()))
    route("POST", "roles", lambda _, data: repository().create_role(data), model=inputs.RoleCreate, status=201)
    route("GET", f"roles/{CODE}", lambda request, _: repository().role(code(request)))
    route("PUT", f"roles/{CODE}", lambda request, data: repository().update_role(code(request), data),
          model=inputs.RoleUpdate)
    route("DELETE", f"roles/{CODE}", delete(lazy('delete_role')))

    # Bot 账号与会话角色
    route("GET", "accounts", lambda _, __: listing(repository().accounts()))
    route("POST", "accounts", created(lazy('create_account')), model=inputs.AccountCreate, status=201)
    route("GET", f"accounts/{CODE}", lambda request, _: repository().account(code(request)))
    route("PUT", f"accounts/{CODE}", saved(lazy('update_account')), model=inputs.AccountUpdate)
    route("DELETE", f"accounts/{CODE}", delete(lazy('delete_account'), guard=not_connected))
    route("GET", f"sessions/{SESSION}/role",
          lambda request, _: repository().session_role(request.match_info["session_id"]))
    route("PUT", f"sessions/{SESSION}/role",
          lambda request, data: repository().set_session_role(request.match_info["session_id"], data.role_code),
          model=inputs.SessionRoleUpdate)
    route("GET", f"sessions/{SESSION}/reviewer",
          lambda request, _: repository().session_reviewer(request.match_info["session_id"]))
    route("PUT", f"sessions/{SESSION}/reviewer",
          lambda request, data: repository().set_session_reviewer(request.match_info["session_id"], data.reviewer_code),
          model=inputs.SessionReviewerUpdate)
    # 会话还没出现过时按账号、类型和平台会话 ID 指定角色；会话出现后按这条指定生效。
    route("POST", "session-roles",
          lambda _, data: repository().set_chat_role(data.account_id, data.chat_type, data.chat_id, data.role_code),
          model=ChatRoleSet)

    # 配置指引：固定文本加已知的原生动作列表，不含密钥或运行数据
    route("GET", "config-guide/human", lambda _, __: guide.human_guide(repository().resources()["nativeActions"]))
    route("GET", "config-guide/ai", lambda _, __: guide.ai_guide(repository().resources()["nativeActions"]))
