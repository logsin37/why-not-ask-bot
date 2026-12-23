"""隔离验收：两个模拟企微账号复用同一批外部 ID 时的行为。

覆盖 DESIGN.md 的首次联调第 1 项，以及会话、任务和回传的边界：
去重按账号生效、角色和群授权互不影响、任务命令限原账号原会话、
同会话排队、不同会话并行、回传失败或未确认后仍可在原会话查询。
全部使用内存外的临时 SQLite 和假实现，不需要凭据或外部网络。
"""

import asyncio
import base64
import json
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from aibot import WsCmd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.admin_records import Records
from bridge.config import Config
from bridge.domain import Account, DeliveryRejected, InboundMessage, NotSent, RoleBinding, WeComIdentity
from bridge.media import ImageError, ImageSizeError
from bridge.opencode import OpenCodeError, OpenCodeInterrupted
from bridge.review import ReviewDecision, Reviewer
from bridge.service import Bridge
from bridge.store import Store
from bridge.wecom import WeCom, _Session

SHARED_GROUP = "group-shared"


class AllowReviewer:
    async def review(self, message, previous, *, inbox_seq):
        return ReviewDecision(verdict="allow", reason_code="safe")


def make_account(name, *, enabled=True, default_role="chat", group_roles=None, direct_roles=None,
                 roles=None, resources=None):
    return Account(
        id=name,
        bot_id=f"bot-{name}",
        secret_env="WECOM_BOT_SECRET",
        channel="wecom",
        enabled=enabled,
        external_tenant=f"tenant-{name}",
        access={
            "resources": resources or {},
            "roles": roles or {"chat": {"resources": []}},
            "default_role": default_role,
            "direct_roles": direct_roles or {},
            "group_roles": group_roles or {},
        },
    )


def make_bridge(tmp_path, accounts, opencode=None):
    config = Config(data_root=str(tmp_path / "data"), accounts=accounts)
    store = Store(tmp_path / "bridge.sqlite")
    store.register(config.accounts)
    return Bridge(config, store, AllowReviewer(), opencode)


def message(account, message_id, text="整理一下", *, chat_id=SHARED_GROUP, chat_type="group"):
    return InboundMessage(
        account_id=account.id,
        message_id=message_id,
        chat_type=chat_type,
        chat_id=chat_id,
        sender_id="user-shared",
        text=text,
    )


def post(bridge, account, incoming, *, expect_new=True):
    added = bridge.receive(incoming)
    assert added is expect_new
    row = bridge.store.db.execute(
        "SELECT * FROM inbox WHERE account_id=? AND message_id=?",
        (account.id, incoming.message_id),
    ).fetchone()
    assert row is not None
    return row


async def admit(bridge, account, incoming, *, already_received=False):
    if already_received:
        row = post(bridge, account, incoming, expect_new=False)
    else:
        row = post(bridge, account, incoming)
    await bridge.admit(account, row)
    return row["seq"]


def reason(store, seq):
    return store.db.execute("SELECT reason FROM inbox WHERE seq=?", (seq,)).fetchone()["reason"]


async def assert_unaccepted(bridge, account, incoming, allowed_reasons):
    """拒绝可以发生在入站筛选或准入审核，但都不能生成任务。"""
    if bridge.receive(incoming):
        seq = await admit(bridge, account, incoming, already_received=True)
        assert reason(bridge.store, seq) in allowed_reasons
    else:
        row = bridge.store.db.execute(
            "SELECT processed, reason, payload FROM inbox WHERE account_id=? AND message_id=?",
            (account.id, incoming.message_id),
        ).fetchone()
        assert tuple(row) == (1, "access_denied", '{"message_type": null}')
    count = bridge.store.db.execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE account_id=?", (account.id,)
    ).fetchone()["c"]
    assert count == 0


def outbox_text(store, seq):
    rows = store.db.execute(
        "SELECT text FROM outbox WHERE inbox_seq=? ORDER BY seq", (seq,)
    ).fetchall()
    return "\n".join(row["text"] for row in rows)


def accepted_task(store, seq):
    row = store.db.execute(
        "SELECT task_id FROM outbox WHERE inbox_seq=? AND kind='accepted'", (seq,)
    ).fetchone()
    assert row is not None and row["task_id"]
    return row["task_id"]


def inbox_payload(store, seq):
    row = store.db.execute("SELECT payload FROM inbox WHERE seq=?", (seq,)).fetchone()
    return json.loads(row["payload"])


def confirm_reply(store, seq):
    row = store.db.execute(
        "SELECT seq FROM outbox WHERE inbox_seq=? AND kind='reply'", (seq,)
    ).fetchone()
    assert row is not None
    assert store.delivery(row["seq"], "sent") == "sent"


def task(store, task_id):
    row = store.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    assert row is not None
    return row


