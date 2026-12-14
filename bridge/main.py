import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import httpx
from pydantic import ValidationError

from .config import load_config
from .domain import TARGET_INTENTS, Account, Grant, InboundMessage, RoleBinding
from .opencode import OpenCode
from .policy import Classifier
from .service import Bridge
from .store import Store
from .wecom import WeCom

log = logging.getLogger(__name__)


def state_directory(root: Path) -> Path:
    state = root / "state"
    if state.resolve() != state:
        raise ValueError("状态目录不得使用符号链接")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise ValueError(f"状态目录必须由当前用户所有且不可被其他用户访问：{state}")
    return state


@contextmanager
def state_lock(root):
    state = state_directory(root)
    with (state / "bridge.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("已有桥接进程使用该状态目录") from error
        yield state


def manage_access(config, args) -> None:
    change = args.access_set or args.access_clear
    account_id = change[0] if change else args.access_list
    account = next((item for item in config.accounts if item.id == account_id), None)
    if account is None:
        raise ValueError(f"配置中没有账号 {account_id}")

    if change and change[1] not in {"direct", "user", "group"}:
        raise ValueError("会话类型必须是 direct（私聊）或 group（群聊）")
    scope = "user" if change and change[1] == "direct" else change[1] if change else None
    if args.access_set:
        grant = access_assignment(account, change[3])

    store = Store(state_directory(config.root) / "bridge.sqlite")
    try:
        store.register([account], recover=False)
        if args.access_list:
            rows = store.list_access_overrides(account_id)
            entries = []
            for row in rows:
                data = json.loads(row["grant_json"])
                scope_name = row["scope"]
                if account.access is not None and scope_name == "user":
                    scope_name = "direct"
                entry = {"scope": scope_name, "id": row["external_id"]}
                entry.update(data if "role" in data else {"permissions": data})
                entries.append(entry)
            print(json.dumps(entries, ensure_ascii=False, indent=2))
        elif args.access_set:
            store.set_access_override(account_id, scope, change[2], grant)
            print("已保存权限例外。")
        elif store.clear_access_override(account_id, scope, change[2]):
            print("已移除权限例外，将按 YAML 中的规则处理。")
        else:
            print("没有找到对应的数据库权限例外。")
    finally:
        store.close()


def access_assignment(account: Account, profile: str) -> Grant | RoleBinding:
    if account.access is not None:
        if profile == "deny":
            return RoleBinding(role=None)
        role = profile.removeprefix("role:")
        if role not in account.access.roles:
            raise ValueError("请填写 access.roles 中已有的角色名，或 deny")
        return RoleBinding(role=role)
    if profile in {"answer", "deny"}:
        return Grant(answer=profile == "answer")
    if profile.startswith("role:") and profile[5:] in account.roles:
        return account.roles[profile[5:]]
    try:
        grant = Grant.model_validate_json(profile)
    except ValidationError:
        raise ValueError("旧版权限请填写 answer、deny、role:角色名或权限 JSON") from None
    for intent in TARGET_INTENTS:
        for target in getattr(grant, intent):
            if not account.allows_target(intent, target):
                raise ValueError(f"账号 YAML 未定义或未开放目标：{intent}={target}")
    return grant


def shutdown_event() -> asyncio.Event:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)
    return stopping


async def discover(account: Account, secret: str):
    stopping = shutdown_event()

    def report(message: InboundMessage):
        if message.text.strip() != "识别ID":
            return
        userid = json.dumps(message.sender_id)
        if message.chat_type == "group":
            chatid = json.dumps(message.chat_id)
            print(f"群聊：userid={userid}  chatid={chatid}", flush=True)
        else:
            print(f"单聊：userid={userid}", flush=True)

    channel = WeCom(account.model_copy(update={"enabled": True}), secret, report)
    print(f"识别账号 {account.id}。连接认证后，请单聊发送「识别ID」，或在群里 @机器人 发送「识别ID」。Ctrl+C 退出。", flush=True)
    async with asyncio.TaskGroup() as workers:
        connection = workers.create_task(channel.run())
        await stopping.wait()
        connection.cancel()


