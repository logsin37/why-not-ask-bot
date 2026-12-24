"""审核器运行路径：按消息取快照、审核记录固定审核器、回复风格只读状态库提示词，启动预检用 has_ready_reviewer。

这里核对的是桥接这一侧怎么调用配置仓储，所以仓储都由测试里的替身提供；真实仓储怎么解析会话覆盖与
Bot 默认审核器、怎么保存回复风格提示词，见 test_config_store。
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

import support
from bridge import admin, main
from bridge import review as review_module
from bridge.admin_records import Records
from bridge.config import ClassifierConfig, Config
from bridge.domain import Account, InboundMessage
from bridge.policy import ResourceDecision, make_permissions
from bridge.review import Reviewer, ReviewSetup
from bridge.service import DEFAULT_REPLY_STYLE, Bridge
from bridge.settings import Runtime
from bridge.store import Store
from test_rbac import (
    AllowReviewer, RecordingOpenCode, configure_sample, context_body, dispatch, sample_account, session_context_file,
)

ALLOW = {"choices": [{"finish_reason": "stop", "message": {"content": '{"verdict":"allow","reason_code":"safe"}'}}]}
STRICT, DEFAULT = ("strict", "严格审核器"), ("default", "默认审核器")


class Reviewers:
    """按消息解析审核器的仓储替身：会话覆盖优先于 Bot 默认，都解析不到时返回 None。"""

    def __init__(self):
        self.defaults = {}  # account_id -> ReviewSetup
        self.sessions = {}  # (account_id, chat_type, chat_id) -> ReviewSetup
        self.calls = []
        self.failure = None

    def review_snapshot(self, message):
        self.calls.append(message)
        if self.failure is not None:
            raise self.failure
        return self.sessions.get(message.chat) or self.defaults.get(message.account_id)


def snapshot(code, name, model_id):
    return ReviewSetup(model_id=model_id, prompt=f"{name} 的规则", timeout=5, default_prompt=False,
                       base_url=f"https://{code}.example/v1", api_key=f"key-{code}", model_code=f"model-{code}",
                       prompt_code=f"prompt-{code}", reviewer_code=code, reviewer_name=name)


def two_reviewers():
    reviewers = Reviewers()
    reviewers.defaults["wecom-a"] = snapshot(*DEFAULT, "model-default")
    reviewers.sessions[("wecom-a", "group", "team")] = snapshot(*STRICT, "model-strict")
    return reviewers


@pytest.fixture
def upstream(monkeypatch):
    """接住每次审核请求的 MockTransport；响应和请求到达时触发的动作可由测试替换。"""
    state = {"seen": [], "status": 200, "body": ALLOW, "on_request": None}

    def handler(request):
        state["seen"].append(request)
        if state["on_request"] is not None:
            state["on_request"]()
        return httpx.Response(state["status"], json=state["body"])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(review_module.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    return state


def review_rows(path):
    """review_calls 里与本文件断言有关的列，按 id 升序。"""
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT reviewer_code, reviewer_name, model, outcome, reason_code FROM review_calls ORDER BY id").fetchall()
    finally:
        connection.close()


def dump(path):
    connection = sqlite3.connect(path)
    try:
        return "\n".join(connection.iterdump())
    finally:
        connection.close()


def test_reviewer_takes_one_snapshot_per_message_and_records_that_reviewer(tmp_path, upstream):
    reviewers = two_reviewers()
    group = InboundMessage("wecom-a", "m1", "group", "team", "person", "整理代码")
    direct = InboundMessage("wecom-a", "m2", "single", "person", "person", "整理代码")
    path = tmp_path / "bridge.sqlite"

    async def run():
        with closing(Store(path)) as store:
            reviewer = Reviewer(store=store, message_loader=reviewers.review_snapshot, credentials=("admin-password",))
            assert (await reviewer.review(group, None, inbox_seq=None)).verdict == "allow"
            # 请求已经发出时，仓储里这个会话被改绑到别的审核器、模型也换了：这一次审核继续用开始时取的那份快照。
            upstream["on_request"] = lambda: reviewers.sessions.__setitem__(
                group.chat, snapshot("strict", "改名后的审核器", "model-changed"))
            assert (await reviewer.review(group, None, inbox_seq=None)).verdict == "allow"
            upstream["on_request"] = None
            # 解密出的 API key 不在固定客户端的请求头里，同样要从审核记录里抹掉。
            upstream["body"] = {**ALLOW, "debug": "Authorization: Bearer key-default"}
            # 之后开始的审核才按当时的配置解析：私聊没有覆盖，用 Bot 的默认审核器。
            assert (await reviewer.review(direct, None, inbox_seq=None)).verdict == "allow"

    asyncio.run(run())
    assert reviewers.calls == [group, group, direct]  # 每次审核把本轮消息交给仓储，只取一份
    assert [(str(request.url), request.headers["Authorization"], json.loads(request.content)["model"],
             json.loads(request.content)["messages"][0]["content"]) for request in upstream["seen"]] == [
        ("https://strict.example/v1/chat/completions", "Bearer key-strict", "model-strict", "严格审核器 的规则"),
        ("https://strict.example/v1/chat/completions", "Bearer key-strict", "model-strict", "严格审核器 的规则"),
        ("https://default.example/v1/chat/completions", "Bearer key-default", "model-default", "默认审核器 的规则"),
    ]
    items = Records(path).reviews(1, 10)["items"]
    assert [(item["id"], item["reviewer_code"], item["reviewer_name"]) for item in reversed(items)] == [
        (1, *STRICT), (2, *STRICT), (3, *DEFAULT)]
    detail = Records(path).review(3)
    assert (detail["model"], detail["reviewer_code"], detail["reviewer_name"]) == ("model-default", *DEFAULT)
    assert "key-default" not in detail["provider_response"]["debug"] and "已隐藏" in detail["provider_response"]["debug"]
    assert all(secret not in dump(path) for secret in ("key-strict", "key-default", "admin-password"))


def test_review_without_a_resolvable_reviewer_fails_closed(tmp_path, upstream):
    reviewers = Reviewers()
    reviewers.defaults["wecom-b"] = snapshot(*DEFAULT, "model-default")  # 只有另一个 Bot 配了审核器
    message = InboundMessage("wecom-a", "m1", "single", "person", "person", "整理代码")
    path = tmp_path / "bridge.sqlite"

    async def run():
        with closing(Store(path)) as store:
            reviewer = Reviewer(store=store, message_loader=reviewers.review_snapshot)
            assert await reviewer.review(message, None, inbox_seq=None) is None

    asyncio.run(run())
    # 不借别的 Bot 或更早的配置发请求；记录如实写明这次没有可用的审核器。
    assert upstream["seen"] == []
    assert review_rows(path) == [(None, None, "", "error", "not_configured")]
    connection = sqlite3.connect(path)
    try:
        assert json.loads(connection.execute("SELECT request_json FROM review_payloads").fetchone()[0]) == {
            "reason": "not_configured"}
    finally:
        connection.close()


@pytest.mark.parametrize("error", [ValueError("API key 解密失败"), TypeError("配置行损坏")])
def test_reviewer_does_not_swallow_lookup_failures_or_switch_to_another_reviewer(tmp_path, upstream, error):
    reviewers = two_reviewers()
    reviewers.failure = error
    message = InboundMessage("wecom-a", "m1", "single", "person", "person", "整理代码")
    path = tmp_path / "bridge.sqlite"

    async def run():
        with closing(Store(path)) as store:
            reviewer = Reviewer(store=store, message_loader=reviewers.review_snapshot)
            with pytest.raises(type(error)) as raised:
                await reviewer.review(message, None, inbox_seq=None)
            assert raised.value is error

    asyncio.run(run())
    # 不换一个审核器重试，也不留下审核记录：这条消息由入站循环按内部错误关闭，同样不放行。
    assert upstream["seen"] == []
    assert review_rows(path) == []


def test_reviewer_needs_a_message_loader_unless_configured_for_tests(tmp_path):
    client = httpx.AsyncClient(base_url="https://review.example/", transport=httpx.MockTransport(lambda _: None))
    with closing(Store(tmp_path / "bridge.sqlite")) as store:
        with pytest.raises(ValueError, match="message_loader"):
            Reviewer(store=store)
        with pytest.raises(ValueError, match="message_loader"):
            Reviewer(client, None, store)
        # 固定配置只供测试直接指定模型接入与提示词，没有按消息解析审核器的入口。
        assert Reviewer(client, ClassifierConfig(model="fake"), store).message_loader is None


def test_review_api_shows_the_reviewer_and_filters_by_it(tmp_path, upstream):
    home = tmp_path.resolve()
    manager = support.manager_for(home)
    manager._repository = SimpleNamespace(accounts=lambda: [])  # 记录接口只读状态库，不碰配置
    reviewers = two_reviewers()
    path = main.state_directory(home) / "bridge.sqlite"
    messages = [
        InboundMessage("wecom-a", "m1", "group", "team", "person", "整理代码"),   # 会话覆盖：strict
        InboundMessage("wecom-b", "m2", "single", "person", "person", "整理代码"),  # 没有可用的审核器
        InboundMessage("wecom-a", "m3", "single", "person", "person", "整理代码"),  # Bot 默认
        InboundMessage("wecom-a", "m4", "single", "person", "person", "整理代码"),  # Bot 默认，上游报错
    ]

    async def record():
        with closing(Store(path)) as store:
            with store.db:
                for account in ("wecom-a", "wecom-b"):
                    store.db.execute("INSERT INTO accounts(id,channel,bot_id) VALUES (?,?,?)", (account, "wecom", f"bot-{account}"))
                for seq, message in enumerate(messages, 1):
                    store.db.execute("""
                        INSERT INTO inbox(seq,account_id,message_id,chat_type,chat_id,payload,received) VALUES (?,?,?,?,?,?,?)
                    """, (seq, message.account_id, message.message_id, message.chat_type, message.chat_id, "{}", 1000 + seq))
            reviewer = Reviewer(store=store, message_loader=reviewers.review_snapshot)
            for seq, message in enumerate(messages, 1):
                if message.message_id == "m4":
                    upstream["status"] = 500
                    upstream["body"] = {"error": {"message": "upstream unavailable"}}
                await reviewer.review(message, None, inbox_seq=seq)

    asyncio.run(record())

    async def scenario():
        headers = {"Authorization": "Bearer fixture-token"}
        async with support.client(manager) as browser:
            page = await (await browser.get("/api/reviews", headers=headers)).json()
            assert [(item["id"], item["reviewer_code"], item["reviewer_name"], item["outcome"]) for item in page["items"]] == [
                (4, *DEFAULT, "error"), (3, *DEFAULT, "allow"), (2, None, None, "error"), (1, *STRICT, "allow")]
            assert all("model" not in item for item in page["items"])  # 模型接入只在单条详情里

            strict = await (await browser.get("/api/reviews?reviewer_code=strict", headers=headers)).json()
            assert strict["total"] == 1 and [item["id"] for item in strict["items"]] == [1]
            default = await (await browser.get("/api/reviews?reviewer_code=default&outcome=error", headers=headers)).json()
            assert [item["id"] for item in default["items"]] == [4]
            assert (await (await browser.get("/api/reviews?reviewer_code=missing", headers=headers)).json())["total"] == 0
            assert (await browser.get("/api/reviews?reviewer_code=" + "x" * 600, headers=headers)).status == 400

            detail = await (await browser.get("/api/reviews/1", headers=headers)).json()
            assert (detail["model"], detail["reviewer_code"], detail["reviewer_name"]) == ("model-strict", *STRICT)
            assert detail["request_options"]["model"] == "model-strict"

            options = await (await browser.get("/api/record-filters", headers=headers)).json()
            assert options == {
                "accounts": [{"id": "wecom-a", "channel": "wecom"}, {"id": "wecom-b", "channel": "wecom"}],
                "reviewers": [{"code": DEFAULT[0], "name": DEFAULT[1]}, {"code": STRICT[0], "name": STRICT[1]}],
            }
            dashboard = await (await browser.get("/api/dashboard", headers=headers)).json()
            assert [(item["id"], item["reviewer_code"], item["reviewer_name"]) for item in dashboard["recent_errors"]] == [
                (4, *DEFAULT), (2, None, None)]

    asyncio.run(scenario())
    assert all(secret not in dump(path) for secret in ("key-strict", "key-default"))


class StartupRepository:
    """启动预检用到的仓储入口替身：账号对象固定，has_ready_reviewer 的答案由测试给。"""

    def __init__(self, runtime, accounts):
        self.runtime_value, self.accounts = runtime, accounts
        self.asked, self.ready = [], False

    def runtime_accounts(self):
        return self.accounts

    def runtime(self, settings):
        return self.runtime_value

    def has_ready_reviewer(self, accounts):
        self.asked.append([account.id for account in accounts])
        return self.ready


def test_startup_checks_ask_has_ready_reviewer_about_the_enabled_bots_only(tmp_path, monkeypatch, capsys):
    settings = support.settings_for(tmp_path.resolve())
    enabled = sample_account().model_copy(update={"enabled": True})
    disabled = sample_account().model_copy(update={"id": "wecom-off", "bot_id": "other-bot", "enabled": False})
    runtime = Runtime(settings, [disabled, enabled], {enabled.id: "fixture-secret"})
    repository = StartupRepository(runtime, [disabled, enabled])

    with pytest.raises(ValueError, match="意图审核"):
        main.prepare(repository, settings)
    main.check_config(repository)
    assert "意图审核" in capsys.readouterr().out
    assert repository.asked == [["wecom-a"], ["wecom-a"]]  # 只问启用的 Bot，停用的不参与

    repository.ready = True
    assert main.prepare(repository, settings) is runtime
    main.check_config(repository)
    assert "意图审核" not in capsys.readouterr().out

    async def scenario():
        manager = admin.Manager(tmp_path.resolve())
        manager.settings = settings
        manager._repository = repository

        async def inspect():
            return "2.5.1", [{"providerID": "opencode", "modelID": "deepseek-v4.1-flash-free"}]

        monkeypatch.setattr(admin, "opencode_client", lambda _: SimpleNamespace(inspect=inspect))
        repository.ready = False
        with pytest.raises(ValueError, match="意图审核"):
            await manager.preflight()
        assert manager.worker is None and manager.error == ""
        repository.ready = True
        assert await manager.preflight() is runtime

    asyncio.run(scenario())
    assert repository.asked[-2:] == [["wecom-a"], ["wecom-a"]]


def test_bridge_runtime_passes_the_repository_lookup_to_the_reviewer(tmp_path, monkeypatch):
    settings = support.settings_for(tmp_path.resolve())
    account = sample_account().model_copy(update={"secret": "fixture-secret"})
    runtime = Runtime(settings, [account], {account.id: "fixture-secret"})
    message = InboundMessage(account.id, "m1", "group", "team", "person", "你好")
    asked = []
    repository = SimpleNamespace(review_snapshot=lambda incoming: asked.append(incoming))

    async def scenario():
        monkeypatch.setattr(main, "opencode_client", lambda _: RecordingOpenCode())
        with closing(Store(main.state_directory(tmp_path.resolve()) / "bridge.sqlite")) as store:
            async with main.bridge_runtime(runtime, store, repository) as (bridge, channels):
                assert list(channels) == [account.id]
                bridge.reviewer.message_loader(message)
            assert asked == [message]

    asyncio.run(scenario())


def test_reply_style_is_gone_from_account_files_and_permissions(tmp_path):
    sample = sample_account()
    # 账号不再有回复风格文件路径：配置里写了按未知字段拒绝，风格只来自状态库里的提示词。
    with pytest.raises(ValidationError, match="default_reply_style_markdown_path"):
        Account.model_validate({**sample.model_dump(), "default_reply_style_markdown_path": "/tmp/style.md"})
    with pytest.raises(TypeError, match="reply_style_file"):
        make_permissions(sample, ResourceDecision(resources=[], reason_code="configured"),
                         tmp_path, tmp_path / "artifacts", tmp_path / "tmp", reply_style_file=tmp_path / "style.md")

    # 没有挂配置仓储时没有风格提示词可用：用默认口吻，不再读任何文件。
    async def scenario():
        account = sample.model_copy(update={"secret": "test-secret"})
        root, _ = configure_sample(account, tmp_path)
        (tmp_path.resolve() / "style.md").write_text("不该被读到的风格正文", encoding="utf-8")
        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([account])
            bridge = Bridge(Config(data_root=str(root), accounts=[account]), store, AllowReviewer(), RecordingOpenCode())
            message = InboundMessage(account.id, "m1", "group", "team", "person", "你好")
            await dispatch(bridge, account, message)
            body = context_body(session_context_file(bridge, account, message))
            assert "## 回复风格\n" + DEFAULT_REPLY_STYLE in body and "不该被读到的风格正文" not in body
        finally:
            store.close()

    asyncio.run(scenario())
