"""状态库配置的安全与兼容回归。

无 Secret 的停用账号、BotID 不可变、首条消息前绑定会话角色、写锁内的引用校验、历史快照 skill-<Skill ID>
对应到现行目录、即时收窄后的派发预约、角色与目录变动不扩大旧任务权限、记录的会话目录沿用、直启时的恢复，
以及模型接口来源与密钥、PUT 显式 null。全部用临时应用目录与合成数据，不触碰运行库。
"""

import asyncio
import base64
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr, ValidationError

import support
from bridge import config_models as inputs
from bridge import main
from bridge.crypto import Vault
from bridge.domain import Account, InboundMessage, Role, RoleBinding, SkillResource
from bridge.policy import Access, ResourceDecision, execution_scope, role_for
from bridge.repository import ConfigError, NotFound, Repository, Restricted
from bridge.schedule import current_decision, dispatch_scope_current, scope_current, stored_decision
from bridge.service import Bridge
from bridge.store import Store, queue_blockers
from test_admin_records import add_account, add_chat, add_task
from test_rbac import AllowReviewer, RecordingOpenCode, effect
from test_task_scheduling import GatedOpenCode, wait_until

BASE = 1_800_000_000.0


@pytest.fixture
def env(tmp_path):
    """一个带状态库配置的应用目录；Skill 目录用临时目录，不读真实的 ~/.agents。"""
    home = tmp_path.resolve() / "app"
    settings = support.settings_for(home)
    path = main.state_directory(home) / "bridge.sqlite"
    skills = tmp_path.resolve() / "agents" / "skills"
    repository = Repository.open(path, Vault(support.TEST_KEY), root=settings.root, app_home=home,
                                 skills_dir=skills).attach()
    return SimpleNamespace(home=home, settings=settings, path=path, skills=skills, repository=repository)


def path_resource(code, path, modes=("read",), **extra):
    return inputs.PathResourceCreate(code=code, kind="path", description="资料", path=str(path), modes=list(modes), **extra)


