"""配置管理 API：鉴权与同源、CRUD 与校验、引用保护、会话角色、配置指引。密钥只收不发。"""

import asyncio
import json
import re

import pytest
from aiohttp.test_utils import TestClient, TestServer

import support
from bridge import admin
from bridge import config_models as inputs
from bridge.domain import InboundMessage
from bridge.policy import role_for
from bridge.repository import DEFAULT_PROMPT
from bridge.review import DEFAULT_REVIEW_PROMPT
from test_admin_records import add_chat

CONFIG_PATHS = ("models", "prompts", "intent-reviewers", "accounts", "resources", "roles",
                "config-guide/human", "config-guide/ai")
MODEL = {"code": "review", "name": "审核模型", "baseUrl": "https://review.example/v1", "modelId": "model-a",
         "apiKey": "fixture-api-key"}
ACCOUNT = {"code": "wecom-a", "name": "甲机器人", "botId": "bot-a", "secret": "fixture-bot-secret", "enabled": True,
           "roles": ["reader"], "defaultRole": "reader", "taskDelegates": ["user-2"], "userNames": {"user-1": "张三"},
           "groupNames": {"group-1": "项目群"}}


@pytest.fixture
def manager(tmp_path):
    # Skill 目录指到临时位置：资源目录不随测试机的 ~/.agents/skills 内容变化。
    manager = support.manager_for(tmp_path)
    manager.skills_dir = tmp_path / "agents" / "skills"
    return manager


def client(manager):
    return support.client(manager)


def resource(**data):
    return inputs.PathResourceCreate.model_validate(data) if data["kind"] == "path" else (
        inputs.ToolResourceCreate.model_validate(data) if data["kind"] == "tool" else inputs.McpResourceCreate.model_validate(data))


def role(**data):
    return inputs.RoleCreate.model_validate(data)


def patch(**data):
    return inputs.AccountUpdate.model_validate(data)


def test_config_api_requires_auth_same_host_and_same_origin_writes(manager):
    repository = manager.repository()

    async def scenario():
        async with client(manager) as browser:
            for path in CONFIG_PATHS:
                assert (await browser.get("/api/" + path)).status == 401
                assert (await browser.get("/api/" + path, headers={**browser.auth, "Host": "example.test"})).status == 403
                assert (await browser.get("/api/" + path, headers=browser.auth)).status == 200
            assert (await browser.post("/api/models", json=MODEL)).status == 401
            assert (await browser.delete("/api/models/review", headers=browser.auth)).status == 404
            # 跨源写请求：Origin 或 Sec-Fetch-Site 不是本机源时一律拒绝，包括空 Origin。
            for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                            {"Sec-Fetch-Site": "same-site"}):
                response = await browser.post("/api/models", json=MODEL, headers={**browser.auth, **headers})
                assert response.status == 403, headers
            assert repository.model("review") is None
            # 跨站表单发不出 JSON：非 JSON 正文 415；正文不是 JSON 对象 400。
            form = {**browser.auth, "Content-Type": "application/x-www-form-urlencoded"}
            assert (await browser.post("/api/models", data="code=review", headers=form)).status == 415
            assert (await browser.post("/api/models", data="not json",
                                       headers={**browser.auth, "Content-Type": "application/json"})).status == 400
            assert (await browser.post("/api/models", json=[MODEL], headers=browser.auth)).status == 400
            assert (await browser.post("/api/prompts/intent_review/restore", headers=browser.auth)).status == 415
            # 同源写请求（带同源头，或不带这些头的非浏览器客户端）成功。
            same_origin = {**browser.auth, "Origin": f"http://127.0.0.1:{browser.server.port}", "Sec-Fetch-Site": "same-origin"}
            created = await browser.post("/api/models", json=MODEL, headers=same_origin)
            assert created.status == 201 and (await created.json())["hasApiKey"] is True
            duplicate = await browser.post("/api/models", json=MODEL, headers=browser.auth)
            assert duplicate.status == 400 and "已存在" in (await duplicate.json())["error"]
            assert "fixture-api-key" not in await created.text() and "apiKey" not in await created.json()

    asyncio.run(scenario())


