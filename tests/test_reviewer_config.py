"""意图审核器与回复风格的配置：旧状态库迁移、按会话与账号解析审核器、启动预检、提示词用途、引用保护与配置接口。

旧结构的运行库用临时应用目录和合成数据现造（旧版全局唯一的意图审核配置、Markdown 文件路径形式的回复风格），
不触碰真实运行库。审核器运行路径本身（每条消息取一次快照、审核记录）由 test_reviewer_runtime 覆盖。
"""

import asyncio
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import SecretStr, ValidationError

import support
from bridge import admin
from bridge import config_models as inputs
from bridge.crypto import Vault, generate_key
from bridge.domain import InboundMessage
from bridge.main import state_directory
from bridge.repository import ConfigError, Repository
from bridge.review import DEFAULT_REVIEW_PROMPT
from bridge.store import Store
from test_admin_records import add_chat, add_message

MODEL = {"code": "review-model", "name": "审核模型", "baseUrl": "https://review.example/v1", "modelId": "model-a",
         "apiKey": "fixture-api-key"}
ACCOUNT = {"code": "wecom-a", "name": "甲机器人", "botId": "bot-a", "secret": "fixture-bot-secret", "enabled": True,
           "roles": ["chat"], "defaultRole": "chat"}
BASE = 1_800_000_000.0
# 旧版（v1.0.0 重构早期）建出的配置表与 accounts 增量列，原样照抄，用来造旧结构的状态库。
LEGACY_SCHEMA = (
    """CREATE TABLE models (
        code TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL, model_id TEXT NOT NULL,
        api_key_ciphertext TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
    )""",
    """CREATE TABLE prompts (
        code TEXT PRIMARY KEY, scene TEXT NOT NULL CHECK(scene IN ('intent_review')), name TEXT NOT NULL,
        content TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
        created_at REAL NOT NULL, updated_at REAL NOT NULL
    )""",
    """CREATE TABLE intent_review (
        scene TEXT PRIMARY KEY CHECK(scene = 'intent_review'),
        model_code TEXT NOT NULL REFERENCES models(code) ON DELETE RESTRICT,
        prompt_code TEXT NOT NULL REFERENCES prompts(code) ON DELETE RESTRICT,
        timeout REAL NOT NULL CHECK(timeout > 0), updated_at REAL NOT NULL
    )""",
    """CREATE TABLE roles (
        code TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL, updated_at REAL NOT NULL
    )""",
)
LEGACY_COLUMNS = (
    ("name", "TEXT NOT NULL DEFAULT ''"), ("secret_ciphertext", "TEXT"), ("enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("mention_prefix", "TEXT"), ("default_reply_style_markdown_path", "TEXT"),
    ("default_role", "TEXT REFERENCES roles(code) ON DELETE RESTRICT"), ("created_at", "REAL"), ("updated_at", "REAL"),
)


@pytest.fixture
def manager(tmp_path):
    # Skill 目录指到临时位置：资源目录不随测试机的 ~/.agents/skills 内容变化。
    manager = support.manager_for(tmp_path)
    manager.skills_dir = tmp_path / "agents" / "skills"
    return manager


def client(manager):
    return support.client(manager)


def legacy_state(tmp_path, *, review=True) -> SimpleNamespace:
    """一个旧结构的运行库：一个启用中的老账号带会话与消息历史，回复风格是 Markdown 文件路径。

    review 为 true 时有全局唯一的一条意图审核配置（模型 old-model、提示词 strict、超时 7.5 秒）。
    """
    home = tmp_path.resolve() / "app"
    settings = support.settings_for(home)
    path = state_directory(home) / "bridge.sqlite"
    vault = Vault(support.TEST_KEY)
    with closing(Store(path)) as store, store.db:
        for statement in LEGACY_SCHEMA:
            store.db.execute(statement)
        for name, declaration in LEGACY_COLUMNS:
            store.db.execute(f"ALTER TABLE accounts ADD COLUMN {name} {declaration}")
        store.db.execute("INSERT INTO models VALUES ('old-model','旧模型','https://old.example/v1','old-id',?,1,1)",
                         (vault.encrypt("old-key"),))
        store.db.execute("INSERT INTO prompts VALUES ('intent_review','intent_review','默认意图审核提示词',?,1,1,1)",
                         ("改过的默认正文",))
        store.db.execute("INSERT INTO prompts VALUES ('strict','intent_review','严格','自定义规则',0,1,1)")
        store.db.execute("""
            INSERT INTO accounts(id,channel,bot_id,name,secret_ciphertext,enabled,default_reply_style_markdown_path,
                                 created_at,updated_at)
            VALUES ('wecom-old','wecom','bot-old','老账号',?,1,'/somewhere/style.md',1,1)
        """, (vault.encrypt("bot-secret"),))
        if review:
            store.db.execute("INSERT INTO intent_review VALUES ('intent_review','old-model','strict',7.5,1)")
        add_chat(store, "wecom-old", "single", "user-1", "ses-old")
        add_message(store, 1, "wecom-old", BASE)
    return SimpleNamespace(home=home, settings=settings, path=path, skills=home / "skills")


def open_repository(state) -> Repository:
    return Repository.open(state.path, Vault(support.TEST_KEY), root=state.settings.root, app_home=state.home,
                           skills_dir=state.skills)


def tables(path) -> set[str]:
    with closing(sqlite3.connect(path)) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def review_setup(repository, message) -> tuple | None:
    """这条消息实际会用到的审核配置；解析不到审核器时为 None。"""
    snapshot = repository.review_snapshot(message)
    if snapshot is None:
        return None
    return (snapshot.reviewer_code, snapshot.reviewer_name, snapshot.model_code, snapshot.prompt_code,
            snapshot.model_id, snapshot.prompt, snapshot.timeout, snapshot.api_key)


# ------------------------------------------------------------------ 旧状态库迁移 ----
def test_legacy_review_config_migrates_once_into_the_default_reviewer(tmp_path):
    state = legacy_state(tmp_path)
    message = InboundMessage("wecom-old", "m2", "single", "user-1", "user-1", "你好")
    # 升级前就开着的另一个连接（外键检查开着）：升级后它看到的是重建的 prompts，外键照常拦。
    stale = sqlite3.connect(state.path, timeout=2)
    try:
        stale.execute("PRAGMA foreign_keys=ON")
        assert [row[0] for row in stale.execute("SELECT code FROM prompts")] == ["intent_review", "strict"]
        repository = open_repository(state)
        try:
            reviewer = repository.reviewer("default")
            assert (reviewer["modelCode"], reviewer["promptCode"], reviewer["timeout"], reviewer["ready"]) == (
                "old-model", "strict", 7.5, True)
            assert [item["code"] for item in repository.reviewers()] == ["default"]  # 只迁真实存在的那一条，不凭空多造
            # 原有账号被指定到迁出的审核器：审核行为、模型接入与提示词正文都不变。
            assert repository.account("wecom-old")["defaultReviewerCode"] == "default"
            assert review_setup(repository, message) == (
                "default", "默认审核器", "old-model", "strict", "old-id", "自定义规则", 7.5, "old-key")
            assert repository.has_ready_reviewer(repository.runtime_accounts()) is True
            # 提示词一行不少，改过的默认正文不被出厂内容盖掉；scene 现在允许回复风格。
            assert [(item["code"], item["content"], item["isDefault"]) for item in repository.prompts()] == [
                ("intent_review", "改过的默认正文", True), ("strict", "自定义规则", False)]
            repository.create_prompt(inputs.PromptCreate(code="talk", name="口吻", scene="reply_style", content="简短"))
            # 旧表与旧的回复风格文件路径列只是迁移来源：迁完即删。业务历史原样保留。
            assert "intent_review" not in tables(state.path)
            columns = {row[1] for row in repository.db.execute("PRAGMA table_info(accounts)")}
            assert {"default_reviewer_code", "reply_style_prompt_code"} <= columns
            if sqlite3.sqlite_version_info >= (3, 35, 0):  # 更老的 SQLite 删不了列，留着也不读
                assert "default_reply_style_markdown_path" not in columns
            assert repository.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 1
            assert repository.db.execute("SELECT session_id FROM chats").fetchone()[0] == "ses-old"
            assert repository.db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert repository.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1  # 升级后本连接的外键检查已恢复
            # 引用按表名落到重建后的表：两个连接上，删掉仍被引用的提示词、模型都拦下。
            for sql in ("DELETE FROM prompts WHERE code='strict'", "DELETE FROM models WHERE code='old-model'"):
                with pytest.raises(sqlite3.IntegrityError), repository.store.db:
                    repository.store.db.execute(sql)
                with pytest.raises(sqlite3.IntegrityError):
                    stale.execute(sql)
                stale.rollback()  # 失败的语句留下未结束的写事务，先回滚再试下一条
            # 再启动不会重复迁移：审核器还是那一个，提示词表不再重建。
            repository.close()
            again = open_repository(state)
            try:
                assert [item["code"] for item in again.reviewers()] == ["default"]
                assert "reply_style" in again.db.execute(
                    "SELECT sql FROM sqlite_master WHERE name='prompts'").fetchone()[0]
                # 操作者清掉默认审核器后重启不会补回：旧来源已经删了，账号上清掉的选择也保持清空。
                again.update_account("wecom-old", inputs.AccountUpdate(default_reviewer_code=None))
                again.delete_reviewer("default")
            finally:
                again.close()
            final = open_repository(state)
            try:
                assert final.reviewers() == [] and final.account("wecom-old")["defaultReviewerCode"] is None
                assert review_setup(final, message) is None
                assert final.has_ready_reviewer(final.runtime_accounts()) is False
            finally:
                final.close()
        finally:
            repository.close()
    finally:
        stale.close()


def test_concurrent_starts_upgrade_a_legacy_state_once(tmp_path):
    state = legacy_state(tmp_path)
    errors = []
    ready = threading.Barrier(3)

    def start():
        try:
            ready.wait()
            repository = open_repository(state)
            try:
                repository.reviewers()
            finally:
                repository.close()
        except Exception as error:  # 带回主线程断言；任何一个启动失败都算迁移有问题。
            errors.append(repr(error))

    workers = [threading.Thread(target=start) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)
    assert errors == []
    repository = open_repository(state)
    try:
        # 表与列的现状在写锁内读：同时启动不会重复加列，也不会留下半升级的状态。
        assert [item["code"] for item in repository.reviewers()] == ["default"]
        assert [row[1] for row in repository.db.execute("PRAGMA table_info(accounts)")].count("default_reviewer_code") == 1
        assert repository.db.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        repository.close()


def test_legacy_state_without_review_config_gains_no_reviewer_and_keeps_dirty_history(tmp_path):
    state = legacy_state(tmp_path, review=False)
    with closing(sqlite3.connect(state.path)) as db:
        # 业务表里早年留下的悬空引用：与这次升级无关，升级既不替它负责，也不顺手删掉。
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO inbox(seq,account_id,message_id,chat_type,chat_id,payload,received) "
                   "VALUES (9,'ghost','m9','single','u9','{}',9)")
        db.commit()
    repository = open_repository(state)
    try:
        assert repository.reviewers() == []  # 旧库没有配置过审核：不伪造审核器回填
        assert repository.account("wecom-old")["defaultReviewerCode"] is None
        assert review_setup(repository, InboundMessage("wecom-old", "m2", "single", "user-1", "user-1", "你好")) is None
        assert repository.has_ready_reviewer(repository.runtime_accounts()) is False
        assert repository.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 2
        assert [(row[0], row[2]) for row in repository.db.execute("PRAGMA foreign_key_check")] == [("inbox", "accounts")]
    finally:
        repository.close()


