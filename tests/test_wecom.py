import asyncio

import pytest
from aibot import WsCmd

from bridge.domain import Account, NotSent
from bridge.wecom import WeCom, _Session


class FakeClient:
    def __init__(self):
        self.handlers = {}
        self.sent = []
        self.is_connected = False
        self.disconnected = asyncio.Event()

    def on(self, name, handler):
        self.handlers[name] = handler

    async def connect(self):
        self.is_connected = True

    def disconnect(self):
        self.is_connected = False
        self.disconnected.set()

    async def reply(self, frame, body, cmd=WsCmd.RESPONSE):
        self.sent.append((frame, body, cmd))
        return {"headers": frame["headers"], "errcode": 0}


def test_wecom_authenticates_before_accepting_group_command_and_sends_on_origin(monkeypatch):
    async def scenario():
        account = Account(id="demo", bot_id="expected-bot", secret_env="BOT_SECRET", enabled=True,
                          mention_prefix="@Test Robot",
                          access={"roles": {"chat": {"resources": []}}, "default_role": "chat"})
        received = []
        channel = WeCom(account, "fake-secret", received.append)
        client = FakeClient()
        connecting = asyncio.Event()

        def make_client():
            connecting.set()
            return client

        monkeypatch.setattr(channel, "_new_client", make_client)
        frame = {
            "cmd": WsCmd.CALLBACK, "headers": {"req_id": "request-id"}, "body": {
                "aibotid": "expected-bot", "msgid": "same-id", "chattype": "group", "chatid": "group-id",
                "from": {"userid": "source-user"}, "msgtype": "text",
                "text": {"content": "@Test Robot /任务 t-0123456789abcdef"},
                "quote": {"msgtype": "text", "text": {"content": "引用正文"}},
            },
        }
        worker = asyncio.create_task(channel.run())
        try:
            await connecting.wait()
            client.handlers["message"](frame)
            assert received == []
            with pytest.raises(NotSent):
                await channel.send("group", "group-id", "测试回复")

            client.handlers["authenticated"]()
            bad_frame = {**frame, "body": {**frame["body"], "aibotid": "wrong-bot"}}
            client.handlers["message"](bad_frame)
            assert received == []
            client.handlers["message"](frame)
            message, = received
            assert message.chat == ("demo", "group", "group-id")
            assert message.text == "/任务 t-0123456789abcdef"
            assert message.quote_text == "引用正文"

            await channel.send(message.chat_type, message.chat_id, "已受理", message.reply_ref)
            await channel.send(message.chat_type, message.chat_id, "已完成")
            assert client.sent[0][0]["headers"]["req_id"] == "request-id"
            assert client.sent[0][2] == WsCmd.RESPONSE
            assert client.sent[1][1]["chatid"] == "group-id"
            assert client.sent[1][1]["chat_type"] == 2
            assert client.sent[1][2] == WsCmd.SEND_MSG

            unsupported = {**frame, "body": {**frame["body"], "msgid": "unsupported", "msgtype": "emotion"}}
            client.handlers["message"](unsupported)
            unknown = received[-1]
            assert unknown.message_type == "emotion" and unknown.callback_rejection == "unsupported_type"
            assert unknown.text == "" and unknown.reply_ref is None and unknown.image_sources is None
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            assert client.disconnected.is_set()

    asyncio.run(scenario())


def test_sdk_raw_callback_hook_observes_missing_msgtype_without_dumping_body(caplog):
    async def scenario():
        account = Account(id="demo", bot_id="expected-bot", secret="fake-secret", enabled=True,
                          access={"roles": {"chat": {"resources": []}}, "default_role": "chat"})
        received = []
        channel = WeCom(account, "fake-secret", received.append)
        client = channel._new_client()
        session = _Session(client)
        channel._session = session
        channel._bind(session)
        frame = {
            "cmd": WsCmd.CALLBACK, "headers": {"req_id": "request-id"}, "body": {
                "aibotid": "expected-bot", "msgid": "unknown-1", "chattype": "single",
                "from": {"userid": "source-user"}, "opaque": "private-body-value",
            },
        }
        client._ws_manager._handle_frame(frame)
        assert not received
        channel._on_authenticated(session)
        client._ws_manager._handle_frame(frame)
        unknown, = received
        assert unknown.message_type == "unknown" and unknown.callback_rejection == "unsupported_type"
        assert unknown.text == "" and "private-body-value" not in caplog.text

        client._ws_manager._handle_frame({"cmd": WsCmd.EVENT_CALLBACK, "body": {
            "msgtype": "event", "event": {"eventtype": "disconnected_event"},
        }})
        assert session.kind == "kicked"

    asyncio.run(scenario())
