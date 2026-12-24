"""管理台登录接口：用户名和密码换取 Bearer 访问令牌，以及令牌的撤销与校验用的解析。

令牌的签发、校验和保存在 admin_sessions。受保护接口的统一校验在 admin.application 的中间件里，
这里提供 Authorization 头的解析、401 应答、凭据的常量时间比对和登录失败的节流。
"""

import asyncio
import json
import logging
import sqlite3
import time
from collections import OrderedDict
from hmac import compare_digest

from aiohttp import web

from .admin_sessions import TOKEN, storable
from .config import ADMIN_USERNAME_LIMIT

LOGIN_PATH = "/api/auth/login"
LOGOUT_PATH = "/api/auth/logout"
FAILURES = 10  # 同一对端地址、同一用户名在一个窗口内允许的失败次数
WINDOW = 60.0  # 节流窗口（秒）
TRACKED = 1024  # 节流记录的条数上限，超出时淘汰最久未用的
# 会话表用不了时按故障处理：状态库、目录或私有目录校验的异常都算。
STORE_FAILURES = (OSError, sqlite3.Error, ValueError)

log = logging.getLogger(__name__)


def bearer(request) -> str | None:
    """Authorization 头里的 Bearer 令牌；头缺失、重复或形态不符时为 None，不查库。"""
    headers = request.headers.getall("Authorization", [])
    scheme, _, value = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
    if scheme.lower() != "bearer" or not TOKEN.fullmatch(value.strip()):
        return None
    return value.strip()


def unauthorized() -> web.HTTPUnauthorized:
    """令牌缺失、无效、已到期或已撤销时的统一应答，不区分原因。"""
    response = web.HTTPUnauthorized(text=json.dumps({"error": "需要有效的管理台访问令牌。"}),
                                    content_type="application/json")
    response.headers["WWW-Authenticate"] = "Bearer"
    return response


def unavailable(error) -> web.HTTPServiceUnavailable:
    """会话表打不开：回 503 而不是 401，客户端不会把仍然有效的令牌当成失效；细节只写日志。"""
    log.error("管理会话表不可用：%s", error)
    return web.HTTPServiceUnavailable(text=json.dumps({"error": "管理登录暂时不可用，请稍后重试。"}),
                                      content_type="application/json")


def matches(config, username: str, password: str) -> bool:
    """常量时间比对用户名和密码；两项都比完才下结论，应答不区分是哪一项不对。

    JSON 里写得进孤立的代理项，这样的文本编码不成 UTF-8，也不可能是配置里的值，直接按无效凭据处理。
    """
    try:
        supplied = username.encode(), password.encode()
        expected = config.username.encode(), config.password.get_secret_value().encode()
    except UnicodeEncodeError:
        return False
    user_ok = compare_digest(supplied[0], expected[0])
    password_ok = compare_digest(supplied[1], expected[1])
    return user_ok and password_ok


class FailureThrottle:
    """登录失败的节流：同一对端地址、同一用户名在一个窗口内失败达到上限后，窗口内余下的时间一律拒绝。

    只数失败，登录成功即清零，不限制成功的会话或设备。对端地址取自已确认的连接，不读转发头：
    经反向代理时大家共用反代地址，所以按用户名分开记。记录条数有上限，超出时淘汰最久未用的。
    """

    def __init__(self, limit: int = FAILURES, window: float = WINDOW, capacity: int = TRACKED):
        self.limit, self.window, self.capacity = limit, window, capacity
        self._failures: OrderedDict[tuple, tuple[int, float]] = OrderedDict()  # 失败次数, 窗口结束时刻

    def wait(self, key, now: float) -> int:
        """仍在拒绝期内时返回建议等待的秒数，否则 0。"""
        record = self._failures.get(key)
        if record is None or record[0] < self.limit or now >= record[1]:
            return 0
        return int(record[1] - now) + 1

    def fail(self, key, now: float) -> None:
        count, until = self._failures.get(key, (0, now + self.window))
        if now >= until:
            count, until = 0, now + self.window
        self._failures[key] = (count + 1, until)
        self._failures.move_to_end(key)
        if len(self._failures) > self.capacity:
            for stale in [name for name, (_, end) in self._failures.items() if now >= end]:
                del self._failures[stale]
            while len(self._failures) > self.capacity:
                self._failures.popitem(last=False)

    def clear(self, key) -> None:
        self._failures.pop(key, None)


def register(app, manager, settings) -> None:
    """登记登录与登出两条路由。登出请求到达这里之前，中间件已确认令牌有效。"""
    config = settings.admin
    throttle = FailureThrottle()

    async def login(request):
        try:
            data = await request.json()
        except (ValueError, UnicodeDecodeError):
            return web.json_response({"error": "请求正文不是有效的 JSON。"}, status=400)
        if (not isinstance(data, dict) or not isinstance(data.get("username"), str)
                or not isinstance(data.get("password"), str)):
            return web.json_response({"error": "登录需要填写用户名和密码。"}, status=400)
        username, password = data["username"], data["password"]
        peer = request.remote or ""
        # 节流按“对端地址 + 用户名”计数；用户名截到配置允许的长度再当键，超长的字段占不了内存。
        key = (peer, storable(username)[:ADMIN_USERNAME_LIMIT])
        now = time.monotonic()
        if wait := throttle.wait(key, now):
            return web.json_response({"error": "登录失败次数过多，请稍后再试。"}, status=429,
                                     headers={"Retry-After": str(wait)})
        if not matches(config, username, password):
            throttle.fail(key, now)
            log.warning("管理台登录失败：%s", peer or "未知来源")
            return web.json_response({"error": "用户名或密码不正确。"}, status=401)
        throttle.clear(key)
        try:
            token, expires_at = await asyncio.to_thread(
                manager.sessions.issue, username=config.username, source="web",
                user_agent=request.headers.get("User-Agent", ""), peer=peer)
        except STORE_FAILURES as error:
            raise unavailable(error) from None
        return web.json_response({"access_token": token, "expires_at": expires_at})

    async def logout(request):
        token = bearer(request)
        try:
            await asyncio.to_thread(manager.sessions.revoke, token)
        except STORE_FAILURES as error:
            raise unavailable(error) from None
        return web.Response(status=204)

    app.router.add_post(LOGIN_PATH, login)
    app.router.add_post(LOGOUT_PATH, logout)