def test_legacy_review_config_with_a_dangling_reference_rolls_the_whole_upgrade_back(tmp_path):
    state = legacy_state(tmp_path, review=False)
    with closing(sqlite3.connect(state.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO intent_review VALUES ('intent_review','old-model','vanished',7.5,1)")
        db.commit()
    with pytest.raises(ValueError, match="旧版意图审核配置"):
        open_repository(state)
    # 升级是一个事务：迁不动就整体回滚，状态库保持打开前的样子，既不丢旧配置也不留半截新表。
    with closing(sqlite3.connect(state.path)) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"intent_review", "models", "prompts"} <= names
        assert not {"intent_reviewers", "session_reviewers"} & names
        assert "reply_style" not in db.execute("SELECT sql FROM sqlite_master WHERE name='prompts'").fetchone()[0]
        assert "default_reply_style_markdown_path" in {row[1] for row in db.execute("PRAGMA table_info(accounts)")}
        assert db.execute("SELECT model_code, prompt_code FROM intent_review").fetchone() == ("old-model", "vanished")


# ------------------------------------------------------- 按会话与账号解析审核器 ----
def test_snapshot_follows_the_session_override_then_the_bot_default_and_fails_closed(manager):
    repository = manager.repository()
    for code, model_id in (("base", "base-id"), ("fast", "fast-id")):
        repository.create_model(inputs.ModelCreate(code=code, name=code, baseUrl=f"https://{code}.example/v1",
                                                   modelId=model_id, apiKey=f"key-{code}"))
    repository.create_prompt(inputs.PromptCreate(code="strict", name="严格", content="严格规则"))
    repository.create_reviewer(inputs.ReviewerCreate(code="base", name="基础审核", model_code="base",
                                                     prompt_code="intent_review", timeout=20))
    repository.create_reviewer(inputs.ReviewerCreate(code="strict", name="严格审核", model_code="fast",
                                                     prompt_code="strict", timeout=5))
    support.seed(repository, role="chat")  # wecom-a 启用，还没指定审核器
    support.seed(repository, code="wecom-b", bot_id="bot-b", role="chat")
    repository.update_account("wecom-a", inputs.AccountUpdate(default_reviewer_code="base"))
    direct = InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "你好")
    group = InboundMessage("wecom-a", "m2", "group", "team", "user-1", "你好")
    other = InboundMessage("wecom-b", "m3", "single", "user-1", "user-1", "你好")
    inherited = ("base", "基础审核", "base", "intent_review", "base-id", DEFAULT_REVIEW_PROMPT, 20.0, "key-base")
    # Bot 的默认审核器对它下面的所有会话生效；另一个 Bot 没指定审核器，解析不到，不放行。
    assert review_setup(repository, direct) == review_setup(repository, group) == inherited
    assert review_setup(repository, other) is None

    # 会话覆盖优先于 Bot 默认，只影响那一个会话。
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    assert repository.set_session_reviewer("ses-1", "strict")["effectiveReviewerCode"] == "strict"
    assert review_setup(repository, direct) == ("strict", "严格审核", "fast", "strict", "fast-id", "严格规则", 5.0, "key-fast")
    assert review_setup(repository, group) == inherited
    # Bot 没设默认审核器时会话覆盖照样生效；同账号的其他会话仍然解析不到。
    with repository.store.db:
        add_chat(repository.store, "wecom-b", "group", "team", "ses-2")
    repository.set_session_reviewer("ses-2", "strict")
    assert review_setup(repository, InboundMessage("wecom-b", "m4", "group", "team", "user-1", "你好"))[0] == "strict"
    assert review_setup(repository, other) is None

    # 清除覆盖回落到 Bot 默认；换默认审核器、改审核器的模型与超时都是下一次快照就生效，不用重启。
    repository.set_session_reviewer("ses-1", None)
    assert review_setup(repository, direct) == inherited
    repository.update_account("wecom-a", inputs.AccountUpdate(default_reviewer_code="strict"))
    assert review_setup(repository, direct)[0] == "strict"
    repository.update_reviewer("strict", inputs.ReviewerUpdate(model_code="base", timeout=9))
    assert review_setup(repository, direct) == ("strict", "严格审核", "base", "strict", "base-id", "严格规则", 9.0, "key-base")
    # 模型接入清掉 API Key 后这条路径不再可用；不存在或不属于该场景的提示词同样解析不到。
    repository.update_model("base", inputs.ModelUpdate(api_key=None))
    assert review_setup(repository, direct) is None
    repository.update_model("base", inputs.ModelUpdate(api_key=SecretStr("key-again")))
    repository.update_prompt("strict", inputs.PromptUpdate(content="新规则"))
    assert review_setup(repository, direct)[5:7] == ("新规则", 9.0)

    # 外键兜底：绕过仓储直接删被账号、会话或审核器引用的行都不行。
    for sql in ("DELETE FROM intent_reviewers WHERE code='strict'", "DELETE FROM prompts WHERE code='strict'",
                "DELETE FROM models WHERE code='base'"):
        with pytest.raises(sqlite3.IntegrityError), repository.store.db:
            repository.store.db.execute(sql)