@pytest.mark.parametrize("case", ["image", "mixed", "blocked", "bad_source", "download_failed", "too_large", "text_model"])
def test_wecom_images_stay_with_the_reviewed_turn(tmp_path, monkeypatch, case):
    image = "data:image/png;base64," + base64.b64encode(b"fixture image bytes").decode()
    source = {
        "url": "https://ww-aibot-img-1258476243.cos.ap-guangzhou.myqcloud.com/image?sign=fixture-signature",
        "aeskey": base64.b64encode(bytes(32)).decode(),
    }
    caption = "请解释截图里的报错"
    sent, delivered = [], []
    size_reply = "第 1 张图片超过 100 MiB 下载上限（下载大小约 110.00 MiB）。请裁剪或压缩后再发。"

    async def download(sources):
        assert sources == [source]
        if case == "download_failed":
            raise ImageError("图片下载失败")
        if case == "too_large":
            raise ImageSizeError(size_reply)
        return [image]

    def upstream(request):
        sent.append(json.loads(request.content))
        decision = {"verdict": "allow", "reason_code": "safe"}
        if case == "blocked":
            decision = {"verdict": "block", "reason_code": "credential_access", "reason": "请求披露凭据"}
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": json.dumps(decision),
                                                  "reasoning_content": f"attachment dump: {image.split(',')[1]}"}}
        ]})

    class VisionExecutor:
        async def supports_images(self, model):
            return case != "text_model"

        async def prepare(self, session_id, directory, model, permissions, owner=None, **kwargs):
            self.directory = directory
            self.permissions = permissions

        async def submit(self, session_id, message_id, text, *, files, before_send):
            assert before_send()
            # 图片随请求以完整 base64 data URI 提交，不再落盘成 file:// 附件。
            assert len(files) == 1
            assert set(files[0]) == {"uri", "name"} and files[0]["name"] == "image-1.png"
            header, _, data = files[0]["uri"].partition(",")
            assert header == "data:image/png;base64"
            assert base64.b64decode(data, validate=True) == b"fixture image bytes"
            assert files[0]["uri"] == image
            assert not list(Path(self.directory).rglob("image-*"))
            delivered.append(text)

        async def result(self, session_id, message_id):
            return "截图已读取。"

    async def scenario():
        account = make_account("vision")
        bridge = make_bridge(tmp_path, [account], VisionExecutor())
        channel = WeCom(account, "fixture-secret", bridge.receive)
        session = _Session(None)
        session.authenticated = True
        channel._session = session
        body = {"msgid": "fixture-message", "aibotid": account.bot_id, "from": {"userid": "user-shared"}}
        if case == "image":
            body.update(chattype="single", msgtype="image", image=source)
        else:
            attachment = {**source, "aeskey": "invalid"} if case == "bad_source" else source
            body.update(chattype="group", chatid=SHARED_GROUP, msgtype="mixed", mixed={"msg_item": [
                {"msgtype": "text", "text": {"content": f"@Bot {caption}"}},
                {"msgtype": "image", "image": attachment},
            ]})
        frame = {"cmd": WsCmd.CALLBACK, "headers": {"req_id": "fixture-request"}, "body": body}
        monkeypatch.setattr("bridge.service.download_images", download)

        try:
            async with httpx.AsyncClient(base_url="https://review.invalid", transport=httpx.MockTransport(upstream)) as client:
                bridge.reviewer = Reviewer(client, bridge.config.classifier, bridge.store)
                channel._on_frame(session, frame)
                channel._on_frame(session, frame)
                row, = bridge.store.pending_inbox(account.id)
                assert source["url"] not in row["payload"]
                seq = row["seq"]
                await bridge.admit(account, row)
                if case in {"bad_source", "download_failed", "too_large"}:
                    assert reason(bridge.store, seq) == "image_error"
                    if case == "too_large":
                        assert outbox_text(bridge.store, seq).endswith("\n" + size_reply)
                    else:
                        assert "图片无法读取" in outbox_text(bridge.store, seq)
                    assert not sent
                else:
                    parts = sent[0]["messages"][1]["content"]
                    text = json.loads(parts[0]["text"])["text"]
                    if case == "image":
                        assert "请说明图片" in text
                    else:
                        assert text == caption
                    assert parts[1] == {"type": "image_url", "image_url": {"url": image}}
                    audit = bridge.store.db.execute("SELECT request_json,provider_response_json FROM review_payloads").fetchone()
                    assert "[图片数据已隐藏]" in audit["request_json"] and image not in audit["request_json"]
                    assert image.split(",")[1] not in audit["provider_response_json"]
                    if case == "blocked":
                        assert outbox_text(bridge.store, seq).endswith("\n您的请求未通过安全校验，拒绝执行。")
                    else:
                        runnable, = bridge.store.runnable(account.id)
                        assert bridge.store.image_sources(seq) == []
                        await bridge.execute_task(account, runnable)
                        if case == "text_model":
                            assert not delivered
                            assert "执行模型不支持图片" in outbox_text(bridge.store, seq)
                        else:
                            prompt, = delivered
                            assert prompt.splitlines()[0] == "[Bridge]"
                            assert prompt.endswith("\n\n[User]\n" + text)
                            assert "images: 1" in prompt.splitlines()
                            assert "截图已读取" in outbox_text(bridge.store, seq)
                assert not bridge.store.runnable(account.id)
                assert bridge.store.image_sources(seq) == bridge.store.image_files(seq) == []
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_shared_ids_are_deduplicated_per_account_and_sessions_are_independent(tmp_path):
    async def scenario():
        alpha, beta = make_account("alpha"), make_account("beta")
        bridge = make_bridge(tmp_path, [alpha, beta])
        try:
            incoming_alpha = message(alpha, "shared-message")
            incoming_beta = message(beta, "shared-message")

            # 同样的消息 ID 在两个账号下各自首次接收，互不吞掉。
            assert bridge.receive(incoming_alpha) is True
            assert bridge.receive(incoming_beta) is True
            # 同账号重复投递只对应原处理记录。
            assert bridge.receive(incoming_alpha) is False
            assert bridge.receive(incoming_beta) is False

            for account in (alpha, beta):
                count = bridge.store.db.execute(
                    "SELECT COUNT(*) AS c FROM inbox WHERE account_id=?", (account.id,)
                ).fetchone()["c"]
                assert count == 1

            seq_alpha = await admit(bridge, alpha, incoming_alpha, already_received=True)
            seq_beta = await admit(bridge, beta, incoming_beta, already_received=True)
            assert reason(bridge.store, seq_alpha) == "accepted"
            assert reason(bridge.store, seq_beta) == "accepted"

            task_alpha = accepted_task(bridge.store, seq_alpha)
            task_beta = accepted_task(bridge.store, seq_beta)
            assert task_alpha != task_beta

            # 同一聊天标识在不同账号下对应不同的持久会话和工作目录键。
            chat_alpha = bridge.store.chat(("alpha", "group", SHARED_GROUP))
            chat_beta = bridge.store.chat(("beta", "group", SHARED_GROUP))
            assert chat_alpha["chat_key"] != chat_beta["chat_key"]
            assert chat_alpha["session_id"] != chat_beta["session_id"]
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_role_grants_are_evaluated_per_account(tmp_path):
    async def scenario():
        alpha = make_account("alpha")
        beta = make_account("beta", default_role=None)
        bridge = make_bridge(tmp_path, [alpha, beta])
        try:
            # 相同 user ID、群 ID、消息 ID，授权结果由各自账号角色决定。
            seq_alpha = await admit(bridge, alpha, message(alpha, "shared-role"))
            assert reason(bridge.store, seq_alpha) == "accepted"
            assert accepted_task(bridge.store, seq_alpha)
            await assert_unaccepted(
                bridge,
                beta,
                message(beta, "shared-role"),
                {"identity_denied"},
            )
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_group_grants_are_evaluated_per_account(tmp_path):
    async def scenario():
        alpha = make_account("alpha")
        beta = make_account("beta", default_role=None, group_roles={"other-group": "chat"})
        bridge = make_bridge(tmp_path, [alpha, beta])
        try:
            # beta 没有 group-shared 的群授权，即使成员角色相同也不能接单。
            seq_alpha = await admit(bridge, alpha, message(alpha, "shared-group"))
            assert reason(bridge.store, seq_alpha) == "accepted"
            await assert_unaccepted(
                bridge,
                beta,
                message(beta, "shared-group"),
                {"identity_denied"},
            )

            # beta 在自己获准的群里仍可独立工作。
            seq_beta_ok = await admit(
                bridge, beta, message(beta, "beta-own-group", chat_id="other-group")
            )
            assert reason(bridge.store, seq_beta_ok) == "accepted"
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("review", "expected"), [
    (ReviewDecision(verdict="block", reason_code="credential_access"), "review_blocked"),
    (None, "review_error"),
])
def test_review_block_and_error_do_not_create_tasks(tmp_path, review, expected):
    class ReviewerStub:
        async def review(self, message, previous, *, inbox_seq):
            return review

    async def scenario():
        account = make_account("alpha")
        bridge = make_bridge(tmp_path, [account])
        bridge.reviewer = ReviewerStub()
        try:
            seq = await admit(bridge, account, message(account, "m1"))
            assert reason(bridge.store, seq) == expected
            assert not bridge.store.runnable(account.id)
            receipt = bridge.store.next_delivery(account.id)
            assert receipt["kind"] == "accepted" and receipt["task_id"] is None
            bridge.store.delivery(receipt["seq"], "sent")
            assert bridge.store.next_delivery(account.id)["kind"] == "reply"
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["waiting", "identity", "image", "review"])
def test_intake_can_be_cancelled_before_creating_execution_task(tmp_path, monkeypatch, stage):
    async def scenario():
        account = make_account("alpha")
        if stage == "identity":
            cli_dir = tmp_path / "wecom-cli"
            cli_dir.mkdir()
            account.wecom_identity = WeComIdentity(config_dir=str(cli_dir))
        bridge = make_bridge(tmp_path, [account])
        blocked, stopped = asyncio.Event(), asyncio.Event()

        async def hold(*args, **kwargs):
            blocked.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        if stage == "identity":
            cli = bridge.identity_cli(account)
            monkeypatch.setattr(bridge, "registered", lambda *_: True)
            monkeypatch.setattr(cli, "group_name", hold)
        elif stage == "image":
            monkeypatch.setattr("bridge.service.download_images", hold)
        else:
            bridge.reviewer.review = hold
        incoming = message(account, "request")
        if stage == "image":
            incoming = replace(incoming, has_images=True, image_sources=[{"url": "fixture", "aeskey": "fixture"}])
        request = post(bridge, account, incoming)
        receipt = bridge.store.next_delivery(account.id)
        assert receipt["inbox_seq"] == request["seq"] and receipt["kind"] == "accepted"
        query, cancel = [line for line in receipt["text"].splitlines() if line.startswith("/")]
        bridge.store.delivery(receipt["seq"], "sent")

        loops = [asyncio.create_task(bridge.inbound_loop(account, control=True))]
        if stage != "waiting":
            loops.append(asyncio.create_task(bridge.inbound_loop(account)))
        try:
            if stage != "waiting":
                await asyncio.wait_for(blocked.wait(), timeout=3)
            query_row = post(bridge, account, message(account, "query", query))
            other = message(account, "other-cancel", cancel)
            denied = post(bridge, account, replace(other, sender_id="other-user"))
            cancel_row = post(bridge, account, message(account, "cancel", cancel))
            async with asyncio.timeout(3):
                while reason(bridge.store, cancel_row["seq"]) != "cancel":
                    await asyncio.sleep(0.01)
            expected = {"waiting": "等待处理", "identity": "正在确认会话", "image": "正在处理图片", "review": "正在审核"}
            assert expected[stage] in outbox_text(bridge.store, query_row["seq"])
            assert reason(bridge.store, denied["seq"]) == "task_denied"
            assert reason(bridge.store, request["seq"]) == "cancelled"
            assert "已取消" in outbox_text(bridge.store, cancel_row["seq"])
            if stage != "waiting":
                await asyncio.wait_for(stopped.wait(), timeout=3)
            await bridge.admit(account, request)  # 取消前已取到的队列快照不能重新开始处理。
            assert bridge.store.image_sources(request["seq"]) == []
            assert bridge.store.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
            followup = await admit(bridge, account, message(account, "query-after", query))
            assert "已取消" in outbox_text(bridge.store, followup)
        finally:
            for loop in loops:
                loop.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
            bridge.store.close()

    asyncio.run(scenario())


