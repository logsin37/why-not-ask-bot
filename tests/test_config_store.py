"""状态库里的配置：加解密、启动配置、默认提示词、引用保护、审核快照、会话角色回落与关系表约束。"""

import asyncio
import base64
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr, ValidationError

import support
from bridge import config_models as inputs
from bridge import main
from bridge import review as review_module
from bridge.crypto import CryptoError, Vault, generate_key, parse_key
from bridge.domain import InboundMessage, RoleBinding
from bridge.main import state_directory
from bridge.policy import ResourceDecision, current_access, execution_scope, make_permissions, role_for
from bridge.repository import CONFIG_TABLES, ConfigError, NotFound, Repository, Restricted
from bridge.review import DEFAULT_REVIEW_PROMPT, Reviewer
from bridge.settings import Settings, load_settings
from bridge.service import Bridge
from bridge.store import Store
from test_admin_records import add_account, add_chat, add_task
from test_rbac import RecordingOpenCode, effect

BASE = 1_800_000_000.0
REVIEW = {"model_code": "review", "prompt_code": "intent_review"}
RESTRICTED_REFERENCES = {("intent_reviewers", "models"), ("intent_reviewers", "prompts"),
                         ("session_reviewers", "intent_reviewers"), ("accounts", "intent_reviewers"), ("accounts", "prompts"),
                         ("session_roles", "roles"), ("accounts", "roles"), ("account_roles", "roles")}


def open_repository(path, home, settings, skills):
    return Repository.open(path, Vault(support.TEST_KEY), root=settings.root, app_home=settings.home, skills_dir=skills)


@pytest.fixture
def env(tmp_path):
    """一个带状态库配置的应用目录；Skill 目录用临时目录，不读真实的 ~/.agents。"""
    home = tmp_path.resolve() / "app"
    settings = support.settings_for(home)
    path = state_directory(home) / "bridge.sqlite"
    skills = tmp_path.resolve() / "agents" / "skills"  # 与应用目录（data_root）平级，对应真实的 ~/.agents/skills
    repository = open_repository(path, home, settings, skills).attach()
    return SimpleNamespace(home=home, settings=settings, path=path, skills=skills, repository=repository)


def model(code="review", **changes):
    return inputs.ModelCreate.model_validate({
        "code": code, "name": "审核模型", "baseUrl": "https://review.example/v1", "modelId": "model-a",
        "apiKey": "key-a", **changes})


def path_resource(code, path, modes=("read",), **extra):
    return inputs.PathResourceCreate(code=code, kind="path", description="资料", path=str(path), modes=list(modes), **extra)


def install_skill(env, name="calculator"):
    (env.skills / name).mkdir(parents=True)
    (env.skills / name / "SKILL.md").write_text("---\nname: calculator\n---\n", encoding="utf-8")


def bind_reviewer(repository, code="default", name="默认审核器", **changes) -> dict:
    """建一个用 REVIEW 的模型接入与默认提示词的审核器，并指定给账号 wecom-a（还没有这个账号就先登记）。"""
    if repository.account("wecom-a") is None:
        support.seed(repository, role="chat")
    if repository.reviewer(code) is None:
        repository.create_reviewer(inputs.ReviewerCreate(code=code, name=name, **{**REVIEW, **changes}))
    return repository.update_account("wecom-a", inputs.AccountUpdate(default_reviewer_code=code))


def test_vault_roundtrip_rejects_wrong_key_and_tampering():
    vault = Vault(generate_key())
    token = vault.encrypt("sk-secret-值")
    assert vault.decrypt(token) == "sk-secret-值" and "sk-secret" not in token
    assert vault.encrypt("same") != vault.encrypt("same")  # 每次随机 nonce：同一明文的密文不同
    with pytest.raises(CryptoError, match="密钥与保存时不一致"):
        Vault(generate_key()).decrypt(token)
    with pytest.raises(CryptoError):
        vault.decrypt(token[:-4] + "AAAA")
    with pytest.raises(CryptoError):
        vault.decrypt("not base64!")
    with pytest.raises(CryptoError):
        vault.decrypt(base64.b64encode(base64.b64decode(token)[:8]).decode())
    key = base64.b64encode(bytes(range(32))).decode("ascii")
    assert parse_key(key) == bytes(range(32)) and len(parse_key(generate_key())) == 32
    for bad in ("", "abc", base64.b64encode(bytes(31)).decode(), base64.b64encode(bytes(33)).decode(),
                key[:-1], key + "\n", key.replace("=", ""), key + "=", 12345):
        with pytest.raises(CryptoError):
            Vault(bad)
    assert "sk-secret" not in repr(vault)


