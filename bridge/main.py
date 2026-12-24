import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sqlite3
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path

from .admin_sessions import SessionStore
from .crypto import Vault, generate_key
from .domain import InboundMessage
from .opencode import OpenCode
from .platform_paths import (HOME_ENV, LEGACY_HOME_ENV, directory_lock, private_directory, resolve_home)
from .repository import Repository
from .review import Reviewer
from .service import Bridge
from .settings import Runtime, Settings, load_settings
from .store import Store
from .wecom import WeCom

log = logging.getLogger(__name__)


def state_directory(root: Path) -> Path:
    return private_directory(private_directory(root) / "state")


@contextmanager
def state_lock(root):
    state = state_directory(root)
    with ExitStack() as stack:
        try:
            stack.enter_context(directory_lock(state))
        except BlockingIOError as error:
            raise ValueError("已有桥接进程使用该状态目录") from error
        yield state


def open_repository(settings: Settings) -> Repository:
    """状态库里的配置仓储：首次打开时建表、迁移并补上默认提示词。"""
    vault = Vault(settings.encryption_key.get_secret_value())
    return Repository.open(state_directory(settings.home) / "bridge.sqlite", vault, root=settings.root,
                           app_home=settings.home)


def issue_admin_token(settings: Settings) -> str:
    """wnab --get-token：凭当前系统用户对应用目录的访问权直接签发管理台令牌，不经登录接口，也不用管理密码。

    应用目录和状态目录必须只有当前用户能访问，这就是授权的依据；状态库尚未创建时在这里建好会话表。
    令牌与网页登录的令牌同一套校验，24 小时后到期，可由 /api/auth/logout 撤销。
    """
    private_directory(settings.home)
    store = SessionStore(state_directory(settings.home) / "bridge.sqlite")
    store.prepare()
    token, _ = store.issue(username=settings.admin.username, source="cli", user_agent="wnab --get-token",
                           peer="local", hostname=socket.gethostname())
    return token


def manage_access(settings: Settings, args) -> None:
    """会话授权命令：查看、指定或清除某个会话的角色覆盖；清除后回落到账号默认角色。

    按账号、会话类型和平台会话 ID 定位：会话还没有出现过时也可以先指定，这时只在状态库里登记会话行，
    不建 OpenCode 会话。角色按有效角色处理，没有“deny”这类保留字。
    """
    repository = open_repository(settings)
    try:
        if args.access_list:
            print(json.dumps(repository.account_session_roles(args.access_list), ensure_ascii=False, indent=2))
            return
        change = args.access_set or args.access_clear
        account_id, kind, external_id = change[:3]
        if kind not in {"direct", "group"}:
            raise ValueError("会话类型必须是 direct（私聊）或 group（群聊）")
        chat_type = "single" if kind == "direct" else "group"
        if args.access_set:
            result = repository.set_chat_role(account_id, chat_type, external_id, change[3])
            print(f"已保存：会话 {result['sessionId']} 使用角色 {result['roleCode']}。")
        else:
            repository.set_chat_role(account_id, chat_type, external_id, None)
            print("已清除会话的角色覆盖，回落到账号默认角色。")
    finally:
        repository.close()


def check_config(repository: Repository) -> None:
    accounts = repository.runtime_accounts()  # 解密各启用账号的 Secret：密钥不符时这里就会报错。
    enabled = [account for account in accounts if account.enabled]
    print(f"配置有效：共 {len(accounts)} 个账号，启用 {len(enabled)} 个。")
    if not repository.has_ready_reviewer(enabled):
        print("意图审核尚未就绪：启用中的 Bot 都还没有可用的审核器，启动后请先在管理台完成配置。")


def prepare(repository: Repository, settings: Settings) -> Runtime:
    """启动桥接前的两项检查：至少一个启用的 Bot，以及其中至少一个 Bot 的消息能交给可用的意图审核器。"""
    runtime = repository.runtime(settings)
    if not repository.has_ready_reviewer([account for account in runtime.accounts if account.enabled]):
        raise ValueError("请先完成意图审核配置：至少给一个启用的 Bot 指定可用的审核器（已填写 API Key 的模型接入和提示词）。")
    return runtime


def shutdown_event() -> asyncio.Event:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        if os.name == "nt":
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stopping.set))
        else:
            loop.add_signal_handler(sig, stopping.set)
    return stopping


async def discover(account, secret: str):
    stopping = shutdown_event()

    def report(message: InboundMessage):
        if message.has_images or message.text.strip() != "识别ID":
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


