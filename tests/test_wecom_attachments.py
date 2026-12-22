"""企微长连接出站附件：真实 SDK 客户端加本机假 socket，不建网络连接。

假 socket 只记录交给它的帧，回执由测试按 req_id 显式给出，用来核对上传顺序、分片内容、目标会话，
以及上传被拒、回执丢失和取消边界下最终消息是否发出。
"""
import asyncio
import base64
import hashlib
import json
import logging

import pytest
from aibot import WsCmd

from bridge.domain import Account, DeliveryRejected, NotSent
from bridge.wecom import (MAX_FILENAME_BYTES, MAX_UPLOAD_BYTES, UPLOAD_CHUNK, UPLOAD_CHUNK_BYTES,
                          UPLOAD_FINISH, UPLOAD_INIT, DeliveryUnconfirmed, WeCom, _Session)

TWO_CHUNKS = [UPLOAD_INIT, UPLOAD_CHUNK, UPLOAD_CHUNK, UPLOAD_FINISH]  # 超过一片的内容的上传步骤


class FakeSocket:
    """替代 websockets 连接：SDK 通过 open 属性判断连接可用。"""

    def __init__(self):
        self.open = True
        self.frames = []

    async def send(self, data):
        self.frames.append(json.loads(data))

    async def close(self, **kwargs):
        self.open = False


class Channel:
    """已认证、已跟踪发送帧的 WeCom 适配器。"""

    def __init__(self):
        account = Account(id="demo", bot_id="bot", secret_env="BOT_SECRET", enabled=True,
                          access={"roles": {"chat": {"resources": []}}, "default_role": "chat"})
        self.channel = WeCom(account, "fake-secret", lambda message: None)
        self.session = _Session(self.channel._new_client())
        self.channel._session = self.session
        self.channel._bind(self.session)
        self.channel._track(self.session)
        self.channel._on_authenticated(self.session)
        self.socket = FakeSocket()
        self.manager = self.session.client._ws_manager
        self.manager._ws = self.socket
        self.manager._reply_ack_timeout = 0.05  # 回执丢失时不必等 SDK 默认的 5 秒
        self.upload_id = "upload-1"

    @property
    def frames(self):
        return self.socket.frames

    @property
    def commands(self):
        return [frame["cmd"] for frame in self.socket.frames]

    async def reach(self, count):
        """推进事件循环，直到第 count 帧交给 socket。"""
        for _ in range(500):
            if len(self.socket.frames) >= count:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"socket 只收到 {self.commands}")

    async def settle(self, times=10):
        for _ in range(times):
            await asyncio.sleep(0)

    def ack(self, frame, body=None, errcode=0):
        """按 req_id 回执；上传回执按当前 upload_id 给出。"""
        if body is None:
            body = {UPLOAD_INIT: {"upload_id": self.upload_id},
                    UPLOAD_FINISH: {"type": "file", "media_id": "media-" + self.upload_id, "created_at": "1"}
                    }.get(frame["cmd"], {})
        self.manager._handle_frame({"headers": {"req_id": frame["headers"]["req_id"]}, "errcode": errcode,
                                    "errmsg": "ok" if not errcode else "invalid file", "body": body})

    async def next_frame(self):
        """等到下一帧交给 socket。"""
        await self.reach(len(self.socket.frames) + 1)
        return self.socket.frames[-1]

    async def upload(self):
        """逐步回执上传，直到最终消息帧交给 socket。"""
        while True:
            frame = await self.next_frame()
            if frame["cmd"] == WsCmd.SEND_MSG:
                return frame
            self.ack(frame)

    async def upload_steps(self, chunks=1):
        """回执全部上传步骤（init、chunks 片、finish），不等最终消息。"""
        for _ in range(chunks + 2):
            self.ack(await self.next_frame())