def test_settings_hold_only_startup_keys_and_require_a_strict_encryption_key(tmp_path):
    home = tmp_path.resolve()
    admin = {"username": support.ADMIN_USERNAME, "password": support.ADMIN_PASSWORD}
    settings = Settings.model_validate({"encryption_key": support.TEST_KEY, "admin": admin}, context={"home": home})
    assert set(Settings.model_fields) == {"data_root", "admin", "opencode", "parallel_tasks", "encryption_key"}
    assert settings.root == home and settings.home == home and settings.parallel_tasks == 4
    assert settings.admin.port == 8765 and settings.admin.username == support.ADMIN_USERNAME
    assert support.ADMIN_PASSWORD not in repr(settings.admin)  # 管理密码不进 repr
    assert "encryption_key" not in settings.model_dump(mode="json") and support.TEST_KEY not in repr(settings)
    for data in ({}, {"encryption_key": support.TEST_KEY},
                 {"encryption_key": support.TEST_KEY, "admin": None},
                 {"encryption_key": support.TEST_KEY, "admin": {"username": "admin"}},
                 {"encryption_key": support.TEST_KEY, "admin": {"password": "secret"}},
                 {"encryption_key": support.TEST_KEY, "admin": {"username": None, "password": "secret"}},
                 {"encryption_key": support.TEST_KEY, "admin": {"username": "admin", "password": None}},
                 {"encryption_key": support.TEST_KEY, "admin": {**admin, "port": 0}},
                 {"encryption_key": support.TEST_KEY, "admin": admin, "accounts": []},
                 {"encryption_key": support.TEST_KEY, "admin": admin, "classifier": {"model": "x"}},
                 {"encryption_key": "short", "admin": admin},
                 {"encryption_key": support.TEST_KEY, "admin": admin, "data_root": "/etc"}):
        with pytest.raises(ValidationError):
            Settings.model_validate(data, context={"home": home})
    loaded = support.settings_for(tmp_path / "other", data_root=str(tmp_path / "data"), parallel_tasks=2)
    assert loaded.root == tmp_path / "data" and loaded.parallel_tasks == 2 and loaded.source_path.is_file()

    broken = tmp_path / "broken"
    broken.mkdir(mode=0o700)
    (broken / "config").mkdir(mode=0o700)
    weak = support.TEST_KEY[:-2]
    (broken / "config" / "settings.yaml").write_text(
        f"encryption_key: {weak}\nadmin:\n  username: a:b\n  password: fixture\n", encoding="utf-8")
    with pytest.raises(ValueError) as error:
        load_settings(broken / "config" / "settings.yaml", home=broken)
    # 校验错误只报字段与说明，不回显文件内容。
    assert "encryption_key" in str(error.value) and weak not in str(error.value) and support.TEST_KEY not in repr(error.value)


def test_default_prompt_is_seeded_editable_restorable_and_never_deletable(env):
    repository = env.repository
    prompt = repository.prompt("intent_review")
    assert prompt["isDefault"] and prompt["content"] == DEFAULT_REVIEW_PROMPT and prompt["scene"] == "intent_review"
    repository.update_prompt("intent_review", inputs.PromptUpdate(content="# 我的审核规则"))
    reopened = open_repository(env.path, env.home, env.settings, env.skills)
    try:
        # 再次启动（迁移）不会用出厂内容盖掉已编辑的默认提示词，只保证它仍标记为内置默认。
        assert reopened.prompt("intent_review")["content"] == "# 我的审核规则"
        assert reopened.prompt("intent_review")["isDefault"]
        with pytest.raises(Restricted, match="不能删除"):
            reopened.delete_prompt("intent_review")
        assert reopened.restore_prompt("intent_review")["content"] == DEFAULT_REVIEW_PROMPT
    finally:
        reopened.close()
    with pytest.raises(ConfigError, match="已存在"):
        repository.create_prompt(inputs.PromptCreate(code="intent_review", name="重复", content="x"))
    repository.create_prompt(inputs.PromptCreate(code="strict", name="严格", content="规则"))
    with pytest.raises(ConfigError, match="只有内置默认提示词"):
        repository.restore_prompt("strict")
    assert repository.delete_prompt("strict") is None and repository.prompt("strict") is None
    with pytest.raises(ConfigError):
        repository.delete_prompt("missing")
    with pytest.raises(ValidationError):
        inputs.PromptCreate.model_validate({"code": "blank", "name": "空", "content": "   "})