def install_skill(env, name="calculator"):
    (env.skills / name).mkdir(parents=True, exist_ok=True)
    (env.skills / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")


async def admit(bridge, account, message):
    """走真实受理：入站、审核通过、登记任务；返回任务行。"""
    assert bridge.receive(message) is True
    row = bridge.store.db.execute("SELECT * FROM inbox WHERE account_id=? AND message_id=?",
                                  (account.id, message.message_id)).fetchone()
    await bridge.admit(account, row)
    task = bridge.store.db.execute("SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.seq=?",
                                   (row["seq"],)).fetchone()
    assert task is not None, dict(bridge.store.db.execute("SELECT reason FROM inbox WHERE seq=?", (row["seq"],)).fetchone())
    return task


def legacy_task(store, seq, task_id, *, decision, scope, state="succeeded"):
    """一行迁移前写法的历史任务：decision 与 target_scope 原样保存，资源码是旧的 skill-<Skill ID>。"""
    with store.db:
        add_task(store, seq, task_id, account_id="wecom-a", chat_type="single", chat_id="user-1", session_id="ses-old",
                 received=BASE + seq, payload=json.dumps({
                     "account_id": "wecom-a", "message_id": f"m-{seq}", "chat_type": "single", "chat_id": "user-1",
                     "sender_id": "sender", "text": "读取代码"}))
        store.db.execute("UPDATE tasks SET decision=?, target_scope=?, state=?, submitted=? WHERE id=?",
                         (json.dumps(decision, ensure_ascii=False), json.dumps(scope, ensure_ascii=False), state,
                          int(state != "queued"), task_id))
    return store.db.execute("SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.id=?",
                            (task_id,)).fetchone()


class DirectoryOpenCode(RecordingOpenCode):
    def __init__(self):
        super().__init__()
        self.directories = []

    async def prepare(self, session_id, directory, model, permissions, owner=None, **kwargs):
        self.directories.append(directory)
        await super().prepare(session_id, directory, model, permissions, owner=owner, **kwargs)


def rejected(bridge, task):
    return {tuple(row) for row in bridge.store.db.execute(
        "SELECT step, status, detail FROM inbound_steps WHERE inbox_seq=?", (task["seq"],))}


# ---------------------------------------------------------------- 账号与密钥 ----
def test_disabled_account_needs_no_secret_and_secret_is_sealed_by_library_aes_gcm(env):
    repository = env.repository
    saved = repository.create_account(inputs.AccountCreate(code="wecom-b", name="乙", botId="bot-b"))
    assert saved["enabled"] is False and saved["hasSecret"] is False and saved["roles"] == []
    assert repository.db.execute("SELECT secret_ciphertext FROM accounts WHERE id='wecom-b'").fetchone()[0] is None
    with pytest.raises(ValidationError, match="启用企微账号前请填写 secret"):
        repository.update_account("wecom-b", inputs.AccountUpdate(enabled=True))  # 没有密钥不能启用
    saved = repository.update_account("wecom-b", inputs.AccountUpdate(secret=SecretStr("bot-b-secret"), enabled=True))
    assert saved["enabled"] and saved["hasSecret"] and "bot-b-secret" not in json.dumps(saved)
    # 既有库（cryptography 的 AESGCM）按启动密钥能解开：12 字节 nonce + 密文 + 16 字节认证标签，改动即失败。
    raw = base64.b64decode(repository.db.execute(
        "SELECT secret_ciphertext FROM accounts WHERE id='wecom-b'").fetchone()[0], validate=True)
    key = base64.b64decode(support.TEST_KEY)
    assert AESGCM(key).decrypt(raw[:12], raw[12:], None) == b"bot-b-secret"
    assert len(raw) == 12 + len(b"bot-b-secret") + 16
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(raw[:12], raw[12:-1] + bytes([raw[-1] ^ 1]), None)
    assert repository.update_account("wecom-b", inputs.AccountUpdate(enabled=False, secret=None))["hasSecret"] is False


def test_bot_id_is_immutable_for_a_registered_account_code(env):
    repository = env.repository
    repository.create_role(inputs.RoleCreate(code="chat", name="对话"))
    support.seed(repository, role="chat")
    assert repository.account("wecom-a")["hasHistory"] is False  # 还没有任何历史：与旧 Store.register 契约一致，同样不能换
    with pytest.raises(Restricted, match="不能更换 BotID"):
        repository.update_account("wecom-a", inputs.AccountUpdate(bot_id="another-bot"))
    assert repository.account("wecom-a")["botId"] == "fixture-bot"
    assert repository.update_account("wecom-a", inputs.AccountUpdate(bot_id="fixture-bot", name="新名字"))["name"] == "新名字"
    # 删除后这个 code 也不能再挂到另一个 BotID 上：运行中的旧连接仍按该 code 写入消息。
    repository.delete_account("wecom-a")
    with pytest.raises(Restricted, match="曾以另一个 BotID 登记"):
        support.seed(repository, role="chat", bot_id="another-bot")
    assert support.seed(repository, role="chat")["botId"] == "fixture-bot"  # 同一个 Bot 可以沿用原 code
    with pytest.raises(ConfigError, match="BotID 已被账号"):
        support.seed(repository, code="wecom-b", role="chat")


def test_migration_registers_bot_identities_of_existing_accounts(tmp_path):
    home = tmp_path.resolve() / "app"
    settings = support.settings_for(home)
    path = main.state_directory(home) / "bridge.sqlite"
    with closing(Store(path)) as store, store.db:
        add_account(store, "wecom-old")
    repository = Repository.open(path, Vault(support.TEST_KEY), root=settings.root, app_home=home).attach()
    try:
        repository.create_role(inputs.RoleCreate(code="chat", name="对话"))
        repository.delete_account("wecom-old")
        with pytest.raises(Restricted, match="曾以另一个 BotID 登记"):
            repository.create_account(inputs.AccountCreate(code="wecom-old", name="旧", botId="bot-new", roles=["chat"]))
        kept = repository.create_account(inputs.AccountCreate(code="wecom-old", name="旧", botId="bot-wecom-old",
                                                               roles=["chat"]))
        assert kept["botId"] == "bot-wecom-old"
    finally:
        repository.close()


# ------------------------------------------------------------- 首条消息前绑定 ----
def test_chat_role_binds_before_the_first_message_and_keeps_session_ids(env):
    repository, store = env.repository, env.repository.store
    work = env.home / "work"
    work.mkdir()
    repository.create_resource(path_resource("repo-files", work))
    for code, name, resources in (("reader", "只读", ["repo-files"]), ("deny", "无资源角色", []), ("chat", "对话", [])):
        repository.create_role(inputs.RoleCreate(code=code, name=name, resources=resources))
    # 账号没有默认角色：不先绑定，任何会话都建不起来。
    repository.create_account(inputs.AccountCreate(code="wecom-a", name="甲", botId="fixture-bot", secret="fixture-secret",
                                                   enabled=True, roles=["reader", "deny"]))
    bridge = Bridge(repository.runtime(env.settings), store, AllowReviewer(), RecordingOpenCode())
    account = bridge.accounts["wecom-a"]
    refused = InboundMessage("wecom-a", "m1", "single", "user-9", "user-9", "读取代码")
    message = InboundMessage("wecom-a", "m2", "single", "user-9", "user-9", "读取代码")

    async def run():
        assert bridge.receive(refused) is False  # 没有角色：按 access_denied 记录，不入队
        assert store.chat(message.chat) is None
        bound = repository.set_chat_role("wecom-a", "single", "user-9", "reader")
        chat = store.chat(message.chat)
        assert bound == {"sessionId": chat["session_id"], "accountId": "wecom-a", "chatType": "single", "chatId": "user-9",
                         "roleCode": "reader", "inherited": False, "effectiveRoleCode": "reader"}
        # 会话行的 chat_key 与受理任务时的规则一致；只写了状态库，没有建会话目录，也不改账号默认角色。
        assert chat["chat_key"] == hashlib.sha256(json.dumps(message.chat, ensure_ascii=False).encode()).hexdigest()
        assert chat["session_id"].startswith("ses") and len(chat["owner"]) == 32
        assert not (env.home / "conversations").exists()
        assert repository.account("wecom-a")["defaultRole"] is None
        assert role_for(account, message, store).resources == ["repo-files"]
        task = await admit(bridge, account, message)
        assert task["session_id"] == chat["session_id"]  # 首条消息复用同一行、同一个会话 ID
        assert json.loads(task["decision"])["resources"] == ["repo-files"]
        assert store.db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 1
        # 已有会话再次指定：会话 ID 不变；叫 deny 的角色是普通角色，按它自己的资源生效。
        again = repository.set_chat_role("wecom-a", "single", "user-9", "deny")
        assert again["sessionId"] == chat["session_id"] and again["effectiveRoleCode"] == "deny"
        assert role_for(account, message, store) == Role(resources=[])
        # 清除覆盖：回落到账号默认角色（这里为空）；会话行与 ID 保留。
        cleared = repository.set_chat_role("wecom-a", "single", "user-9", None)
        assert cleared["inherited"] and cleared["effectiveRoleCode"] is None and cleared["sessionId"] == chat["session_id"]
        assert role_for(account, message, store) is None
        assert store.db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 1

    asyncio.run(run())
    with pytest.raises(NotFound):
        repository.set_chat_role("nobody", "single", "user-9", "reader")
    with pytest.raises(ConfigError, match="会话类型"):
        repository.set_chat_role("wecom-a", "secret", "user-9", "reader")
    for chat_id in ("", "has space", "x" * 257, "tail\x7f"):
        with pytest.raises(ConfigError, match="ID 无效"):
            repository.set_chat_role("wecom-a", "group", chat_id, "reader")
    with pytest.raises(ConfigError, match="不存在"):
        repository.set_chat_role("wecom-a", "group", "g-1", "no-such-role")
    with pytest.raises(ConfigError, match="未分配"):
        repository.set_chat_role("wecom-a", "group", "g-1", "chat")
    with pytest.raises(NotFound, match="没有可清除"):
        repository.set_chat_role("wecom-a", "group", "g-1", None)
    assert store.db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 1  # 被拒的调用不留下会话行
    # 旧的显式覆盖表不再读取：其中的授权既不当成禁用，也不当成授权。
    store.set_access_override("wecom-a", "user", "user-9", RoleBinding(role="reader"))
    assert role_for(account, message, store) is None


def test_access_cli_binds_roles_before_the_chat_exists(tmp_path, monkeypatch, capsys):
    home = tmp_path / "app"
    settings = support.settings_for(home)
    repository = main.open_repository(settings)
    try:
        repository.create_role(inputs.RoleCreate(code="reader", name="只读"))
        repository.create_account(inputs.AccountCreate(code="wecom-a", name="甲", botId="fixture-bot",
                                                       secret="fixture-secret", enabled=True, roles=["reader"]))
    finally:
        repository.close()
    monkeypatch.setattr(main.os, "umask", lambda mask: None)

    def run(*args):
        monkeypatch.setattr("sys.argv", ["bridge", "--home", str(home), *args])
        return main.main(), capsys.readouterr().out

    assert json.loads(run("--access-list", "wecom-a")[1]) == []
    code, out = run("--access-set", "wecom-a", "direct", "user-1", "reader")  # 会话尚未出现
    assert code == 0 and "reader" in out
    (bound,) = json.loads(run("--access-list", "wecom-a")[1])
    assert (bound["chat_type"], bound["chat_id"], bound["role_code"]) == ("single", "user-1", "reader")
    assert run("--access-set", "wecom-a", "group", "g-1", "no-such-role")[0] == 2
    assert run("--access-set", "wecom-a", "direct", "user-2", "deny")[0] == 2  # 没有这个角色：按普通角色报错，没有 deny 保留字
    assert run("--access-clear", "wecom-a", "direct", "nobody")[0] == 2  # 从未出现过的会话没有可清除的覆盖
    assert "回落" in run("--access-clear", "wecom-a", "direct", "user-1")[1]
    assert json.loads(run("--access-list", "wecom-a")[1]) == []
    repository = main.open_repository(settings)
    try:
        repository.create_role(inputs.RoleCreate(code="deny", name="叫 deny 的角色"))
        repository.update_account("wecom-a", inputs.AccountUpdate(roles=["reader", "deny"]))
    finally:
        repository.close()
    assert run("--access-set", "wecom-a", "direct", "user-2", "deny")[0] == 0
    assert [item["role_code"] for item in json.loads(run("--access-list", "wecom-a")[1])] == ["deny"]


# --------------------------------------------------------------- 写锁内的引用 ----
def test_reference_checks_hold_the_write_lock_and_session_roles_stay_granted(env, monkeypatch):
    repository = env.repository
    work = env.home / "work"
    work.mkdir()
    repository.create_resource(path_resource("repo-files", work))
    repository.create_role(inputs.RoleCreate(code="reader", name="只读", resources=["repo-files"]))
    support.seed(repository, role="chat")
    # 另一个进程的连接：写锁被占着时立即失败，不等待。
    other = sqlite3.connect(env.path, timeout=0.05, isolation_level=None)
    try:
        seen = []
        real, real_validate = repository._check_role_resources, repository._validate_account

        def checked(codes):
            seen.append(repository.db.in_transaction)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("DELETE FROM resources WHERE code='repo-files'")  # 校验进行中：引用方删不掉被引用的资源
            return real(codes)

        monkeypatch.setattr(repository, "_check_role_resources", checked)
        repository.update_role("reader", inputs.RoleUpdate(resources=["repo-files"]))

        def validated(entity, row):
            seen.append(repository.db.in_transaction)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("UPDATE roles SET name='x'")
            return real_validate(entity, row)

        monkeypatch.setattr(repository, "_validate_account", validated)
        repository.update_account("wecom-a", inputs.AccountUpdate(name="乙"))
        assert seen == [True, True]
        with pytest.raises(Restricted, match="正被角色引用"):
            repository.delete_resource("repo-files")  # 提交之后引用检查照常拦住
        # 对方先提交的删除，取锁后的校验读得到。
        repository.create_role(inputs.RoleCreate(code="temp", name="临时"))
        other.execute("DELETE FROM roles WHERE code='temp'")
        with pytest.raises(ConfigError, match="引用了不存在的角色"):
            repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "temp"], default_role="chat"))
    finally:
        other.close()
        monkeypatch.setattr(repository, "_check_role_resources", real)
        monkeypatch.setattr(repository, "_validate_account", real_validate)
    # 仍被该账号会话引用的角色不能从可用角色里移除；整次保存回滚，不留下半截。
    with repository.store.db:
        add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader"], default_role="chat"))
    repository.set_session_role("ses-1", "reader")
    with pytest.raises(Restricted, match="reader 仍被该账号的会话使用"):
        repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat"], default_role="chat"))
    assert repository.account("wecom-a")["roles"] == ["chat", "reader"]
    assert repository.update_account("wecom-a", inputs.AccountUpdate(name="丙"))["name"] == "丙"  # 不动角色的更新不受影响
    repository.set_session_role("ses-1", None)
    assert repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat"], default_role="chat"))[
        "roles"] == ["chat"]