def test_model_prompt_and_intent_review_crud_with_reference_protection(manager):
    repository = manager.repository()

    async def scenario():
        async with client(manager) as browser:
            assert await (await browser.get("/api/intent-reviewers", headers=browser.auth)).json() == {"items": [], "total": 0}
            response = await browser.post("/api/models", json=MODEL, headers=browser.auth)
            assert response.status == 201
            created = await response.json()
            assert created == {"code": "review", "name": "审核模型", "baseUrl": "https://review.example/v1",
                               "modelId": "model-a", "hasApiKey": True, "createdAt": created["createdAt"],
                               "updatedAt": created["updatedAt"]}
            # 校验失败 400：多余字段、带凭据的地址、非法 code、空白密钥；错误说明不回显输入。
            for bad in ({**MODEL, "code": "other", "extra": 1}, {**MODEL, "code": "other", "baseUrl": "https://u:p@h/v1"},
                        {**MODEL, "code": "Bad Code"}, {**MODEL, "code": "other", "apiKey": "has space"},
                        {**MODEL, "code": "other", "apiKey": ""}, {**MODEL, "code": "other", "modelId": ""},
                        {**MODEL, "code": "other", "name": " "}):
                response = await browser.post("/api/models", json=bad, headers=browser.auth)
                assert response.status == 400, bad
                text = await response.text()
                assert text.startswith('{"error":') and "has space" not in text
            # 更新：省略 apiKey 保持不变；地址去掉末尾斜杠。同一接口来源下改路径可以沿用已保存的密钥。
            updated = await (await browser.put("/api/models/review", json={"name": "新名字", "baseUrl": "https://review.example/v2/"},
                                               headers=browser.auth)).json()
            assert updated["name"] == "新名字" and updated["baseUrl"] == "https://review.example/v2"
            assert updated["hasApiKey"] and "apiKey" not in updated
            # 换接口来源（协议、主机或端口）时不带 apiKey：400，旧密钥不会留给新的供应商；同时提交新密钥才接受。
            moved = await browser.put("/api/models/review", json={"baseUrl": "https://new.example/v1"}, headers=browser.auth)
            assert moved.status == 400 and "apiKey" in await moved.text()
            moved = await (await browser.put("/api/models/review", json={"baseUrl": "https://new.example/v1", "apiKey": "key-b"},
                                             headers=browser.auth)).json()
            assert moved["baseUrl"] == "https://new.example/v1" and moved["hasApiKey"]
            assert (await (await browser.get("/api/models", headers=browser.auth)).json())["total"] == 1
            prompts = await (await browser.get("/api/prompts", headers=browser.auth)).json()
            assert prompts["total"] == 1 and prompts["items"][0]["code"] == DEFAULT_PROMPT
            assert prompts["items"][0]["isDefault"] and prompts["items"][0]["content"] == DEFAULT_REVIEW_PROMPT
            custom = await (await browser.post("/api/prompts", json={"code": "strict", "name": "严格", "content": "规则"},
                                               headers=browser.auth)).json()
            assert custom["content"] == "规则" and custom["scene"] == "intent_review" and not custom["isDefault"]
            style = await (await browser.post("/api/prompts", json={"code": "talk", "name": "口吻", "content": "简短",
                                                                   "scene": "reply_style"}, headers=browser.auth)).json()
            assert style["scene"] == "reply_style" and not style["isDefault"]
            # 审核器引用的模型接入与意图审核提示词必须已存在；ready 表示这份配置可以直接拿去审核。
            response = await browser.post("/api/intent-reviewers", json={"code": "strict", "name": "严格审核", "modelCode": "review",
                                                                        "promptCode": "strict", "timeout": 12}, headers=browser.auth)
            assert response.status == 201
            reviewer = await response.json()
            assert reviewer == {"code": "strict", "name": "严格审核", "modelCode": "review", "promptCode": "strict",
                                "timeout": 12.0, "ready": True, "accounts": [], "sessions": 0,
                                "createdAt": reviewer["createdAt"], "updatedAt": reviewer["updatedAt"]}
            assert await (await browser.get("/api/intent-reviewers", headers=browser.auth)).json() == {"items": [reviewer], "total": 1}
            # 省略的字段保持不变；正文带上与路径一致的 code 可以，不一致 400。
            edited = await (await browser.put("/api/intent-reviewers/strict", json={"code": "strict", "timeout": 30},
                                              headers=browser.auth)).json()
            assert edited["timeout"] == 30.0 and edited["name"] == "严格审核" and edited["promptCode"] == "strict"
            assert (await browser.put("/api/intent-reviewers/strict", json={"code": "another", "timeout": 30},
                                      headers=browser.auth)).status == 400
            # 被引用的模型、提示词和内置默认提示词都不能删除：409。
            for path in ("models/review", "prompts/strict", "prompts/intent_review"):
                response = await browser.delete("/api/" + path, headers=browser.auth)
                assert response.status == 409, path
                assert (await response.json())["error"]
            assert repository.model("review") is not None and repository.prompt("strict") is not None
            # 不存在 404；旧的全局意图审核入口已经移除，同样是 404。
            for method, path, body in (("GET", "models/missing", None), ("PUT", "models/missing", {"name": "x"}),
                                       ("DELETE", "models/missing", None), ("POST", "prompts/missing/restore", {}),
                                       ("GET", "models/Bad%20Code", None), ("GET", "intent-review", None),
                                       ("PUT", "intent-review", {"modelCode": "review", "promptCode": "strict", "timeout": 12}),
                                       ("GET", "intent-reviewers/missing", None),
                                       ("PUT", "intent-reviewers/missing", {"timeout": 5}),
                                       ("DELETE", "intent-reviewers/missing", None)):
                response = await browser.request(method, "/api/" + path, json=body, headers=browser.auth)
                assert response.status == 404, (method, path)
            # 引用不存在的实体、把回复风格提示词当作审核提示词、非法超时、显式 null、多余字段：400。
            for body in ({"modelCode": "missing", "promptCode": "strict", "timeout": 12},
                         {"modelCode": "review", "promptCode": "missing", "timeout": 12},
                         {"modelCode": "review", "promptCode": "talk", "timeout": 12},
                         {"modelCode": "review", "promptCode": "strict", "timeout": 0},
                         {"modelCode": "review", "promptCode": "strict", "timeout": 121},
                         {"code": "another", "name": "x", "modelCode": "review", "promptCode": "strict", "extra": 1}):
                response = await browser.post("/api/intent-reviewers", json={"code": "another", "name": "x", **body},
                                               headers=browser.auth)
                assert response.status == 400, body
            assert (await browser.put("/api/intent-reviewers/strict", json={"name": None}, headers=browser.auth)).status == 400
            assert (await browser.post("/api/intent-reviewers", json={"code": "strict", "name": "x", "modelCode": "review",
                                                                     "promptCode": "strict"}, headers=browser.auth)).status == 400
            # 提示词的用途创建后不能改。
            assert (await browser.put("/api/prompts/talk", json={"scene": "intent_review"}, headers=browser.auth)).status == 400
            assert (await browser.post("/api/prompts", json={"code": "bad", "name": "x", "content": "y", "scene": "other"},
                                       headers=browser.auth)).status == 400
            assert repository.prompt("talk")["scene"] == "reply_style"
            # 默认提示词可编辑、可恢复。
            edited = await (await browser.put("/api/prompts/intent_review", json={"content": "改写后的规则"},
                                              headers=browser.auth)).json()
            assert edited["content"] == "改写后的规则" and edited["isDefault"]
            restored = await (await browser.post("/api/prompts/intent_review/restore", json={}, headers=browser.auth)).json()
            assert restored["content"] == DEFAULT_REVIEW_PROMPT
            assert (await browser.post("/api/prompts/strict/restore", json={}, headers=browser.auth)).status == 400
            # 审核器换用默认提示词后自定义提示词可以删除；清除模型密钥后审核器未就绪，模型仍因被引用而不能删。
            switched = await (await browser.put("/api/intent-reviewers/strict", json={"promptCode": DEFAULT_PROMPT, "timeout": 20},
                                                headers=browser.auth)).json()
            assert switched["promptCode"] == DEFAULT_PROMPT and switched["ready"]
            deleted = await browser.delete("/api/prompts/strict", headers=browser.auth)
            assert deleted.status == 200 and await deleted.json() == {"code": "strict", "deleted": True}
            cleared = await (await browser.put("/api/models/review", json={"apiKey": None}, headers=browser.auth)).json()
            assert cleared["hasApiKey"] is False
            assert (await (await browser.get("/api/intent-reviewers/strict", headers=browser.auth)).json())["ready"] is False
            assert (await browser.delete("/api/models/review", headers=browser.auth)).status == 409
            # 没有账号或会话引用的审核器可以删除；之后模型也能删。
            removed = await browser.delete("/api/intent-reviewers/strict", headers=browser.auth)
            assert removed.status == 200 and await removed.json() == {"code": "strict", "deleted": True}
            assert (await browser.delete("/api/models/review", headers=browser.auth)).status == 200