def test_send_attachment_uploads_ordered_chunks_then_targets_original_group(caplog):
    async def scenario():
        harness = Channel()
        content = bytes(range(256)) * 2049  # 524544 字节：第一片 512 KiB，第二片 256 字节
        calls = []
        with caplog.at_level(logging.DEBUG):
            task = asyncio.create_task(harness.channel.send_attachment(
                "group", "group-id", "报表.xlsx", "file", content, before_send=lambda: calls.append(1)))
            init = await harness.next_frame()
            assert init["cmd"] == UPLOAD_INIT and init["headers"]["req_id"].startswith(UPLOAD_INIT)
            assert init["body"] == {"type": "file", "filename": "报表.xlsx", "total_size": len(content),
                                    "total_chunks": 2, "md5": hashlib.md5(content).hexdigest()}
            await harness.settle()
            assert len(harness.frames) == 1  # 每一步都等到回执才发下一步
            assert calls == []  # before_send 不在上传前调用
            harness.ack(init, {"upload_id": "upload-1"})
            first = await harness.next_frame()
            assert first["cmd"] == UPLOAD_CHUNK
            assert first["body"] == {"upload_id": "upload-1", "chunk_index": 0,
                                     "base64_data": base64.b64encode(content[:UPLOAD_CHUNK_BYTES]).decode()}
            harness.ack(first)
            second = await harness.next_frame()
            assert second["cmd"] == UPLOAD_CHUNK
            assert second["body"] == {"upload_id": "upload-1", "chunk_index": 1,
                                      "base64_data": base64.b64encode(content[UPLOAD_CHUNK_BYTES:]).decode()}
            harness.ack(second)
            finish = await harness.next_frame()
            assert finish["cmd"] == UPLOAD_FINISH and finish["body"] == {"upload_id": "upload-1"}
            assert calls == []
            harness.ack(finish, {"type": "file", "media_id": "media-1", "created_at": "1"})
            final = await harness.upload()
            assert final["cmd"] == WsCmd.SEND_MSG
            assert final["body"] == {"chatid": "group-id", "chat_type": 2, "msgtype": "file",
                                     "file": {"media_id": "media-1"}}
            assert calls == [1]  # 只在最终消息帧交给 socket 前调用一次
            harness.ack(final)
            await task
        assert harness.commands == TWO_CHUNKS + [WsCmd.SEND_MSG]
        assert not harness.session.attempts and not harness.session.gates
        assert "fake-secret" not in caplog.text and "报表" not in caplog.text
        assert base64.b64encode(content[:UPLOAD_CHUNK_BYTES])[:60].decode() not in caplog.text

    asyncio.run(scenario())


def test_send_attachment_sends_single_chunk_image_to_single_chat():
    async def scenario():
        harness = Channel()
        png = b"\x89PNG\r\n\x1a\n" + bytes(57)  # 65 字节，一片
        task = asyncio.create_task(harness.channel.send_attachment("single", "user-1", "dot.png", "image", png))
        init = await harness.next_frame()
        assert init["body"] == {"type": "image", "filename": "dot.png", "total_size": 65, "total_chunks": 1,
                                "md5": hashlib.md5(png).hexdigest()}
        harness.ack(init)
        chunk = await harness.next_frame()
        assert chunk["cmd"] == UPLOAD_CHUNK
        assert chunk["body"] == {"upload_id": "upload-1", "chunk_index": 0,
                                 "base64_data": base64.b64encode(png).decode()}
        harness.ack(chunk)
        finish = await harness.next_frame()
        assert finish["cmd"] == UPLOAD_FINISH
        harness.ack(finish)
        final = await harness.upload()
        assert final["body"] == {"chatid": "user-1", "chat_type": 1, "msgtype": "image",
                                 "image": {"media_id": "media-upload-1"}}
        assert harness.commands == [UPLOAD_INIT, UPLOAD_CHUNK, UPLOAD_FINISH, WsCmd.SEND_MSG]
        harness.ack(final)
        await task

    asyncio.run(scenario())


@pytest.mark.parametrize("name, media_type, content", [
    ("a.bin", "file", b"1234"),
    ("a.bin", "image", b"x" * (MAX_UPLOAD_BYTES["image"] + 1)),
    ("a.bin", "file", b"x" * (MAX_UPLOAD_BYTES["file"] + 1)),
    ("a.bin", "voice", b"12345"),
    ("", "file", b"12345"),
    ("x" * (MAX_FILENAME_BYTES + 1), "file", b"12345"),
    ("bad\nname", "file", b"12345"),
    ("a.bin", "file", "12345"),
])
def test_send_attachment_rejects_invalid_input_before_any_frame(name, media_type, content):
    async def scenario():
        harness = Channel()
        with pytest.raises(DeliveryRejected):
            await harness.channel.send_attachment("group", "group-id", name, media_type, content)
        assert harness.frames == []

    asyncio.run(scenario())