# --------------------------------------------------------- 历史快照的 Skill 码 ----
def test_legacy_skill_snapshots_map_onto_the_current_catalog(env):
    repository, store = env.repository, env.repository.store
    work = env.home / "work"
    work.mkdir()
    install_skill(env, "calculator")
    skill = str((env.skills / "calculator").resolve())
    repository.create_resource(path_resource("repo-files", work))
    repository.create_role(inputs.RoleCreate(code="reader", name="只读", resources=["repo-files", "calculator"]))
    support.seed(repository, role="reader")
    with store.db:
        add_chat(store, "wecom-a", "single", "user-1", "ses-old")
    legacy = {"kind": "skill", "description": "精确计算和单位转换", "skill": "calculator", "path": skill}
    files = {"kind": "path", "description": "资料", "path": str(work), "modes": ["read"]}
    decision = {"resources": ["repo-files", "skill-calculator"], "reason_code": "configured"}
    scope = {"repo-files": files, "skill-calculator": legacy}
    task = legacy_task(store, 1, "t-old", decision=decision, scope=scope)
    raw = tuple(store.db.execute("SELECT decision, target_scope FROM tasks WHERE id='t-old'").fetchone())
    account = repository.runtime_accounts()[0]
    message = InboundMessage("wecom-a", "m-1", "single", "user-1", "user-1", "读取代码")
    mapped = ResourceDecision(resources=["repo-files", "calculator"], reason_code="configured")

    def current(resources, snapshot, *, access=None):
        return scope_current(account, message, {"decision": json.dumps(resources), "target_scope": json.dumps(snapshot)},
                             store, access=access)

    # 历史核对：旧码对应到现行目录里同一 Skill、同一路径的资源；快照原字节不动。
    assert scope_current(account, message, task, store)
    assert current_decision(account, message, task, store) == mapped
    assert dispatch_scope_current(account, message, task, mapped, store)
    assert not dispatch_scope_current(account, message, task, stored_decision(task), store)  # 未映射的旧 decision 不能派发
    assert tuple(store.db.execute("SELECT decision, target_scope FROM tasks WHERE id='t-old'").fetchone()) == raw
    bridge = Bridge(repository.runtime(env.settings), store, AllowReviewer(), RecordingOpenCode())
    assert bridge.task_scope_permitted(bridge.accounts["wecom-a"], message, task)  # /结果 与附件投递用的历史核对
    # 说明文字不参与授权；Skill ID 与路径任何一项不同都不是同一范围。
    assert current(decision, {"repo-files": files, "skill-calculator": {**legacy, "description": "别的说明"}})
    assert not current(decision, {"repo-files": files, "skill-calculator": {**legacy, "path": skill + "-moved"}})
    assert not current(decision, {"repo-files": files, "skill-calculator": {**legacy, "skill": "pdf"}})
    assert not current({**decision, "resources": ["repo-files", "skill-pdf"]},
                       {"repo-files": files, "skill-pdf": {**legacy, "skill": "pdf"}})  # 现行目录里没有这个 Skill
    # 不是 skill-<Skill ID> 形式的码、非 Skill 资源：即使有内容相同的资源也不映射。
    assert not current({"resources": ["pdf"], "reason_code": "classified"}, {"pdf": legacy})
    assert not current({"resources": ["repo-old"], "reason_code": "classified"}, {"repo-old": files})
    assert not current({"resources": ["repo-files", "skill-calculator", "skill-files"], "reason_code": "classified"},
                       {"repo-files": files, "skill-calculator": legacy, "skill-files": {**legacy, "kind": "path"}})
    # 多个旧码指向同一个现行资源：拒绝。
    assert not current({"resources": ["calculator", "skill-calculator"], "reason_code": "classified"},
                       {"calculator": {**legacy, "description": "本机 Skill calculator"}, "skill-calculator": legacy})
    # 获准资源里有两个同 Skill、同路径的候选：对应不唯一，拒绝。
    twin = SkillResource(kind="skill", description="甲", skill="calculator", path=skill)
    twins = Access(resources={"a": twin, "b": twin.model_copy(update={"description": "乙"})},
                   roles={"r": Role(resources=["a", "b"])}, role=Role(resources=["a", "b"]))
    yaml_account = Account.model_validate({"id": "wecom-a", "bot_id": "bot", "secret": "s", "enabled": True,
                                           "access": {"roles": {"r": {"resources": []}}}})
    assert not scope_current(yaml_account, message, {"decision": json.dumps({"resources": ["skill-calculator"],
                                                                              "reason_code": "classified"}),
                                                     "target_scope": json.dumps({"skill-calculator": legacy})},
                             None, access=twins)
    # account/role 检查不变：角色不再获准这个 Skill、路径资源的定义改了、Skill 不在目录里，历史核对都不通过。
    repository.update_role("reader", inputs.RoleUpdate(resources=["repo-files"]))
    assert not scope_current(account, message, task, store)
    repository.update_role("reader", inputs.RoleUpdate(resources=["repo-files", "calculator"]))
    repository.update_resource("repo-files", inputs.PathResourceSpec(kind="path", description="资料", path=str(work),
                                                                     modes=["read", "write"]))
    assert not scope_current(account, message, task, store)
    repository.update_resource("repo-files", inputs.PathResourceSpec(kind="path", description="资料", path=str(work),
                                                                     modes=["read"]))
    shutil.rmtree(env.skills / "calculator")
    assert not scope_current(account, message, task, store)
    install_skill(env, "calculator")
    assert scope_current(account, message, task, store)
    # 待派发的旧任务按映射后的 decision 执行，以当前角色范围为准；启动时的预约重算也读得懂它。
    queued = legacy_task(store, 2, "t-queued", decision={"resources": ["skill-calculator"], "reason_code": "classified"},
                         scope={"skill-calculator": legacy}, state="queued")
    assert store.db.execute("SELECT parallel_paths FROM tasks WHERE id='t-queued'").fetchone()[0] is None
    store.register(repository.runtime_accounts(), recover=True)
    assert store.db.execute("SELECT parallel_paths FROM tasks WHERE id='t-queued'").fetchone()[0] == "[]"
    opencode = RecordingOpenCode()
    bridge = Bridge(repository.runtime(env.settings), store, AllowReviewer(), opencode)

    async def run():
        await bridge.execute_task(bridge.accounts["wecom-a"], queued)
        assert store.state("t-queued") == "succeeded"
        rules = opencode.calls[-1]["permissions"]
        assert effect(rules, "skill", "calculator") == "allow" and "skill-calculator" not in json.dumps(rules)
        assert effect(rules, "read", work / "a.txt") == "deny"  # classified 范围只有这个 Skill，不带入角色的其他资源
        assert tuple(store.db.execute("SELECT decision, target_scope FROM tasks WHERE id='t-old'").fetchone()) == raw

    asyncio.run(run())


