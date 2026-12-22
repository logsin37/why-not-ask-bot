"""企业微信智能机器人长连接适配器（官方 wecom-aibot-python-sdk 1.0.2）。

每个账号一个 SDK WSClient。对照 SDK 1.0.2 源码，本层补足它缺失的生命周期处理：

- SDK 认证失败后只发 error 事件，连接既不断开也不重连，此时 ``is_connected`` 仍为真。
  这里用 ``max_reconnect_attempts=0`` 关闭 SDK 内部重连，由 ``run()`` 按会话退避重建，
  ``connected`` 只在已认证时为真。
- 回复和主动推送都以平台回执 ``errcode=0`` 判定送达。帧未交给 socket 抛 ``NotSent``，
  已发出但没有成功回执抛 ``DeliveryUnconfirmed``，平台回执拒绝抛 ``DeliveryRejected``。

协议依据：https://developer.work.weixin.qq.com/document/path/101463 （长连接）、
/document/path/100719 （接收消息）。群聊只推送 @机器人 的消息，推送帧没有单独的 @ 标记字段，
所以已认证连接收到的群聊回调即视为 @ 消息，正文开头的 ``@机器人`` 展示前缀会去掉，
其余位置的 @ 不动。带 ``compat_info`` 的回调来自智能助理或频道，不是普通用户消息，直接忽略。
引用结构体只有文本，没有被引用消息的 msgid，``quoted_message_id`` 恒为空。
主动推送到单聊只能用 userid，所以单聊的 ``chat_id`` 固定取发送者 userid。
"""
import asyncio
import logging
import random
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from aibot import WSClient, WSClientOptions, WsCmd, generate_req_id

from .domain import Account, DeliveryRejected, InboundMessage, NotSent
from .media import MAX_IMAGES, valid_image_source

log = logging.getLogger(__name__)

WS_URL = "wss://openws.work.weixin.qq.com"
MAX_CONTENT_BYTES = 20480  # markdown.content 的官方上限
MAX_INBOUND_BYTES = 16384  # 入站正文上限，超长消息不进入后台
MAX_QUOTE_CHARS = 4096
MAX_REMEMBERED = 4096
POLL_SECONDS = 20.0
CHAT_TYPE_CODE = {"single": 1, "group": 2}  # aibot_send_msg 的 body.chat_type
ID = re.compile(r"^[^\x00-\x20\x7f]{1,256}$")
MESSAGE_TYPE = re.compile(r"[a-zA-Z0-9_-]{1,32}")
MENTION = re.compile(r"^[@＠]\S+")  # 官方示例正文："@RobotA hello robot"
AUTH_FAILED = re.compile(r"^Authentication failed: (.*) \(code: (-?\d+)\)$", re.S)
ACK_ERROR = re.compile(r"^Reply ack error: errcode=(-?\d+), errmsg=(.*)$", re.S)
NOT_CONNECTED = "WebSocket not connected, unable to send data"


def _unsent(error: BaseException) -> bool:
    """SDK 在调用 socket 之前就判定连接不可用的那一种失败，帧必然没有发出。

    其余异常（含 ConnectionClosed 和取消）都可能发生在帧已写入 socket 之后，只能算未确认。
    """
    return type(error) is RuntimeError and str(error) == NOT_CONNECTED


class DeliveryUnconfirmed(Exception):
    """帧已交给平台但没有成功回执，送达状态不明，不应重发。"""


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _remember(store: dict, key, value) -> None:
    store[key] = value
    if len(store) > MAX_REMEMBERED:
        store.pop(next(iter(store)))


def _quote_text(quote: Any) -> str | None:
    """引用中可读的文字。图片、文件、视频引用没有文本，协议也不带被引用消息的 msgid。"""
    quote = _mapping(quote)
    parts: list[str] = []
    if quote.get("msgtype") == "text":
        parts.append(_text(_mapping(quote.get("text")).get("content")))
    elif quote.get("msgtype") == "voice":
        parts.append(_text(_mapping(quote.get("voice")).get("content")))
    elif quote.get("msgtype") == "mixed":
        items = _mapping(quote.get("mixed")).get("msg_item")
        parts.extend(_text(_mapping(_mapping(item).get("text")).get("content"))
                     for item in (items if isinstance(items, list) else []) if isinstance(item, dict))
    content = "\n".join(part for part in parts if part)
    return content[:MAX_QUOTE_CHARS] or None