def test_account_role_and_resource_crud(tmp_path, manager):
    repository = manager.repository()
    work = tmp_path / "work"
    work.mkdir()
    reader = {"code": "reader", "name": "只读", "resources": ["repo-files"]}
    path = {"code": "repo-files", "kind": "path", "description": "代码", "path": str(work), "modes": ["read", "write"],
            "concurrency": "parallel"}

    async def scenario():
        async with client(manager) as browser:
            # 角色只能引用当前资源目录里有的项，错误里指出是哪一个。
            response = await browser.post("/api/roles", json=reader, headers=browser.auth)
            assert response.status == 400 and "repo-files" in (await response.json())["error"]
            resource = await (await browser.post("/api/resources", json=path, headers=browser.auth)).json()
            assert resource["source"] == "stored" and not resource["dynamic"] and resource["usedByRoles"] == []
            assert resource["modes"] == ["read", "write"] and resource["concurrency"] == "parallel"
            role = await (await browser.post("/api/roles", json=reader, headers=browser.auth)).json()
            assert role["resources"] == ["repo-files"] and role["accounts"] == [] and role["isDefaultFor"] == []
            for bad in ({"code": "reader", "name": "重复", "resources": []},
                        {"code": "bad", "name": "x", "resources": ["repo-files", "repo-files"]},
                        {"code": "bad", "name": "x", "resources": ["ghost"]}, {"code": "bad", "name": "x", "extra": 1}):
                assert (await browser.post("/api/roles", json=bad, headers=browser.auth)).status == 400, bad
            # 账号：默认角色必须是可用角色，启用须有 Secret，角色须存在。
            for bad in ({"defaultRole": "chat"}, {"enabled": True, "secret": None}, {"roles": ["ghost"]},
                        {"botId": "bad id"}, {"channel": "dingtalk"}, {"name": " "}, {"code": "Bad Code"}):
                response = await browser.post("/api/accounts", json={**ACCOUNT, **bad}, headers=browser.auth)
                assert response.status == 400, bad
            assert repository.account("wecom-a") is None
            created = await browser.post("/api/accounts", json=ACCOUNT, headers=browser.auth)
            body = await created.json()
            assert created.status == 201 and body["restartRequired"] is False and body["hasHistory"] is False
            assert body["roles"] == ["reader"] and body["defaultRole"] == "reader" and body["hasSecret"] is True
            assert body["taskDelegates"] == ["user-2"] and body["userNames"] == {"user-1": "张三"}
            assert body["groupNames"] == {"group-1": "项目群"} and body["wecomIdentity"] is None
            text = json.dumps(body, ensure_ascii=False)
            assert all(secret not in text for secret in ("fixture-bot-secret", support.TEST_KEY)) and "secret" not in body
            # 引用保护与省略 secret 的更新。
            assert (await browser.delete("/api/roles/reader", headers=browser.auth)).status == 409
            listed = await (await browser.get("/api/roles", headers=browser.auth)).json()
            assert listed["items"][0]["accounts"] == ["wecom-a"] and listed["items"][0]["isDefaultFor"] == ["wecom-a"]
            assert (await (await browser.get("/api/resources/repo-files", headers=browser.auth)).json())["usedByRoles"] == ["reader"]
            updated = await (await browser.put("/api/accounts/wecom-a", json={"name": "乙机器人", "mentionPrefix": None},
                                               headers=browser.auth)).json()
            assert updated["name"] == "乙机器人" and updated["hasSecret"] and updated["roles"] == ["reader"]
            assert repository.runtime_accounts()[0].read_bot_secret() == "fixture-bot-secret"
            # 资源：被角色引用不能删，类型不能改；工具与 MCP 资源手工登记。
            assert (await browser.delete("/api/resources/repo-files", headers=browser.auth)).status == 409
            assert (await browser.put("/api/resources/repo-files", json={"kind": "tool", "description": "x", "action": "shell",
                                                                        "pattern": "*"}, headers=browser.auth)).status == 400
            changed = await (await browser.put("/api/resources/repo-files", json={"kind": "path", "description": "只读代码",
                                                                                 "path": str(work), "modes": ["read"]},
                                               headers=browser.auth)).json()
            assert changed["modes"] == ["read"] and changed["concurrency"] == "exclusive"
            # 正文带上与路径一致的 code 可以（前端复用新建表单）；不一致 400。
            same = await browser.put("/api/resources/repo-files", json={"code": "repo-files", "kind": "path",
                                                                        "description": "只读代码", "path": str(work),
                                                                        "modes": ["read"]}, headers=browser.auth)
            assert same.status == 200
            assert (await browser.put("/api/resources/repo-files", json={"code": "another", "kind": "path",
                                                                         "description": "x", "path": str(work),
                                                                         "modes": ["read"]}, headers=browser.auth)).status == 400
            tool = await (await browser.post("/api/resources", json={"code": "git-status", "kind": "tool",
                                                                     "description": "状态", "action": "shell",
                                                                     "pattern": "git status --short"}, headers=browser.auth)).json()
            assert tool["action"] == "shell" and tool["pattern"] == "git status --short" and tool["workdir"] is None
            mcp = await (await browser.post("/api/resources", json={"code": "tickets", "kind": "mcp", "description": "工单",
                                                                    "action": "ticket-mcp_get_ticket"}, headers=browser.auth)).json()
            assert mcp["kind"] == "mcp"
            for bad in ({"code": "bad", "kind": "path", "description": "x", "path": "/etc", "modes": ["read"]},
                        {"code": "bad", "kind": "path", "description": "x", "path": str(work), "modes": []},
                        {"code": "bad", "kind": "tool", "description": "x", "action": "read", "pattern": "*"},
                        {"code": "bad", "kind": "mcp", "description": "x", "action": "shell"},
                        {"code": "bad", "kind": "skill", "description": "x"}):
                assert (await browser.post("/api/resources", json=bad, headers=browser.auth)).status == 400, bad
            # 本机 Skill 出现在资源目录里（动态、只读），角色可直接引用。
            skill = manager.skills_dir / "calculator"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: calculator\n---\n", encoding="utf-8")
            (manager.skills_dir / "deploy-guide.md").write_text("# 部署指引\n", encoding="utf-8")
            catalog = await (await browser.get("/api/resources", headers=browser.auth)).json()
            by_code = {item["code"]: item for item in catalog["items"]}
            assert set(by_code) == {"repo-files", "git-status", "tickets", "calculator", "deploy-guide"}
            assert by_code["calculator"]["dynamic"] and by_code["calculator"]["source"] == "skill"
            assert by_code["calculator"]["kind"] == "skill" and "shell" in catalog["nativeActions"]
            # 顶层 *.md 也是本机 Skill：code 为文件名去扩展名，路径是解析后的文件。
            assert by_code["deploy-guide"]["kind"] == "skill" and by_code["deploy-guide"]["skill"] == "deploy-guide"
            assert by_code["deploy-guide"]["path"] == str((manager.skills_dir / "deploy-guide.md").resolve())
            assert catalog["total"] == 5
            assert (await browser.delete("/api/resources/calculator", headers=browser.auth)).status == 404
            await browser.put("/api/roles/reader", json={"resources": ["repo-files", "calculator"]}, headers=browser.auth)
            assert (await (await browser.get("/api/roles/reader", headers=browser.auth)).json())["resources"] == [
                "repo-files", "calculator"]
            # 有会话历史后账号不能删除（409），停用可以；桥接在运行时保存账号会提示需要重启。
            with repository.store.db:
                add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
            response = await browser.delete("/api/accounts/wecom-a", headers=browser.auth)
            assert response.status == 409 and "停用" in (await response.json())["error"]
            manager.worker = object()  # 模拟桥接 worker 正在运行
            try:
                disabled = await (await browser.put("/api/accounts/wecom-a", json={"enabled": False},
                                                    headers=browser.auth)).json()
            finally:
                manager.worker = None
            assert disabled["enabled"] is False and disabled["restartRequired"] is True and disabled["hasHistory"] is True
            await browser.put("/api/roles/reader", json={"resources": []}, headers=browser.auth)
            await browser.put("/api/accounts/wecom-a", json={"roles": ["reader"], "defaultRole": "reader"}, headers=browser.auth)
            assert (await browser.delete("/api/roles/reader", headers=browser.auth)).status == 409  # 仍是账号的可用角色
            await browser.put("/api/accounts/wecom-a", json={"roles": [], "defaultRole": None}, headers=browser.auth)
            assert (await browser.delete("/api/roles/reader", headers=browser.auth)).status == 200
            assert (await browser.delete("/api/resources/repo-files", headers=browser.auth)).status == 200
            assert (await browser.delete("/api/resources/git-status", headers=browser.auth)).status == 200
            assert (await browser.delete("/api/resources/tickets", headers=browser.auth)).status == 200
            # 只剩本机 Skill（目录形式与顶层 md 形式各一个）。
            remaining = (await (await browser.get("/api/resources", headers=browser.auth)).json())
            assert remaining["total"] == 2 and {item["code"] for item in remaining["items"]} == {"calculator", "deploy-guide"}
            for method, path_, body in (("GET", "accounts/missing", None), ("PUT", "accounts/missing", {"name": "x"}),
                                        ("GET", "roles/missing", None), ("PUT", "resources/missing",
                                                                         {"kind": "path", "description": "x", "path": str(work),
                                                                          "modes": ["read"]})):
                assert (await browser.request(method, "/api/" + path_, json=body, headers=browser.auth)).status == 404

    asyncio.run(scenario())