# ------------------------------------------------------------- 派发与预约 ----
def test_queued_reservations_are_refreshed_before_dispatch_after_narrowing(env):
    repository, store = env.repository, env.repository.store
    work = env.home / "work"
    work.mkdir()
    repository.create_resource(path_resource("repo", work, ("read", "write"), concurrency="parallel"))
    repository.create_role(inputs.RoleCreate(code="writer", name="写", resources=["repo"]))
    support.seed(repository, role="writer")
    fake = GatedOpenCode()
    bridge = Bridge(repository.runtime(env.settings), store, AllowReviewer(), fake)
    account = bridge.accounts["wecom-a"]

    async def scenario():
        first = await admit(bridge, account, InboundMessage("wecom-a", "m1", "group", "g-1", "user-1", "写"))
        second = await admit(bridge, account, InboundMessage("wecom-a", "m2", "group", "g-2", "user-1", "写"))
        assert [json.loads(item["parallel_paths"]) for item in (first, second)] == [[work.as_posix()]] * 2
        assert len(store.runnable("wecom-a")) == 2  # 排队时按 parallel 预约：互不阻塞
        repository.update_resource("repo", inputs.PathResourceSpec(
            kind="path", description="资料", path=str(work), modes=["read", "write"]))  # 默认 exclusive
        assert queue_blockers(store.db, second["id"]) == []  # 预约还是旧的：启动时的重算管不到运行中的改动
        async with asyncio.TaskGroup() as workers:
            loop = workers.create_task(bridge.execution_loop(workers))
            try:
                await wait_until(lambda: len(fake.gates) >= 1)
                await asyncio.sleep(0.7)
                assert len(fake.gates) == 1 and fake.peak == 1  # 收窄后不再按旧预约并行派发
                blockers = [(item["kind"], item["task_id"], item["state"]) for item in queue_blockers(store.db, second["id"])]
                assert blockers == [("path", first["id"], "running")]
                for gate in list(fake.gates):
                    gate.set()
                await wait_until(lambda: len(fake.gates) >= 2)
                for gate in list(fake.gates):
                    gate.set()
                await wait_until(lambda: all(store.state(item["id"]) == "succeeded" for item in (first, second)))
                assert fake.peak == 1
            finally:
                for gate in list(fake.gates):
                    gate.set()
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
        assert [json.loads(store.db.execute("SELECT parallel_paths FROM tasks WHERE id=?", (item["id"],)).fetchone()[0])
                for item in (first, second)] == [[], []]

    asyncio.run(scenario())


