"""本机管理台：页面、只读记录与配置 API，并监管桥接 worker。"""

import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
from hmac import compare_digest
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web
from pydantic import ValidationError

from .admin_auth import BASIC_CHALLENGE, matches_basic
from .admin_config import register as register_config
from .admin_lifecycle import register_lifecycle
from .admin_views import register_views
from .config import MODEL
from .crypto import Vault
from .main import bridge_runtime, opencode_client, shutdown_event, state_directory, state_lock
from .opencode import OpenCodeError
from .platform_paths import directory_lock, private_directory
from .repository import Repository
from .settings import Runtime, Settings, load_settings
from .store import Store


log = logging.getLogger(__name__)
ASSETS = Path(__file__).with_name("web") / "dist"
# Logo files published by the frontend as webui/public/logo-<size>.png; only these are served.
LOGO_SIZES = (16, 32, 48, 64, 128, 180, 192, 256, 512)
SECURITY_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff"}
CSP = ("default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
MODEL_STARTUP_RETRY_DELAYS = (1, 2, 4, 8, 15)


class ExecutionModelUnavailable(ValueError):
    """OpenCode 的当前模型目录不含已配置的执行模型。"""


def atomic_write(path: Path, write):
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            write(handle)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def model_options(models):
    result = set()
    for model in models:
        if not isinstance(model, dict) or model.get("enabled") is False:
            continue
        name = f"{model.get('providerID', '')}/{model.get('modelID', '')}"
        if re.fullmatch(MODEL, name):
            result.add(name)
            for variant in model.get("variants") or []:
                if isinstance(variant, dict) and isinstance(variant.get("id"), str):
                    value = f"{name}#{variant['id']}"
                    if re.fullmatch(MODEL, value):
                        result.add(value)
    return sorted(result)


def load_manager_settings(manager) -> Settings:
    """读取启动配置；文件缺失或校验失败时的说明只含字段与提示，不回显内容（里面有管理密码和加密密钥）。"""
    return load_settings(manager.path, home=manager.home)


class Manager:
    def __init__(self, home: Path):
        self.home = home
        self.path = private_directory(home / "config") / "settings.yaml"
        self.resume_flag = self.path.with_name("bridge-enabled")
        self.lock = asyncio.Lock()
        self.worker: asyncio.Task | None = None
        self.worker_stop = asyncio.Event()
        self.channels = {}
        self.error = ""
        # 运行中的 Bridge 引用，只供管理台读取执行槽等运行态；随 worker 退出在 run() 的 finally 里清理。
        self.bridge = None
        self.settings: Settings | None = None
        self.skills_dir: Path | None = None  # 本机 Skill 目录；None 时用 ~/.agents/skills
        self._repository: Repository | None = None

    def vault(self) -> Vault:
        if self.settings is None:
            raise ValueError("管理台尚未加载启动配置。")
        return Vault(self.settings.encryption_key.get_secret_value())

    def repository(self) -> Repository:
        """管理台自己的一条状态库连接：首次使用时建库、迁移配置表并补上默认提示词。"""
        if self._repository is None:
            settings = self.settings
            if settings is None:
                raise ValueError("管理台尚未加载启动配置。")
            self._repository = Repository.open(state_directory(self.home) / "bridge.sqlite", self.vault(),
                                               root=settings.root, app_home=self.home, skills_dir=self.skills_dir)
        return self._repository

    def initialize(self) -> None:
        """管理台启动时的初始化：加载启动配置，打开配置仓储（建库、迁移配置表、补上默认提示词）。

        只启动管理台、还没打开任何页面时也已完成，不必等第一个请求。状态库打不开时管理台照常启动，
        原因写进日志，配置接口在修复前返回错误。
        """
        self.settings = load_manager_settings(self)
        try:
            self.repository()
        except (OSError, sqlite3.Error, ValueError) as error:
            log.error("配置仓储未能初始化，配置接口在修复前不可用：%s", error_message(error))

    def close(self) -> None:
        if self._repository is not None:
            self._repository.close()
            self._repository = None

    def status(self):
        return {"running": self.worker is not None, "busy": self.lock.locked(), "error": self.error,
                "connected": {name: channel.connected for name, channel in self.channels.items()}}

    async def preflight(self) -> Runtime:
        """启动桥接前的检查，不改变任何运行状态：读出 Bot 账号、确认意图审核可用、核对执行模型。

        给“先验证当前保存的配置，再停止旧 worker”的流程使用：预检通过后由调用方决定何时停旧的，
        再把返回的 Runtime 交给 start()。任何一项不满足都抛错，已在运行的 worker 不受影响。
        """
        repository = self.repository()
        # Bot 账号在这里读出并保持到停止：账号的改动要重启才生效。审核与权限配置每次使用时再读。
        runtime = repository.runtime(self.settings)
        # 审核器按消息所属的账号与会话解析：只要有一个启用的 Bot 能找到可用的意图审核器即可启动，
        # 解析不到审核器的会话在收到消息时不放行。
        if not repository.has_ready_reviewer([account for account in runtime.accounts if account.enabled]):
            raise ValueError("请先完成意图审核配置：至少给一个启用的 Bot 指定可用的审核器（已填写 API Key 的模型接入和提示词）。")
        version, models = await opencode_client(self.settings).inspect()
        model = self.settings.opencode.default_model
        if model not in model_options(models):
            raise ExecutionModelUnavailable(f"OpenCode {version} 未提供所选执行模型：{model}")
        return runtime

    async def start(self, runtime: Runtime | None = None):
        """启动桥接；runtime 是 preflight() 刚验证过的启动配置，省略时在这里做同样的检查。"""
        if self.worker is not None:
            return
        if runtime is None:
            runtime = await self.preflight()
        self.worker_stop.clear()
        self.error = ""
        ready = asyncio.get_running_loop().create_future()
        self.worker = asyncio.create_task(self.run(runtime, ready))
        await asyncio.shield(ready)

    async def run(self, runtime, ready):
        try:
            with state_lock(runtime.home) as state:
                store = Store(state / "bridge.sqlite")
                try:
                    repository = Repository(store, self.vault(), root=runtime.root, app_home=self.home).attach()
                    store.register(runtime.accounts)
                    async with bridge_runtime(runtime, store, repository) as (bridge, channels):
                        self.channels = channels
                        self.bridge = bridge
                        ready.set_result(None)
                        await bridge.run(channels, self.worker_stop)
                finally:
                    store.close()
        except Exception as error:
            self.error = error_message(error)
            if not ready.done():
                ready.set_exception(error)
            else:
                log.error("桥接后台停止：%s", self.error)
        finally:
            self.channels = {}
            self.bridge = None
            self.worker = None

    async def stop(self):
        if self.worker is not None:
            self.worker_stop.set()
            await asyncio.shield(self.worker)

    async def resume(self, *, start_bridge=False):
        if not start_bridge and not self.resume_flag.is_file():
            return
        # OpenCode 冷启动时模型目录可能先于插件注册完成返回。只重查这个启动错误，每次重新做完整预检。
        for delay in (*MODEL_STARTUP_RETRY_DELAYS, None):
            async with self.lock:
                try:
                    await self.start()
                    return
                except ExecutionModelUnavailable as error:
                    self.error = error_message(error)
                except Exception as error:
                    self.error = error_message(error)
                    break
            if delay is None:
                break
            log.info("启动预检暂未找到执行模型，%s 秒后重新检查：%s", delay, self.error)
            await asyncio.sleep(delay)
        log.error("恢复桥接失败：%s", self.error)


def error_message(error):
    if isinstance(error, ValidationError):
        return "；".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                        for item in error.errors(include_input=False, include_context=False, include_url=False))
    if isinstance(error, FileNotFoundError):
        return "找不到配置或所需文件，请先保存配置并核对路径。"
    if isinstance(error, TimeoutError):
        return "连接检查超时。"
    if isinstance(error, (ValueError, OpenCodeError)):
        return str(error)
    if isinstance(error, (OSError, sqlite3.Error)):
        return f"本机配置、目录或状态库操作失败：{type(error).__name__}。"
    return f"后台操作失败：{type(error).__name__}。"