def test_referenced_configuration_cannot_be_deleted(env):
    repository = env.repository
    repository.create_model(model())
    repository.create_prompt(inputs.PromptCreate(code="strict", name="严格", content="规则"))
    repository.create_prompt(inputs.PromptCreate(code="casual", name="随和", content="松一点", scene="reply_style"))
    strict = repository.create_reviewer(inputs.ReviewerCreate(
        code="strict", name="严格", model_code="review", prompt_code="strict", timeout=5))
    assert (strict["modelCode"], strict["promptCode"], strict["timeout"], strict["ready"]) == ("review", "strict", 5.0, True)
    with pytest.raises(Restricted, match="正被意图审核使用"):
        repository.delete_model("review")
    with pytest.raises(Restricted, match="正被意图审核使用"):
        repository.delete_prompt("strict")

    work = env.home / "work"
    work.mkdir()
    repository.create_resource(path_resource("repo-files", work, ("read", "write")))
    repository.create_role(inputs.RoleCreate(code="reader", name="只读", resources=["repo-files"]))
    with pytest.raises(Restricted, match="正被角色引用"):
        repository.delete_resource("repo-files")
    repository.create_role(inputs.RoleCreate(code="chat", name="对话"))
    support.seed(repository, role="chat")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader"], default_role="reader"))
    with pytest.raises(Restricted, match="已分配给 Bot 账号"):
        repository.delete_role("reader")
    # 账号绑定的回复风格提示词同样不能删；审核器没有被任何账号或会话引用时可以删。
    repository.update_account("wecom-a", inputs.AccountUpdate(reply_style_prompt_code="casual"))
    with pytest.raises(Restricted, match="回复风格"):
        repository.delete_prompt("casual")
    assert repository.delete_reviewer("strict") is None and repository.reviewer("strict") is None

    # 会话角色引用的角色同样不能删：从账号的可用角色里移除它会被拒绝，要先清除会话的覆盖。
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    repository.create_role(inputs.RoleCreate(code="temp", name="临时"))
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader", "temp"], default_role="reader"))
    repository.set_session_role("ses-1", "temp")
    with pytest.raises(Restricted, match="仍被该账号的会话使用"):
        repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader"], default_role="reader"))
    with repository.store.db:  # 旧数据：账号已不再分配这个角色，会话里的引用仍保护它不被删除。
        repository.store.db.execute("DELETE FROM account_roles WHERE account_id='wecom-a' AND role_code='temp'")
    with pytest.raises(Restricted, match="正被会话使用"):
        repository.delete_role("temp")

    # 有任务或会话历史的账号不能删除，只能停用；没有历史的账号可以删除。
    with pytest.raises(Restricted, match="请把 enabled 设为 false"):
        repository.delete_account("wecom-a")
    assert repository.update_account("wecom-a", inputs.AccountUpdate(enabled=False))["enabled"] is False
    support.seed(repository, code="wecom-b", bot_id="bot-b", enabled=False)
    assert repository.delete_account("wecom-b") is None and repository.account("wecom-b") is None

    # 解除引用后可以删除。
    repository.set_session_role("ses-1", None)
    repository.delete_role("temp")
    repository.delete_prompt("strict")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat"], default_role="chat", reply_style_prompt_code=None))
    repository.delete_prompt("casual")
    repository.delete_model("review")
    repository.delete_role("reader")
    repository.delete_resource("repo-files")
    assert repository.db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_review_snapshot_is_read_per_call_and_immune_to_later_changes(env):
    repository = env.repository
    support.seed(repository, role="chat")
    message = InboundMessage("wecom-a", "msg", "single", "user-1", "user-1", "你好")
    # 新账号不会自动获得审核器：没有指定就解析不到，不放行。
    assert repository.review_snapshot(message) is None and repository.reviewers() == []
    repository.create_model(model())
    repository.create_reviewer(inputs.ReviewerCreate(code="default", name="默认审核器", **REVIEW, timeout=20))
    assert repository.review_snapshot(message) is None  # 审核器建好了，账号还没指定
    repository.update_account("wecom-a", inputs.AccountUpdate(default_reviewer_code="default"))
    first = repository.review_snapshot(message)
    repository.update_model("review", inputs.ModelUpdate(api_key=SecretStr("key-b"), model_id="model-b",
                                                          base_url="https://b.example/v1/"))
    repository.update_prompt("intent_review", inputs.PromptUpdate(content="自定义提示词"))
    repository.update_reviewer("default", inputs.ReviewerUpdate(timeout=7))
    second = repository.review_snapshot(message)
    assert (first.model_id, first.base_url, first.api_key, first.prompt, first.timeout) == (
        "model-a", "https://review.example/v1", "key-a", DEFAULT_REVIEW_PROMPT, 20.0)
    assert (second.model_id, second.base_url, second.api_key, second.prompt, second.timeout) == (
        "model-b", "https://b.example/v1", "key-b", "自定义提示词", 7.0)
    assert (second.reviewer_code, second.reviewer_name, second.model_code, second.prompt_code) == (
        "default", "默认审核器", "review", "intent_review")
    assert "key-b" not in repr(second) and "key-b" not in str(repository.model("review"))
    stored = repository.db.execute("SELECT api_key_ciphertext FROM models").fetchone()[0]
    assert "key-b" not in stored and repository.vault.decrypt(stored) == "key-b"
    # 就绪与否看密文能不能解开，不看密文是否非空：换了加密密钥就明确报错，不会报告可用。
    tampered = Repository(repository.store, Vault(generate_key()), root=env.settings.root, app_home=env.home)
    with pytest.raises(ConfigError, match="解不开"):
        tampered.reviewer("default")
    with pytest.raises(ConfigError, match="解不开"):
        tampered.has_ready_reviewer(repository.runtime_accounts())
    with pytest.raises(CryptoError):
        tampered.review_snapshot(message)


