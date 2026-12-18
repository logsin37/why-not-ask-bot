"""Local, browser-based configuration and supervision of the bridge."""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from hmac import compare_digest
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web
from pydantic import ValidationError
from ruamel.yaml import YAML

from .admin_auth import BASIC_CHALLENGE, matches_basic
from .autostart import configure_login
from .config import MODEL, AdminConfig, Config, load_config, read_yaml
from .domain import InboundMessage
from .main import bridge_runtime, classifier_client, opencode_client, shutdown_event, state_directory, state_lock
from .opencode import OpenCodeError
from .platform_paths import directory_lock, private_directory
from .review import Reviewer
from .store import Store
from .wecom import WeCom


log = logging.getLogger(__name__)
ASSETS = Path(__file__).with_name("web")
SETTINGS_FIELDS = {"classifier": ("base_url", "model", "api_key"),
                   "opencode": ("cli", "default_model")}
SECURITY_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                    "X-Content-Type-Options": "nosniff"}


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
    def __init__(self, home: Path, stopping: asyncio.Event):
        self.home = home
        self.path = private_directory(home / "config") / "accounts.yaml"
        self.resume_flag = self.path.with_name("bridge-enabled")
        self.stopping = stopping
        self.lock = asyncio.Lock()
        self.worker: asyncio.Task | None = None
        self.worker_stop = asyncio.Event()
        self.channels = {}
        self.error = ""

    def raw(self):
        if self.path.exists():
            raw = read_yaml(self.path)
            if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
                raise ValueError("配置文件需要包含 accounts 列表。")
            return raw
        return {"accounts": [], "opencode": {"cli": default_cli()}}

    def validate_config(self, raw):
        return Config.model_validate(raw, context={"home": self.home})

    def settings(self):
        config = self.validate_config(self.raw())
        return {
            "classifier": {"base_url": config.classifier.base_url, "model": config.classifier.model,
                           "has_key": bool(config.classifier.api_key or os.environ.get(config.classifier.key_env))},
            "opencode": config.opencode.model_dump(exclude={"timeout", "complex_model"}),
            "accounts": [{"id": account.id, "bot_id": account.bot_id, "enabled": account.enabled,
                          "has_secret": bool(account.secret or account.secret_env)} for account in config.accounts],
        }

    def save(self, changes):
        raw = self.raw()
        self.validate_config(raw)
        for group, fields in SETTINGS_FIELDS.items():
            if group in changes:
                section = raw.setdefault(group, {})
                for key in fields:
                    if key in changes[group] and (key != "api_key" or changes[group][key]):
                        section[key] = changes[group][key]
        if "account" in changes:
            update = changes["account"]
            existing = next((account for account in raw["accounts"] if account["id"] == update["id"]), None)
            if existing is None:
                existing = {"id": update["id"], "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"}}
                raw["accounts"].append(existing)
            if existing.get("bot_id", update["bot_id"]) != update["bot_id"]:
                raise ValueError("更换 BotID 时请停用旧账号，再用新账号 ID 添加。")
            existing.update({key: update[key] for key in ("bot_id", "enabled")})
            if update.get("secret"):
                existing["secret"] = update["secret"]
        self.validate_config(raw)
        atomic_write(self.path, lambda handle: YAML().dump(raw, handle))

    async def start(self, *, remember=False):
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
        if remember:
            try:
                atomic_write(self.resume_flag, lambda handle: handle.write("enabled\n"))
            except OSError:
                await self.stop()
                raise

    async def run(self, config, key, bot_secrets, ready):
        try:
            with state_lock(config.home) as state:
                store = Store(state / "bridge.sqlite")
                try:
                    store.register(config.accounts)
                    async with bridge_runtime(config, store, key, bot_secrets) as (bridge, channels):
                        self.channels = channels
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
            self.worker = None

    async def stop(self, *, remember=False):
        if remember:
            self.resume_flag.unlink(missing_ok=True)
        if self.worker is not None:
            self.worker_stop.set()
            await asyncio.shield(self.worker)

    async def resume(self):
        async with self.lock:
            try:
                if self.resume_flag.is_file():
                    await self.start()
            except Exception as error:
                self.error = error_message(error)
                log.error("恢复桥接失败：%s", self.error)

    async def check_classifier(self, config):
        key = config.classifier.read_api_key()
        message = InboundMessage("probe", "probe", "single", "probe", "probe", "请用一句话介绍你自己。")
        with closing(Store(state_directory(config.home) / "bridge.sqlite")) as store:
            async with classifier_client(config, key) as client:
                result = await Reviewer(client, config.classifier, store).review(message, None, inbox_seq=None)
        if result is None:
            raise ValueError("审核接口未返回有效结论，请核对地址、凭据、模型和提示词。")
        if result.verdict == "block":
            raise ValueError("审核接口已连接，但拦截了测试问答，请检查审核提示词。")

    async def check_wecom(self, config, account_id):
        account = next((item for item in config.accounts if item.id == account_id), None)
        if account is None:
            raise ValueError("请先保存并选择要测试的账号。")
        if self.worker is not None:
            if account_id in self.channels and self.channels[account_id].connected:
                return
            raise ValueError("后台正在运行，请查看连接状态或先停止后台，再单独测试企微。")
        with state_lock(config.home):
            channel = WeCom(account, account.read_bot_secret(), lambda _: None)
            if not await channel.check_connection():
                raise ValueError("企微认证未通过，请检查 BotID、Secret、长连接模式和网络。")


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


def login_command(home):
    script = Path(sys.argv[0]).resolve()
    python = Path(sys.executable)
    if os.name == "nt":
        python = python.with_name("pythonw.exe")
    return [str(python), str(script), "--serve", "--home", str(home)]