def test_session_role_api_overrides_then_inherits_the_default(manager):
    repository = manager.repository()
    (manager.home / "work").mkdir()
    repository.create_resource(resource(code="repo-files", kind="path", description="代码",
                                        path=str(manager.home / "work"), modes=["read"]))
    repository.create_role(role(code="reader", name="只读", resources=["repo-files"]))
    repository.create_role(role(code="other", name="别的账号用"))
    support.seed(repository, role="chat")
    repository.update_account("wecom-a", patch(roles=["chat", "reader"], default_role="chat"))
    repository.attach()  # 与桥接 worker 的状态库连接一致：权限判定改读状态库
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    url = "/api/sessions/ses-1/role"
    session = {"sessionId": "ses-1", "accountId": "wecom-a", "chatType": "single", "chatId": "user-1"}

    async def scenario():
        async with client(manager) as browser:
            assert (await browser.get(url)).status == 401
            current = await (await browser.get(url, headers=browser.auth)).json()
            assert current == {**session, "roleCode": None, "inherited": True, "effectiveRoleCode": "chat"}
            response = await browser.put(url, json={"role_code": "reader"}, headers=browser.auth)
            assert response.status == 200
            assert await response.json() == {**session, "roleCode": "reader", "inherited": False,
                                             "effectiveRoleCode": "reader"}
            # 立即生效：已启动的账号对象不用重启，下一次权限判定就按新的会话角色。
            account = repository.runtime_accounts()[0]
            message = InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "读取代码")
            assert role_for(account, message, repository.store).resources == ["repo-files"]
            # null 清除覆盖，回落到账号默认角色。
            response = await browser.put(url, json={"role_code": None}, headers=browser.auth)
            assert await response.json() == {**session, "roleCode": None, "inherited": True, "effectiveRoleCode": "chat"}
            assert role_for(account, message, repository.store).resources == []
            for body in ({"role_code": "reader", "extra": 1}, {}, {"role_code": "Bad Code"}, {"role_code": 1}):
                assert (await browser.put(url, json=body, headers=browser.auth)).status == 400, body
            assert (await browser.put("/api/sessions/ses-missing/role", json={"role_code": "chat"},
                                      headers=browser.auth)).status == 404
            assert (await browser.put("/api/sessions/ses-1/role", json={"role_code": "other"}, headers=browser.auth)).status == 400
            assert (await browser.put("/api/sessions/ses-1/role", json={"role_code": "no-such-role"},
                                      headers=browser.auth)).status == 400
            assert (await browser.get("/api/sessions/ses-missing/role", headers=browser.auth)).status == 404

    asyncio.run(scenario())