def test_reviewer_uses_the_snapshot_taken_at_each_call_start(env, monkeypatch):
    repository = env.repository
    store = repository.store
    repository.create_model(model())
    bind_reviewer(repository)
    seen = []
    real_client = httpx.AsyncClient

    def handler(request):
        payload = json.loads(request.content)
        seen.append((str(request.url), request.headers["Authorization"], payload["model"],
                     payload["messages"][0]["content"]))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": '{"verdict":"allow","reason_code":"safe"}'}}], "debug": request.headers["Authorization"]})

    monkeypatch.setattr(review_module.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    reviewer = Reviewer(store=store, message_loader=repository.review_snapshot, credentials=("admin-password",))

    async def run():
        message = InboundMessage("wecom-a", "msg", "single", "user-1", "user-1", "你好")
        assert (await reviewer.review(message, None, inbox_seq=None)).verdict == "allow"
        repository.update_model("review", inputs.ModelUpdate(api_key=SecretStr("key-b"), model_id="model-b",
                                                             base_url="https://b.example/v1"))
        repository.update_prompt("intent_review", inputs.PromptUpdate(content="新提示词"))
        assert (await reviewer.review(message, None, inbox_seq=None)).verdict == "allow"
        # 模型接入被改成没有密钥：之后的新审核不放行，也不会沿用更早的快照。
        repository.update_model("review", inputs.ModelUpdate(api_key=None))
        assert await reviewer.review(message, None, inbox_seq=None) is None

    asyncio.run(run())
    assert [(url, auth, model_id) for url, auth, model_id, _ in seen] == [
        ("https://review.example/v1/chat/completions", "Bearer key-a", "model-a"),
        ("https://b.example/v1/chat/completions", "Bearer key-b", "model-b"),
    ]
    assert DEFAULT_REVIEW_PROMPT in seen[0][3] and "新提示词" in seen[1][3] and DEFAULT_REVIEW_PROMPT not in seen[1][3]
    assert [tuple(row) for row in store.db.execute("SELECT model, outcome, reason_code FROM review_calls")] == [
        ("model-a", "allow", "safe"), ("model-b", "allow", "safe"), ("", "error", "not_configured")]
    # 审核记录写下每次审核实际使用的审核器；解析不到审核器的那一次为空。
    assert [tuple(row) for row in store.db.execute("SELECT reviewer_code, reviewer_name FROM review_calls")] == [
        ("default", "默认审核器")] * 2 + [(None, None)]
    dump = "\n".join(store.db.iterdump())
    assert all(secret not in dump for secret in ("key-a", "key-b", "admin-password"))
    stored = store.db.execute("SELECT provider_response_json FROM review_payloads WHERE review_id=1").fetchone()[0]
    assert json.loads(stored)["debug"] == "Bearer [已隐藏]"  # 解密出的 API Key 列入审核记录的脱敏。


def test_dynamic_skills_read_root_markdown_and_skill_directories_within_the_directory(env):
    repository = env.repository
    root = env.skills
    root.mkdir(parents=True)
    install_skill(env, "calculator")  # 目录形式：<目录>/SKILL.md
    (root / "deploy-guide.md").write_text("# 部署指引\n", encoding="utf-8")  # 顶层 md 形式
    # 同一 code 两种形式并存：目录形式优先。
    (root / "calculator.md").write_text("# 另一份\n", encoding="utf-8")
    # 不是 Skill 的条目：没有 SKILL.md 的目录、其他扩展名、不符合 code 规则的名字。
    (root / "empty-dir").mkdir()
    (root / "notes").mkdir()
    (root / "notes" / "README.md").write_text("x", encoding="utf-8")
    (root / "readme.txt").write_text("x", encoding="utf-8")
    (root / "Bad-Name.md").write_text("x", encoding="utf-8")
    (root / "UPPER.md").write_text("x", encoding="utf-8")
    skills = repository.dynamic_skills()
    assert set(skills) == {"calculator", "deploy-guide"}
    assert skills["calculator"].path == str((root / "calculator").resolve())
    assert skills["deploy-guide"].path == str((root / "deploy-guide.md").resolve())
    assert skills["deploy-guide"].skill == "deploy-guide"
    assert all(Path(item.path).is_relative_to(root.resolve()) for item in skills.values())
    # 角色按 code 引用顶层 md 形式的 Skill，运行时下发的是这个文件的只读授权。
    repository.create_role(inputs.RoleCreate(code="guide", name="指引", resources=["deploy-guide"]))
    support.seed(repository, role="chat")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "guide"], default_role="guide"))
    account = repository.runtime_accounts()[0]
    message = InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "看指引")
    access = current_access(account, message, repository.store)
    rules = make_permissions(account, ResourceDecision(resources=["deploy-guide"], reason_code="configured"),
                             env.home, env.home / "artifacts", env.home / "tmp", access=access)
    assert {"action": "skill", "resource": "deploy-guide", "effect": "allow"} in rules
    assert {"action": "read", "resource": (root / "deploy-guide.md").as_posix(), "effect": "allow"} in rules

    outside = env.home / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("---\nname: outside\n---\n", encoding="utf-8")
    (outside / "secret.md").write_text("# 目录之外\n", encoding="utf-8")

    def link(target, name, *, directory=False):
        try:
            (root / name).symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError):  # 当前系统不允许创建符号链接：跳过涉及链接的断言
            return False
        return True

    linked = [link(outside, "linked-dir", directory=True), link(outside / "secret.md", "linked.md")]
    (root / "linked-doc").mkdir()
    linked.append(link(outside / "SKILL.md", Path("linked-doc") / "SKILL.md"))
    skills = repository.dynamic_skills()
    if all(linked):
        # 链接形式的条目、目录里的 SKILL.md 是链接：一律不下发，授权范围不会被引到 Skill 目录之外。
        assert set(skills) == {"calculator", "deploy-guide"}
        assert not any("outside" in item.path or "linked" in item.skill for item in skills.values())
        assert repository.resource("linked-dir") is None and repository.resource("linked.md") is None
    # Skill 目录本身是链接时按解析后的真实目录读取：这是配置的目录，不算越界。
    real = env.home / "real-skills"
    real.mkdir()
    (real / "pdf").mkdir()
    (real / "pdf" / "SKILL.md").write_text("---\nname: pdf\n---\n", encoding="utf-8")
    alias = env.home / "skills-alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        alias = None
    if alias is not None:
        moved = Repository(repository.store, repository.vault, root=env.settings.root, app_home=env.home,
                           skills_dir=alias)
        assert set(moved.dynamic_skills()) == {"pdf"}
        assert moved.dynamic_skills()["pdf"].path == str((real / "pdf").resolve())
    (root / "calculator.md").unlink()
    assert repository.dynamic_skills()["calculator"].path == str((root / "calculator").resolve())