def opencode_client(settings: Settings) -> OpenCode:
    # 桥接自己的凭据都在状态库里、不在环境变量中：OpenCode CLI 子进程直接继承当前环境。
    return OpenCode(cli=settings.opencode.cli, timeout=settings.opencode.timeout)


@asynccontextmanager
async def bridge_runtime(runtime: Runtime, store: Store, repository: Repository):
    # 审核器、模型接入、提示词与超时在每次审核开始时按这条消息所属的会话从状态库读快照（见 Reviewer）；
    # 管理密码和各 Bot 的 Secret 列入审核记录的脱敏清单。
    password = runtime.settings.admin.password.get_secret_value()
    reviewer = Reviewer(store=store, message_loader=repository.review_snapshot,
                        credentials=(password, *runtime.secrets.values()))
    bridge = Bridge(runtime, store, reviewer, opencode_client(runtime.settings))
    channels = {account.id: WeCom(account, runtime.secrets[account.id], bridge.receive)
                for account in bridge.accounts.values()}
    yield bridge, channels


async def run(runtime: Runtime, store: Store, repository: Repository):
    stopping = shutdown_event()
    async with bridge_runtime(runtime, store, repository) as (bridge, channels):
        await bridge.run(channels, stopping)


def main():
    parser = argparse.ArgumentParser(description="何不问智械 Why Not Ask Bot：企微多账号 OpenCode 桥接")
    parser.add_argument("--home", help=f"应用目录，优先于 {HOME_ENV}（旧变量 {LEGACY_HOME_ENV} 仍可识别），默认 ~/.wnab")
    parser.add_argument("--config", type=Path, help="启动配置文件，默认使用应用目录下的 config/settings.yaml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-config", action="store_true", help="仅校验启动配置与状态库里的配置，不建立连接")
    mode.add_argument("--discover", metavar="ACCOUNT", help="连接指定企微 Bot，只显示测试消息的用户和群 ID")
    mode.add_argument("--access-list", metavar="ACCOUNT", help="查看账号下已指定角色覆盖的会话")
    mode.add_argument("--access-set", nargs=4, metavar=("ACCOUNT", "SCOPE", "ID", "ROLE"),
                      help="给 direct（私聊）或 group（群聊）会话指定角色；会话尚未出现时也可以先指定")
    mode.add_argument("--access-clear", nargs=3, metavar=("ACCOUNT", "SCOPE", "ID"), help="清除会话的角色覆盖")
    mode.add_argument("--generate-key", action="store_true", help="生成一把新的 encryption_key 并退出")
    mode.add_argument("--get-token", action="store_true",
                      help="签发一个管理台访问令牌并输出到标准输出，24 小时内有效；供有权访问应用目录的本机自动化使用")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.umask(0o077)
    try:
        if args.generate_key:
            print(generate_key())
            return 0
        home = resolve_home(args.home)
        path = args.config or home / "config" / "settings.yaml"
        manage = args.access_list is not None or args.access_set is not None or args.access_clear is not None
        # load_settings 的校验错误只含字段与说明，不回显输入值（里面有管理密码和加密密钥）。
        settings = load_settings(path.expanduser(), home=home)
        if manage:
            manage_access(settings, args)
            return 0
        if args.get_token:
            print(issue_admin_token(settings))  # 标准输出只有这一行令牌；出错时的说明都走标准错误。
            return 0
        if args.check_config:
            repository = open_repository(settings)
            try:
                check_config(repository)
            finally:
                repository.close()
            return 0
        if args.discover:
            repository = open_repository(settings)
            try:
                accounts = repository.runtime_accounts()
            finally:
                repository.close()
            account = next((item for item in accounts if item.id == args.discover), None)
            if account is None:
                raise ValueError("--discover 需要填写已配置的账号 code")
            with state_lock(settings.home):
                asyncio.run(discover(account, account.read_bot_secret()))
            return 0
        with state_lock(settings.home) as state:
            store = Store(state / "bridge.sqlite")
            try:
                # 桥接进程自己的状态库连接：挂上配置仓储后，权限与审核配置每次使用都从这里即时读取。
                repository = Repository(store, Vault(settings.encryption_key.get_secret_value()),
                                        root=settings.root, app_home=settings.home).attach()
                runtime = prepare(repository, settings)
                # 与管理台启动一致：恢复上次运行遗留的状态，并按当前权限重算排队任务的路径预约。
                store.register(runtime.accounts)
                asyncio.run(run(runtime, store, repository))
            finally:
                store.close()
    except (ValueError, OSError, sqlite3.Error) as error:
        log.error("启动失败: %s", error)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