def application(manager, token, command, config: AdminConfig):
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
            if host == f"127.0.0.1:{port}":
                origin = f"http://{host}"
            elif public_host and host == public_host:
                origin = public_origin
            else:
                raise web.HTTPForbidden()

            api_request = request.path.startswith("/api/")
            supplied = request.headers.get("Authorization", "")
            if basic_credentials is not None:
                if not matches_basic(supplied, basic_credentials):
                    raise web.HTTPUnauthorized(headers={"WWW-Authenticate": BASIC_CHALLENGE})
            elif api_request and not compare_digest(supplied.encode(errors="replace"), bearer):
                raise web.HTTPUnauthorized()

            if api_request and request.method == "POST":
                if request.headers.get("Origin") != origin:
                    raise web.HTTPForbidden()
                if basic_credentials is not None and request.content_type != "application/json":
                    raise web.HTTPUnsupportedMediaType()
            response = await handler(request)
        except web.HTTPException as error:
            error.headers.update(SECURITY_HEADERS)
            raise
        response.headers.update(SECURITY_HEADERS)
        return response

    async def status(_):
        return web.json_response({"running": manager.worker is not None, "busy": manager.lock.locked(),
                                  "error": manager.error, "connected": {name: channel.connected for name, channel in manager.channels.items()}})

    async def settings(_):
        try:
            return web.json_response({**manager.settings(), "login": configure_login(command), "config_file": str(manager.path)})
        except Exception as error:
            return web.json_response({"error": error_message(error)}, status=400)

    async def action(request):
        if manager.lock.locked():
            return web.json_response({"error": "有正在进行的操作，请稍后再试。"}, status=409)
        async with manager.lock:
            try:
                result = await do_action(manager, command, request.match_info["action"], await request.json())
                return web.json_response(result or {})
            except (KeyError, TypeError, AttributeError):
                return web.json_response({"error": "请求字段无效。"}, status=400)
            except web.HTTPException:
                raise
            except Exception as error:
                return web.json_response({"error": error_message(error)}, status=400)

    app = web.Application(middlewares=[security], client_max_size=64 * 1024)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/settings", settings)
    app.router.add_post("/api/{action}", action)
    async def static(request):
        asset = request.match_info.get("asset")
        if asset:
            return web.FileResponse(ASSETS / asset)
        page = (ASSETS / "index.html").read_text(encoding="utf-8")
        auth_mode = "basic" if basic_credentials is not None else "token"
        page = page.replace('name="bridge-auth" content="token"', f'name="bridge-auth" content="{auth_mode}"')
        return web.Response(text=page, content_type="text/html")

    app.router.add_get("/", static)
    app.router.add_get(r"/{asset:app\.js|style\.css}", static)
    return app


async def do_action(manager, command, verb, data):
    if verb == "save":
        if manager.worker is not None:
            raise ValueError("请先停止桥接，再修改配置。")
        manager.save(data)
        manager.error = ""
    elif verb == "start":
        await manager.start(remember=True)
    elif verb == "stop":
        await manager.stop(remember=True)
    elif verb == "exit":
        manager.stopping.set()
    elif verb == "login":
        if type(data.get("enabled")) is not bool:
            raise ValueError("自启设置必须为布尔值。")
        return {"login": configure_login(command, data["enabled"])}
    elif verb in {"opencode", "classifier", "wecom"}:
        config = manager.validate_config(manager.raw())
        if verb == "opencode":
            config.opencode.cli = data.get("cli") or config.opencode.cli
            if not isinstance(config.opencode.cli, str):
                raise ValueError("OpenCode 命令必须是文件路径。")
            version, models = await opencode_client(config).inspect()
            return {"version": version, "models": model_options(models)}
        if verb == "classifier":
            await manager.check_classifier(config)
        else:
            await manager.check_wecom(config, data["account_id"])
    else:
        raise ValueError("未知操作。")


async def serve(home: Path):
    stopping = shutdown_event()
    run_dir = private_directory(private_directory(home) / "run")
    with directory_lock(run_dir, "admin.lock"):
        manager = Manager(home, stopping)
        raw = read_yaml(manager.path) if manager.path.exists() else {}
        if not isinstance(raw, dict):
            raise ValueError("配置文件的顶层必须是映射。")
        try:
            config = AdminConfig.model_validate(raw.get("admin", {}))
        except ValidationError as error:
            raise ValueError(f"管理端配置无效：{error_message(error)}") from None
        token = secrets.token_urlsafe(32)
        runner = web.AppRunner(application(manager, token, login_command(home), config), access_log=None)
        await runner.setup()
        endpoint = run_dir / "admin.json"
        try:
            await web.TCPSite(runner, "127.0.0.1", config.port).start()
            port = runner.addresses[0][1]
            info = {"port": port, "auth": "basic"} if config.password is not None else {"port": port, "token": token}
            atomic_write(endpoint, lambda handle: json.dump(info, handle))
            async with asyncio.TaskGroup() as tasks:
                resume = tasks.create_task(manager.resume())
                await stopping.wait()
                resume.cancel()
        finally:
            try:
                await runner.cleanup()
            finally:
                await manager.stop()
                endpoint.unlink(missing_ok=True)


def main(home):
    os.umask(0o077)
    logs = private_directory(private_directory(home) / "logs")
    handler = RotatingFileHandler(logs / "bridge.log", maxBytes=2 * 1024 * 1024,
                                  backupCount=2, encoding="utf-8", delay=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[handler])
    asyncio.run(serve(home))