def test_session_role_overrides_and_falls_back_to_the_account_default(env):
    repository = env.repository
    store = repository.store
    work = env.home / "work"
    work.mkdir()
    install_skill(env)
    repository.create_resource(path_resource("repo-files", work))
    for code, name, resources in (("chat", "对话", []), ("reader", "只读", ["repo-files"]), ("calc", "计算", ["calculator"])):
        repository.create_role(inputs.RoleCreate(code=code, name=name, resources=resources))
    support.seed(repository, role="chat")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader", "calc"], default_role="chat"))
    account = repository.runtime(env.settings).accounts[0]
    message = InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "你好")

    # 会话还不存在（没有 chats 行）：按账号默认角色处理；角色与资源来自状态库，账号自带的 access 是空的。
    assert account.access.roles == {} and role_for(account, message, store).resources == []
    with store.db:
        add_chat(store, "wecom-a", "single", "user-1", "ses-1")
    assert repository.session_role("ses-1") == {
        "sessionId": "ses-1", "accountId": "wecom-a", "chatType": "single", "chatId": "user-1",
        "roleCode": None, "inherited": True, "effectiveRoleCode": "chat"}

    # 指定会话角色后立即生效：同一个已启动的账号对象不用重启就拿到新角色。
    assert repository.set_session_role("ses-1", "reader")["effectiveRoleCode"] == "reader"
    assert role_for(account, message, store).resources == ["repo-files"]
    assert execution_scope(account, message, store) == ResourceDecision(resources=["repo-files"], reason_code="configured")
    access = current_access(account, message, store)
    rules = make_permissions(account, ResourceDecision(resources=["repo-files"], reason_code="configured"),
                             env.home, env.home / "artifacts", env.home / "tmp", access=access)
    assert {"action": "read", "resource": work.as_posix() + "/*", "effect": "allow"} in rules
    assert not any(rule["action"] == "edit" and rule["resource"].startswith(work.as_posix()) for rule in rules)

    # 清除覆盖：回落到账号默认角色；没有“显式拒绝”这种覆盖状态。
    cleared = repository.set_session_role("ses-1", None)
    assert cleared["inherited"] and cleared["roleCode"] is None and cleared["effectiveRoleCode"] == "chat"
    assert role_for(account, message, store).resources == []

    # 本机 Skill 动态出现在资源目录里，角色按 code 引用；Skill 目录消失后不再授权。
    repository.set_session_role("ses-1", "calc")
    assert execution_scope(account, message, store).resources == ["calculator"]
    listed = {item["code"]: item for item in repository.resources()["items"]}
    assert listed["calculator"]["dynamic"] and listed["calculator"]["source"] == "skill"
    assert not listed["repo-files"]["dynamic"] and listed["repo-files"]["source"] == "stored"
    assert listed["repo-files"]["usedByRoles"] == ["reader"] and "shell" in repository.resources()["nativeActions"]
    shutil.rmtree(env.skills / "calculator")
    assert execution_scope(account, message, store).resources == []
    with pytest.raises(ConfigError, match="当前目录里没有的资源"):
        repository.create_role(inputs.RoleCreate(code="ghost-user", name="x", resources=["calculator"]))

    # 角色不再分配给账号：引用它的会话拿不到角色；默认角色为空时，没有覆盖的会话也没有角色。
    repository.set_session_role("ses-1", "reader")
    with pytest.raises(Restricted, match="仍被该账号的会话使用"):
        repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "calc"], default_role="chat"))
    with store.db:  # 旧数据：账号已不再分配这个角色
        store.db.execute("DELETE FROM account_roles WHERE account_id='wecom-a' AND role_code='reader'")
    assert role_for(account, message, store) is None and repository.session_role("ses-1")["effectiveRoleCode"] is None
    with pytest.raises(ConfigError, match="未分配给该会话所属的 Bot 账号"):
        repository.set_session_role("ses-1", "reader")
    repository.set_session_role("ses-1", None)
    repository.update_account("wecom-a", inputs.AccountUpdate(default_role=None))
    assert role_for(account, message, store) is None
    repository.set_session_role("ses-1", "calc")
    assert role_for(account, message, store).resources == []
    with pytest.raises(NotFound):
        repository.set_session_role("ses-missing", "chat")
    with pytest.raises(ConfigError, match="不存在"):
        repository.set_session_role("ses-1", "no-such-role")
    with pytest.raises(ConfigError, match="defaultRole"):  # 默认角色必须是账号可用角色之一
        repository.update_account("wecom-a", inputs.AccountUpdate(default_role="reader", roles=["chat"]))