def test_role_and_catalog_changes_do_not_widen_queued_tasks(env):
    repository, store = env.repository, env.repository.store
    work = env.home / "work"
    work.mkdir()
    install_skill(env, "calculator")
    repository.create_resource(path_resource("repo-files", work))
    for code, name, resources in (("chat", "对话", []), ("reader", "只读", ["repo-files"]), ("calc", "计算", ["calculator"])):
        repository.create_role(inputs.RoleCreate(code=code, name=name, resources=resources))
    support.seed(repository, role="chat")
    repository.update_account("wecom-a", inputs.AccountUpdate(roles=["chat", "reader", "calc"], default_role="chat"))
    opencode = RecordingOpenCode()
    bridge = Bridge(repository.runtime(env.settings), store, AllowReviewer(), opencode)
    account = bridge.accounts["wecom-a"]

    async def run():
        # 角色加了资源、资源自身放宽：已受理的排队任务不跟着扩大，派发时按“授权已变更”收尾。
        widened = await admit(bridge, account, InboundMessage("wecom-a", "m1", "single", "u1", "u1", "你好"))
        repository.update_role("chat", inputs.RoleUpdate(resources=["repo-files"]))
        await bridge.execute_task(account, widened)
        assert store.state(widened["id"]) == "failed" and opencode.calls == []
        assert ("dispatch", "rejected", "access_denied") in rejected(bridge, widened)
        repository.update_account("wecom-a", inputs.AccountUpdate(default_role="reader"))
        relaxed = await admit(bridge, account, InboundMessage("wecom-a", "m2", "single", "u2", "u2", "你好"))
        repository.update_resource("repo-files", inputs.PathResourceSpec(
            kind="path", description="资料", path=str(work), modes=["read", "write"]))
        await bridge.execute_task(account, relaxed)
        assert store.state(relaxed["id"]) == "failed" and opencode.calls == []
        # 目录里新出现的 Skill 同理：受理时不在目录里，出现后旧任务也不带上它。
        repository.update_resource("repo-files", inputs.PathResourceSpec(
            kind="path", description="资料", path=str(work), modes=["read"]))
        repository.update_account("wecom-a", inputs.AccountUpdate(default_role="calc"))
        shutil.rmtree(env.skills / "calculator")
        skilled = await admit(bridge, account, InboundMessage("wecom-a", "m3", "single", "u3", "u3", "算一下"))
        assert json.loads(skilled["decision"])["resources"] == []
        install_skill(env, "calculator")
        assert execution_scope(account, InboundMessage("wecom-a", "x", "single", "u3", "u3", "算一下"), store).resources == [
            "calculator"]
        await bridge.execute_task(account, skilled)
        assert store.state(skilled["id"]) == "failed" and opencode.calls == []
        # 范围未变的排队任务照常执行；范围已变的任务不重算预约，留给派发时收尾。
        repository.update_account("wecom-a", inputs.AccountUpdate(default_role="chat"))
        plain = await admit(bridge, account, InboundMessage("wecom-a", "m4", "single", "u4", "u4", "你好"))
        bridge.refresh_reservation(account, plain)
        await bridge.execute_task(account, plain)
        assert store.state(plain["id"]) == "succeeded" and len(opencode.calls) == 1

    asyncio.run(run())