def application(manager, token, settings: Settings):
    config = settings.admin
    basic_credentials = None
    if config.password is not None:
        basic_credentials = f"{config.username}:{config.password.get_secret_value()}".encode()
    public_origin = str(config.public_origin).removesuffix("/") if config.public_origin else ""
    public_host = public_origin.removeprefix("https://")
    bearer = f"Bearer {token}".encode()

    def same_origin(request, expected_origin):
        """写请求以通过校验的 Host 确定源；命令行客户端可省略浏览器请求头。"""
        origins = request.headers.getall("Origin", [])
        if origins and origins != [expected_origin]:
            raise web.HTTPForbidden()
        site = request.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            raise web.HTTPForbidden()
        if request.method != "DELETE" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="写接口只接受 application/json 的 JSON 正文。")

    @web.middleware
    async def security(request, handler):
        try:
            port = request.transport.get_extra_info("sockname")[1]
            host = request.headers.get("Host", "").lower()
            if host == f"127.0.0.1:{port}":
                origin = f"http://{host}"
            elif public_host and host == public_host:
                origin = public_origin
            else:
                raise web.HTTPForbidden()
            if request.method in WRITE_METHODS:
                same_origin(request, origin)

            api_request = request.path.startswith("/api/")
            supplied = request.headers.get("Authorization", "")
            if basic_credentials is not None:
                if not matches_basic(supplied, basic_credentials):
                    raise web.HTTPUnauthorized(headers={"WWW-Authenticate": BASIC_CHALLENGE})
            elif api_request and not compare_digest(supplied.encode(errors="replace"), bearer):
                raise web.HTTPUnauthorized()

            response = await handler(request)
        except web.HTTPException as error:
            error.headers.update(SECURITY_HEADERS)
            error.headers["Content-Security-Policy"] = CSP
            raise
        response.headers.update(SECURITY_HEADERS)
        response.headers.setdefault("Content-Security-Policy", CSP)
        return response

    async def page(_):
        try:
            html = (ASSETS / "index.html").read_text(encoding="utf-8")
        except FileNotFoundError:
            raise web.HTTPServiceUnavailable(text="缺少管理页构建产物，请使用发布 ZIP 或运行 npm --prefix webui run build。") from None
        nonce = secrets.token_urlsafe(24)
        auth_mode = "basic" if basic_credentials is not None else "token"
        html = html.replace('name="bridge-auth" content="token"', f'name="bridge-auth" content="{auth_mode}"')
        html = html.replace("__BRIDGE_CSP_NONCE__", nonce)
        csp = f"{CSP}; style-src 'self' 'nonce-{nonce}'; style-src-attr 'unsafe-inline'"
        return web.Response(text=html, content_type="text/html", headers={"Content-Security-Policy": csp})

    def send(path: Path):
        if path.resolve() != path or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def asset(request):
        return send(ASSETS / "assets" / request.match_info["name"])

    async def logo(request):
        # The route matches the published sizes only, so the file name never comes from the client.
        return send(ASSETS / f"logo-{request.match_info['size']}.png")

    app = web.Application(middlewares=[security])
    register_views(app, manager, error_message)
    register_config(app, manager, error_message)
    # 桥接 worker 的启动与重启由 admin_lifecycle 提供：这两条路由只能注册一次，先注册的会遮住后面的。
    register_lifecycle(app, manager, error_message)
    # 页面路由与前端 router.ts 一一对应（配置页直接刷新地址栏也要能打开应用）；
    # 旧版顶级 /settings 已并入系统管理，不再提供。
    for route in ("/", "/bots", "/reviews", "/inbound", "/sessions", "/im-users", "/attachments",
                  "/system-settings", "/scheduled-tasks", "/task-queue", "/configuration-guide",
                  "/models", "/prompts", "/intent-review", "/resources", "/roles"):
        app.router.add_get(route, page)
    app.router.add_get(r"/assets/{name:[a-zA-Z0-9_-]+\.(?:js|css)}", asset)
    # aiohttp treats everything outside {} as literal text, so the suffix is a plain ".png".
    app.router.add_get("/logo-{size:(?:" + "|".join(map(str, LOGO_SIZES)) + ")}.png", logo)
    return app