def _message_content(body: dict) -> tuple[str, list[dict[str, str]] | None]:
    """None 表示纯文本；空列表表示图片回调不完整，不能只执行其中的文字。"""
    if body["msgtype"] == "text":
        return _text(_mapping(body.get("text")).get("content")), None
    items = [body] if body["msgtype"] == "image" else _mapping(body.get("mixed")).get("msg_item")
    if not isinstance(items, list) or not items:
        return "", []
    parts, sources = [], []
    for item in items:
        item = _mapping(item)
        if item.get("msgtype") == "text":
            parts.append(_text(_mapping(item.get("text")).get("content")))
        elif item.get("msgtype") == "image":
            image = _mapping(item.get("image"))
            url, aeskey = _text(image.get("url")), _text(image.get("aeskey"))
            if len(sources) >= MAX_IMAGES or not valid_image_source(url, aeskey):
                return "", []
            sources.append({"url": url, "aeskey": aeskey})
        else:
            return "", []
    return "\n".join(part for part in parts if part), sources or None


async def _wait_any(events: tuple[asyncio.Event, ...], timeout: float) -> None:
    """等待任一事件置位，超时后正常返回。"""
    tasks = [asyncio.ensure_future(event.wait()) for event in events]
    try:
        async with asyncio.timeout(timeout):
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except TimeoutError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class _Attempt:
    """一次在途发送。handed_over 记录帧是否已交给 socket，未知时为 None。"""

    __slots__ = ("handed_over",)

    def __init__(self) -> None:
        self.handed_over: bool | None = None


class _SdkLogger:
    """SDK 日志接入标准 logging：丢弃含消息正文的逐帧 debug 日志，降级输出并脱敏密钥。"""

    def __init__(self, account_id: str, redact: Callable[[str], str]) -> None:
        self._logger = logging.getLogger("bridge.wecom.sdk")
        self._prefix = f"account={account_id} sdk:"
        self._redact = redact

    def _write(self, level: int, message: str, *args: Any) -> None:
        if args:
            message = " ".join((message, *map(str, args)))
        self._logger.log(level, "%s %s", self._prefix, self._redact(message)[:500])

    def debug(self, message: str, *args: Any) -> None:
        """SDK 的 debug 日志逐帧输出消息正文，不转发。"""

    def info(self, message: str, *args: Any) -> None:
        self._write(logging.DEBUG, message, *args)

    def warn(self, message: str, *args: Any) -> None:
        self._write(logging.INFO, message, *args)

    def error(self, message: str, *args: Any) -> None:
        self._write(logging.WARNING, message, *args)


class _Session:
    """一个 WSClient 从建连到拆除的生命周期。"""

    def __init__(self, client: WSClient) -> None:
        self.client = client
        self.attempts: dict[str, _Attempt] = {}
        self.req_ids: dict[str, bool] = {}  # 本连接收到的回调 req_id，reply_ref 只认这些
        self.auth_ok = asyncio.Event()
        self.finished = asyncio.Event()
        self.authenticated = False
        self.authenticated_at = 0.0
        self.kind: str | None = None
        self.detail = ""

    def finish(self, kind: str, detail: str) -> bool:
        """记录会话结束原因，先到者生效。"""
        if self.finished.is_set():
            return False
        self.kind, self.detail = kind, detail
        self.finished.set()
        return True