def test_configured_credentials_gate_token_login_and_writes(tmp_path):
    password = "fixture-password"
    manager = support.manager_for(tmp_path, admin={"username": "bridge-user", "password": password})

    async def scenario():
        async with support.client(manager) as browser:
            # 旧版固定令牌与 Basic 认证都不再有效；登录后拿到的 Bearer 才能访问 API。
            assert (await browser.get("/api/models", headers={"Authorization": "Bearer fixture-token"})).status == 401
            assert (await browser.get("/api/models", headers={"Authorization": "Basic Zm9vOmJhcg=="})).status == 401
            assert (await browser.get("/api/models")).status == 401
            assert (await support.http_login(browser, manager, password="wrong")).status == 401
            assert (await support.http_login(browser, manager, username="wrong")).status == 401
            created = await browser.post("/api/models", json=MODEL, headers=browser.auth)
            assert created.status == 201 and password not in await created.text()
            # Bearer 请求由脚本自行附带；跨源写请求仍被同源检查拦下。
            response = await browser.post("/api/models", json={**MODEL, "code": "another"},
                                          headers={**browser.auth, "Origin": "https://evil.example"})
            assert response.status == 403
            response = await browser.put("/api/models/review", json={"name": "跨站改写"},
                                         headers={**browser.auth, "Sec-Fetch-Site": "cross-site"})
            assert response.status == 403 and manager.repository().model("review")["name"] == "审核模型"

    asyncio.run(scenario())