def test_bot_account_changes_need_a_restart_and_secrets_are_write_only(env):
    repository = env.repository
    repository.create_role(inputs.RoleCreate(code="chat", name="对话"))
    support.seed(repository, role="chat", mention_prefix="@旧名字")
    runtime = repository.runtime(env.settings)
    account = runtime.accounts[0]
    saved = repository.update_account("wecom-a", inputs.AccountUpdate(mention_prefix="@新名字"))
    assert saved["mentionPrefix"] == "@新名字"
    # 已启动的账号对象保持启动时的连接与资料字段；重新读取（重启）后才看到修改。
    assert account.mention_prefix == "@旧名字"
    assert repository.runtime(env.settings).accounts[0].mention_prefix == "@新名字"
    # Secret 只收不发：省略保持不变，传 null 清除，启用时必须有。
    assert "secret" not in saved and saved["hasSecret"] and "fixture-secret" not in json.dumps(saved)
    assert account.read_bot_secret() == "fixture-secret"
    repository.update_account("wecom-a", inputs.AccountUpdate(secret=SecretStr("n3w-secret")))
    assert repository.runtime(env.settings).secrets["wecom-a"] == "n3w-secret"
    repository.update_account("wecom-a", inputs.AccountUpdate(enabled=False, secret=None))
    assert repository.account("wecom-a")["hasSecret"] is False
    with pytest.raises(ValidationError, match="启用企微账号前请填写 secret"):
        repository.update_account("wecom-a", inputs.AccountUpdate(enabled=True))
    with pytest.raises(ValidationError):
        inputs.AccountUpdate.model_validate({"channel": "dingtalk"})  # 渠道与 code 不能修改
    with pytest.raises(ConfigError, match="已存在"):
        support.seed(repository, role="chat")
    with pytest.raises(ConfigError, match="BotID 已被账号"):
        support.seed(repository, code="wecom-b", role="chat", bot_id="fixture-bot")
    with pytest.raises(ConfigError, match="引用了不存在的角色"):
        repository.create_account(inputs.AccountCreate(code="wecom-c", name="C", botId="bot-c", roles=["ghost"]))
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    with pytest.raises(Restricted, match="不能更换 BotID"):
        repository.update_account("wecom-a", inputs.AccountUpdate(bot_id="another-bot"))


def test_resource_paths_keep_the_authorization_boundaries(env):
    repository = env.repository
    work = env.home / "work"
    work.mkdir()
    stored = repository.create_resource(path_resource("files", work, ("read", "write")))
    assert stored["path"] == str(work) and stored["modes"] == ["read", "write"] and stored["concurrency"] == "exclusive"
    # Agent 资料目录（~/.agents）只能授予只读；这个目录在 data_root、~/code/hand 和系统临时目录之外。
    agents = Path.home().parent / "wnab-test-agents"
    checked = Repository(repository.store, repository.vault, root=env.settings.root, app_home=env.home,
                         skills_dir=agents / "skills")
    read_only = checked.create_resource(path_resource("agents", agents, concurrency="parallel"))
    assert read_only["modes"] == ["read"] and read_only["concurrency"] == "parallel"
    for bad in ({"path": "/etc", "modes": ["read"]}, {"path": "/etc", "modes": ["read", "write"]},
                {"path": str(agents), "modes": ["write"]},
                {"path": str(env.home / "config"), "modes": ["read"]}, {"path": "relative/path", "modes": ["read"]}):
        with pytest.raises(ValueError):
            checked.create_resource(inputs.PathResourceCreate(code="bad", kind="path", description="x", **bad))
    with pytest.raises(ValidationError):
        path_resource("dup", work, ("read", "read"))
    tool = repository.create_resource(inputs.ToolResourceCreate(code="git-status", kind="tool", description="状态",
                                                                action="shell", pattern="git status *"))
    assert tool["action"] == "shell" and tool["workdir"] is None
    assert repository.create_resource(inputs.McpResourceCreate(
        code="tickets", kind="mcp", description="工单", action="ticket-mcp_get_ticket"))["kind"] == "mcp"
    for bad in ({"action": "read", "pattern": "*"}, {"action": "skill", "pattern": "*"},
                {"action": "webfetch", "pattern": "*", "workdir": str(work)}, {"action": "shell", "pattern": "a\nb"}):
        with pytest.raises(ValueError):
            repository.create_resource(inputs.ToolResourceCreate(code="bad", kind="tool", description="x", **bad))
    with pytest.raises(ConfigError, match="MCP"):
        repository.create_resource(inputs.McpResourceCreate(code="bad", kind="mcp", description="x", action="shell"))
    with pytest.raises(ConfigError, match="类型不能修改"):
        repository.update_resource("files", inputs.ToolResourceSpec(kind="tool", description="x", action="shell", pattern="*"))
    assert repository.update_resource("files", inputs.PathResourceSpec(
        kind="path", description="资料", path=str(work), modes=["read"]))["modes"] == ["read"]
    assert repository.delete_resource("git-status") is None and repository.resource("git-status") is None
    install_skill(env, "pdf")
    with pytest.raises(ConfigError, match="与本机 Skill 重名"):
        repository.create_resource(path_resource("pdf", work))
    with pytest.raises(ConfigError):
        repository.delete_resource("pdf")  # 本机 Skill 不是手工表里的资源，不能删除。


