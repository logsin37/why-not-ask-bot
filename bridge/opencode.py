"""The bridge's OpenCode V2 session adapter."""

import asyncio
import json
import math
import os
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx


class OpenCodeError(Exception):
    """A definitive rejection or an idle session without a usable result."""


class OpenCodeUncertain(OpenCodeError):
    """Do not dispatch the next task until the session has been reconciled."""


class OpenCodeInterrupted(OpenCodeError):
    """The completed turn reports an interruption or a cancelled job."""


class OpenCodePromptMissing(OpenCodeError):
    """The session is idle and its queued prompt is no longer present."""


class _APIError(OpenCodeError):
    def __init__(self, method: str, path: str, status: int, body: object):
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        super().__init__(f"OpenCode {method} {path.split('?')[0]}: HTTP {status}")

    def missing(self, kind: str, session_id: str, message_id: str | None = None) -> bool:
        return (
            self.status == 404 and self.body.get("_tag") == kind
            and self.body.get("sessionID") == session_id
            and (message_id is None or self.body.get("messageID") == message_id)
        )


_BRIDGE = "wnab"
# Sessions and prompt messages written before the rename carry the former product name under this key.
# It is read with the same checks and is never written again.
_LEGACY_BRIDGE = "yqcloud-bot-bridge"
_AGENT = "build"
_SETTINGS_MESSAGES = {"agent-switched", "model-switched", "location-switched"}
# `opencode api --data` takes a literal JSON argument. Leave room on Windows for command-line
# quoting and the other arguments; Linux limits a single argument to 128 KiB including its NUL.
_ARGV_LIMIT = (16 if os.name == "nt" else 128) * 1024
_SERVICE_USER = "opencode"
# How the CLI's own client maps a registration's advertised address (service-probe.ts).
_LOOPBACK = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1",
             "::": "[::1]", "::1": "[::1]"}