class WeCom:
    def __init__(self, account: Account, secret: str, receive: Callable[[InboundMessage], None], *,
                 ws_url: str = WS_URL, backoff: tuple[float, float] = (1.0, 60.0),
                 auth_backoff: tuple[float, float] = (15.0, 300.0), stable_for: float = 120.0,
                 connect_timeout: float = 15.0, auth_timeout: float = 20.0) -> None:
        if account.channel != "wecom":
            raise ValueError(f"{account.id}: 渠道 {account.channel} 不是 wecom")
        if not isinstance(secret, str) or not secret or secret != secret.strip() or any(ord(c) < 32 for c in secret):
            raise ValueError(f"{account.id}: 机器人 Secret 为空或含空白、控制字符")
        if not callable(receive):
            raise TypeError("receive 必须可调用")
        url = urlsplit(ws_url)
        if (url.scheme != "wss" or not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment):
            raise ValueError("长连接地址必须是 wss://：订阅帧携带 Secret，只允许经 TLS 发送")
        for name, (base, cap) in (("backoff", backoff), ("auth_backoff", auth_backoff)):
            if not 0 < base <= cap:
                raise ValueError(f"{name} 必须满足 0 < 基础间隔 <= 上限")
        mention = getattr(account, "mention_prefix", None)
        mention = mention.strip() if isinstance(mention, str) else ""
        if mention and mention[0] not in "@＠":
            raise ValueError(f"{account.id}: mention_prefix 必须以 @ 开头")
        self.account = account
        self._bot_id = account.bot_id
        self._secret = secret
        self._receive = receive
        self._ws_url = ws_url
        self._mention = mention or None
        self._backoff = backoff
        self._auth_backoff = auth_backoff
        self._stable_for = stable_for
        self._connect_timeout = connect_timeout
        self._auth_timeout = auth_timeout
        self._running = False
        self._session: _Session | None = None
        self._failures = 0  # 断线和连接失败的连续次数
        self._auth_failures = 0  # 认证失败的连续次数
        self._locks: dict[str, asyncio.Lock] = {}

    def __repr__(self) -> str:
        return f"<WeCom account={self.account.id!r} connected={self.connected}>"

    @property
    def connected(self) -> bool:
        session = self._session
        return bool(self._running and session and self._live(session))

    async def check_connection(self) -> bool:
        """Authenticate once without enabling message handling or reconnects."""
        session = _Session(self._new_client())
        self._bind(session)
        try:
            await self._authenticate(session)
            return session.authenticated and not session.finished.is_set()
        finally:
            await self._teardown(session)

    async def run(self) -> None:
        """建立并保持长连接，断线或认证失败时只对本账号退避重连，直到任务被取消。"""
        if self._running:
            raise RuntimeError("同一账号的 run() 只能运行一个")
        self._running = True
        log.info("wecom 启动 account=%s", self.account.id)
        try:
            while self.account.enabled:
                session = _Session(self._new_client())
                self._session = session
                self._bind(session)
                self._track(session)
                try:
                    await self._authenticate(session)
                    if session.authenticated:
                        self._auth_failures = 0
                        log.info("wecom 已认证 account=%s", self.account.id)
                        await self._hold(session)
                except Exception:
                    log.exception("wecom 连接会话异常 account=%s", self.account.id)
                    session.finish("network", "适配器内部异常")
                finally:
                    self._session = None
                    await self._teardown(session)
                await self._pause(session)
        finally:
            self._session = None
            self._running = False
            log.info("wecom 已停止 account=%s", self.account.id)

    async def send(self, chat_type: str, chat_id: str, text: str, reply_ref: str | None = None) -> None:
        """回复原回调（reply_ref 存在）或向原会话主动推送，并核对平台回执。"""
        session = self._session
        if not (session and self._live(session)):
            raise NotSent("账号未连接")
        if (not isinstance(chat_type, str) or chat_type not in CHAT_TYPE_CODE
                or not isinstance(chat_id, str) or not ID.match(chat_id)):
            raise DeliveryRejected(f"无效的会话标识 chat_type={chat_type!r}")
        if not isinstance(text, str) or not text.strip():
            raise DeliveryRejected("消息为空")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            size = MAX_CONTENT_BYTES + 1
        if size > MAX_CONTENT_BYTES:
            raise DeliveryRejected(f"消息超过 {MAX_CONTENT_BYTES} 字节")
        if reply_ref is not None and (not isinstance(reply_ref, str) or not ID.match(reply_ref)):
            raise DeliveryRejected("无效的 reply_ref")
        content = {"msgtype": "markdown", "markdown": {"content": text}}
        if reply_ref is None:
            # 单聊的 chat_id 就是 userid，群聊就是 chatid，两者都是 aibot_send_msg 的 chatid 取值。
            req_id = generate_req_id(WsCmd.SEND_MSG)
            body = {"chatid": chat_id, "chat_type": CHAT_TYPE_CODE[chat_type], **content}
            await self._exchange(session, req_id,
                                 session.client.reply({"headers": {"req_id": req_id}}, body, WsCmd.SEND_MSG))
            return
        # 重连后旧回调的 req_id 是否仍有效没有文档依据，只在本连接上回复，交给调用方改用主动推送。
        if reply_ref not in session.req_ids:
            raise NotSent("reply_ref 不属于当前连接")
        if reply_ref not in self._locks:
            _remember(self._locks, reply_ref, asyncio.Lock())
        async with self._locks[reply_ref]:
            if not self._live(session):
                raise NotSent("账号未连接")
            await self._exchange(session, reply_ref, session.client.reply({"headers": {"req_id": reply_ref}}, content))

    def _live(self, session: _Session) -> bool:
        return session is self._session and session.authenticated and not session.finished.is_set()

    def _redact(self, value: Any) -> str:
        text = value if isinstance(value, str) else str(value)
        return text.replace(self._secret, "***") if len(self._secret) >= 4 else text

    def _new_client(self) -> WSClient:
        options = WSClientOptions(bot_id=self._bot_id, secret=self._secret, ws_url=self._ws_url,
                                  logger=_SdkLogger(self.account.id, self._redact), max_reconnect_attempts=0)
        return WSClient(options)

    def _bind(self, session: _Session) -> None:
        def guarded(handler):
            def call(*args):
                try:
                    handler(*args)
                except Exception:
                    log.exception("wecom 事件处理失败 account=%s", self.account.id)
            return call

        for event, handler in (("authenticated", lambda: self._on_authenticated(session)),
                               ("disconnected", lambda reason: self._on_disconnected(session, reason)),
                               ("error", lambda error: self._on_error(session, error)),
                               ("message", lambda frame: self._on_frame(session, frame)),
                               ("event", lambda frame: self._on_event(session, frame))):
            session.client.on(event, guarded(handler))
        # SDK 1.0.2 的 MessageHandler 会在 `msgtype` 缺失时丢掉回调，甚至把原帧写入 warn。
        # 在 SDK 分发前接收普通消息；事件和其余帧仍交还 SDK。
        manager = getattr(session.client, "_ws_manager", None)
        dispatch = getattr(manager, "on_message", None)
        if callable(dispatch):
            message_callback = guarded(lambda frame: self._on_frame(session, frame))

            def on_message(frame):
                if isinstance(frame, dict) and frame.get("cmd") == WsCmd.CALLBACK:
                    message_callback(frame)
                else:
                    dispatch(frame)

            manager.on_message = on_message

    def _track(self, session: _Session) -> None:
        """在帧交给 socket 的位置做标记，用来区分未发出和已发出无回执。

        依赖 SDK 1.0.2 私有的 WsConnectionManager.send；结构不符时退回按异常文本判断。
        只有 SDK 在调用 socket 之前就拒绝发送的失败才记为未发出，其余异常时帧可能已写入 socket，
        保持未知，按未确认处理。
        """
        manager = getattr(session.client, "_ws_manager", None)
        original = getattr(manager, "send", None)
        if not callable(original):
            log.warning("wecom 无法跟踪发送帧 account=%s", self.account.id)
            return
        attempts = session.attempts

        async def send(frame):
            attempt = None
            try:
                req_id = _mapping(_mapping(frame).get("headers")).get("req_id")
                if isinstance(req_id, str):
                    attempt = attempts.get(req_id)
            except Exception:
                attempt = None
            try:
                await original(frame)
            except BaseException as error:
                if attempt is not None and _unsent(error):
                    attempt.handed_over = False
                raise
            if attempt is not None:
                attempt.handed_over = True

        manager.send = send

    async def _authenticate(self, session: _Session) -> None:
        """connect() 返回只代表订阅帧已发出，继续等认证结果。"""
        try:
            async with asyncio.timeout(self._connect_timeout):
                await session.client.connect()
        except Exception as error:
            session.finish("network", f"{type(error).__name__}: {self._redact(error)[:200]}")
        await _wait_any((session.auth_ok, session.finished), self._auth_timeout)
        if not session.auth_ok.is_set():
            session.finish("network", "订阅响应超时")

    async def _hold(self, session: _Session) -> None:
        """保持会话到断开、出错或取消，并核对 SDK 没有漏报的连接关闭。"""
        waiter = asyncio.ensure_future(session.finished.wait())
        missed = 0
        try:
            while missed < 2:
                await asyncio.wait({waiter}, timeout=POLL_SECONDS)
                if waiter.done():
                    return
                missed = 0 if self._socket_open(session.client) else missed + 1
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def _teardown(self, session: _Session) -> None:
        session.finish("stopped", "适配器停止")
        try:
            session.client.disconnect()
        except Exception:
            log.exception("wecom 断开连接失败 account=%s", self.account.id)
        deadline = time.monotonic() + 2.0
        while self._socket_open(session.client) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    async def _pause(self, session: _Session) -> None:
        if session.authenticated and time.monotonic() - session.authenticated_at >= self._stable_for:
            self._failures = 0  # 稳定运行过的会话之后从基础间隔重新退避
        kind = session.kind or "network"
        if kind == "auth":
            self._auth_failures += 1
            base, cap, attempt = *self._auth_backoff, self._auth_failures
        else:
            self._failures += 1
            base, cap, attempt = *self._backoff, self._failures
        if kind == "kicked":
            # 被新连接替换后重连会反过来踢掉对方，间隔取长并逐次翻倍。
            delay = min(self._auth_backoff[1] * 12, self._auth_backoff[1] * 2 ** min(attempt - 1, 4))
        else:
            delay = min(cap, base * 2 ** min(attempt - 1, 16) + random.uniform(0, base))
        log.log(logging.ERROR if kind == "kicked" else logging.WARNING,
                "wecom 将重连 account=%s reason=%s delay=%.1fs detail=%s",
                self.account.id, kind, delay, session.detail)
        await asyncio.sleep(delay)

    @staticmethod
    def _socket_open(client: WSClient) -> bool:
        try:
            return bool(client.is_connected)
        except Exception:
            return False

    def _on_authenticated(self, session: _Session) -> None:
        if not session.finished.is_set():
            session.authenticated = True
            session.authenticated_at = time.monotonic()
            session.auth_ok.set()

    def _on_disconnected(self, session: _Session, reason) -> None:
        if session.finish("network", self._redact(reason)[:200] or "连接断开"):
            log.warning("wecom 连接断开 account=%s reason=%s", self.account.id, session.detail)

    def _on_error(self, session: _Session, error) -> None:
        if session.finished.is_set():
            return  # SDK 放弃重连时会在 disconnected 之后补发同一个错误
        detail = self._redact(error)[:300]
        rejected = AUTH_FAILED.match(detail)
        if rejected:
            session.finish("auth", f"errcode={rejected[2]} errmsg={rejected[1][:200]}")
            log.error("wecom 认证失败 account=%s %s", self.account.id, session.detail)
        else:
            session.finish("network", f"{type(error).__name__}: {detail}")
            log.warning("wecom 连接失败 account=%s %s", self.account.id, session.detail)

    def _on_event(self, session: _Session, frame) -> None:
        if not isinstance(frame, dict) or frame.get("cmd") != WsCmd.EVENT_CALLBACK:
            return
        if _mapping(_mapping(frame.get("body")).get("event")).get("eventtype") == "disconnected_event":
            if session.finish("kicked", "同一机器人的其他长连接已上线"):
                log.error("wecom 连接被新连接替换 account=%s：每个机器人同时只能保持一个长连接", self.account.id)

    def _on_frame(self, session: _Session, frame) -> None:
        """把已认证、可归属到会话的用户消息交给 receive，包括只记录的类型。"""
        if not isinstance(frame, dict) or frame.get("cmd") != WsCmd.CALLBACK or not self._live(session):
            return
        body = frame.get("body")
        if not isinstance(body, dict):
            log.warning("wecom 收到缺少有效 body 的消息回调 account=%s", self.account.id)
            return
        raw_type = _text(body.get("msgtype"))
        msgtype = raw_type if MESSAGE_TYPE.fullmatch(raw_type) else "unknown"
        log.info("wecom 收到消息回调 account=%s msgtype=%s", self.account.id, msgtype)
        if "compat_info" in body:
            log.info("wecom 忽略非普通用户消息 account=%s source=%s",
                     self.account.id, self._redact(_mapping(body["compat_info"]).get("source"))[:64])
            return
        message = self._inbound(session, frame, body)
        if message is None:
            return
        try:
            self._receive(message)
        except Exception:
            log.exception("wecom 接收回调失败 account=%s message_id=%s", self.account.id, message.message_id)

    def _inbound(self, session: _Session, frame: dict, body: dict) -> InboundMessage | None:
        """校验平台账号和必要字段，通过后返回统一消息。"""
        account = self.account.id
        if body.get("aibotid") != self._bot_id:
            log.warning("wecom 忽略 aibotid 不匹配的消息 account=%s aibotid=%s",
                        account, self._redact(body.get("aibotid"))[:64])
            return None
        chat_type = body.get("chattype")
        sender = _text(_mapping(body.get("from")).get("userid"))
        message_id = _text(body.get("msgid"))
        reply_ref = _text(_mapping(frame.get("headers")).get("req_id"))
        if (not isinstance(chat_type, str) or chat_type not in CHAT_TYPE_CODE
                or not all(ID.fullmatch(value) for value in (sender, message_id))):
            log.warning("wecom 忽略字段不完整的消息 account=%s chattype=%s", account, self._redact(chat_type)[:64])
            return None
        # 主动推送到单聊只能用 userid，单聊会话标识固定取发送者；群聊用平台返回的 chatid。
        chat_id = _text(body.get("chatid")) if chat_type == "group" else sender
        if not ID.fullmatch(chat_id):
            log.warning("wecom 忽略缺少会话标识的消息 account=%s", account)
            return None
        raw_type = _text(body.get("msgtype"))
        msgtype = raw_type if MESSAGE_TYPE.fullmatch(raw_type) else "unknown"
        rejection = None
        if not ID.fullmatch(reply_ref):
            rejection = "invalid_callback"
        elif msgtype not in ("text", "image", "mixed"):
            rejection = "unsupported_type"
        elif msgtype == "image" and chat_type != "single":
            rejection = "group_image"
        if rejection:
            return InboundMessage(account, message_id, chat_type, chat_id, sender, "",
                                  message_type=msgtype, callback_rejection=rejection)
        content, sources = _message_content(body)
        try:
            size = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            size = MAX_INBOUND_BYTES + 1
        if size > MAX_INBOUND_BYTES:
            log.info("wecom 忽略超长消息 account=%s bytes=%d", account, size)
            if sources is None:
                return InboundMessage(account, message_id, chat_type, chat_id, sender, "",
                                      message_type=msgtype, callback_rejection="oversize_message")
            content, sources = "", []
        if chat_type == "group":
            content = self._strip_mention(content)
        if not content.strip() and sources is None:
            log.info("wecom 忽略空消息 account=%s", account)
            return InboundMessage(account, message_id, chat_type, chat_id, sender, "",
                                  message_type=msgtype, callback_rejection="empty_message")
        _remember(session.req_ids, reply_ref, True)
        return InboundMessage(account_id=account, message_id=message_id, chat_type=chat_type, chat_id=chat_id,
                              sender_id=sender, text=content, reply_ref=reply_ref,
                              quote_text=_quote_text(body.get("quote")), has_images=sources is not None,
                              image_sources=sources,
                              is_plain_text_message=msgtype == "text" and "quote" not in body,
                              message_type=msgtype)

    def _strip_mention(self, text: str) -> str:
        """去掉群消息开头 @机器人 的展示前缀，其他位置的 @ 不动。

        未配置 mention_prefix 时按官方示例去掉开头一个非空白 token；配置后只去掉该完整前缀，
        显示名含空格时使用，前缀对不上时保持原文。
        """
        prefix = self._mention
        if prefix is None:
            match = MENTION.match(text)
            return text[match.end():].lstrip() if match else text
        # 前缀之后必须是空白或结尾，避免把 @RobotX 这样的其他名称截成 X。
        rest = text[len(prefix):] if text.startswith(prefix) else None
        if rest is None or (rest and not rest[0].isspace()):
            if MENTION.match(text):
                log.info("wecom 群消息的 @ 前缀与 mention_prefix 不一致 account=%s", self.account.id)
            return text
        return rest.lstrip()

    async def _exchange(self, session: _Session, req_id: str, call) -> None:
        attempt = _Attempt()
        session.attempts[req_id] = attempt
        try:
            ack = await call
        except Exception as error:
            raise self._classify(error, attempt) from error
        finally:
            session.attempts.pop(req_id, None)
        if not isinstance(ack, dict) or ack.get("errcode") != 0:
            raise DeliveryUnconfirmed(f"回执异常 account={self.account.id} req_id={req_id} ack={self._redact(ack)[:200]}")

    def _classify(self, error: Exception, attempt: _Attempt) -> Exception:
        detail = self._redact(f"{type(error).__name__}: {error}")[:300]
        rejected = ACK_ERROR.match(str(error))
        if rejected:
            failure = DeliveryRejected(f"平台回执拒绝 errcode={rejected[1]} errmsg={self._redact(rejected[2])[:200]}")
            failure.errcode = int(rejected[1])
            return failure
        if attempt.handed_over is False or (attempt.handed_over is None and _unsent(error)):
            return NotSent(f"消息未发出 account={self.account.id} {detail}")
        return DeliveryUnconfirmed(f"送达状态不明 account={self.account.id} {detail}")
