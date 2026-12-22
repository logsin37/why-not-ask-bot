"""企微身份登记：按 Bot 调用 wecom-cli，先核对授权 Bot，再查询通讯录和最近会话。

子进程直接执行配置的 CLI（不经 shell），固定超时。子进程环境先剔除全部 WECOM_CLI_* 覆盖，
再只强制写入该 Bot 的 WECOM_CLI_CONFIG_DIR，环境里的 token、端点或额外请求头都不能把查询
切到别的 Bot。CLI 的明文输出、候选人员和错误输出都不写日志，只记录原因代码。
"""
import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)
ENV_PREFIX = "WECOM_CLI_"
CONFIG_DIR_ENV = "WECOM_CLI_CONFIG_DIR"
TIMEOUT = 20.0  # 每次 CLI 调用的固定超时（秒）
MAX_OUTPUT = 4 * 1024 * 1024
GROUP_TTL = 600.0  # 最近会话群名缓存：每个 Bot 至少间隔这么多秒才重新查询
MAX_TEXT = 80
STATUS = re.compile(r"^Status:\s*(\S+)\s*$")
BOT_ID = re.compile(r"^Bot ID:\s*(\S+)\s*$")


class IdentityError(Exception):
    """CLI 超时、失败或返回无法识别；reason 是不含明文的固定原因代码。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ImProfile:
    """平台返回的本人资料，只保留缓存表需要的字段；不含邮箱等其余返回项。"""
    name: str
    alias: str | None
    departments: tuple[str, ...]
    position: str | None


def _clean(value, limit: int = MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    return value


def parse_auth(output: str) -> tuple[str, str | None]:
    """解析 ``auth show`` 的文本输出：返回 (授权状态, Bot ID)。"""
    status, bot_id = "", None
    for line in output.splitlines():
        if match := STATUS.match(line):
            status = match[1]
        elif match := BOT_ID.match(line):
            if bot_id is not None and bot_id != match[1]:
                raise IdentityError("bot_mismatch")
            bot_id = match[1]
    return status, bot_id


def select_profile(data, sender_id: str) -> ImProfile | None:
    """只认 userid 等于回调 sender_id 的唯一候选；没有或不唯一都返回 None。"""
    users = data.get("users", []) if isinstance(data, dict) else None
    if not isinstance(users, list):
        raise IdentityError("invalid_response")
    matches = [user for user in users if isinstance(user, dict) and user.get("userid") == sender_id]
    if len(matches) != 1:
        return None
    user = matches[0]
    name = _clean(user.get("name"))
    if name is None:
        return None
    departments = user.get("departments")
    parts = [_clean(part, 200) for part in departments] if isinstance(departments, list) else []
    return ImProfile(name=name, alias=_clean(user.get("alias")),
                     departments=tuple(part for part in parts if part)[:10],
                     position=_clean(user.get("position")))


class WeComCLI:
    """一个 Bot 的 wecom-cli 入口：同 Bot 跨群和私聊共用，跨 Bot 各自独立。"""

    def __init__(self, cli: str, config_dir: str, bot_id: str, *, timeout: float = TIMEOUT,
                 group_ttl: float = GROUP_TTL):
        self.cli, self.config_dir, self.bot_id = cli, config_dir, bot_id
        self.timeout, self.group_ttl = timeout, group_ttl
        self._groups: dict[str, str] = {}  # chat_id -> 群名，取自最近会话列表
        self._checked = 0.0  # 上次查询最近会话的时刻（monotonic），失败也计入，避免每条消息都重试
        self._group_lock = asyncio.Lock()

    def environment(self) -> dict[str, str]:
        env = {name: value for name, value in os.environ.items()
               if not name.upper().startswith(ENV_PREFIX)}
        env[CONFIG_DIR_ENV] = self.config_dir
        return env

    async def run(self, *args: str) -> str:
        """执行一次 CLI 调用并返回标准输出；失败只抛原因代码，不带输出明文。"""
        try:
            process = await asyncio.create_subprocess_exec(
                self.cli, *args, env=self.environment(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as error:
            raise IdentityError("unavailable") from error
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), self.timeout)
        except TimeoutError:
            await self._terminate(process)
            raise IdentityError("timeout") from None
        except asyncio.CancelledError:
            # 登记被取消（如停机）时不留游离的 CLI 子进程。
            await self._terminate(process)
            raise
        if process.returncode != 0:
            raise IdentityError("cli_failed")
        if len(stdout) > MAX_OUTPUT:
            raise IdentityError("invalid_response")
        return stdout.decode("utf-8", errors="replace")

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process) -> None:
        try:
            process.kill()
        except OSError:  # 已经退出并被回收
            return
        await process.wait()

    async def verified(self) -> None:
        """用 auth show 精确核对授权 Bot，之后的查询才属于本账号。"""
        status, bot_id = parse_auth(await self.run("auth", "show"))
        if status != "authorized":
            raise IdentityError("unauthorized")
        if bot_id != self.bot_id:
            raise IdentityError("bot_mismatch")

    async def _json(self, *args: str):
        try:
            data = json.loads(await self.run(*args))
        except ValueError:
            raise IdentityError("invalid_response") from None
        if not isinstance(data, dict):
            raise IdentityError("invalid_response")
        # CLI 以退出码 0 输出业务失败时不能当作查询结果用于登记。
        if "error" in data or data.get("errcode", 0) != 0:
            raise IdentityError("cli_failed")
        return data

    async def search_users(self, name: str) -> dict:
        """按姓名检索已核验 Bot 的通讯录（list 模式，不分页）。"""
        await self.verified()
        body = json.dumps({"keywords": [name], "search_mode": "list"}, ensure_ascii=False)
        return await self._json("contact", "users", "search", "--json", body)

    def cached_group(self, chat_id: str) -> str | None:
        return self._groups.get(chat_id)

    async def group_name(self, chat_id: str) -> str | None:
        """从最近会话列表取 chat_type=group 且 chat_id 精确相同的群名。

        每个 Bot 在 TTL 内沿用缓存；TTL 过后重新拉取列表并更新群名（含改名），
        列表里没有的群保留旧值。查询失败时保留旧缓存（可能为空），调用方继续处理。
        """
        async with self._group_lock:
            if time.monotonic() - self._checked >= self.group_ttl:
                self._checked = time.monotonic()
                await self._refresh_groups()
            return self._groups.get(chat_id)

    async def _refresh_groups(self):
        try:
            await self.verified()
            sessions = (await self._json("message", "aibot", "sessions", "list")).get("sessions")
            if not isinstance(sessions, list):
                raise IdentityError("invalid_response")
        except IdentityError as error:
            log.info("wecom 最近会话群名查询失败 reason=%s", error.reason)
            return
        fresh = {}
        for item in sessions:
            if (isinstance(item, dict) and item.get("chat_type") == "group"
                    and isinstance(item.get("chat_id"), str) and (name := _clean(item.get("chat_name")))):
                fresh[item["chat_id"]] = name
        self._groups.update(fresh)