def test_task_commands_are_scoped_to_origin_account_and_chat(tmp_path):
    async def scenario():
        alpha, beta = make_account("alpha"), make_account("beta")
        bridge = make_bridge(tmp_path, [alpha, beta])
        try:
            seq = await admit(bridge, alpha, message(alpha, "message-task"))
            task_id = accepted_task(bridge.store, seq)
            receipt = outbox_text(bridge.store, seq)
            commands = [line for line in receipt.splitlines() if line.startswith("/")]
            assert "群聊先 @我" in receipt
            assert commands == [
                f"/任务 {task_id}", f"/取消 {task_id}",
            ]

            # 另一账号即使复用相同群 ID 和消息 ID，也查不到、取消不了、续接不了。
            seq = await admit(
                bridge, beta, message(beta, "command-query", f"/任务 {task_id}")
            )
            assert reason(bridge.store, seq) == "task_denied"
            assert "找不到可操作的任务" in outbox_text(bridge.store, seq)

            seq = await admit(
                bridge, beta, message(beta, "command-cancel", f"/取消 {task_id}")
            )
            assert reason(bridge.store, seq) == "task_denied"
            assert task(bridge.store, task_id)["state"] == "queued"

            seq = await admit(
                bridge, beta, message(beta, "command-continue", f"/继续 {task_id} 再整理")
            )
            assert reason(bridge.store, seq) == "task_denied"
            assert bridge.store.db.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE account_id='beta'"
            ).fetchone()["c"] == 0

            # 同账号的另一个会话也不能操作原会话的任务。
            seq = await admit(
                bridge,
                alpha,
                message(alpha, "command-other-chat", f"/任务 {task_id}", chat_id="other-group"),
            )
            assert reason(bridge.store, seq) == "task_denied"

            # 同群非发起人，编号与格式正确也没有代管权限。
            for verb in ("任务", "取消"):
                incoming = message(alpha, f"other-sender-{verb}", f"/{verb} {task_id}")
                seq = await admit(bridge, alpha, replace(incoming, sender_id="other-user"))
                assert reason(bridge.store, seq) == "task_denied"
                assert "原会话由任务发起人或获授权的代管人" in outbox_text(bridge.store, seq)
            assert task(bridge.store, task_id)["state"] == "queued"

            # 从受理回执复制的查询命令可以直接使用。
            seq = await admit(bridge, alpha, message(alpha, "command-query", commands[0]))
            assert reason(bridge.store, seq) == "query"
            assert f"{task_id} 排队中" in outbox_text(bridge.store, seq)

            seq = await admit(bridge, alpha, message(alpha, "command-both", f"/任务 {task_id}\n/取消 {task_id}"))
            assert reason(bridge.store, seq) == "task_denied"
            assert "请单独发送" in outbox_text(bridge.store, seq)
            assert bridge.store.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1

            # 原会话续接会生成带 parent_id 的新任务。
            seq = await admit(
                bridge, alpha, message(alpha, "command-continue", f"/继续 {task_id} 再整理")
            )
            assert reason(bridge.store, seq) == "accepted"
            child_id = accepted_task(bridge.store, seq)
            assert task(bridge.store, child_id)["parent_id"] == task_id

            # 原会话取消只影响目标任务。
            seq = await admit(
                bridge, alpha, message(alpha, "command-cancel", commands[1])
            )
            assert reason(bridge.store, seq) == "cancel"
            assert task(bridge.store, task_id)["state"] == "cancelled"
            assert task(bridge.store, child_id)["state"] == "queued"
            assert "已取消" in outbox_text(bridge.store, seq)

            seq = await admit(bridge, alpha, message(alpha, "command-cancel-again", f"/取消 {task_id}"))
            assert outbox_text(bridge.store, seq) == f"{task_id} 已取消。"

            seq = await admit(
                bridge, alpha, message(alpha, "command-query-after", f"/任务 {task_id}")
            )
            assert reason(bridge.store, seq) == "query"
            assert "已取消" in outbox_text(bridge.store, seq)
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_task_command_flow_payload_type_filter_and_step_projection(tmp_path):
    async def scenario():
        alpha = make_account("alpha")
        bridge = make_bridge(tmp_path, [alpha])
        try:
            normal_group = await admit(bridge, alpha, message(alpha, "normal-group"))
            task_group = accepted_task(bridge.store, normal_group)
            normal_single = await admit(
                bridge, alpha, message(alpha, "normal-single", chat_id="user-1", chat_type="single")
            )
            task_single = accepted_task(bridge.store, normal_single)

            query_group = await admit(
                bridge, alpha, message(alpha, "query-group", f"/任务 {task_group}")
            )
            result_group = await admit(
                bridge, alpha, message(alpha, "result-group", f"/结果 {task_group}")
            )
            cancel_single = await admit(
                bridge, alpha,
                message(alpha, "cancel-single", f"/取消 {task_single}", chat_id="user-1", chat_type="single"),
            )
            assert reason(bridge.store, cancel_single) == "cancel"
            for seq in (query_group, result_group, cancel_single):
                confirm_reply(bridge.store, seq)

            parse_reject = await admit(
                bridge, alpha, message(alpha, "parse-reject", "/任务")
            )
            missing = await admit(
                bridge, alpha, message(alpha, "exec-missing", "/结果 t-0000000000000000")
            )
            denied = await admit(
                bridge, alpha,
                replace(message(alpha, "exec-denied", f"/取消 {task_group}"), sender_id="other-user"),
            )
            for seq in (parse_reject, missing, denied):
                assert reason(bridge.store, seq) == "task_denied"
                confirm_reply(bridge.store, seq)
            assert task(bridge.store, task_group)["state"] == "queued"

            pending_query = await admit(
                bridge, alpha, message(alpha, "query-pending", f"/任务 {task_group}")
            )
            records = Records(tmp_path / "bridge.sqlite")

            def by_seq(page):
                return {item["seq"]: item for item in page["items"]}

            pending = by_seq(records.inbound(1, 100))[pending_query]
            pending_steps = {step["key"]: step for step in pending["steps"]}
            assert pending["type"] == "task_command"
            assert pending_steps["command_parse"]["status"] == "success"
            assert pending_steps["command_execute"]["status"] == "success"
            assert pending_steps.get("reply", {}).get("status") != "success"
            confirm_reply(bridge.store, pending_query)

            continued = await admit(
                bridge, alpha, message(alpha, "continue-ok", f"/继续 {task_group} 继续整理")
            )
            assert reason(bridge.store, continued) == "accepted"
            assert task(bridge.store, accepted_task(bridge.store, continued))["parent_id"] == task_group
            rejected_continue = await admit(
                bridge, alpha, message(alpha, "continue-rejected", f"/继续 {task_group}")
            )
            assert reason(bridge.store, rejected_continue) == "task_denied"
            confirm_reply(bridge.store, rejected_continue)

            class BlockedReviewer:
                async def review(self, *args, **kwargs):
                    return ReviewDecision(verdict="block", reason_code="other_policy")

            reviewer = bridge.reviewer
            bridge.reviewer = BlockedReviewer()
            try:
                blocked = await admit(
                    bridge, alpha,
                    message(alpha, "blocked-normal", "普通拒绝", chat_id="user-2", chat_type="single"),
                )
            finally:
                bridge.reviewer = reviewer
            assert reason(bridge.store, blocked) == "review_blocked"
            confirm_reply(bridge.store, blocked)

            command_seqs = {query_group, result_group, cancel_single, pending_query,
                            parse_reject, missing, denied}
            for seq in command_seqs:
                assert inbox_payload(bridge.store, seq).get("task_command") is True
            for seq in (normal_group, normal_single, continued, rejected_continue, blocked):
                assert inbox_payload(bridge.store, seq).get("task_command") is not True

            items = by_seq(records.inbound(1, 100))
            assert {seq for seq, item in items.items() if item["type"] == "task_command"} == command_seqs
            for seq in (normal_group, normal_single, continued, rejected_continue, blocked):
                assert items[seq]["type"] == "conversation"

            assert {item["seq"] for item in records.inbound(1, 100, type="task_command")["items"]} == command_seqs
            group_commands = {query_group, result_group, parse_reject, missing, denied, pending_query}
            assert {item["seq"] for item in records.inbound(
                1, 100, type="task_command", chat_type="group")["items"]
            } == group_commands
            assert {item["seq"] for item in records.inbound(
                1, 100, type="task_command", chat_type="single")["items"]
            } == {cancel_single}
            assert {item["seq"] for item in records.inbound(
                1, 100, type="conversation", chat_type="single")["items"]
            } == {normal_single, blocked}

            command_keys = ["identity", "command_parse", "command_execute", "reply"]
            for seq in (query_group, result_group, cancel_single, pending_query):
                item = items[seq]
                assert item["status"] == "completed"
                assert [step["key"] for step in item["steps"]] == command_keys
                assert [step["status"] for step in item["steps"]] == ["success"] * 4

            parsed = items[parse_reject]
            assert parsed["status"] == "rejected"
            assert [step["key"] for step in parsed["steps"]] == ["identity", "command_parse", "reply"]
            parsed_steps = {step["key"]: step for step in parsed["steps"]}
            assert parsed_steps["identity"]["status"] == "success"
            assert parsed_steps["command_parse"]["status"] == "rejected"
            assert parsed_steps["reply"]["status"] == "success"

            for seq in (missing, denied):
                item = items[seq]
                assert item["status"] == "rejected"
                assert [step["key"] for step in item["steps"]] == command_keys
                assert [step["status"] for step in item["steps"]] == [
                    "success", "success", "rejected", "success",
                ]

            for seq in (continued, rejected_continue, normal_group, normal_single, blocked):
                keys = {step["key"] for step in items[seq]["steps"]}
                assert "command_parse" not in keys and "command_execute" not in keys
            rejected = items[rejected_continue]
            assert rejected["status"] == "rejected"
            assert [step["key"] for step in rejected["steps"]] == [
                "identity", "continue_validation", "reply",
            ]
            assert [step["status"] for step in rejected["steps"]] == ["success", "rejected", "success"]
            assert {step["key"]: step["status"] for step in items[blocked]["steps"]}["review"] == "rejected"
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_running_task_cancel_command_completes_without_marking_target_cancelled(tmp_path):
    async def scenario():
        alpha = make_account("alpha")
        bridge = make_bridge(tmp_path, [alpha])
        try:
            seq = await admit(bridge, alpha, message(alpha, "running-task"))
            task_id = accepted_task(bridge.store, seq)
            assert bridge.store.change(task_id, "queued", "running")
            cancel_seq = await admit(bridge, alpha, message(alpha, "cancel-running", f"/取消 {task_id}"))
            assert reason(bridge.store, cancel_seq) == "cancel"
            assert bridge.store.state(task_id) == "cancelling"
            assert "已请求取消" in outbox_text(bridge.store, cancel_seq)
            confirm_reply(bridge.store, cancel_seq)

            items = {
                item["seq"]: item
                for item in Records(tmp_path / "bridge.sqlite").inbound(1, 20)["items"]
            }
            command = items[cancel_seq]
            assert command["type"] == "task_command"
            assert command["status"] == "completed"
            assert [step["key"] for step in command["steps"]] == [
                "identity", "command_parse", "command_execute", "reply",
            ]
            assert [step["status"] for step in command["steps"]] == ["success"] * 4
            assert inbox_payload(bridge.store, cancel_seq).get("task_command") is True
            target = items[seq]
            assert target["type"] == "conversation"
            assert target["status"] == "cancelling"
            assert bridge.store.state(task_id) == "cancelling"
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_same_session_is_ordered_and_distinct_sessions_are_eligible(tmp_path):
    async def scenario():
        alpha = make_account("alpha")
        bridge = make_bridge(tmp_path, [alpha])
        try:
            first = accepted_task(
                bridge.store, await admit(bridge, alpha, message(alpha, "task-first"))
            )
            second = accepted_task(
                bridge.store, await admit(bridge, alpha, message(alpha, "task-second"))
            )
            other = accepted_task(
                bridge.store,
                await admit(
                    bridge, alpha, message(alpha, "task-other", chat_id="group-two")
                ),
            )

            assert task(bridge.store, first)["session_id"] == task(bridge.store, second)["session_id"]
            assert task(bridge.store, other)["session_id"] != task(bridge.store, first)["session_id"]

            # 同会话只有最早的任务可执行；不同会话的任务同时可执行。
            runnable = bridge.store.runnable("alpha")
            assert [row["id"] for row in runnable] == [first, other]

            bridge.store.finish(runnable[0], "succeeded", "完成", result="ok", notify=False)

            runnable = bridge.store.runnable("alpha")
            assert [row["id"] for row in runnable] == [second, other]
        finally:
            bridge.store.close()

    asyncio.run(scenario())


