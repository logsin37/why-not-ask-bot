"""任务附件的登记入口：Bridge 为每个任务生成的启动器、登记 CLI 和本机受限登记 socket。

每个任务有自己的启动器：``<sys.executable> -I <应用 home>/run/attachments/<任务编号>/launch.py``，不带参数。
OpenCode 会话规则逐字放行本轮这一条命令；``bridge-context.md`` 的附件一节给出只差任务编号的命令模板
（把 ``<任务编号>`` 换成本轮的任务编号），每轮消息本身不再出现命令。启动器从自己所在的受保护目录读取
本轮票据，把当前任务 ``tmp/attachments.json`` 里的相对路径交给本机登记入口。票据只存在内存和该目录：
任务结束即注销，Bridge 重启后全部失效。这里不 import 桥接器的其余模块，也不接触管理端或数据库凭据。
"""
import argparse
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import struct
import sys
from contextlib import suppress
from pathlib import Path

from . import attachments
from .attachments import AttachmentRejected
from .platform_paths import private_directory

log = logging.getLogger(__name__)
LAUNCHER_NAME = "launch.py"
TICKET_NAME = "ticket"
CONTEXT_NAME = "task.json"
TASK_ID = re.compile(r"t-[0-9a-f]{16}")
TICKET = re.compile(r"[0-9a-f]{64}")
TASK_PLACEHOLDER = "<任务编号>"  # 上下文命令模板里的占位符，与本文件其他处 tasks/<任务编号>/ 的写法一致
PLACEHOLDER_TASK = "t-0000000000000000"  # 合法形态的任务编号，只用来按真实引用方式生成命令模板
# 命令作为 OpenCode 的 shell 规则逐字匹配。路径可以含空格和非 ASCII 字符，但不能含引号、通配符或
# 其他 shell 元字符：规则里的 * 和 ? 会被当作通配符，其余元字符可能被命令扫描器改写。
POSIX_ARGUMENT = re.compile(r"[\w.\-+/@:, ]+", re.UNICODE)
WINDOWS_ARGUMENT = re.compile(r"[\w.\-+\\/:, ]+", re.UNICODE)
LOOPBACK = "127.0.0.1"
MAX_REQUEST = 64 * 1024
MAX_REPLY = 1024 * 1024
CLI_TIMEOUT = 120.0
LAUNCHER_SOURCE = (
    "import sys\n"
    "sys.path.insert(0, {parent!r})\n"
    "from bridge.attach import launch\n"
    "raise SystemExit(launch(__file__))\n"
)
USAGE = ("在桥接任务内登记附件：先把文件写进本任务 artifacts/，把相对路径写入本任务 tmp/attachments.json"
         "（JSON 字符串数组），再把 bridge-context.md 附件一节命令模板里的 <任务编号> 换成本轮 [Bridge] 的任务编号，"
         "原样执行。启动器由桥接器为每个任务生成，不接受参数。")
MANIFEST_HELP = "清单需是不超过 64 KB 的普通文件，内容为 JSON 字符串数组，每项是相对本任务 artifacts 的文件路径。"


def launcher_directory(home: Path, task_id: str) -> Path:
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        raise ValueError("任务编号无效")
    return Path(home) / "run" / "attachments" / task_id


def shell_command(launcher: Path) -> str | None:
    """启动器的调用命令：逐项引用绝对路径的可信参数。无法构造逐字匹配的命令时返回 None。"""
    executable = sys.executable
    if not executable or not os.path.isabs(executable):
        return None
    if os.name == "nt":
        target = str(launcher)
        pattern = WINDOWS_ARGUMENT
    else:
        target = launcher.as_posix()
        pattern = POSIX_ARGUMENT
    if any(pattern.fullmatch(part) is None or part != part.strip() for part in (executable, target)):
        return None
    if os.name == "nt":
        # cmd 与 PowerShell 都按双引号字符串处理；白名单已排除两者会解释的元字符。
        return f'"{executable}" -I "{target}"'
    return shlex.join([executable, "-I", target])