def test_has_ready_reviewer_counts_enabled_bots_and_accepts_a_session_override(manager):
    repository = manager.repository()
    support.seed(repository, role="chat")
    support.review(repository)
    repository.update_account("wecom-a", inputs.AccountUpdate(default_reviewer_code=None))  # 启用的账号没有默认审核器
    support.seed(repository, code="wecom-b", bot_id="bot-b", role="chat", enabled=False)
    repository.update_account("wecom-b", inputs.AccountUpdate(default_reviewer_code="default"))
    accounts = repository.runtime_accounts()
    # 只统计启用的账号：停用的 Bot 配好了不算数；启用的 Bot 没有任何可用的审核路径就不就绪。
    assert repository.has_ready_reviewer(accounts) is False
    assert repository.has_ready_reviewer([]) is False
    # Bot 没设默认审核器，但它的一个会话有有效覆盖：这个 Bot 就能把消息交给审核器。
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    repository.set_session_reviewer("ses-1", "default")
    assert repository.has_ready_reviewer(accounts) is True
    # 审核器用的模型接入没有 API Key：这条路径不算可用。
    repository.update_model("review-model", inputs.ModelUpdate(api_key=None))
    assert repository.reviewer("default")["ready"] is False
    assert repository.has_ready_reviewer(accounts) is False
    repository.update_model("review-model", inputs.ModelUpdate(api_key=SecretStr("key-again")))
    assert repository.has_ready_reviewer(accounts) is True
    # 密文解不开（换了加密密钥）时不按“密文非空”算可用，而是点名审核器与模型报错。
    wrong_key = Repository(repository.store, Vault(generate_key()), root=manager.settings.root, app_home=manager.home,
                           skills_dir=manager.skills_dir)
    with pytest.raises(ConfigError, match="审核器 default.*review-model"):
        wrong_key.has_ready_reviewer(accounts)
    with pytest.raises(ConfigError, match="审核器 default.*review-model"):
        wrong_key.reviewers()