def test_config_tables_are_relational_and_hold_no_json_or_plaintext_secrets(env):
    repository = env.repository
    work = env.home / "work"
    work.mkdir()
    repository.create_model(model())
    repository.create_prompt(inputs.PromptCreate(code="talk", name="口吻", scene="reply_style", content="简短"))
    repository.create_reviewer(inputs.ReviewerCreate(code="default", name="默认审核器", **REVIEW, timeout=20))
    repository.create_resource(path_resource("repo", work, ("read", "write"), concurrency="parallel"))
    repository.create_role(inputs.RoleCreate(code="reader", name="只读", resources=["repo"]))
    repository.create_account(inputs.AccountCreate(
        code="wecom-a", name="甲", botId="bot-a", secret="bot-secret-value", enabled=True, roles=["reader"],
        default_role="reader", default_reviewer_code="default", reply_style_prompt_code="talk",
        task_delegates=["user-2", "user-3"], user_names={"user-1": "张三"},
        group_names={"group-1": "项目群"}))
    with closing(sqlite3.connect(env.path)) as db:
        for table in (*CONFIG_TABLES, "accounts"):
            columns = db.execute(f"PRAGMA table_info({table})").fetchall()
            assert columns and all("json" not in row[1].lower() and row[2].upper() in {"TEXT", "INTEGER", "REAL"}
                                   for row in columns), table
        for table in CONFIG_TABLES:
            for row in db.execute(f"SELECT * FROM {table}"):
                for value in row:
                    assert not (isinstance(value, str) and value.lstrip().startswith(("{", "["))), (table, row)
        # 列表和字典是子表里的行，读写模式是布尔列。
        assert db.execute("SELECT COUNT(*) FROM role_resources WHERE role_code='reader'").fetchone()[0] == 1
        assert db.execute("SELECT read_mode, write_mode, concurrency FROM resource_paths").fetchone() == (1, 1, "parallel")
        assert db.execute("SELECT sender_id FROM account_delegates ORDER BY sender_id").fetchall() == [("user-2",), ("user-3",)]
        assert db.execute("SELECT sender_id, name FROM account_user_names").fetchall() == [("user-1", "张三")]
        assert db.execute("SELECT chat_id, name FROM account_group_names").fetchall() == [("group-1", "项目群")]
        assert db.execute("SELECT code, model_code, prompt_code, timeout FROM intent_reviewers").fetchone() == (
            "default", "review", "intent_review", 20.0)
        assert db.execute("SELECT default_reviewer_code, reply_style_prompt_code FROM accounts").fetchone() == (
            "default", "talk")
        # 密钥只以密文保存。
        dump = "\n".join(db.iterdump())
        assert all(secret not in dump for secret in ("key-a", "bot-secret-value"))
        # 对被引用的配置实体一律外键 RESTRICT；从属的明细行随主体级联删除。
        tables = (*CONFIG_TABLES, "accounts")
        foreign = {(table, row[2], row[6]) for table in tables for row in db.execute(f"PRAGMA foreign_key_list({table})")}
        assert all(action in {"RESTRICT", "CASCADE"} for _, _, action in foreign)
        assert {(table, target) for table, target, action in foreign if action == "RESTRICT"} == RESTRICTED_REFERENCES
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_extends_existing_business_tables_without_touching_history(tmp_path):
    home = tmp_path.resolve() / "app"
    settings = support.settings_for(home)
    path = state_directory(home) / "bridge.sqlite"
    with closing(Store(path)) as store, store.db:
        add_account(store, "wecom-a")
        add_chat(store, "wecom-a", "single", "user-1", "ses-old")
        add_task(store, 1, "t-old", account_id="wecom-a", chat_type="single", chat_id="user-1",
                 session_id="ses-old", received=BASE)
        store.set_access_override("wecom-a", "user", "user-1", RoleBinding(role="legacy"))
    repository = open_repository(path, home, settings, home / ".agents" / "skills")
    try:
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT state FROM tasks WHERE id='t-old'").fetchone()[0] == "succeeded"
            assert db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM access_overrides").fetchone()[0] == 1  # 旧表原样保留，不再读取
            assert db.execute("SELECT name, enabled, secret_ciphertext, default_role FROM accounts").fetchone() == (
                "wecom-a", 0, None, None)
            assert db.execute("SELECT is_default FROM prompts WHERE code='intent_review'").fetchone()[0] == 1
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        open_repository(path, home, settings, home / ".agents" / "skills").close()  # 重复迁移无副作用
        account = repository.account("wecom-a")
        assert account["hasHistory"] and not account["hasSecret"] and not account["enabled"]
        with pytest.raises(ConfigError, match="请先配置并启用至少一个企微机器人"):
            repository.runtime(settings)
        # 挂上配置仓储后，Store.register 只做恢复，不再插入账号行。
        with closing(Store(path)) as worker, worker.db:
            worker.repository = repository
            worker.register(repository.runtime_accounts(), recover=True)
            assert worker.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1
    finally:
        repository.close()