def command_template(home: Path) -> str | None:
    """写进会话上下文的命令模板：用真实引用方式生成命令，只把任务编号那一段换成占位符，不含票据。

    把模板里的占位符换成本轮任务编号，得到的字符串与下发给 OpenCode 的那条逐字规则完全相同。
    无法生成命令时返回 None，由调用方在上下文里明示不能登记。
    """
    command = shell_command(launcher_directory(home, PLACEHOLDER_TASK) / LAUNCHER_NAME)
    if command is None:
        return None
    head, found, tail = command.rpartition(PLACEHOLDER_TASK)
    return head + TASK_PLACEHOLDER + tail if found else None


def _read_regular(path: Path, limit: int) -> str:
    """读取启动器依赖的文件：不跟随符号链接，只读普通文件，最多 limit 字节。"""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("不是普通文件")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件过大")
    return data.decode("utf-8")


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def _peer_uid(writer) -> int | None:
    """Unix socket 对端用户的 UID；平台不支持时返回 None，此时由目录权限限制连接。

    Linux 的 struct ucred 依次是 pid、uid、gid。
    """
    connection = writer.get_extra_info("socket")
    try:
        credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except (AttributeError, OSError):
        return None
    return struct.unpack("3i", credentials)[1]


class AttachmentServer:
    """本机受限登记入口。每个执行中的任务一张票据；是否仍可登记由状态库里的任务状态决定。"""

    def __init__(self, home: Path, store, artifacts):
        self.home = Path(home)
        self.store = store
        self.artifacts = artifacts  # task_id -> 该任务 artifacts 目录
        self.tickets: dict[str, str] = {}
        self.server = None
        self.socket_path: Path | None = None
        self.endpoint: str | None = None
        self.unavailable = ""

    def command_template(self) -> str | None:
        """写进会话上下文的命令模板。

        入口没有在监听（尚未启动、启动失败或已关闭）或报告不可用时返回 None，上下文据此如实写明不能登记；
        模板本身与下发的规则无关，不改变任何授权。
        """
        if self.server is None or self.endpoint is None or self.unavailable:
            return None
        return command_template(self.home)

    async def start(self) -> None:
        """清掉上次运行遗留的启动器并建立登记入口；入口建不起来时任务照常执行，只是不提供附件登记。"""
        run = private_directory(self.home / "run")
        with suppress(OSError, ValueError):
            shutil.rmtree(run / "attachments")
        private_directory(self.home / "state" / "attachments")
        self._sweep()
        self.unavailable = ""
        if os.name != "nt":
            path = run / "attachments.sock"
            try:
                path.unlink(missing_ok=True)
                self.server = await asyncio.start_unix_server(self._handle, path=str(path), limit=MAX_REQUEST)
            except (OSError, ValueError) as error:
                log.warning("附件登记 socket 未建立，改用回环端口：%s", type(error).__name__)
            else:
                os.chmod(path, 0o600)
                self.socket_path = path
                self.endpoint = str(path)
        if self.server is None:
            self.server = await asyncio.start_server(self._handle, LOOPBACK, 0, limit=MAX_REQUEST)
            self.endpoint = f"tcp://{LOOPBACK}:{self.server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        self.tickets.clear()
        if self.server is not None:
            self.server.close()
            with suppress(OSError):
                await self.server.wait_closed()
            self.server = None
        if self.socket_path is not None:
            with suppress(OSError):
                self.socket_path.unlink(missing_ok=True)
            self.socket_path = None
        self.endpoint = None

    def issue(self, task_id: str, manifest: Path) -> str | None:
        """为一个执行中的任务生成启动器与本轮票据，返回写进会话规则的命令；入口不可用时返回 None。

        启动器路径只由任务编号决定：Bridge 重启后为恢复中的任务再次签发时路径不变，
        OpenCode 会话里已有的那条逐字规则仍然匹配，而票据是新的、旧的已失效。
        """
        if self.endpoint is None or self.unavailable:
            return None
        directory = launcher_directory(self.home, task_id)
        command = shell_command(directory / LAUNCHER_NAME)
        if command is None:
            # 不为生成不了的命令创建任何目录；上下文会如实写明本机不能登记。
            self.unavailable = "解释器或应用 home 路径含引号、通配符或 shell 元字符，不能生成逐字放行的登记命令"
            log.warning("附件登记不可用：%s", self.unavailable)
            return None
        try:
            private_directory(self.home / "run" / "attachments")
            private_directory(directory)
            ticket = secrets.token_hex(32)
            _write_private(directory / TICKET_NAME, ticket)
            _write_private(directory / CONTEXT_NAME, json.dumps({
                "task": task_id, "manifest": manifest.as_posix(), "endpoint": self.endpoint}))
            _write_private(directory / LAUNCHER_NAME, LAUNCHER_SOURCE.format(
                parent=Path(__file__).resolve().parents[1].as_posix()))
        except (OSError, ValueError) as error:
            log.warning("附件登记启动器未生成 task=%s error=%s", task_id, type(error).__name__)
            return None
        self.tickets[task_id] = ticket
        return command

    def revoke(self, task_id: str) -> None:
        """任务结束：票据立即失效，启动器目录删除。没有为本任务签发过票据时什么都不动。"""
        if self.tickets.pop(task_id, None) is None:
            return
        try:
            shutil.rmtree(launcher_directory(self.home, task_id))
        except OSError:
            pass

    def task_for(self, ticket) -> str | None:
        """按票据找出任务；票据本身证明身份，不采信请求里的任务编号。"""
        if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
            return None
        for task_id, expected in self.tickets.items():
            if hmac.compare_digest(expected, ticket):
                return task_id
        return None

    async def register(self, line: bytes) -> dict:
        if len(line) > MAX_REQUEST:
            return {"ok": False, "error": "登记请求过大"}
        try:
            request = json.loads(line)
        except (UnicodeError, ValueError):
            return {"ok": False, "error": "登记请求不是有效的 JSON"}
        if not isinstance(request, dict):
            return {"ok": False, "error": "登记请求需是 JSON 对象"}
        task_id = self.task_for(request.get("ticket"))
        if task_id is None:
            return {"ok": False, "error": "票据无效：任务已结束、桥接器已重启，或不在当前任务内。请使用 bridge-context.md 附件一节的命令模板，把 <任务编号> 换成本轮 [Bridge] 的任务编号。"}
        try:
            paths = attachments.parse_manifest(request.get("paths"))
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        registered, rejected = [], []
        for relative in paths:
            staged = None
            try:
                # 文件校验与复制在工作线程；快照先落到受控目录的正式位置，登记行再由事件循环线程
                # 用一个短事务写入，与任务完成、取消同一写边界。两者之间中断的副本没有登记行，
                # 下次启动时清掉；登记不成立时立即删除刚建的副本。
                staged = await asyncio.to_thread(attachments.stage, self.artifacts(task_id), relative,
                                                 self.home, attachments.new_id())
                attachments.commit(staged)
            except (ValueError, OSError) as error:
                if staged is not None:
                    attachments.discard(staged)
                rejected.append({"path": relative, "error": str(error) if isinstance(error, ValueError)
                                 else type(error).__name__})
                continue
            try:
                attachment_id, created = self.store.register_attachment(task_id, staged.columns(task_id))
            except AttachmentRejected as error:
                attachments.remove_staged(self.home, staged.id)
                rejected.append({"path": relative, "error": str(error)})
                break  # 任务已结束：后面的路径也不再处理
            if not created:
                attachments.remove_staged(self.home, staged.id)  # 同一内容已登记：沿用原登记行和时间
            registered.append({"id": attachment_id, "path": relative, "name": staged.name,
                               "media": staged.media, "duplicate": not created})
        return {"ok": True, "task": task_id, "registered": registered, "rejected": rejected}

    def _sweep(self) -> None:
        """启动时删除没有登记行的受控副本和临时文件：上次运行在快照落盘与登记之间中断留下的。"""
        known = self.store.attachment_ids()
        for entry in attachments.staging_root(self.home).iterdir():
            if entry.name not in known:
                with suppress(OSError):
                    entry.unlink()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            uid = _peer_uid(writer)
            if uid is not None and uid != os.getuid():
                log.warning("附件登记入口拒绝其他用户的连接 uid=%s", uid)
                return
            try:
                line = await asyncio.wait_for(reader.readline(), 15)
            except (TimeoutError, ValueError, ConnectionError, asyncio.LimitOverrunError):
                return
            reply = await self.register(line)
            writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception:
            log.exception("附件登记请求处理异常")
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


