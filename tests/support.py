"""管理台接口测试的公共准备：启动配置 settings.yaml，以及状态库里的 Bot、角色、审核器与回复风格提示词。"""

import base64
import json
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from bridge import admin
from bridge import config_models as inputs
from bridge.settings import Settings, load_settings

# 只用于测试的固定密钥（32 字节的 Base64）；任何测试断言里都不应出现它。
TEST_KEY = base64.b64encode(bytes(range(32))).decode("ascii")


def settings_for(home, **extra) -> Settings:
    """写一份 settings.yaml 并加载；extra 是顶层字段（如 admin、opencode、data_root）。"""
    manager = admin.Manager(Path(home).resolve())
    manager.home.chmod(0o700)  # 应用目录须是当前用户专用的私有目录
    manager.path.write_text(json.dumps({"encryption_key": TEST_KEY, **extra}), encoding="utf-8")
    return load_settings(manager.path, home=manager.home)


def manager_for(home, **extra) -> admin.Manager:
    manager = admin.Manager(Path(home).resolve())
    manager.settings = settings_for(manager.home, **extra)
    return manager


def client(manager) -> TestClient:
    if manager.settings is None:
        manager.settings = settings_for(manager.home)
    return TestClient(TestServer(admin.application(manager, "fixture-token", manager.settings)))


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