# ------------------------------------------------------- 会话目录与直接启动 ----
def test_recorded_session_workspace_is_reused_after_the_data_root_changes(env, tmp_path):
    repository, store = env.repository, env.repository.store
    work = env.home / "work"
    work.mkdir()
    repository.create_resource(path_resource("repo-files", work))
    repository.create_role(inputs.RoleCreate(code="reader", name="只读", resources=["repo-files"]))
    support.seed(repository, role="reader")
    opencode = DirectoryOpenCode()
    bridge = Bridge(repository.runtime(env.settings), store, AllowReviewer(), opencode)
    account = bridge.accounts["wecom-a"]
    former = tmp_path.resolve() / "former-root"

    async def run():
        task = await admit(bridge, account, InboundMessage("wecom-a", "m1", "single", "user-1", "user-1", "读取代码"))
        # 旧会话：首次执行时的工作目录在迁移前的 data_root 下，session_workspaces 记着它。
        recorded = former / "conversations" / "wecom-a" / store.chat(("wecom-a", "single", "user-1"))["chat_key"]
        recorded.mkdir(parents=True)
        store.remember_workspace(task["session_id"], recorded)
        assert store.workspace_directory(task["session_id"]) == recorded
        assert bridge.task_artifacts(task["id"]) == recorded / "tasks" / task["id"] / "artifacts"
        await bridge.execute_task(account, task)
        assert store.state(task["id"]) == "succeeded"
        # OpenCode 会话仍按原目录准备，产物目录与上下文都在原目录；当前 data_root 下没有另建一份。
        assert opencode.directories == [recorded]
        assert (recorded / "tasks" / task["id"] / "artifacts").is_dir() and (recorded / "bridge-context.md").is_file()
        assert not (env.home / "conversations" / "wecom-a" / recorded.name).exists()
        assert store.workspace_directory(task["session_id"]) == recorded

    asyncio.run(run())
    chat = store.chat(("wecom-a", "single", "user-1"))
    chat_key, session_id = chat["chat_key"], chat["session_id"]
    recorded = former / "conversations" / "wecom-a" / chat_key

    def under(base):
        return base / "conversations" / "wecom-a" / chat_key

    # 记录须是这个会话自己的目录：别的账号、别的上级目录、相对路径、私有目录内、路径上有符号链接，都不可用。
    assert bridge.usable_workspace(under(tmp_path / "not-yet"), "wecom-a", chat_key)  # 旧根目录不在了，执行时会建出来
    assert bridge.usable_workspace(under(env.home), "wecom-a", chat_key)
    for bad in (former / "conversations" / "wecom-b" / chat_key, former / "elsewhere" / "wecom-a" / chat_key,
                env.home / "state" / "conversations" / "wecom-a" / chat_key, Path("conversations/wecom-a") / chat_key):
        assert not bridge.usable_workspace(bad, "wecom-a", chat_key), bad
    try:
        (tmp_path / "linked").symlink_to(former, target_is_directory=True)
    except OSError:  # 当前系统不允许创建符号链接
        pass
    else:
        assert not bridge.usable_workspace(under(tmp_path / "linked"), "wecom-a", chat_key)
    # 没有记录或记录不可用：按当前 data_root 计算。
    current = under(env.home)
    assert bridge.session_directory("ses-none", "wecom-a", chat_key) == current
    store.remember_workspace(session_id, former / "elsewhere" / "wecom-a" / chat_key)
    assert bridge.session_directory(session_id, "wecom-a", chat_key) == current
    with store.db:
        store.db.execute("UPDATE session_workspaces SET directory='relative/path' WHERE session_id=?", (session_id,))
    assert store.workspace_directory(session_id) is None
    assert bridge.session_directory(session_id, "wecom-a", chat_key) == current