def test_send_attachment_checks_chat_and_socket_before_uploading():
    async def scenario():
        harness = Channel()
        calls = []

        def before_send():
            calls.append(1)

        with pytest.raises(DeliveryRejected):
            await harness.channel.send_attachment("channel", "group-id", "a.bin", "file", b"12345")
        with pytest.raises(DeliveryRejected):
            await harness.channel.send_attachment("group", "bad id", "a.bin", "file", b"12345")
        harness.socket.open = False
        with pytest.raises(NotSent) as info:
            await harness.channel.send_attachment("group", "group-id", "a.bin", "file", b"12345",
                                                  before_send=before_send)
        assert "未连接" in str(info.value)
        harness.socket.open = True
        harness.session.tracked = False  # SDK 结构不符、无法在帧交给 socket 前复核时不发附件
        with pytest.raises(NotSent) as info:
            await harness.channel.send_attachment("group", "group-id", "a.bin", "file", b"12345",
                                                  before_send=before_send)
        assert "复核" in str(info.value)
        harness.session.tracked = True
        harness.channel._session = None
        with pytest.raises(NotSent):
            await harness.channel.send_attachment("group", "group-id", "a.bin", "file", b"12345")
        assert harness.frames == [] and calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize("rejected, step", [(0, "初始化"), (1, "第 1/2 片"), (2, "第 2/2 片"), (3, "完成")])
def test_send_attachment_does_not_send_message_when_upload_is_rejected(rejected, step):
    async def scenario():
        harness = Channel()
        calls = []
        task = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "a.bin", "file", b"y" * (UPLOAD_CHUNK_BYTES + 1),
            before_send=lambda: calls.append(1)))
        for index in range(rejected):
            harness.ack(await harness.next_frame())
        harness.ack(await harness.next_frame(), errcode=400)
        with pytest.raises(DeliveryRejected) as info:
            await task
        assert info.value.stage == "upload" and info.value.errcode == 400
        assert f"附件上传{step}失败，消息未发出" in str(info.value)
        await harness.settle()
        assert harness.commands == TWO_CHUNKS[:rejected + 1]  # 后续分片、完成和消息都没有发
        assert calls == [] and not harness.session.attempts and not harness.session.gates

    asyncio.run(scenario())


@pytest.mark.parametrize("broken, detail", [("ack_lost", "第 1/2 片"), ("no_upload_id", "upload_id"),
                                            ("no_media_id", "media_id")])
def test_send_attachment_reports_incomplete_upload_as_not_sent(broken, detail):
    """上传没成功时绝不发消息；回执丢失只说明上传结果不明，消息没有发出，按未发出报告而不是未确认。"""
    async def scenario():
        harness = Channel()
        task = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "a.bin", "file", b"y" * (UPLOAD_CHUNK_BYTES + 1)))
        init = await harness.next_frame()
        if broken == "no_upload_id":
            harness.ack(init, {})
            frames = 1
        else:
            harness.ack(init)
            first = await harness.next_frame()
            if broken == "ack_lost":
                frames = 2  # 第一片没有回执
            else:
                harness.ack(first)
                harness.ack(await harness.next_frame())
                harness.ack(await harness.next_frame(), {"type": "file"})  # 完成回执缺少 media_id
                frames = 4
        with pytest.raises(NotSent) as info:
            await task
        assert info.value.stage == "upload" and detail in str(info.value) and "消息未发出" in str(info.value)
        await harness.settle()
        assert harness.commands == TWO_CHUNKS[:frames] and WsCmd.SEND_MSG not in harness.commands

    asyncio.run(scenario())