def _id(value: str, prefix: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise OpenCodeError(f"无效的 OpenCode ID，要求前缀 {prefix}")
    return value


def _model_ref(model: str) -> dict:
    name, sep, variant = model.partition("#")
    provider, slash, model_id = name.partition("/")
    if not slash or not provider or not model_id or (sep and (not variant or "#" in variant)):
        raise OpenCodeError("模型格式应为 provider/model[#variant]")
    ref = {"providerID": provider, "id": model_id}
    if sep:
        ref["variant"] = variant
    return ref


def _data(body: object, expected: type):
    value = body.get("data") if isinstance(body, dict) else None
    if not isinstance(value, expected):
        raise OpenCodeUncertain("OpenCode 返回的 data 格式不符合 V2 API")
    return value


def _overflows(body: dict) -> bool:
    """Whether `opencode api --data` cannot carry this body as one argument."""
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8")) >= _ARGV_LIMIT


def _binding_of(session: dict) -> object | None:
    """The binding this bridge stored on a session, under its current or its former key.
    None when the key is absent, or when both are present: such a session is not claimed."""
    metadata = session.get("metadata")
    if not isinstance(metadata, dict):
        return None
    keys = [key for key in (_BRIDGE, _LEGACY_BRIDGE) if key in metadata]
    return metadata[keys[0]] if len(keys) == 1 else None


def _marked(metadata: object, session_id: str) -> bool:
    """Whether a user message is this bridge's own prompt for exactly `session_id`, under either key.
    Anything else (another session, extra entries, another owner of the message) does not match."""
    return isinstance(metadata, dict) and any(metadata == {key: session_id} for key in (_BRIDGE, _LEGACY_BRIDGE))


def _registration(env) -> tuple[str, httpx.BasicAuth | None, dict]:
    """The endpoint the CLI itself uses (packages/client/src/service-probe.ts): the background
    service registered in `$XDG_STATE_HOME`, else `<home>/.local/state`, as `opencode/service.json`.
    Only its loopback address is returned, so the password in that file never leaves this machine.
    The messages name neither the password nor the file's content."""
    home = env.get("USERPROFILE" if os.name == "nt" else "HOME") or str(Path.home())
    path = Path(env.get("XDG_STATE_HOME") or Path(home, ".local", "state"), "opencode", "service.json")
    try:
        registered = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise OpenCodeError("无法读取 OpenCode 本地后台服务登记，过大的请求未提交") from None
    try:
        url = urlsplit(registered["url"])
        host, port = _LOOPBACK[url.hostname], url.port
    except (KeyError, TypeError, ValueError):
        raise OpenCodeError("OpenCode 本地后台服务登记不是本机回环地址，过大的请求未提交") from None
    password = registered.get("password")
    if (url.scheme != "http" or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment or port is None
            or type(registered.get("pid")) is not int or registered["pid"] <= 0
            or not isinstance(registered.get("version"), str) or not registered["version"].startswith("2.")
            or password is not None and (not isinstance(password, str) or not password)):
        raise OpenCodeError("OpenCode 本地后台服务登记无效，过大的请求未提交")
    return f"http://{host}:{port}", httpx.BasicAuth(_SERVICE_USER, password) if password else None, registered


class OpenCode:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        cli: str = "opencode",
        timeout: float = 900,
        poll_interval: float = 1,
        cli_env: dict[str, str] | None = None,
    ):
        if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("timeout 和 poll_interval 必须是有限的正数")
        self.client = client
        self.cli = cli
        self.cli_env = cli_env
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._bindings: dict[str, dict] = {}
        self._prepared: dict[str, tuple[dict, list[dict]]] = {}

    async def inspect(self):
        async with asyncio.timeout(15):
            info = await self._request("get", "/api/info")
            if not isinstance(info, dict) or not re.match(r"^2\.", str(info.get("version", ""))):
                raise OpenCodeError("需要可连接的 OpenCode V2 服务")
            models = _data(await self._request("get", "/api/model"), list)
        return info["version"], models

    async def supports_images(self, model: str) -> bool:
        ref = _model_ref(model)
        try:
            _, models = await self.inspect()
        except (TimeoutError, OpenCodeError):
            raise OpenCodeError("无法查询执行模型的图片能力") from None
        return any(item.get("id") == ref["id"] and item.get("providerID") == ref["providerID"]
                   and "image" in item.get("capabilities", {}).get("input", []) for item in models)

    async def _request(self, method: str, path: str, body: dict | None = None, *, client: httpx.AsyncClient | None = None):
        client = self.client if client is None else client
        if client is not None:
            try:
                kwargs = {} if body is None else {"json": body}
                if path.endswith("/wait"):
                    configured = client.timeout
                    kwargs["timeout"] = httpx.Timeout(
                        connect=configured.connect, write=configured.write,
                        pool=configured.pool, read=self.timeout,
                    )
                response = await client.request(method, path, follow_redirects=False, **kwargs)
            except httpx.HTTPError as exc:
                raise OpenCodeUncertain(f"OpenCode HTTP 请求失败 ({type(exc).__name__})") from None
            status, output = response.status_code, response.content
        else:
            args = [self.cli, "api", method, path]
            if body is not None:
                args += ["--data", json.dumps(body, ensure_ascii=False)]
            try:
                process = await asyncio.create_subprocess_exec(
                    *args, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    env=self.cli_env,
                )
            except FileNotFoundError:
                raise OpenCodeUncertain("找不到 OpenCode CLI 可执行文件") from None
            except (OSError, ValueError) as exc:
                raise OpenCodeUncertain(f"无法启动 OpenCode CLI ({type(exc).__name__})") from None
            try:
                output, stderr = await process.communicate()
            except asyncio.CancelledError:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await process.communicate()
                raise
            status = 204 if not output.strip() else 200
            if process.returncode:
                # V2 CLI prints the error JSON on stdout and the HTTP status on stderr.
                error = re.search(rb"^HTTP ([45][0-9]{2})\b", stderr, re.MULTILINE)
                if not error:
                    raise OpenCodeUncertain(f"OpenCode CLI 调用失败，退出码 {process.returncode}")
                status = int(error[1])

        try:
            value = json.loads(output) if output.strip() else None
        except (UnicodeError, ValueError):
            if 200 <= status < 300:
                raise OpenCodeUncertain("OpenCode 返回了无效 JSON") from None
            value = None
        if not 200 <= status < 300:
            raise _APIError(method, path, status, value)
        return value

    @asynccontextmanager
    async def _service(self):
        """The background service behind the CLI, through its loopback address only: no proxy and
        no redirects, so the registered password is sent to that service alone."""
        base, auth, registered = _registration(self.cli_env if self.cli_env is not None else os.environ)
        async with httpx.AsyncClient(base_url=base, auth=auth, timeout=self.timeout,
                                     follow_redirects=False, trust_env=False) as client:
            info = await self._request("get", "/api/info", client=client)
            # The CLI's own probe: a server with another pid or version is not the registered one.
            if (not isinstance(info, dict) or info.get("pid") != registered["pid"]
                    or info.get("version") != registered["version"]):
                raise OpenCodeError("OpenCode 本地后台服务与登记不一致，过大的请求未提交")
            yield client

    async def _session(self, session_id: str, *, client: httpx.AsyncClient | None = None) -> dict | None:
        try:
            return _data(await self._request("get", f"/api/session/{session_id}", client=client), dict)
        except _APIError as exc:
            if exc.missing("SessionNotFoundError", session_id):
                return None
            raise

    @staticmethod
    def _binding(session: dict, session_id: str, expected: dict | None = None) -> dict:
        binding = _binding_of(session)
        if (session.get("id") != session_id or session.get("parentID") or not isinstance(binding, dict)
                or binding.get("sessionID") != session_id or not isinstance(binding.get("owner"), str)
                or not binding["owner"] or (expected is not None and binding != expected)):
            raise OpenCodeError("OpenCode 会话归属不匹配")
        location = session.get("location")
        directory = binding.get("directory")
        if (session.get("agent") != _AGENT or not isinstance(location, dict)
                or not isinstance(directory, str) or not Path(directory).is_absolute()
                or location.get("directory") != directory):
            raise OpenCodeError("OpenCode 会话的 Agent 或目录已变更")
        return binding

    async def _wait(self, session_id: str) -> None:
        if await self._request("post", f"/api/experimental/session/{session_id}/wait") is not None:
            raise OpenCodeUncertain("OpenCode wait 返回了意外的响应")

    async def _inbox(self, session_id: str) -> list[dict]:
        records = _data(await self._request("get", f"/api/session/{session_id}/inbox"), list)
        if any(not isinstance(item, dict) or item.get("sessionID") != session_id for item in records):
            raise OpenCodeUncertain("OpenCode inbox 返回了无效条目")
        return records

    async def _jobs(self, session_id: str) -> list[dict]:
        params = urlencode({"sessionID": session_id, "descendants": "true"})
        jobs = _data(await self._request("get", f"/api/experimental/job?{params}"), list)
        if any(not isinstance(job, dict) or job.get("status") not in
               ("running", "completed", "error", "cancelled") for job in jobs):
            raise OpenCodeUncertain("OpenCode 返回了未知的后台任务状态")
        return jobs

    async def _children(self, session_id: str):
        """Traverse only this session's descendants, including foreground children."""
        parents = [session_id]
        seen = {session_id}
        for parent in parents:
            params = {"parentID": parent}
            cursors = set()
            while True:
                page = await self._request("get", f"/api/session?{urlencode(params)}")
                for session in _data(page, list):
                    if not isinstance(session, dict) or session.get("parentID") != parent:
                        raise OpenCodeUncertain("OpenCode 返回了归属不匹配的子会话")
                    try:
                        child = _id(session.get("id"), "ses")
                    except OpenCodeError as exc:
                        raise OpenCodeUncertain(str(exc)) from exc
                    if child in seen:
                        raise OpenCodeUncertain("OpenCode 子会话列表出现重复 ID")
                    seen.add(child)
                    parents.append(child)
                    yield child
                cursor = page.get("cursor")
                if not isinstance(cursor, dict):
                    raise OpenCodeUncertain("OpenCode 返回了无效的子会话分页")
                next_page = cursor.get("next")
                if next_page is None:
                    break
                if not isinstance(next_page, str) or not next_page or next_page in cursors:
                    raise OpenCodeUncertain("OpenCode 返回了无效的子会话游标")
                cursors.add(next_page)
                params = {"cursor": next_page}

    async def _quiet(self, session_id: str) -> bool:
        await self._wait(session_id)
        # The wait endpoint only observes the foreground agent. Unconsumed jobs
        # can still notify and wake it, even when the job itself already exited.
        if await self._inbox(session_id) or await self._jobs(session_id):
            return False
        has_children = False
        async for child in self._children(session_id):
            has_children = True
            await self._wait(child)
            if await self._inbox(child):
                return False
        if has_children:
            await self._wait(session_id)
            return not await self._inbox(session_id) and not await self._jobs(session_id)
        return True

    async def verify_owner(self, session_id: str, owner: str) -> None:
        """Check the store's expected owner before recovery or cancellation."""
        _id(session_id, "ses")
        try:
            async with asyncio.timeout(self.timeout):
                session = await self._session(session_id)
                if session is None:
                    return  # Recovery reports the missing session; interrupt is a no-op.
                binding = self._binding(session, session_id, self._bindings.get(session_id))
                if binding["owner"] != owner:
                    raise OpenCodeUncertain("OpenCode 会话归属与桥接记录不一致")
                self._bindings[session_id] = binding
        except TimeoutError:
            raise OpenCodeUncertain("核对 OpenCode 会话归属超时") from None
        except OpenCodeUncertain:
            raise
        except OpenCodeError as exc:
            raise OpenCodeUncertain(str(exc)) from exc

    async def prepare(self, session_id: str, directory: Path, model: str, permissions: list[dict], owner: str) -> None:
        _id(session_id, "ses")
        if not isinstance(owner, str) or not owner:
            raise OpenCodeError("缺少 OpenCode 会话归属标识")
        binding = {"sessionID": session_id, "owner": owner, "directory": str(directory.expanduser().resolve())}
        ref = _model_ref(model)
        rules = [dict(rule) for rule in permissions]
        self._prepared.pop(session_id, None)
        try:
            async with asyncio.timeout(self.timeout):
                session = await self._session(session_id)
                if session is None:
                    session = _data(await self._request("post", "/api/session", {
                        "id": session_id, "agent": _AGENT, "model": ref,
                        "location": {"directory": binding["directory"]},
                        "metadata": {_BRIDGE: binding}, "permissions": rules,
                    }), dict)
                self._binding(session, session_id, binding)
                while not await self._quiet(session_id):
                    await asyncio.sleep(self.poll_interval)
                session = await self._session(session_id)
                if session is None:
                    raise OpenCodeError("OpenCode 会话已删除")
                self._binding(session, session_id, binding)
                path = f"/api/session/{session_id}"
                if session.get("permissions", []) != rules:
                    await self._request("patch", path, {"permissions": rules})
                if session.get("model") != ref:
                    await self._request("post", f"{path}/model", {"model": ref})
                self._bindings[session_id] = binding
                self._prepared[session_id] = (ref, rules)
        except TimeoutError:
            raise OpenCodeUncertain("OpenCode 准备会话超时") from None
        except _APIError as exc:
            if exc.status >= 500:
                raise OpenCodeUncertain(str(exc)) from exc
            raise

    async def submit(self, session_id: str, message_id: str, text: str, *, files: list[dict] | None = None,
                     before_send: Callable[[], bool] | None = None) -> bool:
        _id(session_id, "ses")
        _id(message_id, "msg_")
        prepared = self._prepared.get(session_id)
        if prepared is None:
            raise OpenCodeError("提交前须调用 OpenCode.prepare")
        ref, rules = prepared
        try:
            async with asyncio.timeout(self.timeout):
                session = await self._session(session_id)
                if session is None:
                    raise OpenCodeError("OpenCode 会话已删除")
                self._binding(session, session_id, self._bindings[session_id])
                if session.get("model") != ref or session.get("permissions", []) != rules:
                    raise OpenCodeError("OpenCode 会话模型或权限已变更")
                marker = {_BRIDGE: session_id}
                request = {
                    "id": message_id, "text": text, "delivery": "queue", "metadata": marker,
                }
                if files:
                    request["files"] = files
                path = f"/api/session/{session_id}/prompt"
                if files and self.client is None and _overflows(request):
                    async with self._service() as client:
                        # The CLI just read this session; the service must hold that same binding.
                        session = await self._session(session_id, client=client)
                        if session is None:
                            raise OpenCodeError("OpenCode 会话已删除")
                        self._binding(session, session_id, self._bindings[session_id])
                        if session.get("model") != ref or session.get("permissions", []) != rules:
                            raise OpenCodeError("OpenCode 会话模型或权限已变更")
                        if before_send is not None and not before_send():
                            return False
                        item = _data(await self._request("post", path, request, client=client), dict)
                else:
                    if before_send is not None and not before_send():
                        return False
                    item = _data(await self._request("post", path, request), dict)
                payload = item.get("payload")
                if (item.get("id") != message_id or item.get("sessionID") != session_id
                        or item.get("type") != "user" or not isinstance(payload, dict)
                        or payload.get("text") != text or payload.get("metadata") != marker):
                    raise OpenCodeUncertain("OpenCode 返回的提交回执与本轮消息不匹配")
                if files:
                    attached = payload.get("files")
                    if not isinstance(attached, list) or len(attached) != len(files) or any(
                        not isinstance(part, dict) or not str(part.get("mime", "")).startswith("image/")
                        or not part.get("data") for part in attached
                    ):
                        raise OpenCodeUncertain("OpenCode 未确认本轮图片附件")
                return True
        except TimeoutError:
            raise OpenCodeUncertain("OpenCode 提交超时，消息可能已入库") from None
        except _APIError as exc:
            if exc.status >= 500:
                raise OpenCodeUncertain(str(exc)) from exc
            raise

    async def _message(self, session_id: str, message_id: str) -> dict | None:
        try:
            return _data(await self._request("get", f"/api/session/{session_id}/message/{message_id}"), dict)
        except _APIError as exc:
            if exc.missing("MessageNotFoundError", session_id, message_id):
                return None
            raise

    async def _head(self, session_id: str) -> str | None:
        path = f"/api/session/{session_id}/message?limit=1&order=desc"
        records = _data(await self._request("get", path), list)
        if not records:
            return None
        if not isinstance(records[0], dict) or not isinstance(records[0].get("id"), str):
            raise OpenCodeUncertain("OpenCode 返回了无效的历史消息")
        return records[0]["id"]

    async def _turn(self, session_id: str, message_id: str) -> tuple[str, list[dict]]:
        """Scan newest-to-oldest. A later user message cuts off its whole turn."""
        path = f"/api/session/{session_id}/message"
        params = {"limit": "100", "order": "desc"}
        cursors = set()
        history = []
        head = ""
        while True:
            page = await self._request("get", f"{path}?{urlencode(params)}")
            records = _data(page, list)
            for message in records:
                if not isinstance(message, dict) or not isinstance(message.get("id"), str):
                    raise OpenCodeUncertain("OpenCode 返回了无效的历史消息")
                if not head:
                    head = message["id"]
                if message["id"] == message_id:
                    if message.get("type") != "user" or not _marked(message.get("metadata"), session_id):
                        raise OpenCodeUncertain("OpenCode 历史中的消息不属于本轮提交")
                    return head, history
                if message.get("type") == "user":
                    history.clear()
                else:
                    history.append(message)
            cursor = page.get("cursor")
            if not isinstance(cursor, dict):
                raise OpenCodeUncertain("OpenCode 返回了无效的历史分页")
            next_page = cursor.get("next")
            if not isinstance(next_page, str) or not next_page or next_page in cursors:
                raise OpenCodeUncertain("OpenCode 的完整消息历史中未找到本轮用户消息")
            cursors.add(next_page)
            params = {"limit": "100", "cursor": next_page}

    @staticmethod
    def _answer(history: list[dict]) -> str:
        # Each execution (including a background wake-up) ends in a durable idle
        # record. An unfinished execution after it cannot inherit an earlier reply.
        history = [message for message in history if message.get("type") not in _SETTINGS_MESSAGES]
        if not history or history[0].get("type") != "idle":
            raise OpenCodeError("本轮没有持久化的完成记录")
        idle = history[0]
        outcome = idle.get("outcome")
        if outcome not in ("succeeded", "failed", "interrupted"):
            raise OpenCodeUncertain("OpenCode 返回了未知的执行结果")
        if outcome == "interrupted":
            raise OpenCodeInterrupted("本轮 OpenCode 执行未成功 (interrupted)")
        if outcome != "succeeded" or idle.get("error"):
            raise OpenCodeError(f"本轮 OpenCode 执行未成功 ({outcome})")
        for message in history:
            metadata = message.get("metadata")
            if message.get("type") == "shell":
                raise OpenCodeError("本轮历史包含独立 Shell 输入，无法归属回复")
            if message.get("type") != "synthetic":
                continue
            if isinstance(metadata, dict) and (metadata.get("jobID") or
                                               metadata.get("source") == "subagent" and metadata.get("childID")):
                if metadata.get("state") != "cancelled":
                    continue
                raise OpenCodeInterrupted("本轮 OpenCode 后台任务已取消")
            # OpenCode emits this control notice when moving work to the job registry.
            if str(message.get("text", "")).startswith("User requested that active blocking work be moved to the background.\n"):
                continue
            raise OpenCodeError("本轮历史包含来源无法归属的合成输入")
        for message in history[1:]:
            if message.get("type") in ("idle", "synthetic", "shell"):
                break
            if message.get("type") != "assistant":
                continue
            time = message.get("time")
            if not isinstance(time, dict) or not isinstance(time.get("completed"), (float, int)):
                raise OpenCodeError("本轮 OpenCode 回复未完成")
            if message.get("error") or message.get("finish") not in ("stop", "length"):
                raise OpenCodeError("本轮 OpenCode 没有成功的最终文本回复")
            content = message.get("content")
            if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
                raise OpenCodeUncertain("OpenCode 返回了无效的回复内容")
            texts = [part.get("text") for part in content if part.get("type") == "text"]
            if any(not isinstance(text, str) for text in texts):
                raise OpenCodeUncertain("OpenCode 返回了无效的文本内容")
            result = "\n".join(texts).strip()
            if result:
                return result
            break
        raise OpenCodeError("本轮 OpenCode 已结束但没有最终文本回复")

    async def result(self, session_id: str, message_id: str) -> str:
        _id(session_id, "ses")
        _id(message_id, "msg_")
        previous_head = None
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    session = await self._session(session_id)
                    if session is None:
                        raise OpenCodeError("OpenCode 会话不存在，无法恢复本轮消息")
                    try:
                        self._binding(session, session_id, self._bindings.get(session_id))
                    except OpenCodeError as exc:
                        raise OpenCodeUncertain(str(exc)) from exc
                    if await self._quiet(session_id):
                        message = await self._message(session_id, message_id)
                        head, history = ("", []) if message is None else await self._turn(session_id, message_id)
                        if head == previous_head and await self._quiet(session_id):
                            if message is None:
                                if await self._message(session_id, message_id) is None:
                                    raise OpenCodePromptMissing("本轮 OpenCode 用户消息未入库或已被取消／删除")
                            elif head == await self._head(session_id):
                                return self._answer(history)
                        previous_head = head
                    else:
                        previous_head = None
                    await asyncio.sleep(self.poll_interval)
        except TimeoutError:
            raise OpenCodeUncertain("等待 OpenCode 会话与后台任务空闲超时") from None
        except _APIError as exc:
            raise OpenCodeUncertain(str(exc)) from exc

    async def interrupt(self, session_id: str) -> None:
        _id(session_id, "ses")
        try:
            async with asyncio.timeout(self.timeout):
                session = await self._session(session_id)
                if session is None:
                    return
                self._binding(session, session_id, self._bindings.get(session_id))
                path = f"/api/session/{session_id}"
                reply = await self._request("post", f"{path}/interrupt?resume=false")
                if not isinstance(reply, dict) or not isinstance(reply.get("interrupted"), bool):
                    raise OpenCodeUncertain("OpenCode 返回了无效的中断回执")
                for item in await self._inbox(session_id):
                    payload = item.get("payload")
                    if (item.get("type") == "user" and isinstance(payload, dict)
                            and _marked(payload.get("metadata"), session_id)):
                        message_id = _id(item.get("id"), "msg_")
                        await self._request("delete", f"{path}/inbox/{message_id}")
                for job in await self._jobs(session_id):
                    if job["status"] == "running":
                        job_id = job.get("id")
                        if not isinstance(job_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", job_id):
                            raise OpenCodeUncertain("OpenCode 返回了无效的后台任务 ID")
                        await self._request("post", f"/api/experimental/job/{job_id}/cancel")
                async for child in self._children(session_id):
                    await self._request("post", f"/api/session/{child}/interrupt?resume=false")
        except TimeoutError:
            raise OpenCodeUncertain("OpenCode 中断超时，实际状态待核对") from None
        except _APIError as exc:
            raise OpenCodeUncertain(str(exc)) from exc

    async def recover(self, session_id: str, message_id: str) -> str:
        return await self.result(session_id, message_id)