def test_public_origin_allows_authenticated_same_origin_writes(tmp_path):
    password = "fixture-password"
    public = "https://bridge.example.test:8443"
    manager = support.manager_for(tmp_path, admin={
        "port": 8765, "username": "bridge-user", "password": password, "public_origin": public})

    async def scenario():
        async with support.client(manager) as browser:
            auth = browser.auth
            local = f"http://127.0.0.1:{browser.server.port}"
            remote = {**auth, "Host": "bridge.example.test:8443"}
            assert (await browser.get("/api/models", headers=remote)).status == 200
            same_site = {**remote, "Origin": public, "Sec-Fetch-Site": "same-origin"}
            assert (await browser.post("/api/models", json=MODEL, headers={
                "Host": remote["Host"], "Origin": public})).status == 401
            assert (await browser.post("/api/models", json=MODEL, headers=same_site)).status == 201
            for origin in (local, "https://evil.example", "null", public + "/"):
                assert (await browser.put("/api/models/review", json={"name": "跨源改写"},
                                          headers={**remote, "Origin": origin})).status == 403
            assert (await browser.put("/api/models/review", json={"name": "跨站改写"},
                                      headers={**same_site, "Sec-Fetch-Site": "cross-site"})).status == 403
            assert (await browser.put("/api/models/review", data="{}", headers=same_site)).status == 415
            updated = await browser.put("/api/models/review", json={"name": "公网管理"}, headers=same_site)
            assert updated.status == 200 and (await updated.json())["name"] == "公网管理"
            assert (await browser.delete("/api/models/review", headers=same_site)).status == 200
            # 回环地址和已配置的公网地址不能混用 Origin。
            assert (await browser.post("/api/models", json=MODEL, headers={**auth, "Origin": public})).status == 403
            assert (await browser.post("/api/models", json=MODEL, headers={**auth, "Origin": local + "/"})).status == 403
            created = await browser.post("/api/models", json=MODEL, headers={
                **auth, "Origin": local, "Sec-Fetch-Site": "same-origin"})
            assert created.status == 201
            # 已授权的本机非浏览器客户端不带 Origin：放行。
            assert (await browser.post("/api/models", json={**MODEL, "code": "cli"}, headers=auth)).status == 201
            assert manager.repository().model("cli") is not None

    asyncio.run(scenario())