def test_send_attachment_reports_unconfirmed_when_final_ack_is_missing():
    async def scenario():
        harness = Channel()
        calls = []
        task = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "a.bin", "file", b"12345", before_send=lambda: calls.append(1)))
        final = await harness.upload()
        harness.manager._handle_frame({"headers": {"req_id": final["headers"]["req_id"]},
                                       "errcode": 0, "body": {"msgid": "m1"}})  # 送达
        await task
        assert harness.commands == [UPLOAD_INIT, UPLOAD_CHUNK, UPLOAD_FINISH, WsCmd.SEND_MSG]

        harness.frames.clear()
        task = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "a.bin", "file", b"12345", before_send=lambda: calls.append(1)))
        await harness.upload()  # 最终消息的回执一直不来
        with pytest.raises(DeliveryUnconfirmed) as info:
            await task
        assert info.value.stage == "send" and "附件消息" in str(info.value)
        await harness.settle(20)
        assert harness.commands.count(WsCmd.SEND_MSG) == 1  # 不自动重发
        assert calls == [1, 1]

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [NotSent("任务已取消"), DeliveryRejected("授权已撤回")])
def test_send_attachment_rechecks_before_send_at_the_final_socket_boundary(failure):
    """上传期间任务被取消：最终消息帧不交给 socket，before_send 的拒绝原样返回。"""
    async def scenario():
        harness = Channel()
        cancelled = []

        def before_send():
            if cancelled:
                raise failure

        task = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "a.bin", "file", b"y" * (UPLOAD_CHUNK_BYTES + 1), before_send=before_send))
        await harness.upload_steps(2)
        cancelled.append(True)
        with pytest.raises(type(failure)) as info:
            await task
        assert str(failure) in str(info.value) and info.value.stage == "send"
        await harness.settle()
        assert harness.commands == TWO_CHUNKS  # 最终消息没有交给 socket
        assert not harness.session.attempts and not harness.session.gates

    asyncio.run(scenario())


def test_send_attachment_blocks_final_send_when_caller_is_cancelled_while_queued():
    """调用方在最终消息已进入 SDK 回复队列、尚未交给 socket 时被取消：帧不发出，也不调用 before_send。"""
    async def scenario():
        harness = Channel()
        calls = []
        task = asyncio.create_task(harness.channel.send_attachment(
            "single", "user-1", "a.bin", "file", b"12345", before_send=lambda: calls.append(1)))
        await harness.upload_steps()
        for _ in range(50):
            await asyncio.sleep(0)
            if harness.session.gates:
                break
        assert harness.session.gates and WsCmd.SEND_MSG not in harness.commands  # 正处在排队窗口
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await harness.settle()
        assert harness.commands == [UPLOAD_INIT, UPLOAD_CHUNK, UPLOAD_FINISH]
        assert calls == [] and not harness.session.gates

    asyncio.run(scenario())


def test_send_attachment_reports_unexpected_before_send_error_as_not_sent():
    async def scenario():
        harness = Channel()

        def before_send():
            raise RuntimeError("state store closed")

        task = asyncio.create_task(harness.channel.send_attachment(
            "single", "user-1", "a.bin", "file", b"12345", before_send=before_send))
        await harness.upload_steps()
        with pytest.raises(NotSent) as info:
            await task
        assert info.value.stage == "send" and "state store closed" in str(info.value)
        await harness.settle()
        assert harness.commands == [UPLOAD_INIT, UPLOAD_CHUNK, UPLOAD_FINISH]

    asyncio.run(scenario())


def test_send_attachment_serializes_uploads_on_the_same_connection():
    async def scenario():
        harness = Channel()
        first = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "first.bin", "file", b"f" * (UPLOAD_CHUNK_BYTES + 5)))
        second = asyncio.create_task(harness.channel.send_attachment(
            "group", "group-id", "second.bin", "file", b"12345"))
        while harness.commands.count(WsCmd.SEND_MSG) < 2:
            frame = await harness.next_frame()
            if frame["cmd"] == UPLOAD_INIT:
                harness.upload_id = "upload-" + frame["body"]["filename"]
            harness.ack(frame)
        await asyncio.gather(first, second)

        def owner(frame):
            body = frame["body"]
            if frame["cmd"] == UPLOAD_INIT:
                return body["filename"]
            if frame["cmd"] == WsCmd.SEND_MSG:
                return body["file"]["media_id"].removeprefix("media-upload-")
            return body["upload_id"].removeprefix("upload-")

        assert [owner(frame) for frame in harness.frames] == ["first.bin"] * 5 + ["second.bin"] * 4
        assert harness.commands == TWO_CHUNKS + [WsCmd.SEND_MSG, UPLOAD_INIT, UPLOAD_CHUNK, UPLOAD_FINISH,
                                                 WsCmd.SEND_MSG]

    asyncio.run(scenario())