def test_bridge_reads_roles_and_session_roles_from_the_store_without_restart(env, monkeypatch):
    repository = env.repository
    store = repository.store
    work = env.home / "work"
    work.mkdir()
    repository.create_resource(path_resource("repo-files", work))
    for code, name, resources in (("chat", "对话", []), ("reader", "只读", ["repo-files"]), ("guest", "访客", [])):
        repository.create_role(inputs.RoleCreate(code=code, name=name, resources=resources))
    support.seed(repository, role="chat")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader", "guest"], default_role="chat"))
    repository.create_model(model())
    bind_reviewer(repository)
    allow = httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
        "content": '{"verdict":"allow","reason_code":"safe"}'}}]})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(review_module.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(lambda _: allow), **kwargs))
    runtime = repository.runtime(env.settings)  # 相当于桥接启动：账号对象此后保持不变
    opencode = RecordingOpenCode()
    bridge = Bridge(runtime, store, Reviewer(store=store, message_loader=repository.review_snapshot), opencode)
    account = bridge.accounts["wecom-a"]

    async def run_one(number):
        message = InboundMessage("wecom-a", f"m{number}", "single", "user-1", "user-1", "读取代码")
        assert bridge.receive(message)
        for row in store.pending_inbox("wecom-a"):
            await bridge.admit(account, row)
        candidates = store.runnable("wecom-a")
        assert len(candidates) == 1, [tuple(row) for row in store.db.execute("SELECT seq, processed, reason FROM inbox")]
        (task,) = candidates
        await bridge.execute_task(account, task)
        assert store.state(task["id"]) == "succeeded"
        return task

    async def accept(number, chat_id="user-1"):
        message = InboundMessage("wecom-a", f"m{number}", "single", chat_id, chat_id, "读取代码")
        assert bridge.receive(message)
        for row in store.pending_inbox("wecom-a"):
            await bridge.admit(account, row)
        return message

    async def run():
        # 启动时账号的默认角色没有资源：任务照常受理，但不下发仓库路径。
        task = await run_one(1)
        assert json.loads(task["decision"])["resources"] == []
        assert effect(opencode.calls[-1]["permissions"], "read", work / "a.txt") == "deny"
        # 会话角色覆盖立即生效：同一个已启动的 Bridge、同一个账号对象，下一条消息就按覆盖的角色执行。
        session_id = store.chat(("wecom-a", "single", "user-1"))["session_id"]
        repository.set_session_role(session_id, "guest")
        task = await run_one(2)
        assert json.loads(task["decision"])["resources"] == []
        assert effect(opencode.calls[-1]["permissions"], "read", work / "a.txt") == "deny"
        repository.set_session_role(session_id, None)  # 清除覆盖：回落到账号默认角色
        # 角色的资源改动立即生效：下一条消息就带上新授权。
        repository.update_role("chat", inputs.RoleUpdate(resources=["repo-files"]))
        task = await run_one(3)
        assert json.loads(task["decision"])["resources"] == ["repo-files"]
        assert effect(opencode.calls[-1]["permissions"], "read", work / "a.txt") == "allow"
        # 把已有更宽授权历史的会话收窄后，续接按既有规则失败收尾，不会带着旧授权执行。
        repository.set_session_role(session_id, "guest")
        await accept(4)
        (narrowed,) = store.runnable("wecom-a")
        await bridge.execute_task(account, narrowed)
        assert store.state(narrowed["id"]) == "failed" and len(opencode.calls) == 3
        steps = {tuple(row) for row in store.db.execute(
            "SELECT step, status, detail FROM inbound_steps WHERE inbox_seq=?", (narrowed["seq"],))}
        assert ("dispatch", "rejected", "history_scope_denied") in steps
        repository.set_session_role(session_id, None)
        # 审核用的是状态库里的模型接入：模型 ID 来自每次审核开始时的快照，热更新只影响之后的审核。
        assert [row[0] for row in store.db.execute("SELECT model FROM review_calls")] == ["model-a"] * 4
        repository.update_model("review", inputs.ModelUpdate(model_id="model-b"))
        await run_one(5)
        assert [row[0] for row in store.db.execute("SELECT model FROM review_calls")] == ["model-a"] * 4 + ["model-b"]
        # 角色收窄后，此前已受理但尚未派发的任务不会带着旧授权执行。
        await accept(6)
        (queued,) = store.runnable("wecom-a")
        repository.update_role("chat", inputs.RoleUpdate(resources=[]))
        await bridge.execute_task(account, queued)
        assert store.state(queued["id"]) == "failed" and len(opencode.calls) == 4

    asyncio.run(run())


def test_access_commands_manage_session_roles_and_no_longer_accept_deny(tmp_path, monkeypatch, capsys):
    home = tmp_path / "app"
    settings = support.settings_for(home)
    repository = main.open_repository(settings)
    try:
        support.seed(repository, role="chat")
        repository.create_role(inputs.RoleCreate(code="reader", name="只读"))
        repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader"], default_role="chat"))
        with repository.store.db:
            add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    finally:
        repository.close()
    monkeypatch.setattr(main.os, "umask", lambda mask: None)

    def run(*args):
        monkeypatch.setattr("sys.argv", ["bridge", "--home", str(home), *args])
        assert main.main() == 0
        return capsys.readouterr().out

    assert json.loads(run("--access-list", "wecom-a")) == []
    assert "reader" in run("--access-set", "wecom-a", "direct", "user-1", "reader")
    assert json.loads(run("--access-list", "wecom-a")) == [
        {"session_id": "ses-1", "chat_type": "single", "chat_id": "user-1", "role_code": "reader"}]
    monkeypatch.setattr("sys.argv", ["bridge", "--home", str(home), "--access-set", "wecom-a", "direct", "user-1", "deny"])
    capsys.readouterr()
    assert main.main() == 2  # 显式禁用会话已不支持：改用默认角色留空或收回角色
    assert "回落" in run("--access-clear", "wecom-a", "direct", "user-1")
    assert json.loads(run("--access-list", "wecom-a")) == []