class BarrierOpenCode:
    """两个不同会话的结果同时到达时才放行，用来验证并发。"""

    def __init__(self):
        self.active = 0
        self.peak = 0
        self.started = asyncio.Event()

    async def prepare(self, session_id, directory, model, permissions, owner):
        return None

    async def submit(self, session_id, message_id, text, *, files, before_send):
        return before_send()

    async def result(self, session_id, message_id):
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active >= 2:
            self.started.set()
        try:
            await asyncio.wait_for(self.started.wait(), timeout=2)
        finally:
            self.active -= 1
        return f"answer:{session_id}"


@pytest.mark.parametrize("stage", ["prepare", "preflight", "submit"])
def test_cancellation_at_opencode_dispatch_boundary(tmp_path, stage):
    class DispatchBarrier(BarrierOpenCode):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()
            self.interrupted = asyncio.Event()
            self.submissions = 0

        async def prepare(self, *args):
            if stage == "prepare":
                self.started.set()
                await self.release.wait()

        async def submit(self, *args, before_send, **kwargs):
            if stage == "preflight":
                self.started.set()
                await self.release.wait()
            if not before_send():
                return False
            self.submissions += 1
            self.started.set()
            await self.release.wait()
            return True

        async def verify_owner(self, session_id, owner):
            assert owner

        async def interrupt(self, session_id):
            self.interrupted.set()

        async def result(self, *args):
            await self.interrupted.wait()
            raise OpenCodeInterrupted("interrupted")

    async def scenario():
        account = make_account("alpha")
        engine = DispatchBarrier()
        bridge = make_bridge(tmp_path, [account], engine)
        canceller = asyncio.create_task(bridge.cancel_loop())
        worker = None
        try:
            task_id = accepted_task(bridge.store, await admit(bridge, account, message(account, "request")))
            row, = bridge.store.runnable(account.id)
            assert bridge.store.change(task_id, "queued", "running")
            await bridge.ready.acquire()
            bridge.active_sessions.add(row["session_id"])
            worker = asyncio.create_task(bridge.run_task(account, row, False))
            await asyncio.wait_for(engine.started.wait(), timeout=3)
            await admit(bridge, account, message(account, "cancel", f"/取消 {task_id}"))
            assert bridge.store.state(task_id) == "cancelling"
            assert not engine.interrupted.is_set()
            engine.release.set()
            await asyncio.wait_for(worker, timeout=3)
            assert bridge.store.state(task_id) == "cancelled"
            assert engine.submissions == int(stage == "submit")
            assert engine.interrupted.is_set() is (stage == "submit")
        finally:
            workers = [canceller] + ([worker] if worker is not None else [])
            for running in workers:
                running.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            bridge.store.close()

    asyncio.run(scenario())


