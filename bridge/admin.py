"""Serve the read-only management UI and supervise the bridge worker."""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
from hmac import compare_digest
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web
from pydantic import ValidationError

from .admin_auth import BASIC_CHALLENGE, matches_basic
from .admin_views import register_views
from .config import MODEL, AdminConfig, Config, load_config, read_yaml
from .main import bridge_runtime, opencode_client, shutdown_event, state_lock
from .opencode import OpenCodeError
from .platform_paths import directory_lock, private_directory
from .store import Store


log = logging.getLogger(__name__)
ASSETS = Path(__file__).with_name("web") / "dist"
# Logo files published by the frontend as webui/public/logo-<size>.png; only these are served.
LOGO_SIZES = (16, 32, 48, 64, 128, 180, 192, 256, 512)
SECURITY_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff"}
CSP = ("default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def default_cli() -> str:
    executable = "opencode.exe" if os.name == "nt" else "opencode"
    candidates = (shutil.which(executable), Path.home() / ".opencode" / "bin" / executable,
                  Path("/opt/homebrew/bin/opencode"), Path("/usr/local/bin/opencode"))
    return next((str(path) for path in candidates if path and Path(path).is_file()), executable)


def atomic_write(path: Path, write):
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            write(handle)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def credentials(config):
    enabled = [account for account in config.accounts if account.enabled]
    if not enabled:
        raise ValueError("请先配置并启用至少一个企微机器人。")
    return config.classifier.read_api_key(), {account.id: account.read_bot_secret() for account in enabled}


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


class Manager:
    def __init__(self, home: Path):
        self.home = home
        self.path = private_directory(home / "config") / "accounts.yaml"
        self.resume_flag = self.path.with_name("bridge-enabled")
        self.lock = asyncio.Lock()
        self.worker: asyncio.Task | None = None
        self.worker_stop = asyncio.Event()
        self.channels = {}
        self.error = ""
        # 运行中的 Bridge 引用，只供管理台读取执行槽等运行态；随 worker 退出在 run() 的 finally 里清理。
        self.bridge = None

    def raw(self):
        if self.path.exists():
            raw = read_yaml(self.path)
            if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
                raise ValueError("配置文件需要包含 accounts 列表。")
            return raw
        return {"accounts": [], "opencode": {"cli": default_cli()}}

    def validate_config(self, raw):
        return Config.model_validate(raw, context={"home": self.home})

    def status(self):
        return {"running": self.worker is not None, "busy": self.lock.locked(), "error": self.error,
                "connected": {name: channel.connected for name, channel in self.channels.items()}}

    async def start(self):
        if self.worker is not None:
            return
        config = load_config(self.path, home=self.home)
        key, bot_secrets = credentials(config)
        version, models = await opencode_client(config).inspect()
        options = model_options(models)
        model = config.opencode.default_model
        if model not in options:
            raise ValueError(f"OpenCode {version} 未提供所选执行模型：{model}")
        self.worker_stop.clear()
        self.error = ""
        ready = asyncio.get_running_loop().create_future()
        self.worker = asyncio.create_task(self.run(config, key, bot_secrets, ready))
        await asyncio.shield(ready)

    async def run(self, config, key, bot_secrets, ready):
        try:
            with state_lock(config.home) as state:
                store = Store(state / "bridge.sqlite")
                try:
                    store.register(config.accounts)
                    async with bridge_runtime(config, store, key, bot_secrets) as (bridge, channels):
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
        async with self.lock:
            try:
                if start_bridge or self.resume_flag.is_file():
                    await self.start()
            except Exception as error:
                self.error = error_message(error)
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


def application(manager, token, config: AdminConfig):
    basic_credentials = None
    if config.password is not None:
        basic_credentials = f"{config.username}:{config.password.get_secret_value()}".encode()
    public_origin = str(config.public_origin).removesuffix("/") if config.public_origin else ""
    public_host = public_origin.removeprefix("https://")
    bearer = f"Bearer {token}".encode()

    @web.middleware
    async def security(request, handler):
        try:
            port = request.transport.get_extra_info("sockname")[1]
            host = request.headers.get("Host", "").lower()
            if host != f"127.0.0.1:{port}" and not (public_host and host == public_host):
                raise web.HTTPForbidden()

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
    # 页面路由与前端 router.ts 一一对应；旧版顶级 /settings 已并入系统管理，不再提供。
    for route in ("/", "/bots", "/reviewers", "/reviews", "/inbound", "/sessions", "/im-users", "/attachments",
                  "/system-settings", "/scheduled-tasks", "/task-queue"):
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
        raw = read_yaml(manager.path) if manager.path.exists() else {}
        if not isinstance(raw, dict):
            raise ValueError("配置文件的顶层必须是映射。")
        try:
            config = AdminConfig.model_validate(raw.get("admin", {}))
        except ValidationError as error:
            raise ValueError(f"管理端配置无效：{error_message(error)}") from None
        token = secrets.token_urlsafe(32)
        runner = web.AppRunner(application(manager, token, config), access_log=None)
        await runner.setup()
        endpoint = run_dir / "admin.json"
        try:
            await web.TCPSite(runner, "127.0.0.1", config.port).start()
            port = runner.addresses[0][1]
            info = {"port": port, "auth": "basic"} if config.password is not None else {"port": port, "token": token}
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


def main(home, *, start_bridge=False):
    os.umask(0o077)
    logs = private_directory(private_directory(home) / "logs")
    handler = RotatingFileHandler(logs / "bridge.log", maxBytes=2 * 1024 * 1024,
                                  backupCount=2, encoding="utf-8", delay=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[handler])
    asyncio.run(serve(home, start_bridge=start_bridge))