# --------------------------------------------------------------- 提示词用途 ----
def test_prompt_scene_is_fixed_at_creation_and_bindings_check_it(manager):
    repository = manager.repository()
    repository.create_model(inputs.ModelCreate(**{"code": "review-model", "name": "审核模型",
                                                  "baseUrl": "https://review.example/v1", "modelId": "model-a",
                                                  "apiKey": "fixture-api-key"}))
    assert repository.create_prompt(inputs.PromptCreate(code="rules", name="规则", content="审核规则"))["scene"] == "intent_review"
    repository.create_prompt(inputs.PromptCreate(code="talk", name="口吻", scene="reply_style", content="简短"))
    # 用途只能取两种，创建后不能改。
    with pytest.raises(ValidationError):
        inputs.PromptCreate(code="bad", name="x", content="y", scene="other")
    with pytest.raises(ValidationError):
        inputs.PromptUpdate(scene="reply_style")
    assert repository.update_prompt("rules", inputs.PromptUpdate(content="新规则"))["scene"] == "intent_review"
    # 审核器只能引用意图审核提示词。
    for changes, needle in (({"prompt_code": "talk"}, "回复风格提示词"), ({"prompt_code": "missing"}, "不存在"),
                            ({"model_code": "missing"}, "不存在")):
        with pytest.raises(ConfigError, match=needle):
            repository.create_reviewer(inputs.ReviewerCreate(code="bad", name="x", **{
                "model_code": "review-model", "prompt_code": "rules", **changes}))
    assert repository.reviewers() == []
    repository.create_reviewer(inputs.ReviewerCreate(code="base", name="基础审核", model_code="review-model",
                                                     prompt_code="rules"))
    with pytest.raises(ConfigError, match="回复风格提示词"):
        repository.update_reviewer("base", inputs.ReviewerUpdate(prompt_code="talk"))
    # Bot 的回复风格只能绑定回复风格提示词。
    support.seed(repository, role="chat")
    for changes, needle in (({"reply_style_prompt_code": "rules"}, "只能绑定回复风格"),
                            ({"reply_style_prompt_code": "missing"}, "不存在"),
                            ({"default_reviewer_code": "missing"}, "不存在的审核器")):
        with pytest.raises(ConfigError, match=needle):
            repository.update_account("wecom-a", inputs.AccountUpdate(**changes))
    with pytest.raises(ConfigError, match="只能绑定回复风格"):
        repository.create_account(inputs.AccountCreate(code="wecom-b", name="乙", botId="bot-b", secret="s",
                                                       roles=["chat"], reply_style_prompt_code="rules"))
    assert repository.reply_style_prompt("wecom-a") is None
    repository.update_account("wecom-a", inputs.AccountUpdate(reply_style_prompt_code="talk"))
    # 正文每次用时读当前的：改了提示词，下一次执行任务就是新正文。
    assert repository.reply_style_prompt("wecom-a") == "简短"
    repository.update_prompt("talk", inputs.PromptUpdate(content="更简短"))
    assert repository.reply_style_prompt("wecom-a") == "更简短"
    assert repository.reply_style_prompt("missing") is None
    # 绑定期间提示词删不掉；解除绑定后可以删。
    with pytest.raises(sqlite3.IntegrityError), repository.store.db:
        repository.store.db.execute("DELETE FROM prompts WHERE code='talk'")
    with pytest.raises(ConfigError, match="回复风格"):
        repository.delete_prompt("talk")
    repository.update_account("wecom-a", inputs.AccountUpdate(reply_style_prompt_code=None))
    assert repository.reply_style_prompt("wecom-a") is None
    assert repository.delete_prompt("talk") is None and repository.prompt("talk") is None