async def run(config, store, key, secrets):
    stopping = shutdown_event()
    async with httpx.AsyncClient(base_url=config.classifier.base_url.rstrip("/") + "/",
                                 headers={"Authorization": f"Bearer {key}"},
                                 timeout=config.classifier.timeout, follow_redirects=False,
                                 trust_env=False) as client:
        classifier = Classifier(client, config.classifier.model, timeout=config.classifier.timeout, store=store)
        secret_names = {account.secret_env_name for account in config.accounts if account.secret_env_name}
        secret_names.add(config.classifier.key_env)
        cli_env = {name: value for name, value in os.environ.items() if name not in secret_names}
        opencode = OpenCode(cli=config.opencode.cli, timeout=config.opencode.timeout, cli_env=cli_env)
        bridge = Bridge(config, store, classifier, opencode)
        channels = {account.id: WeCom(account, secrets[account.id], bridge.receive)
                    for account in bridge.accounts.values()}
        await bridge.run(channels, stopping)


def main():
    parser = argparse.ArgumentParser(description="企微多账号 OpenCode 桥接")
    parser.add_argument("--config", type=Path, help="配置文件，默认使用 ~/why-not-ask-bot/config/accounts.yaml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-config", action="store_true", help="仅校验配置，不要求环境变量或建立连接")
    mode.add_argument("--discover", metavar="ACCOUNT_ID", help="连接指定企微 Bot，只显示测试消息的用户和群 ID")
    mode.add_argument("--access-list", metavar="ACCOUNT", help="查看账号在 SQLite 中的权限例外")
    mode.add_argument("--access-set", nargs=4, metavar=("ACCOUNT", "SCOPE", "ID", "ROLE"),
                      help="给 direct（私聊）或 group（群聊）绑定角色，或用 deny 禁用")
    mode.add_argument("--access-clear", nargs=3, metavar=("ACCOUNT", "SCOPE", "ID"), help="移除指定权限例外")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.umask(0o077)
    try:
        default = Path.home() / "why-not-ask-bot/config/accounts.yaml"
        legacy = Path.home() / "wnab-data/config/accounts.toml"
        path = args.config or (legacy if not default.exists() and legacy.exists() else default)
        manage = args.access_list is not None or args.access_set is not None or args.access_clear is not None
        config = load_config(path.expanduser(), connection_only=manage or args.discover is not None)
        if manage:
            manage_access(config, args)
            return 0
        enabled = [account for account in config.accounts if account.enabled]
        if args.check_config:
            print(f"配置有效：共 {len(config.accounts)} 个账号，启用 {len(enabled)} 个。")
            return 0
        if args.discover:
            account = next((account for account in config.accounts if account.id == args.discover), None)
            if account is None:
                raise ValueError("--discover 需要填写 accounts 中的 id，例如 wecom-a")
            secret = account.read_bot_secret()
            with state_lock(config.root):
                asyncio.run(discover(account, secret))
            return 0
        if not enabled:
            raise ValueError("没有启用的账号；请检查配置")
        key = config.classifier.read_api_key()
        secrets = {account.id: account.read_bot_secret() for account in enabled}
        with state_lock(config.root) as state:
            store = Store(state / "bridge.sqlite")
            try:
                store.register(config.accounts)
                asyncio.run(run(config, store, key, secrets))
            finally:
                store.close()
    except ValidationError as error:
        for item in error.errors(include_input=False, include_context=False, include_url=False):
            log.error("配置错误 %s: %s", ".".join(map(str, item["loc"])), item["msg"])
        return 2
    except (ValueError, OSError, sqlite3.Error) as error:
        log.error("启动失败: %s", error)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