# ------------------------------------------------------------------ CLI ----
async def _call(endpoint: str, base: Path, request: str) -> dict:
    """连接登记入口：回环 endpoint 只接受 127.0.0.1，socket 路径必须是不经符号链接的本应用 run 目录内路径。"""
    if endpoint.startswith("tcp://"):
        host, _, port = endpoint[len("tcp://"):].partition(":")
        if host != LOOPBACK or not port.isascii() or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("登记入口地址无效")
        reader, writer = await asyncio.open_connection(LOOPBACK, int(port), limit=MAX_REPLY)
    else:
        path = Path(endpoint)
        if not path.is_absolute() or not path.is_relative_to(base) or path.resolve() != path:
            raise ValueError("登记入口地址无效")
        reader, writer = await asyncio.open_unix_connection(str(path), limit=MAX_REPLY)
    try:
        writer.write(request.encode("utf-8"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), CLI_TIMEOUT)
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    reply = json.loads(line)
    if not isinstance(reply, dict):
        raise ValueError("登记入口返回了无效响应")
    return reply


def launch(file: str) -> int:
    """任务启动器的入口：读取同目录的票据和任务说明，把清单交给登记入口并打印结果。"""
    base = Path(file).resolve().parent
    try:
        spec = json.loads(_read_regular(base / CONTEXT_NAME, 16 * 1024))
        ticket = _read_regular(base / TICKET_NAME, 256).strip()
        endpoint, manifest = spec["endpoint"], Path(spec["manifest"])
        if not isinstance(endpoint, str) or not manifest.is_absolute():
            raise ValueError("任务说明无效")
    except (OSError, ValueError, KeyError, TypeError):
        print("附件登记启动器不完整或已失效：任务可能已结束，或桥接器已重启。", file=sys.stderr)
        return 2
    try:
        paths = attachments.parse_manifest(json.loads(_read_regular(manifest, MAX_REQUEST)))
    except OSError as error:
        print(f"无法读取附件清单 {manifest}（{type(error).__name__}）：请检查文件是否存在、是否为普通文件。",
              file=sys.stderr)
        return 2
    except ValueError as error:
        print(f"附件清单无效：{error}\n请检查 {manifest}：{MANIFEST_HELP}", file=sys.stderr)
        return 2
    request = json.dumps({"ticket": ticket, "paths": paths}, ensure_ascii=False) + "\n"
    try:
        reply = asyncio.run(_call(endpoint, base.parents[1], request))
    except (OSError, TimeoutError, ValueError) as error:
        print(f"无法完成附件登记（{type(error).__name__}）：登记入口只在桥接器运行且任务执行期间可用，请稍后重试。",
              file=sys.stderr)
        return 2
    if not reply.get("ok"):
        print(f"附件未登记：{reply.get('error', '登记入口拒绝')}", file=sys.stderr)
        return 2
    for item in reply.get("registered", []):
        state = "此前已登记同一内容，沿用原登记" if item.get("duplicate") else "任务成功结束后发送"
        print(f"已登记 {item['id']}  {item['path']}（{'图片' if item['media'] == 'image' else '文件'}），{state}。")
    for item in reply.get("rejected", []):
        print(f"未登记 {item['path']}：{item['error']}", file=sys.stderr)
    return 1 if reply.get("rejected") else 0


def main(argv=None) -> int:
    """``python -m bridge.attach`` 与控制台脚本的入口：显示用法；登记只经由任务启动器。"""
    parser = argparse.ArgumentParser(prog="why-not-ask-bot-attach",
                                     description="登记桥接任务的附件。本命令由桥接器为每个任务生成的启动器调用，不接受参数。")
    parser.add_argument("args", nargs="*", help="不接受任何参数")
    args = parser.parse_args(argv)
    launcher = Path(sys.argv[0]) if argv is None and sys.argv[0] else None
    if not args.args and launcher is not None and launcher.is_file() and launcher.name == LAUNCHER_NAME:
        return launch(str(launcher))
    parser.exit(2, USAGE + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