# --------------------------------------------------------------- 配置接口 ----
def test_session_reviewer_api_overrides_then_inherits_and_protects_referenced_reviewers(manager):
    repository = manager.repository()
    support.seed(repository, role="chat")
    support.review(repository)  # default 审核器 + 模型接入，并指定给账号 wecom-a
    repository.create_prompt(inputs.PromptCreate(code="strict", name="严格", content="规则"))
    repository.create_reviewer(inputs.ReviewerCreate(code="strict", name="严格审核", model_code="review-model",
                                                     prompt_code="strict", timeout=5))
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    url = "/api/sessions/ses-1/reviewer"
    session = {"sessionId": "ses-1", "accountId": "wecom-a", "chatType": "single", "chatId": "user-1"}
    message = InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "读取代码")

    async def scenario():
        async with client(manager) as browser:
            assert (await browser.get(url)).status == 401
            current = await (await browser.get(url, headers=browser.auth)).json()
            assert current == {**session, "reviewerCode": None, "inherited": True, "effectiveReviewerCode": "default"}
            response = await browser.put(url, json={"reviewerCode": "strict"}, headers=browser.auth)
            assert response.status == 200
            assert await response.json() == {**session, "reviewerCode": "strict", "inherited": False,
                                             "effectiveReviewerCode": "strict"}
            # 立即生效：下一次审核就按会话覆盖的审核器。
            assert repository.review_snapshot(message).reviewer_code == "strict"
            response = await browser.put(url, json={"reviewer_code": None}, headers=browser.auth)  # 也接受 snake_case
            assert await response.json() == {**session, "reviewerCode": None, "inherited": True,
                                             "effectiveReviewerCode": "default"}
            assert repository.review_snapshot(message).reviewer_code == "default"
            for body in ({"reviewerCode": "strict", "extra": 1}, {}, {"reviewerCode": "Bad Code"}, {"reviewerCode": 1}):
                assert (await browser.put(url, json=body, headers=browser.auth)).status == 400, body
            assert (await browser.put("/api/sessions/ses-missing/reviewer", json={"reviewerCode": "strict"},
                                      headers=browser.auth)).status == 404
            assert (await browser.put(url, json={"reviewerCode": "no-such-reviewer"}, headers=browser.auth)).status == 400
            assert (await browser.get("/api/sessions/ses-missing/reviewer", headers=browser.auth)).status == 404
            # 被账号默认引用、或被会话覆盖引用的审核器都不能删（409），错误里说明被谁引用。
            await browser.put(url, json={"reviewerCode": "strict"}, headers=browser.auth)
            response = await browser.delete("/api/intent-reviewers/default", headers=browser.auth)
            assert response.status == 409 and "默认审核器" in (await response.json())["error"]
            assert {item["code"]: (item["accounts"], item["sessions"]) for item in
                    (await (await browser.get("/api/intent-reviewers", headers=browser.auth)).json())["items"]} == {
                "default": (["wecom-a"], 0), "strict": ([], 1)}
            await browser.put("/api/accounts/wecom-a", json={"defaultReviewerCode": None}, headers=browser.auth)
            response = await browser.delete("/api/intent-reviewers/strict", headers=browser.auth)
            assert response.status == 409 and "会话" in (await response.json())["error"]  # 只剩会话覆盖在引用
            await browser.put(url, json={"reviewerCode": None}, headers=browser.auth)
            for code in ("default", "strict"):
                removed = await browser.delete("/api/intent-reviewers/" + code, headers=browser.auth)
                assert removed.status == 200 and await removed.json() == {"code": code, "deleted": True}
            assert await (await browser.get("/api/intent-reviewers", headers=browser.auth)).json() == {"items": [], "total": 0}

    asyncio.run(scenario())