def test_direct_start_recovers_and_refreshes_reservations_like_the_admin_worker(tmp_path, monkeypatch):
    home = tmp_path / "app"
    settings = support.settings_for(home)
    repository = main.open_repository(settings)
    try:
        work = home / "work"
        work.mkdir()
        repository.create_resource(path_resource("repo", work, ("read", "write")))
        repository.create_role(inputs.RoleCreate(code="writer", name="写", resources=["repo"]))
        support.seed(repository, role="writer")
        support.review(repository)
        path = repository.resource("repo")["path"]
        with repository.store.db:  # 上次运行在提交前中断的任务：running、未提交、预约是旧格式（NULL）。
            add_chat(repository.store, "wecom-a", "single", "user-1", "ses-1")
            add_task(repository.store, 1, "t-interrupted", account_id="wecom-a", chat_type="single", chat_id="user-1",
                     session_id="ses-1", received=BASE, payload=json.dumps({
                         "account_id": "wecom-a", "message_id": "m-1", "chat_type": "single", "chat_id": "user-1",
                         "sender_id": "sender", "text": "写"}))
            repository.store.db.execute("""
                UPDATE tasks SET state='running', submitted=0, decision=?, target_scope=? WHERE id='t-interrupted'
            """, (json.dumps({"resources": ["repo"], "reason_code": "configured"}),
                  json.dumps({"repo": {"kind": "path", "description": "资料", "path": path, "modes": ["read", "write"]}})))
    finally:
        repository.close()
    seen = {}

    async def fake_run(runtime, store, repository):
        seen["tasks"] = [tuple(row) for row in store.db.execute("SELECT id, state, parallel_paths FROM tasks")]

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(main.os, "umask", lambda mask: None)
    monkeypatch.setattr("sys.argv", ["bridge", "--home", str(home)])
    assert main.main() == 0
    # 恢复为排队，并按当前权限与并发策略重算了路径预约（与管理台启动一致）。
    assert seen["tasks"] == [("t-interrupted", "queued", "[]")]


