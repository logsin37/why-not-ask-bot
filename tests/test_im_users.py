"""隔离验收：企微身份登记门禁、IM 用户缓存与只读管理接口。

所有测试只使用临时 SQLite、假审核器/执行器与本机替身 CLI，不读取真实凭据或访问网络。
"""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bridge import admin
from bridge.config import AdminConfig, Config
from bridge.domain import Account, InboundMessage
from bridge.review import ReviewDecision
from bridge.service import Bridge
from bridge.store import Store
from bridge.admin_records import Records
from bridge.wecom import WeCom, _Session


IMAGE_SOURCE = {
    "url": "https://ww-aibot-img-1258476243.cos.ap-guangzhou.myqcloud.com/image?sign=fixture",
    "aeskey": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
}

OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL, bot_id TEXT NOT NULL,
    UNIQUE(channel, bot_id)
);
CREATE TABLE IF NOT EXISTS chats (
    account_id TEXT NOT NULL REFERENCES accounts(id), chat_type TEXT NOT NULL,
    chat_id TEXT NOT NULL, chat_key TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL UNIQUE,
    owner TEXT NOT NULL, PRIMARY KEY(account_id, chat_type, chat_id)
);
"""


class StubEndpoint:
    def __init__(self, stub, name: str, config_dir: Path):
        self.stub = stub
        self.config_dir = config_dir
        self.whoami = config_dir / "whoami.json"
        self.users = config_dir / "users.json"
        self.sessions = config_dir / "sessions.json"
        self.fail = config_dir / "contact.fail"
        self.sessions_fail = config_dir / "sessions.fail"
        self.cli = stub.root / f"wecom-cli-{name}.py"
        script = f"""#!{sys.executable}
import json, os, sys
LOG = {str(stub.calls_file)!r}
WHO = {str(self.whoami)!r}
USERS = {str(self.users)!r}
SESSIONS = {str(self.sessions)!r}
SESSIONS_FAIL = {str(self.sessions_fail)!r}
FAIL = {str(self.fail)!r}
args = sys.argv[1:]
if "whoami" in args or (args and args[0] == "identity"):
    kind = "whoami"
elif args and args[0] == "auth":
    kind = "auth"
elif "aibot" in args and "sessions" in args:
    kind = "sessions"
elif "contact" in args or "search" in args:
    kind = "contact"
else:
    kind = "other"
record = {{"kind": kind, "argv": args,
           "config_dir": os.environ.get("WECOM_CLI_CONFIG_DIR"),
           "access_token": os.environ.get("WECOM_CLI_ACCESS_TOKEN"),
           "cwd": os.getcwd()}}
with open(LOG, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(record, ensure_ascii=False) + "\\n")
if kind == "auth":
    if "--status" in args:
        print("authorized")
    else:
        data = json.loads(open(WHO, encoding="utf-8").read())
        bot = data.get("bot_id") or data.get("botid") or data.get("botId")
        print("Status: authorized")
        print("Bot ID: " + str(bot))
    sys.exit(0)
if kind == "whoami":
    print(open(WHO, encoding="utf-8").read())
    sys.exit(0)
if kind == "sessions":
    if os.path.exists(SESSIONS_FAIL):
        print(json.dumps({{"error": {{"message": "fixture sessions unavailable"}}}}), file=sys.stderr)
        sys.exit(1)
    print(open(SESSIONS, encoding="utf-8").read())
    sys.exit(0)
if kind == "contact":
    if os.path.exists(FAIL):
        print(json.dumps({{"error": {{"message": "fixture contact lookup unavailable"}}}}), file=sys.stderr)
        sys.exit(1)
    print(open(USERS, encoding="utf-8").read())
    sys.exit(0)