def test_account_api_binds_reviewer_and_reply_style_and_rejects_the_old_file_path(manager):
    repository = manager.repository()

    async def scenario():
        async with client(manager) as browser:
            await browser.post("/api/models", json=MODEL, headers=browser.auth)
            await browser.post("/api/prompts", json={"code": "talk", "name": "口吻", "content": "简短",
                                                     "scene": "reply_style"}, headers=browser.auth)
            await browser.post("/api/roles", json={"code": "chat", "name": "对话"}, headers=browser.auth)
            await browser.post("/api/intent-reviewers", json={"code": "base", "name": "基础审核", "modelCode": "review-model",
                                                              "promptCode": "intent_review"}, headers=browser.auth)
            # 新账号不会自动获得审核器；旧的回复风格文件路径字段不再接受，也不再返回。
            created = await browser.post("/api/accounts", json=ACCOUNT, headers=browser.auth)
            assert created.status == 201
            account = await created.json()
            assert account["defaultReviewerCode"] is None and account["replyStylePromptCode"] is None
            assert "defaultReplyStyleMarkdownPath" not in account
            rejected = await browser.post("/api/accounts", json={**ACCOUNT, "code": "wecom-b", "botId": "bot-b",
                                                                 "defaultReplyStyleMarkdownPath": "/somewhere/style.md"},
                                          headers=browser.auth)
            assert rejected.status == 400 and "defaultReplyStyleMarkdownPath" in (await rejected.json())["error"]
            assert (await browser.put("/api/accounts/wecom-a", json={"defaultReplyStyleMarkdownPath": None},
                                      headers=browser.auth)).status == 400
            # 引用必须存在，用途要相符。
            for body, needle in (({"defaultReviewerCode": "missing"}, "不存在的审核器"),
                                 ({"replyStylePromptCode": "intent_review"}, "只能绑定回复风格"),
                                 ({"replyStylePromptCode": "missing"}, "不存在")):
                response = await browser.put("/api/accounts/wecom-a", json=body, headers=browser.auth)
                assert response.status == 400 and needle in (await response.json())["error"], body
            saved = await (await browser.put("/api/accounts/wecom-a", json={"defaultReviewerCode": "base",
                                                                            "replyStylePromptCode": "talk"}, headers=browser.auth)).json()
            assert (saved["defaultReviewerCode"], saved["replyStylePromptCode"]) == ("base", "talk")
            # 审核器与回复风格每次使用时读状态库：改绑不用重启桥接。
            assert saved["connectionChanged"] is False and saved["restartRequired"] is False
            assert repository.reply_style_prompt("wecom-a") == "简短"
            message = InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "你好")
            assert repository.review_snapshot(message).reviewer_code == "base"
            reviewer = await (await browser.get("/api/intent-reviewers/base", headers=browser.auth)).json()
            assert reviewer["accounts"] == ["wecom-a"] and reviewer["sessions"] == 0 and reviewer["ready"] is True
            # 账号绑定的回复风格提示词不能删；解除绑定后可以删。
            response = await browser.delete("/api/prompts/talk", headers=browser.auth)
            assert response.status == 409 and "回复风格" in (await response.json())["error"]
            await browser.put("/api/accounts/wecom-a", json={"replyStylePromptCode": None}, headers=browser.auth)
            assert repository.reply_style_prompt("wecom-a") is None
            assert (await browser.delete("/api/prompts/talk", headers=browser.auth)).status == 200

    asyncio.run(scenario())