# ------------------------------------------------- 模型接口来源与 PUT 显式 null ----
def test_saved_api_key_stays_with_its_api_origin(env):
    repository = env.repository
    repository.create_model(inputs.ModelCreate(code="m", name="模型", baseUrl="https://API.Example/v1/", modelId="model-a",
                                               apiKey="key-a"))

    def stored():
        return repository.db.execute("SELECT base_url, api_key_ciphertext FROM models WHERE code='m'").fetchone()

    # 同一来源下改路径可以沿用密钥：主机与协议不分大小写，默认端口与省略等价。
    for url in ("https://api.example/v2", "HTTPS://API.EXAMPLE:443/v3", "https://api.example:443/v1"):
        assert repository.update_model("m", inputs.ModelUpdate(baseUrl=url))["baseUrl"] == url
        assert repository.vault.decrypt(stored()["api_key_ciphertext"]) == "key-a"
    # 换协议、主机或端口：不带 apiKey 就被拒，旧密钥不会发往新的供应商。
    before = tuple(stored())
    for url in ("http://api.example:443/v1", "https://other.example/v1", "https://api.example:8443/v1",
                "https://api.example:80/v1"):
        with pytest.raises(ConfigError, match="apiKey"):
            repository.update_model("m", inputs.ModelUpdate(baseUrl=url))
        assert tuple(stored()) == before
    moved = repository.update_model("m", inputs.ModelUpdate(baseUrl="https://other.example/v1", apiKey=SecretStr("key-b")))
    assert moved["baseUrl"] == "https://other.example/v1" and repository.vault.decrypt(stored()["api_key_ciphertext"]) == "key-b"
    assert repository.update_model("m", inputs.ModelUpdate(baseUrl="http://other.example/v1", apiKey=None))["hasApiKey"] is False
    assert stored()["api_key_ciphertext"] is None
    assert repository.update_model("m", inputs.ModelUpdate(baseUrl="https://third.example/v1"))["baseUrl"] == "https://third.example/v1"
    with pytest.raises(NotFound):
        repository.update_model("missing", inputs.ModelUpdate(name="x"))


def test_api_address_rejects_invalid_ports_and_put_rejects_explicit_null():
    for url in ("https://api.example:abc/v1", "https://api.example:99999/v1", "https://api.example:-1/v1",
                "https://api.example:443:5/v1", "https://api.example:65536/v1"):
        with pytest.raises(ValidationError, match="端口"):
            inputs.ModelCreate.model_validate({"code": "m", "name": "模型", "baseUrl": url, "modelId": "a", "apiKey": "k"})
    assert inputs.api_origin("https://api.example:443/v1") == inputs.api_origin("HTTPS://API.EXAMPLE/v1") == (
        "https", "api.example", 443)
    assert inputs.api_origin("http://api.example:80/x") == ("http", "api.example", 80) != inputs.api_origin("https://api.example/x")
    for model, fields in ((inputs.ModelUpdate, ("name", "base_url", "model_id")), (inputs.PromptUpdate, ("name", "content")),
                          (inputs.RoleUpdate, ("name", "description", "resources"))):
        for field in fields:
            for key in (field, inputs.to_camel(field)):
                with pytest.raises(ValidationError, match="不能为 null"):
                    model.model_validate({key: None})
        assert model.model_validate({}).model_fields_set == set()  # 正常省略保持不变
    assert inputs.ModelUpdate.model_validate({"apiKey": None}).model_fields_set == {"api_key"}  # api_key 的 null 表示清除
    assert inputs.AccountUpdate.model_validate({"mentionPrefix": None, "defaultRole": None}).default_role is None
    assert inputs.RoleUpdate.model_validate({"name": "新名字"}).name == "新名字"