def test_distinct_sessions_execute_concurrently(tmp_path):
    async def scenario():
        alpha = make_account("alpha")
        fake = BarrierOpenCode()
        bridge = make_bridge(tmp_path, [alpha], fake)
        try:
            first = accepted_task(
                bridge.store, await admit(bridge, alpha, message(alpha, "task-one"))
            )
            second = accepted_task(
                bridge.store,
                await admit(bridge, alpha, message(alpha, "task-two", chat_id="group-two")),
            )
            rows = bridge.store.runnable("alpha")
            assert {row["id"] for row in rows} == {first, second}
            for row in rows:
                assert bridge.store.change(row["id"], "queued", "running")

            await asyncio.gather(*(bridge.execute_task(alpha, row) for row in rows))

            assert fake.peak >= 2
            assert bridge.store.state(first) == "succeeded"
            assert bridge.store.state(second) == "succeeded"
        finally:
            bridge.store.close()

    asyncio.run(scenario())


class FailingChannel:
    connected = True

    def __init__(self, error):
        self.error = error
        self.calls = []

    async def send(self, chat_type, chat_id, text, reply_ref):
        self.calls.append((chat_type, chat_id, text, reply_ref))
        raise self.error


@pytest.mark.parametrize(
    ("error", "status", "label"),
    [
        (DeliveryRejected("平台拒绝"), "failed", "发送失败"),
        (RuntimeError("连接中断"), "unconfirmed", "发送未确认"),
    ],
    ids=["rejected", "unconfirmed"],
)
def test_failed_or_unconfirmed_delivery_is_queryable_in_original_session(
    tmp_path, error, status, label
):
    async def scenario():
        alpha = make_account("alpha")
        bridge = make_bridge(tmp_path, [alpha])
        try:
            seq = await admit(bridge, alpha, message(alpha, "message-task"))
            task_id = accepted_task(bridge.store, seq)
            row = task(bridge.store, task_id)
            bridge.store.finish(
                row, "succeeded", f"{task_id} 已完成。\n最终答案", result="最终答案"
            )

            channel = FailingChannel(error)
            # 第一次发受理消息，第二次发最终结果，两次都失败。
            assert await bridge.deliver_once(alpha, channel) is True
            assert await bridge.deliver_once(alpha, channel) is True
            assert bridge.store.delivery_status(task_id) == status

            # 投递失败不丢任务；原账号原会话仍能查询状态、投递状态和结果。
            seq = await admit(
                bridge, alpha, message(alpha, "command-query", f"/任务 {task_id}")
            )
            assert reason(bridge.store, seq) == "query"
            text = outbox_text(bridge.store, seq)
            assert task_id in text
            assert "已完成" in text
            assert label in text
            assert "最终答案" in text
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_stale_callback_switches_to_push_after_known_non_delivery(tmp_path):
    async def scenario():
        account = make_account("alpha")
        bridge = make_bridge(tmp_path, [account])
        try:
            incoming = InboundMessage("alpha", "message", "group", SHARED_GROUP, "user-shared", "整理",
                                      reply_ref="old-connection")
            await admit(bridge, account, incoming)
            channel = FailingChannel(NotSent("old connection"))
            assert await bridge.deliver_once(account, channel)
            assert channel.calls[0][-1] == "old-connection"
            bridge.store.db.execute("UPDATE outbox SET due=0")
            assert await bridge.deliver_once(account, channel)
            assert channel.calls[1][1] == SHARED_GROUP
            assert channel.calls[1][-1] is None
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("delivery", ["pending", "sending", "sent"])
def test_cancel_after_completion_preserves_result_and_prevents_unsent_notifications(tmp_path, delivery):
    async def scenario():
        account = make_account("alpha")
        bridge = make_bridge(tmp_path, [account])
        try:
            request_seq = await admit(bridge, account, message(account, "request"))
            task_id = accepted_task(bridge.store, request_seq)
            receipt = bridge.store.next_delivery(account.id)
            bridge.store.delivery(receipt["seq"], "sent")
            bridge.store.finish(task(bridge.store, task_id), "succeeded", "已完成。", result="保留的结果")
            final = bridge.store.next_delivery(account.id)
            bridge.store.delivery(final["seq"], delivery)

            seq = await admit(bridge, account, message(account, "cancel", f"/取消 {task_id}"))
            reply = outbox_text(bridge.store, seq)
            assert ("待发送的通知已取消" in reply) is (delivery == "pending")
            assert ("已停止后续重试" in reply) is (delivery == "sending")
            expected = {"pending": "cancelled", "sending": "stop_retry", "sent": "sent"}[delivery]
            assert bridge.store.delivery_status(task_id) == expected
            if delivery == "sending":
                # If the in-flight call reports NotSent, don't put it back in the retry queue.
                assert bridge.store.delivery(final["seq"], "pending") == "cancelled"
            assert bridge.store.next_delivery(account.id)["inbox_seq"] == seq
            queried = await admit(bridge, account, message(account, "query", f"/任务 {task_id}"))
            reply = outbox_text(bridge.store, queried)
            assert "已完成" in reply and "保留的结果" in reply
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("result", "state"), [
    (OpenCodeInterrupted("interrupted"), "cancelled"),
    (OpenCodeError("upstream failure"), "failed"),
    ("已完成的结果", "succeeded"),
])
def test_running_task_cancellation_waits_for_execution_to_stop(tmp_path, result, state):
    class InterruptibleOpenCode(BarrierOpenCode):
        def __init__(self):
            self.started = asyncio.Event()
            self.interrupted = asyncio.Event()
            self.stopped = asyncio.Event()
            self.calls = []

        async def verify_owner(self, session_id, owner):
            assert owner

        async def interrupt(self, session_id):
            self.calls.append(session_id)
            self.interrupted.set()

        async def result(self, session_id, message_id):
            self.started.set()
            await self.interrupted.wait()
            await self.stopped.wait()
            if isinstance(result, OpenCodeError):
                raise result
            return result

    async def scenario():
        account = make_account("alpha")
        opencode = InterruptibleOpenCode()
        bridge = make_bridge(tmp_path, [account], opencode)
        cancellation = asyncio.create_task(bridge.cancel_loop())
        execution = None
        try:
            task_id = accepted_task(bridge.store, await admit(bridge, account, message(account, "running")))
            row = bridge.store.runnable(account.id)[0]
            assert bridge.store.change(task_id, "queued", "running")
            await bridge.ready.acquire()
            bridge.active_sessions.add(row["session_id"])
            execution = asyncio.create_task(bridge.run_task(account, row, False))
            await asyncio.wait_for(opencode.started.wait(), timeout=3)
            seq = await admit(bridge, account, message(account, "cancel", f"/取消 {task_id}"))
            assert "正在等待执行停止" in outbox_text(bridge.store, seq)
            await asyncio.wait_for(opencode.interrupted.wait(), timeout=3)
            assert opencode.calls == [row["session_id"]]
            assert bridge.store.state(task_id) == "cancelling"
            opencode.stopped.set()
            await asyncio.wait_for(execution, timeout=3)
            assert bridge.store.state(task_id) == state
        finally:
            workers = [cancellation] + ([execution] if execution is not None else [])
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            bridge.store.close()

    asyncio.run(scenario())