print(json.dumps({{"error": {{"message": "unsupported fixture command"}}}}), file=sys.stderr)
sys.exit(2)
"""
        self.cli.write_text(script, encoding="utf-8")
        self.cli.chmod(0o755)
        self.set_whoami("fixture-bot")
        self.set_users([])
        self.set_sessions([])

    @property
    def identity(self) -> dict[str, str]:
        return {"cli": str(self.cli), "config_dir": str(self.config_dir)}

    def set_whoami(self, bot_id: str) -> None:
        payload = {
            "extra_identity_context": f"机器人身份\nBot ID: {bot_id}\n授权真人用户身份\n姓名: 测试用户\nuserid: fixture-admin",
            "bot_id": bot_id,
            "botid": bot_id,
            "botId": bot_id,
        }
        self.whoami.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def set_users(self, users: list[dict], *, hint: str | None = None) -> None:
        payload = {"users": users, "users_count": len(users)}
        if hint is not None:
            payload["hint"] = hint
        self.users.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def set_sessions(self, sessions: list[dict]) -> None:
        payload = {"sessions": sessions, "sessions_count": len(sessions)}
        self.sessions.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def set_sessions_fail(self, fail: bool = True) -> None:
        if fail:
            self.sessions_fail.write_text("1", encoding="utf-8")
        else:
            self.sessions_fail.unlink(missing_ok=True)

    def set_fail(self, fail: bool = True) -> None:
        if fail:
            self.fail.write_text("1", encoding="utf-8")
        else:
            self.fail.unlink(missing_ok=True)

    def calls(self, kind: str | None = None) -> list[dict]:
        if not self.stub.calls_file.exists():
            return []
        records = [json.loads(line) for line in self.stub.calls_file.read_text(encoding="utf-8").splitlines()
                   if line.strip()]
        own = [item for item in records if item.get("config_dir") == str(self.config_dir)]
        return [item for item in own if kind is None or item["kind"] == kind]

    def contact_calls(self) -> list[dict]:
        return self.calls("contact")

    def session_calls(self) -> list[dict]:
        return self.calls("sessions")


class IdentityStub:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.calls_file = self.root / "identity-calls.jsonl"
        self._next = 0

    def endpoint(self, name: str) -> StubEndpoint:
        self._next += 1
        config_dir = self.root / f"cfg-{self._next}-{name}"
        config_dir.mkdir(parents=True, exist_ok=True)
        return StubEndpoint(self, f"{self._next}-{name}", config_dir)


@pytest.fixture
def identity_stub(tmp_path):
    return IdentityStub(tmp_path / "identity-stub")


def make_account(account_id: str, bot_id: str, *, identity: dict | None = None,
                 resources: dict | None = None, roles: dict | None = None,
                 default_role: str | None = "chat", direct_roles: dict | None = None,
                 group_roles: dict | None = None, user_names: dict | None = None,
                 group_names: dict | None = None) -> Account:
    data = {
        "id": account_id,
        "bot_id": bot_id,
        "secret_env": "FIXTURE_BOT_SECRET",
        "enabled": True,
        "access": {
            "resources": resources or {},
            "roles": roles or {"chat": {"resources": []}},
            "default_role": default_role,
            "direct_roles": direct_roles or {},
            "group_roles": group_roles or {},
        },
    }
    if identity is not None:
        data["wecom_identity"] = identity
    if user_names is not None:
        data["user_names"] = user_names
    if group_names is not None:
        data["group_names"] = group_names
    return Account.model_validate(data)


def make_stub_user(userid: str, name: str, *, alias: str = "", departments: list[str] | None = None,
                   position: str = "") -> dict:
    return {
        "userid": userid,
        "name": name,
        "alias": alias,
        "departments": departments or [],
        "position": position,
    }


def incoming(account: Account, message_id: str, text: str, *, sender_id: str = "sender-a",
             chat_type: str = "single", chat_id: str | None = None, has_images: bool = False,
             image_sources: list[dict] | None = None, quote_text: str | None = None,
             quoted_message_id: str | None = None, is_plain_text_message: bool | None = None,
             identity_registered: bool | None = None) -> InboundMessage:
    return InboundMessage(
        account_id=account.id,
        message_id=message_id,
        chat_type=chat_type,
        chat_id=chat_id or sender_id,
        sender_id=sender_id,
        text=text,
        quote_text=quote_text,
        quoted_message_id=quoted_message_id,
        has_images=has_images,
        image_sources=image_sources,
        is_plain_text_message=is_plain_text_message,
        identity_registered=identity_registered,
    )


class CountingReviewer:
    def __init__(self):
        self.calls = 0

    async def review(self, message, previous, *, inbox_seq, images=None):
        self.calls += 1
        return ReviewDecision(verdict="allow", reason_code="safe")


class ForbiddenReviewer:
    async def review(self, *_args, **_kwargs):
        raise AssertionError("未注册用户的普通消息不应进入安全审核")


class RecordingOpenCode:
    def __init__(self):
        self.calls = []

    async def prepare(self, session_id, directory, model, permissions, owner=None, **kwargs):
        return None

    async def submit(self, session_id, prompt_id, text, *, files, before_send):
        if not before_send():
            return False
        self.calls.append({
            "session_id": session_id,
            "prompt_id": prompt_id,
            "text": text,
            "files": files,
        })
        return True

    async def result(self, session_id, prompt_id, **kwargs):
        return "已完成"

    async def verify_owner(self, session_id, owner):
        return None


def make_bridge(tmp_path: Path, accounts: list[Account], store: Store,
                reviewer=None, opencode=None) -> Bridge:
    config = Config(data_root=str(tmp_path / "data"), accounts=accounts)
    return Bridge(config, store, reviewer or CountingReviewer(), opencode or RecordingOpenCode())


async def receive_and_admit(bridge: Bridge, account: Account, message: InboundMessage) -> int:
    assert bridge.receive(message), "入站消息应写入待处理队列"
    row = bridge.store.db.execute(
        "SELECT * FROM inbox WHERE account_id=? AND message_id=?",
        (account.id, message.message_id),
    ).fetchone()
    assert row is not None
    await bridge.admit(account, row)
    return row["seq"]


def inbox_row(store: Store, account_id: str, message_id: str):
    row = store.db.execute(
        "SELECT * FROM inbox WHERE account_id=? AND message_id=?", (account_id, message_id)
    ).fetchone()
    assert row is not None
    return row


def task_count(store: Store, account_id: str | None = None) -> int:
    if account_id is None:
        return store.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    return store.db.execute("SELECT COUNT(*) FROM tasks WHERE account_id=?", (account_id,)).fetchone()[0]


def task_with_payload(store: Store, seq: int):
    return store.db.execute(
        "SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.seq=?", (seq,)
    ).fetchone()


def outbox_text(store: Store, seq: int) -> str:
    rows = store.db.execute(
        "SELECT text FROM outbox WHERE inbox_seq=? ORDER BY seq", (seq,)
    ).fetchall()
    return "\n".join(row["text"] for row in rows)


def seed_im_user(store: Store, account_id: str, sender_id: str, *, name: str, alias: str = "",
                 departments: list[str] | None = None, position: str = "",
                 verified_at: float = 1_800_000_000.0, refreshed_at: float = 1_800_000_000.0) -> None:
    with store.db:
        store.db.execute(
            """
            INSERT INTO im_users(account_id,sender_id,departments,name,alias,position,verified_at,refreshed_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id,sender_id) DO UPDATE SET
                name=excluded.name, alias=excluded.alias, departments=excluded.departments,
                position=excluded.position, verified_at=excluded.verified_at,
                refreshed_at=excluded.refreshed_at
            """,
            (account_id, sender_id, json.dumps(departments or [], ensure_ascii=False),
             name, alias, position, verified_at, refreshed_at),
        )


def test_account_wecom_identity_accepts_cli_and_config_dir(tmp_path, identity_stub):
    endpoint = identity_stub.endpoint("config")
    account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
    assert account.wecom_identity is not None
    assert Path(account.wecom_identity.cli) == endpoint.cli
    assert Path(account.wecom_identity.config_dir) == endpoint.config_dir


def test_identity_gate_only_applies_when_wecom_identity_is_configured(tmp_path, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("gate")
        legacy = make_account("wecom-legacy", "bot-legacy")
        gated = make_account("wecom-gated", "bot-gated", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([legacy, gated])
            reviewer = CountingReviewer()
            bridge = make_bridge(tmp_path, [legacy, gated], store, reviewer=reviewer)

            legacy_seq = await receive_and_admit(
                bridge, legacy, incoming(legacy, "legacy-msg", "未配置身份门禁的普通问题")
            )
            assert task_count(store, legacy.id) == 1
            assert reviewer.calls == 1
            assert "userInit" not in outbox_text(store, legacy_seq)

            gated_seq = await receive_and_admit(
                bridge, gated, incoming(gated, "gated-msg", "已配置身份门禁的普通问题")
            )
            assert task_count(store, gated.id) == 0
            assert task_count(store, legacy.id) == 1
            assert reviewer.calls == 1
            assert "userInit" in outbox_text(store, gated_seq)
        finally:
            store.close()

    asyncio.run(scenario())


def test_unregistered_media_is_guided_without_download_review_or_task(tmp_path, monkeypatch, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("media")
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())
            downloads = []

            async def forbidden_download(sources):
                downloads.append(sources)
                raise AssertionError("未注册用户图片不应下载")

            monkeypatch.setattr("bridge.service.download_images", forbidden_download)

            text_seq = await receive_and_admit(
                bridge, account, incoming(account, "unreg-text", "先帮我看看这个问题")
            )
            hybrid_seq = await receive_and_admit(
                bridge, account, incoming(account, "unreg-mixed", "看下这张截图", chat_type="group",
                                          chat_id="group-a", has_images=True,
                                          image_sources=[IMAGE_SOURCE])
            )
            for seq in (text_seq, hybrid_seq):
                assert "userInit" in outbox_text(store, seq)
            assert downloads == []
            assert task_count(store) == 0
            assert store.db.execute("SELECT COUNT(*) FROM review_calls").fetchone()[0] == 0
            assert endpoint.contact_calls() == []
        finally:
            store.close()

    asyncio.run(scenario())


def test_registration_matches_exact_sender_id_among_candidates_and_alias_suffix(
        tmp_path, monkeypatch, identity_stub):
    async def scenario():
        monkeypatch.setenv("WECOM_CLI_ACCESS_TOKEN", "fixture-token-must-not-reach-cli")
        monkeypatch.setenv("WECOM_CLI_CONFIG_DIR", str(tmp_path / "decoy-config"))
        endpoint = identity_stub.endpoint("register")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("user-other", "张三", alias="other", departments=["市场部"], position="经理"),
            make_stub_user("sender-a", "张三(zhangsan)", alias="zhangsan",
                           departments=["研发部", "平台组"], position="工程师"),
        ], hint="候选较多，仅返回部分结果")
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())

            seq = await receive_and_admit(
                bridge, account, incoming(account, "init-msg", "【userInit:张三】", sender_id="sender-a")
            )

            row = store.db.execute(
                "SELECT * FROM im_users WHERE account_id=? AND sender_id=?",
                (account.id, "sender-a"),
            ).fetchone()
            assert row is not None
            assert "张三" in row["name"]
            assert row["alias"] == "zhangsan"
            assert json.loads(row["departments"]) == ["研发部", "平台组"]
            assert row["position"] == "工程师"
            assert isinstance(row["verified_at"], (int, float)) and row["verified_at"] > 0
            assert isinstance(row["refreshed_at"], (int, float)) and row["refreshed_at"] > 0
            assert store.db.execute(
                "SELECT 1 FROM im_users WHERE account_id=? AND sender_id=?",
                (account.id, "user-other"),
            ).fetchone() is None
            assert task_count(store) == 0

            contact = endpoint.contact_calls()
            assert len(contact) == 1
            assert "张三" in " ".join(contact[0]["argv"])
            assert contact[0]["config_dir"] == str(endpoint.config_dir)
            assert all(call["access_token"] is None for call in endpoint.calls())
            assert all(call["config_dir"] == str(endpoint.config_dir) for call in endpoint.calls())

            before_calls = len(contact)
            partial = await receive_and_admit(
                bridge, account, incoming(account, "partial-init", "【userInit:张三】再加一句话",
                                          sender_id="sender-partial")
            )
            assert len(endpoint.contact_calls()) == before_calls
            assert store.db.execute(
                "SELECT 1 FROM im_users WHERE account_id=? AND sender_id=?",
                (account.id, "sender-partial"),
            ).fetchone() is None
            assert "userInit" in outbox_text(store, partial)
            assert task_count(store) == 0
            assert seq > 0
        finally:
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("hint", [None, "结果已截断，仅返回了部分候选"])
def test_unmatched_or_truncated_candidates_never_register_sender(tmp_path, identity_stub, hint):
    async def scenario():
        endpoint = identity_stub.endpoint("unmatched")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("other-1", "张三", alias="zhangsan", departments=["研发部"], position="工程师"),
            make_stub_user("other-2", "张三(zhangsan)", alias="zhangsan", departments=["市场部"], position="经理"),
        ], hint=hint)
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())

            seq = await receive_and_admit(
                bridge, account, incoming(account, "init-unmatched", "【userInit:张三】", sender_id="sender-a")
            )
            assert len(endpoint.contact_calls()) == 1
            assert store.db.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 0
            assert task_count(store) == 0
            assert "userInit" in outbox_text(store, seq)
        finally:
            store.close()

    asyncio.run(scenario())


def test_duplicate_matching_sender_candidates_do_not_register(tmp_path, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("duplicate")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan",
                           departments=["研发部"], position="工程师"),
            make_stub_user("sender-a", "张三", alias="zhangsan2",
                           departments=["市场部"], position="经理"),
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())

            seq = await receive_and_admit(
                bridge, account, incoming(account, "init-duplicate", "【userInit:张三】", sender_id="sender-a")
            )
            assert len(endpoint.contact_calls()) == 1
            assert store.db.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 0
            assert task_count(store) == 0
            reply = outbox_text(store, seq)
            assert "未能核实" in reply
            assert "userInit" in reply
        finally:
            store.close()

    asyncio.run(scenario())


def test_identity_command_requires_plain_message_without_images_or_quotes(
        tmp_path, monkeypatch, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("plain")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan",
                           departments=["研发部"], position="工程师"),
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())
            downloads = []

            async def forbidden_download(sources):
                downloads.append(sources)
                raise AssertionError("登记命令带图时不应下载图片")

            monkeypatch.setattr("bridge.service.download_images", forbidden_download)
            image_seq = await receive_and_admit(
                bridge, account, incoming(account, "init-image", "【userInit:张三】", sender_id="sender-a",
                                          has_images=True, image_sources=[IMAGE_SOURCE])
            )
            quote_seq = await receive_and_admit(
                bridge, account, incoming(account, "init-quote", "【userInit:张三】", sender_id="sender-a",
                                          quote_text="被引用的消息")
            )
            for seq in (image_seq, quote_seq):
                reply = outbox_text(store, seq)
                assert "请先@机器人发送" in reply
                assert "userInit" in reply
            assert downloads == []
            assert endpoint.contact_calls() == []
            assert store.db.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 0
            assert task_count(store) == 0
        finally:
            store.close()

    asyncio.run(scenario())


def test_identity_credentials_must_bind_to_account_bot_before_contact_lookup(tmp_path, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("mismatch")
        endpoint.set_whoami("other-bot")
        endpoint.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan",
                           departments=["研发部"], position="工程师"),
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())

            seq = await receive_and_admit(
                bridge, account, incoming(account, "init-mismatch", "【userInit:张三】", sender_id="sender-a")
            )
            assert endpoint.contact_calls() == []
            assert store.db.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 0
            assert task_count(store) == 0
            assert "userInit" in outbox_text(store, seq)
        finally:
            store.close()

    asyncio.run(scenario())


def test_registered_identity_is_shared_per_account_and_rbac_still_applies(tmp_path, identity_stub):
    async def scenario():
        endpoint_a = identity_stub.endpoint("bot-a")
        endpoint_a.set_whoami("bot-a")
        endpoint_a.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan", departments=["研发部"], position="工程师"),
        ])
        endpoint_b = identity_stub.endpoint("bot-b")
        endpoint_b.set_whoami("bot-b")
        endpoint_b.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan", departments=["研发部"], position="工程师"),
        ])
        resources = {"calc": {"kind": "tool", "description": "隔离测试计算器", "action": "calculator",
                              "pattern": "*"}}
        roles = {"chat": {"resources": []}, "calc": {"resources": ["calc"]}}
        account_a = make_account("wecom-a", "bot-a", identity=endpoint_a.identity,
                                 resources=resources, roles=roles,
                                 direct_roles={"sender-a": "calc", "sender-denied": None})
        account_b = make_account("wecom-b", "bot-b", identity=endpoint_b.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account_a, account_b])
            bridge = make_bridge(tmp_path, [account_a, account_b], store, reviewer=CountingReviewer())

            await receive_and_admit(
                bridge, account_a, incoming(account_a, "init-a", "【userInit:张三】", sender_id="sender-a")
            )
            assert store.db.execute(
                "SELECT 1 FROM im_users WHERE account_id=? AND sender_id=?",
                (account_a.id, "sender-a"),
            ).fetchone() is not None

            private_seq = await receive_and_admit(
                bridge, account_a, incoming(account_a, "a-private", "私聊继续", sender_id="sender-a")
            )
            private_task = store.db.execute(
                "SELECT * FROM tasks WHERE account_id=? ORDER BY seq DESC LIMIT 1", (account_a.id,)
            ).fetchone()
            assert private_task is not None
            assert json.loads(private_task["decision"])["resources"] == ["calc"]
            assert private_seq == private_task["seq"]

            group_seq = await receive_and_admit(
                bridge, account_a, incoming(account_a, "a-group", "群里也继续", sender_id="sender-a",
                                            chat_type="group", chat_id="group-a")
            )
            assert store.db.execute(
                "SELECT 1 FROM tasks WHERE account_id=? AND seq=?", (account_a.id, group_seq)
            ).fetchone() is not None
            assert task_count(store, account_a.id) == 2
            assert task_count(store, account_b.id) == 0

            b_seq = await receive_and_admit(
                bridge, account_b, incoming(account_b, "b-unregistered", "另一个 Bot 没注册", sender_id="sender-a")
            )
            assert task_count(store, account_b.id) == 0
            assert "userInit" in outbox_text(store, b_seq)
            assert endpoint_b.contact_calls() == []

            seed_im_user(store, account_a.id, "sender-denied", name="李四", alias="lisi",
                         departments=["市场部"], position="经理")
            before = task_count(store, account_a.id)
            denied = incoming(account_a, "a-denied", "已注册但无角色", sender_id="sender-denied")
            if bridge.receive(denied):
                row = store.db.execute(
                    "SELECT * FROM inbox WHERE account_id=? AND message_id=?",
                    (account_a.id, denied.message_id),
                ).fetchone()
                assert row is not None
                await bridge.admit(account_a, row)
            assert task_count(store, account_a.id) == before
        finally:
            store.close()

    asyncio.run(scenario())


def test_cached_identity_survives_refresh_failure_without_replaying_messages(tmp_path, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("cache")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("sender-a", "张三(zhangsan)", alias="zhangsan",
                           departments=["研发部"], position="工程师"),
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=CountingReviewer())

            await receive_and_admit(
                bridge, account, incoming(account, "init-cache", "【userInit:张三】", sender_id="sender-a")
            )
            assert len(endpoint.contact_calls()) == 1
            before = store.db.execute(
                "SELECT * FROM im_users WHERE account_id=? AND sender_id=?", (account.id, "sender-a")
            ).fetchone()
            assert before is not None

            await receive_and_admit(
                bridge, account, incoming(account, "cached-1", "第一条普通问题", sender_id="sender-a")
            )
            assert task_count(store, account.id) == 1
            assert len(endpoint.contact_calls()) == 1

            with store.db:
                store.db.execute(
                    "UPDATE im_users SET refreshed_at=0 WHERE account_id=? AND sender_id=?",
                    (account.id, "sender-a"),
                )
            endpoint.set_fail(True)

            await receive_and_admit(
                bridge, account, incoming(account, "cached-2", "刷新失败后继续使用缓存", sender_id="sender-a")
            )
            assert task_count(store, account.id) == 2
            after = store.db.execute(
                "SELECT * FROM im_users WHERE account_id=? AND sender_id=?", (account.id, "sender-a")
            ).fetchone()
            assert after is not None
            for field in ("name", "alias", "departments", "position", "verified_at"):
                assert after[field] == before[field]

            replay = incoming(account, "cached-2", "刷新失败后继续使用缓存", sender_id="sender-a")
            assert bridge.receive(replay) is False
            assert task_count(store, account.id) == 2

            await receive_and_admit(
                bridge, account, incoming(account, "init-failed-refresh", "【userInit:张三】", sender_id="sender-a")
            )
            assert task_count(store, account.id) == 2
            rows = store.db.execute(
                "SELECT * FROM im_users WHERE account_id=? AND sender_id=?", (account.id, "sender-a")
            ).fetchall()
            assert len(rows) == 1
            for field in ("name", "alias", "departments", "position", "verified_at"):
                assert rows[0][field] == before[field]
        finally:
            store.close()

    asyncio.run(scenario())


def test_identity_freeze_keeps_inflight_messages_unregistered_after_init_completes(
        tmp_path, monkeypatch, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("inflight")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan",
                           departments=["研发部"], position="工程师"),
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            reviewer = CountingReviewer()
            bridge = make_bridge(tmp_path, [account], store, reviewer=reviewer)
            identity = bridge.identity_cli(account)
            started = asyncio.Event()
            release = asyncio.Event()
            original_search_users = identity.search_users

            async def delayed_search_users(name):
                started.set()
                await release.wait()
                return await original_search_users(name)

            monkeypatch.setattr(identity, "search_users", delayed_search_users)
            downloads = []

            async def forbidden_download(sources):
                downloads.append(sources)
                raise AssertionError("未登记的冻结消息不应下载图片")

            monkeypatch.setattr("bridge.service.download_images", forbidden_download)

            init_msg = incoming(account, "inflight-init", "【userInit:张三】", sender_id="sender-a")
            assert bridge.receive(init_msg)
            init_row = inbox_row(store, account.id, init_msg.message_id)
            init_task = asyncio.create_task(bridge.admit(account, init_row))
            await asyncio.wait_for(started.wait(), 5)
            records = Records(tmp_path / "bridge.sqlite")
            binding, = records.inbound(1, 10, type="binding", status="running")["items"]
            assert {step["key"]: step["status"] for step in binding["steps"]} == {"format": "success", "cli": "running"}

            text_msg = incoming(account, "inflight-text", "等待登记时发送的文字", sender_id="sender-a")
            image_msg = incoming(account, "inflight-image", "等待登记时发送的截图", sender_id="sender-a",
                                 has_images=True, image_sources=[IMAGE_SOURCE])
            assert bridge.receive(text_msg)
            assert bridge.receive(image_msg)
            text_row = inbox_row(store, account.id, text_msg.message_id)
            image_row = inbox_row(store, account.id, image_msg.message_id)
            assert json.loads(text_row["payload"])["identity_registered"] is False
            assert json.loads(image_row["payload"])["identity_registered"] is False
            assert store.db.execute("SELECT COUNT(*) FROM inbox_images").fetchone()[0] == 0

            release.set()
            await init_task
            binding, = records.inbound(1, 10, type="binding")["items"]
            assert {step["key"]: step["status"] for step in binding["steps"]} == {
                "format": "success", "cli": "success", "verify": "success", "bind": "success",
            }
            assert store.db.execute(
                "SELECT 1 FROM im_users WHERE account_id=? AND sender_id=?",
                (account.id, "sender-a"),
            ).fetchone() is not None
            init_reply = outbox_text(store, init_row["seq"])
            assert "已核实" in init_reply
            assert "重新发送" in init_reply

            await bridge.admit(account, text_row)
            await bridge.admit(account, image_row)
            assert reviewer.calls == 0
            assert task_count(store) == 0
            assert downloads == []
            assert store.db.execute("SELECT COUNT(*) FROM inbox_images").fetchone()[0] == 0
            for row in (text_row, image_row):
                reply = outbox_text(store, row["seq"])
                assert "重新发送" in reply
                assert "userInit" in reply

            new_seq = await receive_and_admit(
                bridge, account,
                incoming(account, "after-init", "登记后的真正新消息", sender_id="sender-a")
            )
            assert reviewer.calls == 1
            assert task_count(store) == 1
            assert task_with_payload(store, new_seq) is not None
            new_payload = json.loads(inbox_row(store, account.id, "after-init")["payload"])
            assert new_payload["identity_registered"] is True
        finally:
            store.close()

    asyncio.run(scenario())


def test_wecom_quote_file_and_mixed_callbacks_are_not_plain_identity_commands(tmp_path, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("wecom-flags")
        endpoint.set_whoami("bot-a")
        endpoint.set_users([
            make_stub_user("sender-a", "张三", alias="zhangsan",
                           departments=["研发部"], position="工程师"),
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = make_bridge(tmp_path, [account], store, reviewer=ForbiddenReviewer())
            channel = WeCom(account, "fixture-secret", lambda message: None)
            session = _Session(None)

            def callback_body(message_id: str, *, msgtype: str = "text", quote: dict | None = None) -> dict:
                body = {
                    "aibotid": account.bot_id,
                    "msgid": message_id,
                    "chattype": "single",
                    "from": {"userid": "sender-a"},
                    "msgtype": msgtype,
                }
                if msgtype == "text":
                    body["text"] = {"content": "【userInit:张三】"}
                else:
                    body["mixed"] = {"msg_item": [
                        {"msgtype": "text", "text": {"content": "【userInit:张三】"}},
                    ]}
                if quote is not None:
                    body["quote"] = quote
                return body

            cases = [
                ("quote-image", "text", {"msgtype": "image", "image": IMAGE_SOURCE}),
                ("quote-file", "text", {"msgtype": "file", "file": {"filename": "报价单.pdf"}}),
                ("mixed-text", "mixed", None),
            ]
            for message_id, msgtype, quote in cases:
                body = callback_body(message_id, msgtype=msgtype, quote=quote)
                message = channel._inbound(session, {"headers": {"req_id": f"req-{message_id}"}}, body)
                assert message is not None
                assert message.message_id == message_id
                assert message.sender_id == "sender-a"
                assert message.text == "【userInit:张三】"
                assert message.quote_text is None
                assert message.has_images is False
                assert message.is_plain_text_message is False
                assert bridge.receive(message)
                row = inbox_row(store, account.id, message_id)
                await bridge.admit(account, row)
                assert endpoint.contact_calls() == []
                assert store.db.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 0
                assert task_count(store) == 0
                reply = outbox_text(store, row["seq"])
                assert "请先@机器人发送" in reply
                assert "userInit" in reply

            plain_body = callback_body("plain-init")
            plain = channel._inbound(session, {"headers": {"req_id": "req-plain-init"}}, plain_body)
            assert plain is not None
            assert plain.quote_text is None
            assert plain.has_images is False
            assert plain.is_plain_text_message is True
            assert plain.text == "【userInit:张三】"
            assert bridge.receive(plain)
            plain_row = inbox_row(store, account.id, "plain-init")
            await bridge.admit(account, plain_row)
            assert len(endpoint.contact_calls()) == 1
            assert store.db.execute(
                "SELECT 1 FROM im_users WHERE account_id=? AND sender_id=?",
                (account.id, "sender-a"),
            ).fetchone() is not None
            assert task_count(store) == 0
            assert "已核实" in outbox_text(store, plain_row["seq"])
        finally:
            store.close()

    asyncio.run(scenario())


def test_group_name_and_per_turn_speaker_follow_user_original_text(tmp_path, identity_stub):
    async def scenario():
        endpoint = identity_stub.endpoint("origin")
        endpoint.set_whoami("bot-a")
        endpoint.set_sessions([
            {"chat_id": "group-other", "chat_name": "无关群", "chat_type": "group",
             "last_msg_time": "2026-12-21 10:00:00"},
            {"chat_id": "group-a-copy", "chat_name": "相似群", "chat_type": "group",
             "last_msg_time": "2026-12-21 10:05:00"},
            {"chat_id": "group-a", "chat_name": "项目讨论", "chat_type": "group",
             "last_msg_time": "2026-12-21 10:10:00"},
            {"chat_id": "sender-a", "chat_name": "张三(zhangsan)", "chat_type": "single",
             "last_msg_time": "2026-12-21 10:15:00"},
        ])
        account = make_account("wecom-a", "bot-a", identity=endpoint.identity)
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            seed_im_user(store, account.id, "sender-a", name="张三(Zhangsan)", alias="zhangsan",
                         departments=["研发部", "平台组"], position="工程师")
            seed_im_user(store, account.id, "sender-b", name="李四", alias="lisi",
                         departments=["市场部", "销售部"], position="经理")
            opencode = RecordingOpenCode()
            bridge = make_bridge(tmp_path, [account], store, opencode=opencode)

            def context_file(message):
                chat = store.chat(message.chat)
                return bridge.root / "conversations" / account.id / chat["chat_key"] / "bridge-context.md"

            first_message = incoming(account, "origin-1", "第一轮原话", sender_id="sender-a",
                                     chat_type="group", chat_id="group-a")
            first_seq = await receive_and_admit(bridge, account, first_message)
            first_task = task_with_payload(store, first_seq)
            assert first_task is not None
            await bridge.execute_task(account, first_task)
            first_text = opencode.calls[-1]["text"]
            assert first_text.splitlines()[0] == "[Bridge]"
            assert first_text.endswith("\n\n[User]\n第一轮原话")
            first_sender = next(line for line in first_text.splitlines() if line.startswith("sender:"))
            assert first_sender == "sender: 张三（zhangsan）（主部门：研发部）"
            assert "sender_id: sender-a" in first_text.splitlines()
            assert "张三（zhangsan）" in first_sender
            assert "Zhangsan" not in first_text
            assert "研发部" in first_sender
            assert "群成员" not in first_text and "不同编号" not in first_text
            assert first_text.index("[Bridge]") < first_text.index("第一轮原话")
            first_context = context_file(first_message).read_text(encoding="utf-8")
            assert "企微群聊「项目讨论」" in first_context
            assert "未标注发言人的历史消息作者未知" in first_context
            assert "sender 只是本轮发言人的显示名" in first_context
            assert "项目讨论" not in first_text

            second_message = incoming(account, "origin-2", "第二轮原话", sender_id="sender-b",
                                      chat_type="group", chat_id="group-a")
            second_seq = await receive_and_admit(bridge, account, second_message)
            second_task = task_with_payload(store, second_seq)
            assert second_task is not None
            await bridge.execute_task(account, second_task)
            second_text = opencode.calls[-1]["text"]
            assert second_text.endswith("\n\n[User]\n第二轮原话")
            second_sender = next(line for line in second_text.splitlines() if line.startswith("sender:"))
            assert second_sender == "sender: 李四（lisi）（主部门：市场部）"
            assert "sender_id: sender-b" in second_text.splitlines()
            assert "李四（lisi）" in second_sender
            assert "市场部" in second_sender
            assert "群成员" not in second_sender and "不同编号" not in second_sender
            assert second_text.index("[Bridge]") < second_text.index("第二轮原话")
            assert context_file(second_message).read_bytes() == context_file(first_message).read_bytes()
            assert opencode.calls[-1]["session_id"] == opencode.calls[-2]["session_id"]

            session_calls = endpoint.session_calls()
            assert session_calls
            assert all(call["config_dir"] == str(endpoint.config_dir) for call in session_calls)
            assert any("aibot" in call["argv"] and "sessions" in call["argv"] for call in session_calls)

            private_message = incoming(account, "origin-private", "私聊原话", sender_id="sender-a")
            private_seq = await receive_and_admit(bridge, account, private_message)
            private_task = task_with_payload(store, private_seq)
            assert private_task is not None
            await bridge.execute_task(account, private_task)
            private_text = opencode.calls[-1]["text"]
            assert private_text.endswith("\n\n[User]\n私聊原话")
            private_sender = next(line for line in private_text.splitlines() if line.startswith("sender:"))
            assert private_sender == "sender: 张三（zhangsan）（主部门：研发部）"
            assert "sender_id: sender-a" in private_text.splitlines()
            assert private_text.index("[Bridge]") < private_text.index("私聊原话")
            assert "企微私聊" in context_file(private_message).read_text(encoding="utf-8")
            assert "项目讨论" not in private_text
            assert "项目讨论" not in context_file(private_message).read_text(encoding="utf-8")
        finally:
            store.close()

    asyncio.run(scenario())


def test_im_users_schema_contract_and_legacy_database_does_not_fabricate_users(tmp_path):
    path = tmp_path / "bridge.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(OLD_SCHEMA)
    connection.execute("INSERT INTO accounts VALUES ('wecom-old', 'wecom', 'old-bot')")
    connection.execute(
        "INSERT INTO chats VALUES ('wecom-old', 'group', 'legacy-group', 'legacy-key', 'seslegacy', 'owner')"
    )
    connection.commit()
    connection.close()

    store = Store(path)
    try:
        rows = store.db.execute("PRAGMA table_info(im_users)").fetchall()
        assert [row["name"] for row in rows] == [
            "account_id", "sender_id", "name", "alias", "departments", "position", "verified_at", "refreshed_at",
        ]
        types = {row["name"]: row["type"].upper() for row in rows}
        assert types["departments"] == "TEXT"
        assert types["verified_at"] == "REAL"
        assert types["refreshed_at"] == "REAL"
        primary = [row["name"] for row in sorted(rows, key=lambda row: row["pk"]) if row["pk"]]
        assert primary == ["account_id", "sender_id"]
        assert store.db.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 0
        assert store.db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 1
    finally:
        store.close()


def test_admin_im_users_endpoint_auth_pagination_filters_and_read_only(tmp_path):
    home = tmp_path.resolve()
    manager = admin.Manager(home)
    state = home / "state"
    state.mkdir(mode=0o700)
    store = Store(state / "bridge.sqlite")
    try:
        with store.db:
            store.db.execute("INSERT INTO accounts(id,channel,bot_id) VALUES ('wecom-a','wecom','bot-a')")
            store.db.execute("INSERT INTO accounts(id,channel,bot_id) VALUES ('wecom-b','wecom','bot-b')")
            store.db.execute("INSERT INTO accounts(id,channel,bot_id) VALUES ('other-c','dingtalk','bot-c')")
        seed_im_user(store, "wecom-a", "sender-1", name="张三", alias="zhangsan",
                     departments=["研发部", "平台组"], position="工程师",
                     verified_at=100.0, refreshed_at=200.0)
        seed_im_user(store, "wecom-a", "sender-2", name="李四", alias="lisi",
                     departments=["市场部"], position="经理",
                     verified_at=101.0, refreshed_at=201.0)
        seed_im_user(store, "wecom-b", "sender-3", name="王五", alias="",
                     departments=[], position="",
                     verified_at=102.0, refreshed_at=202.0)
        seed_im_user(store, "other-c", "sender-4", name="赵六", alias="zhaoliu",
                     departments=["外部"], position="顾问",
                     verified_at=103.0, refreshed_at=203.0)
    finally:
        store.close()

    manager.path.write_text(json.dumps({
        "accounts": [
            {"id": "wecom-a", "bot_id": "bot-a", "secret": "fixture-secret",
             "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}},
            {"id": "wecom-b", "bot_id": "bot-b", "secret": "fixture-secret",
             "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}},
        ],
    }), encoding="utf-8")
    token = {"Authorization": "Bearer im-users-token"}
    expected_fields = {
        "channel", "account_id", "sender_id", "name", "alias", "departments",
        "position", "verified_at", "refreshed_at",
    }

    async def scenario():
        app = admin.application(manager, "im-users-token", AdminConfig())
        async with TestClient(TestServer(app)) as browser:
            for headers in ({}, {"Authorization": "Bearer wrong-token"},
                            {**token, "Host": "other.example.test"}):
                result = await browser.get("/api/im-users", headers=headers)
                assert result.status in (401, 403)
            assert (await browser.get("/api/im-users")).status == 401
            assert (await browser.get("/api/im-users", headers={"Authorization": "Bearer wrong"})).status == 401
            assert (await browser.get("/api/im-users", headers={**token, "Host": "wrong.example.test"})).status == 403

            payload = await (await browser.get("/api/im-users", headers=token)).json()
            assert payload["total"] == 4
            assert payload["page"] == 1 and payload["page_size"] == 20
            assert len(payload["items"]) == 4
            by_sender = {item["sender_id"]: item for item in payload["items"]}
            for item in payload["items"]:
                assert set(item) == expected_fields
                assert isinstance(item["departments"], list)
                assert all(isinstance(part, str) for part in item["departments"])
            assert by_sender["sender-1"] == {
                "channel": "wecom", "account_id": "wecom-a", "sender_id": "sender-1",
                "name": "张三", "alias": "zhangsan", "departments": ["研发部", "平台组"],
                "position": "工程师", "verified_at": 100.0, "refreshed_at": 200.0,
            }
            assert by_sender["sender-3"]["departments"] == []
            assert by_sender["sender-4"]["channel"] == "dingtalk"

            first = await (await browser.get("/api/im-users?page=1&page_size=2", headers=token)).json()
            second = await (await browser.get("/api/im-users?page=2&page_size=2", headers=token)).json()
            assert first["total"] == second["total"] == 4
            assert len(first["items"]) == len(second["items"]) == 2
            first_ids = {item["sender_id"] for item in first["items"]}
            second_ids = {item["sender_id"] for item in second["items"]}
            assert first_ids.isdisjoint(second_ids)
            assert first_ids | second_ids == set(by_sender)

            assert (await (await browser.get(
                "/api/im-users", params={"q": "张"}, headers=token
            )).json())["total"] == 1
            assert (await (await browser.get(
                "/api/im-users", params={"q": "不存在"}, headers=token
            )).json())["total"] == 0
            assert (await (await browser.get(
                "/api/im-users", params={"channel": "wecom"}, headers=token
            )).json())["total"] == 3
            assert (await (await browser.get(
                "/api/im-users", params={"channel": "dingtalk"}, headers=token
            )).json())["total"] == 1
            assert (await (await browser.get(
                "/api/im-users", params={"account_id": "wecom-b"}, headers=token
            )).json())["total"] == 1
            assert (await (await browser.get(
                "/api/im-users", params={"q": "王五", "account_id": "wecom-a"}, headers=token
            )).json())["total"] == 0
            for query in ("page=0", "page=-1", "page=abc", "page_size=0", "page_size=101", "page_size=abc"):
                assert (await browser.get("/api/im-users?" + query, headers=token)).status == 400

            for method in ("post", "put", "patch", "delete"):
                response = await getattr(browser, method)("/api/im-users", headers=token, json={})
                assert response.status in (404, 405)
                response = await getattr(browser, method)("/api/im-users/sender-1", headers=token, json={})
                assert response.status in (404, 405)

            final = await (await browser.get("/api/im-users", headers=token)).json()
            assert final["total"] == 4
            assert {item["sender_id"] for item in final["items"]} == set(by_sender)

    asyncio.run(scenario())
    connection = sqlite3.connect(state / "bridge.sqlite")
    try:
        assert connection.execute("SELECT COUNT(*) FROM im_users").fetchone()[0] == 4
    finally:
        connection.close()
