"""管理台接口测试的公共准备：启动配置 settings.yaml、会话登录，以及状态库里的 Bot、角色、审核器与回复风格提示词。"""

import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from bridge import admin
from bridge import config_models as inputs
from bridge.settings import Settings, load_settings

# 只用于测试的固定密钥（32 字节的 Base64）；任何测试断言里都不应出现它。
TEST_KEY = base64.b64encode(bytes(range(32))).decode("ascii")
# 测试默认管理员凭据；各测试不会把这份密码写进生产配置或真实应用目录。
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "fixture-admin-password"


def settings_for(home, **extra) -> Settings:
    """写一份 settings.yaml 并加载；extra 是顶层字段（如 admin、opencode、data_root）。"""
    manager = admin.Manager(Path(home).resolve())
    manager.home.chmod(0o700)  # 应用目录须是当前用户专用的私有目录
    given_admin = extra.pop("admin", None)
    admin_config = {"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    if given_admin is not None:
        admin_config.update(given_admin)
    # 端口由测试服务器动态分配；固定默认端口等校验由 settings 相关用例单独验证。
    admin_config.setdefault("port", 8765)
    manager.path.write_text(json.dumps({"encryption_key": TEST_KEY, "admin": admin_config, **extra}),
                            encoding="utf-8")
    return load_settings(manager.path, home=manager.home)


def manager_for(home, **extra) -> admin.Manager:
    manager = admin.Manager(Path(home).resolve())
    manager.settings = settings_for(manager.home, **extra)
    return manager


async def http_login(browser, manager, *, username=None, password=None, headers=None):
    """经真实 HTTP 登录接口提交凭据；用于正常登录与错误凭据用例。"""
    config = manager.settings.admin
    body = {
        "username": config.username if username is None else username,
        "password": config.password.get_secret_value() if password is None else password,
    }
    return await browser.post("/api/auth/login", json=body, headers=headers)


async def login_headers(browser, manager) -> tuple[dict, dict]:
    """一次 HTTP 登录换取 Bearer 请求头；失败时直接把响应内容报出来。"""
    response = await http_login(browser, manager)
    assert response.status == 200, await response.text()
    payload = await response.json()
    return {"Authorization": f"Bearer {payload['access_token']}"}, payload


@asynccontextmanager
async def client_app(app, manager):
    """启动测试服务器，一次 HTTP 登录得到 Bearer 请求头，挂在 browser.auth 上。"""
    if manager.settings is None:
        manager.settings = settings_for(manager.home)
    async with TestClient(TestServer(app)) as browser:
        browser.auth, browser.login = await login_headers(browser, manager)
        yield browser


@asynccontextmanager
async def client(manager):
    if manager.settings is None:
        manager.settings = settings_for(manager.home)
    async with client_app(admin.application(manager, manager.settings), manager) as browser:
        yield browser


def seed(repository, *, code="wecom-a", bot_id="fixture-bot", secret="fixture-secret", enabled=True, role="chat",
         resources=(), **fields) -> dict:
    """登记一个 Bot 账号，并建好它可用的角色（同名角色已存在时沿用）。"""
    if repository.role(role) is None:
        repository.create_role(inputs.RoleCreate(code=role, name=role, resources=list(resources)))
    return repository.create_account(inputs.AccountCreate(code=code, name=code, botId=bot_id, secret=secret,
                                                          enabled=enabled, roles=[role], defaultRole=role, **fields))


def review(repository, *, model_id="historical-model", api_key="fixture-key", timeout=20) -> dict:
    """登记一个模型接入并选为意图审核使用的模型；提示词用内置默认。"""
    model = repository.create_model(inputs.ModelCreate(code="review-model", name="审核模型",
                                                       baseUrl="https://review.example/v1", modelId=model_id,
                                                       apiKey=api_key))
    if repository.reviewer("default") is None:
        repository.create_reviewer(inputs.ReviewerCreate(code="default", name="默认审核器", model_code="review-model",
                                                         prompt_code="intent_review", timeout=timeout))
    # 新账号不会自动获得审核器：沿用“登记完就具备审核条件”的旧约定，给还没指定审核器的账号指定它。
    for account in repository.accounts():
        if account["defaultReviewerCode"] is None:
            repository.update_account(account["code"], inputs.AccountUpdate(default_reviewer_code="default"))
    return model