def test_recovery_separates_undispatched_and_possibly_submitted_tasks(tmp_path):
    async def scenario():
        alpha, beta = make_account("alpha"), make_account("beta")
        bridge = make_bridge(tmp_path, [alpha, beta])
        unsubmitted = accepted_task(bridge.store, await admit(bridge, alpha, message(alpha, "first")))
        submitted = accepted_task(bridge.store, await admit(bridge, beta, message(beta, "first")))
        cancelling = accepted_task(bridge.store, await admit(
            bridge, alpha, message(alpha, "preparing", chat_id="other-group"),
        ))
        assert bridge.store.change(unsubmitted, "queued", "running")
        assert bridge.store.change(submitted, "queued", "running")
        bridge.store.mark_submitted(submitted)
        assert bridge.store.change(cancelling, "queued", "running")
        await admit(bridge, alpha, message(alpha, "cancel-preparing", f"/取消 {cancelling}", chat_id="other-group"))
        bridge.store.close()

        store = Store(tmp_path / "bridge.sqlite")
        try:
            store.register([alpha, beta])
            assert [row["id"] for row in store.runnable(alpha.id)] == [unsubmitted]
            assert [row["id"] for row in store.recoverable(beta.id)] == [submitted]
            assert store.runnable(beta.id) == []
            row, = store.recoverable(alpha.id)
            assert row["id"] == cancelling
            recovered = Bridge(bridge.config, store, AllowReviewer(), None)
            await recovered.collect(alpha, row, recovering=True)
            assert store.state(cancelling) == "cancelled"
        finally:
            store.close()

    asyncio.run(scenario())


def test_live_db_denial_blocks_dispatch_and_result_delivery(tmp_path):
    async def scenario():
        account = make_account("alpha")
        bridge = make_bridge(tmp_path, [account])
        admin = Store(tmp_path / "bridge.sqlite")
        try:
            queued = accepted_task(bridge.store, await admit(bridge, account, message(account, "queued")))
            done = accepted_task(bridge.store, await admit(bridge, account, message(account, "done")))
            bridge.store.finish(task(bridge.store, done), "succeeded", "结果正文", result="结果正文")
            admin.set_access_override(account.id, "group", SHARED_GROUP, RoleBinding(role=None))
            assert not bridge.receive(message(account, "new"))

            # No OpenCode client is configured. Revocation must stop dispatch before any call.
            await bridge.execute_task(account, bridge.store.runnable(account.id)[0])
            assert bridge.store.state(queued) == "failed"

            channel = FailingChannel(AssertionError("revoked results must not be sent"))
            while await bridge.deliver_once(account, channel):
                pass
            assert not channel.calls
            assert bridge.store.delivery_status(done) == "failed"
        finally:
            admin.close()
            bridge.store.close()

    asyncio.run(scenario())
