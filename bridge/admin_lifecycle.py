"""桥接生命周期 API：首次配置完成后的启动，以及 Bot 连接信息修改后的重启。

两个接口都挂在既有的 security 中间件之内：本机同源、管理台认证、JSON 正文。它们与 Manager.resume 共用
manager.lock 串行执行，成功时返回 manager.status()。

重启的顺序是先验证、再停旧、后启动：Manager.preflight 读当前保存的 Bot 账号、意图审核和执行模型，
任何一项不满足时正在运行的桥接保持不动。旧桥接还有任务在执行或结果在投递时拒绝重启（409）。
启动成功后写下 config/bridge-enabled，管理服务下次启动时 resume() 据此恢复桥接。
"""

import asyncio
import logging

from aiohttp import web

from .opencode import OpenCodeError
from .store import ACTIVE_TASKS

log = logging.getLogger(__name__)
# 停桥接时正在进行的投递：下次启动的 Store.register 会把它们记为“未确认”并且不再重发。
SENDING = "status IN ('sending','stop_retry')"
TRANSFERRING = "status IN ('uploading','sending')"


class Busy(Exception):
    """旧桥接还有没收尾的工作，现在不能重启。"""


class Exited(Exception):
    """桥接在启动后立刻退出，没有在运行；参数是 Manager 记下的原因。"""


def unfinished(db) -> str | None:
    """旧桥接尚未收尾的工作：返回给操作者的说明，没有则返回 None。

    以状态库为准：uncertain 的任务此刻可能没有 worker 在跑，但执行结果还没有确认，同样算没结束。
    """
    if db.execute(f"SELECT 1 FROM tasks WHERE {ACTIVE_TASKS} LIMIT 1").fetchone():
        return "仍有任务在执行、取消中或等待确认执行状态，结束后才能重启。"
    if db.execute(f"SELECT 1 FROM outbox WHERE {SENDING} LIMIT 1").fetchone():
        return "仍有结果通知正在发送，送达并记下结果后才能重启。"
    if db.execute(f"SELECT 1 FROM attachments WHERE {TRANSFERRING} LIMIT 1").fetchone():
        return "仍有附件正在投递，投递结束后才能重启。"
    return None


def register_lifecycle(app, manager, error_message) -> None:
    async def remember():
        """记下“保持运行”：管理服务下次启动时 resume() 据此恢复桥接。resume 只看标记在不在，不读内容。"""
        try:
            manager.resume_flag.write_text("enabled\n", encoding="ascii")
        except OSError:
            # 标记写不进去，就不留下一个下次不会恢复的运行态：停掉刚启动的桥接，错误照常返回。
            await manager.stop()
            raise

    async def restart():
        """重启前的准备，返回预检得到的启动配置；旧桥接在这里停下。"""
        if manager.worker is None:
            return None  # 没有在运行的桥接：重启等同启动，由 start() 自己预检。
        if reason := unfinished(manager.repository().db):
            raise Busy(reason)
        runtime = await manager.preflight()
        # 预检要等 OpenCode 应答，这期间可能有新任务开始或结果开始投递：停之前再查一次。
        if manager.worker is not None and (reason := unfinished(manager.repository().db)):
            raise Busy(reason)
        await manager.stop()
        return runtime

    async def start():
        return None  # start() 不带启动配置时自己做预检。

    def route(path, action):
        async def lifecycle():
            async with manager.lock:
                runtime = await action()
                running = manager.worker is not None
                await manager.start(runtime)
                if manager.worker is None:
                    # 桥接在启动后立刻退出，start() 这时正常返回：如实报失败，不把没跑起来的启动当成成功。
                    raise Exited(manager.error or "桥接启动后立即退出。")
                if not running:  # 这次请求确实启动了桥接才记运行偏好；本来就在运行的空操作不动它。
                    await remember()
            return manager.status()  # 操作已经做完：这时读到的 busy 是 false

        async def respond(_):
            work = asyncio.ensure_future(lifecycle())
            # 请求被取消时启停照常做完，桥接不会停在“旧桥接已停、新的没启”的状态；没人来取结果时也不留下未读取的异常。
            work.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            try:
                return web.json_response(await asyncio.shield(work))
            except Busy as error:
                return web.json_response({"error": str(error)}, status=409)
            except Exited as error:
                return web.json_response({"error": str(error)}, status=500)
            except (ValueError, OpenCodeError, TimeoutError) as error:
                return web.json_response({"error": error_message(error)}, status=400)
            except Exception as error:
                log.exception("桥接启动或重启失败：%s", path)
                return web.json_response({"error": error_message(error)}, status=500)

        app.router.add_post("/api/" + path, respond)

    route("bridge/start", start)
    route("bridge/restart", restart)