async def serve(home: Path, *, start_bridge=False):
    stopping = shutdown_event()
    run_dir = private_directory(private_directory(home) / "run")
    with directory_lock(run_dir, "admin.lock"):
        manager = Manager(home)
        manager.initialize()  # 启动即建库、迁移并补上默认提示词，不等第一个请求
        token = secrets.token_urlsafe(32)
        runner = web.AppRunner(application(manager, token, manager.settings), access_log=None)
        await runner.setup()
        endpoint = run_dir / "admin.json"
        try:
            await web.TCPSite(runner, "127.0.0.1", manager.settings.admin.port).start()
            port = runner.addresses[0][1]
            if manager.settings.admin.password is not None:
                info = {"port": port, "auth": "basic"}
            else:
                info = {"port": port, "token": token}
            atomic_write(endpoint, lambda handle: json.dump(info, handle))
            async with asyncio.TaskGroup() as tasks:
                resume = tasks.create_task(manager.resume(start_bridge=start_bridge))
                await stopping.wait()
                resume.cancel()
        finally:
            try:
                await runner.cleanup()
            finally:
                await manager.stop()
                endpoint.unlink(missing_ok=True)
                manager.close()


def main(home, *, start_bridge=False):
    os.umask(0o077)
    logs = private_directory(private_directory(home) / "logs")
    handler = RotatingFileHandler(logs / "bridge.log", maxBytes=2 * 1024 * 1024,
                                  backupCount=2, encoding="utf-8", delay=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[handler])
    asyncio.run(serve(home, start_bridge=start_bridge))