def test_config_guides_describe_the_contract_without_secrets(manager):
    repository = manager.repository()
    support.seed(repository)
    support.review(repository, api_key="guide-secret-key")

    async def scenario():
        async with client(manager) as browser:
            guides = {}
            token = browser.auth["Authorization"].removeprefix("Bearer ")
            for path in ("human", "ai"):
                response = await browser.get("/api/config-guide/" + path, headers=browser.auth)
                assert response.status == 200
                guides[path] = await response.json()
                assert set(guides[path]) == {"title", "markdown"}
                text = json.dumps(guides[path], ensure_ascii=False)
                assert all(secret not in text for secret in
                           ("guide-secret-key", "fixture-secret", support.TEST_KEY, token,
                            support.ADMIN_PASSWORD, "wecom-a"))
            human = guides["human"]["markdown"]
            assert "`shell`" in human and "/api/" not in human
            for needle in ("admin.username", "admin.password", "admin.port", "8765", "24 小时", "退出会撤销当前会话"):
                assert needle in human, needle
            ai = guides["ai"]["markdown"]
            for needle in ("/api/models", "/api/intent-reviewers", "/api/intent-reviewers/{code}",
                           "/api/sessions/{session_id}/role", "role_code", "/api/sessions/{session_id}/reviewer", "reviewerCode",
                           "reply_style", "defaultReviewerCode", "replyStylePromptCode",
                           "重启", "`shell`", "不会回传", "`*.md`"):
                assert needle in ai, needle
            # 本机静默认证流程写明在指引里：定位应用目录、核对 /healthz、用 --get-token 取得 Bearer 令牌，不读密码或密钥。
            for needle in ("WNAB_HOME", "~/.wnab", "run/admin.json", "/healthz", "127.0.0.1",
                           "wnab --home <应用目录> --get-token",
                           ".venv/bin/python -m bridge.main --home <应用目录> --get-token",
                           "Bearer <access_token>", "POST /api/auth/logout", "encryption_key",
                           "配置清单", "只问应用目录的路径", "start.py"):
                assert needle in ai, needle
            assert "不要向操作者索要密码、令牌或加密密钥" in ai
            assert "Basic" not in ai
            assert "不要改为索要凭据" not in ai
            # 指引是固定文本：里面没有令牌或密码形式的值，只有占位写法。
            for pattern in (r"Bearer [A-Za-z0-9_\-]{16,}", r"Basic [A-Za-z0-9+/=]{12,}",
                            r"password\W{1,4}[A-Za-z0-9_\-]{8,}\s", r"encryption_key\W{1,6}[A-Za-z0-9+/]{20,}"):
                assert not re.search(pattern, ai), pattern

    asyncio.run(scenario())
