"""桥接生命周期 API：首次启动、预检通过后才停旧桥接的重启、未收尾工作时的 409，以及运行偏好的记录。"""

import asyncio
import gc
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import support
from bridge import admin, admin_lifecycle
from bridge import config_models as inputs
from bridge.main import state_lock
from bridge.opencode import OpenCodeError
from test_admin_records import add_attachment, add_chat, add_delivery, add_task

START, RESTART = "/api/bridge/start", "/api/bridge/restart"
# 启停做完之后读到的状态：桥接在运行，没有操作占着 manager.lock。
RUNNING = {"running": True, "busy": False, "error": "", "connected": {}}
# (任务状态, 结果通知状态, 附件状态, 是否拦住重启)。前七种是旧桥接手上还没收尾的工作，重启要等它们结束；
# 后几种已经收尾，或者本来就会留到重启之后继续处理：排队中的任务、还没开始发的通知和附件。
WORK = [pytest.param("running", None, None, True, id="task-running"),
        pytest.param("cancelling", None, None, True, id="task-cancelling"),
        pytest.param("uncertain", None, None, True, id="task-uncertain"),
        pytest.param("succeeded", "sending", None, True, id="notice-sending"),
        pytest.param("succeeded", "stop_retry", None, True, id="notice-stop_retry"),
        pytest.param("succeeded", None, "uploading", True, id="attachment-uploading"),
        pytest.param("succeeded", None, "sending", True, id="attachment-sending"),
        pytest.param("queued", None, None, False, id="settled-queued-task"),
        pytest.param("succeeded", "pending", None, False, id="settled-pending-notice"),
        pytest.param("succeeded", "unconfirmed", None, False, id="settled-unconfirmed-notice"),
        pytest.param("failed", "sent", "pending", False, id="settled-pending-attachment"),
        pytest.param("cancelled", "failed", "sent", False, id="settled-sent-attachment")]


class OpenCode:
    """OpenCode 客户端的替身：记下预检次数，可以让所选模型缺席、直接报错，或在预检期间做别的事。"""

    def __init__(self):
        self.offered = "test"
        self.variants = []
        self.calls = 0
        self.error = None
        self.during_inspect = None

    async def inspect(self):
        self.calls += 1
        if self.during_inspect is not None:
            await self.during_inspect()
        if self.error is not None:
            raise self.error
        return "2.5.1", [{"providerID": "local", "modelID": self.offered, "variants": self.variants}]


class Worker:
    """替代 Bridge：像真实 Bridge 一样只留本次运行启用的账号，并记下自己是否已经停下。"""

    def __init__(self, runtime, started):
        self.accounts = {account.id: account for account in runtime.accounts if account.enabled}
        self.finished = False
        started.append(self)

    async def run(self, channels, stopping):
        try:
            await stopping.wait()
        finally:
            self.finished = True


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    """配置齐全的临时 Manager：已启用一个 Bot、选好意图审核；OpenCode 与桥接运行时都是替身。"""
    opencode, started = OpenCode(), []

    @asynccontextmanager
    async def runtime(runtime_config, store, repository):
        # 状态目录只容得下一个桥接：新建 worker 之前，上一个必须已经停下。
        assert all(worker.finished for worker in started)
        yield Worker(runtime_config, started), {}

    monkeypatch.setattr(admin, "bridge_runtime", runtime)
    monkeypatch.setattr(admin, "opencode_client", lambda _: opencode)
    manager = support.manager_for(tmp_path, opencode={"default_model": "local/test"})
    repository = manager.repository()
    support.seed(repository)
    support.review(repository)
    return manager, opencode, started


def client(manager):
    app = admin.application(manager, manager.settings)
    for path in (START, RESTART):
        handlers = [route.handler for route in app.router.routes() if route.resource.canonical == path]
        assert [handler.__module__ for handler in handlers] == [admin_lifecycle.__name__]
    return support.client_app(app, manager)


@pytest.mark.parametrize("model_appears", [True, False])
def test_resume_rechecks_cold_model_catalog_without_falling_back(bridge, monkeypatch, model_appears):
    manager, opencode, started = bridge
    manager.settings.opencode.default_model = "local/test#max"
    monkeypatch.setattr(admin, "MODEL_STARTUP_RETRY_DELAYS", (0, 0))

    async def publish_variant():
        if model_appears and opencode.calls == 2:
            opencode.variants = [{"id": "max"}]

    opencode.during_inspect = publish_variant

    async def scenario():
        try:
            await manager.resume(start_bridge=True)
            if model_appears:
                assert opencode.calls == 2 and started == [manager.bridge] and not manager.error
            else:
                assert opencode.calls == 3 and not started
                assert manager.worker is None and "未提供所选执行模型：local/test#max" in manager.error
        finally:
            await manager.stop()
            manager.close()

    asyncio.run(scenario())


def handler(manager, action):
    """只注册了生命周期路由的应用里，一个接口的处理函数：不经 HTTP 直接调用，用来测试请求被取消的情形。"""
    app = web.Application()
    admin_lifecycle.register_lifecycle(app, manager, admin.error_message)
    return next(route.handler for route in app.router.routes() if route.resource.canonical == "/api/bridge/" + action)


async def until(condition):
    """等到条件成立；一直不成立时明确报失败，而不是挂到用例超时。"""
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("等待的操作没有完成")


def occupy(repository, state="succeeded", delivery=None, attachment=None, seq=1):
    """在状态库里放一条任务及其结果通知、附件，模拟旧桥接手上还没收尾（或已经收尾）的工作。"""
    task = f"t-{seq:016x}"
    with repository.db:
        add_chat(repository, "wecom-a", "single", f"user-{seq}", f"ses-{seq}")
        add_task(repository, seq, task, account_id="wecom-a", chat_type="single", chat_id=f"user-{seq}",
                 session_id=f"ses-{seq}", received=1_800_000_000.0 + seq, state=state)
        if delivery:
            add_delivery(repository, seq, seq, "final", task, delivery)
        if attachment:
            add_attachment(repository, task, f"a-{seq}", status=attachment)
    return task


def test_start_runs_the_configured_bridge_and_remembers_it(bridge):
    manager, opencode, started = bridge

    async def scenario():
        async with client(manager) as browser:
            # 执行模型不在 OpenCode 提供的列表里：说明原因，不启动，也不留下运行标记。
            opencode.offered = "other"
            refused = await browser.post(START, json={}, headers=browser.auth)
            assert refused.status == 400 and "未提供所选执行模型" in (await refused.json())["error"]
            assert manager.worker is None and manager.error == "" and not manager.resume_flag.exists()
            opencode.offered = "test"
            response = await browser.post(START, json={}, headers=browser.auth)
            assert response.status == 200 and await response.json() == RUNNING
            assert manager.worker is not None and manager.bridge is started[0]
            assert list(manager.bridge.accounts) == ["wecom-a"] and manager.resume_flag.read_text() == "enabled\n"
            # 已经在运行时再启动是空操作：不重新预检，也不换 worker。
            again = await browser.post(START, json={}, headers=browser.auth)
            assert again.status == 200 and await again.json() == RUNNING
            assert opencode.calls == 2 and started == [manager.bridge]
            await manager.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure, message", [
    (OpenCodeError("需要可连接的 OpenCode V2 服务"), "需要可连接的 OpenCode V2 服务"),
    (TimeoutError(), "连接检查超时。")])
def test_start_reports_an_unreachable_opencode_without_starting(bridge, failure, message):
    manager, opencode, started = bridge

    async def scenario():
        opencode.error = failure
        async with client(manager) as browser:
            response = await browser.post(START, json={}, headers=browser.auth)
            assert response.status == 400 and (await response.json()) == {"error": message}
            assert manager.worker is None and started == [] and not manager.resume_flag.exists()

    asyncio.run(scenario())


def test_start_reports_a_worker_that_fails_to_run(bridge):
    manager, _, started = bridge

    async def scenario():
        async with client(manager) as browser:
            # 状态目录被别的桥接进程占着：worker 起不来，接口如实返回失败。
            with state_lock(manager.home):
                response = await browser.post(START, json={}, headers=browser.auth)
            assert response.status == 400 and (await response.json()) == {"error": "已有桥接进程使用该状态目录"}
            assert manager.worker is None and manager.error == "已有桥接进程使用该状态目录"
            assert started == [] and not manager.resume_flag.exists()

    asyncio.run(scenario())


def test_start_does_not_pass_off_a_bridge_that_exits_at_once(tmp_path, monkeypatch):
    @asynccontextmanager
    async def runtime(*_):
        class Crashing:
            async def run(self, channels, stopping):
                raise RuntimeError("fixture crash")

        yield Crashing(), {}

    monkeypatch.setattr(admin, "bridge_runtime", runtime)
    monkeypatch.setattr(admin, "opencode_client", lambda _: OpenCode())
    manager = support.manager_for(tmp_path, opencode={"default_model": "local/test"})
    support.seed(manager.repository())
    support.review(manager.repository())

    async def scenario():
        async with client(manager) as browser:
            response = await browser.post(START, json={}, headers=browser.auth)
            # worker 在就绪后立刻退出：start() 正常返回，但桥接并没有在运行。
            assert response.status == 500 and (await response.json()) == {"error": "后台操作失败：RuntimeError。"}
            assert manager.worker is None and not manager.resume_flag.exists()

    asyncio.run(scenario())


def test_start_stops_the_bridge_when_the_run_preference_cannot_be_saved(bridge):
    manager, _, started = bridge

    async def scenario():
        async with client(manager) as browser:
            manager.resume_flag = manager.home / "config"  # 一个目录：标记写不进去。
            response = await browser.post(START, json={}, headers=browser.auth)
            error = (await response.json())["error"]
            assert response.status == 500 and error.startswith("本机配置、目录或状态库操作失败：")
            # 不留下一个“正在运行、但下次启动管理服务不会恢复”的桥接。
            assert manager.worker is None and started[-1].finished
            # 本来就在运行的桥接（开机恢复拉起的）不受影响：对它再启动是空操作，不写标记，也不会被停掉。
            await manager.resume(start_bridge=True)
            running = manager.worker
            response = await browser.post(START, json={}, headers=browser.auth)
            assert response.status == 200 and await response.json() == RUNNING and manager.worker is running
            await manager.stop()

    asyncio.run(scenario())


def test_restart_stops_the_old_bridge_only_after_the_new_config_checks_out(bridge):
    manager, opencode, started = bridge
    repository = manager.repository()

    async def scenario():
        async with client(manager) as browser:
            await manager.resume(start_bridge=True)  # 开机由 systemd 的启动参数拉起：没有运行标记。
            old = manager.worker
            assert old is not None and not manager.resume_flag.exists()
            repository.update_account("wecom-a", inputs.AccountUpdate(mention_prefix="@新名字"))
            assert manager.bridge.accounts["wecom-a"].mention_prefix is None  # 旧桥接仍用启动时读到的账号
            # 意图审核不可用：拒绝重启，旧桥接照常运行。
            repository.update_model("review-model", inputs.ModelUpdate(apiKey=None))
            response = await browser.post(RESTART, json={}, headers=browser.auth)
            assert response.status == 400 and "意图审核" in (await response.json())["error"]
            assert manager.worker is old and opencode.calls == 1 and not manager.resume_flag.exists()
            # 执行模型不可用：同样拒绝，预检过不了就不停旧桥接。
            repository.update_model("review-model", inputs.ModelUpdate(apiKey="fixture-key"))
            opencode.offered = "other"
            response = await browser.post(RESTART, json={}, headers=browser.auth)
            assert response.status == 400 and "未提供所选执行模型" in (await response.json())["error"]
            assert manager.worker is old and opencode.calls == 2 and started == [manager.bridge]
            # 预检期间有任务开始执行：停之前再查一次，照样拒绝。
            opencode.offered = "test"

            async def new_task():
                occupy(repository, state="running", seq=1)

            opencode.during_inspect = new_task
            response = await browser.post(RESTART, json={}, headers=browser.auth)
            assert response.status == 409 and "任务在执行" in (await response.json())["error"]
            assert manager.worker is old and opencode.calls == 3
            # 任务结束后重启：旧 worker 先停下，新 worker 用的是改动后的账号；运行标记随之写下。
            opencode.during_inspect = None
            with repository.db:
                repository.db.execute("UPDATE tasks SET state='succeeded'")
            response = await browser.post(RESTART, json={}, headers=browser.auth)
            assert response.status == 200 and await response.json() == RUNNING
            assert opencode.calls == 4  # 只预检一次，start() 直接用预检得到的启动配置
            assert [worker.finished for worker in started] == [True, False]
            assert manager.worker is not old and manager.bridge is started[1]
            assert manager.bridge.accounts["wecom-a"].mention_prefix == "@新名字"
            assert manager.resume_flag.read_text() == "enabled\n"
            await manager.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("state, delivery, attachment, blocked", WORK)
def test_restart_refuses_while_the_old_bridge_has_unfinished_work(bridge, state, delivery, attachment, blocked):
    manager, opencode, started = bridge

    async def scenario():
        async with client(manager) as browser:
            await manager.resume(start_bridge=True)
            old, calls = manager.worker, opencode.calls
            occupy(manager.repository(), state, delivery, attachment)
            response = await browser.post(RESTART, json={}, headers=browser.auth)
            if blocked:
                assert response.status == 409 and "才能重启" in (await response.json())["error"]
                # 拒绝发生在预检之前：旧桥接照常运行，状态库里的记录原样保留。
                assert manager.worker is old and opencode.calls == calls and started == [manager.bridge]
                assert not manager.resume_flag.exists()
                assert manager.repository().db.execute("SELECT state FROM tasks").fetchone()[0] == state
            else:
                assert response.status == 200 and await response.json() == RUNNING
                assert manager.worker is not old and manager.bridge is started[1]
            await manager.stop()

    asyncio.run(scenario())


def test_restart_without_a_running_bridge_starts_it(bridge):
    manager, _, started = bridge

    async def scenario():
        async with client(manager) as browser:
            response = await browser.post(RESTART, json={}, headers=browser.auth)
            assert response.status == 200 and await response.json() == RUNNING
            assert manager.worker is not None and started == [manager.bridge] and manager.resume_flag.is_file()
            await manager.stop()

    asyncio.run(scenario())


def test_lifecycle_requests_wait_for_resume_and_share_its_lock(bridge):
    manager, opencode, started = bridge

    async def scenario():
        gate = asyncio.Event()
        opencode.during_inspect = gate.wait
        resume = asyncio.create_task(manager.resume(start_bridge=True))  # 开机恢复正持有 manager.lock 做预检
        async with client(manager) as browser:
            await asyncio.sleep(0.05)
            request = asyncio.create_task(browser.post(START, json={}, headers=browser.auth))
            await asyncio.sleep(0.05)
            assert opencode.calls == 1 and manager.status()["busy"] and not request.done()
            gate.set()
            response = await request
            await resume
            assert response.status == 200 and await response.json() == RUNNING
            # 等到锁时桥接已由恢复流程启动：接口没有再预检，也没有第二个 worker。
            assert opencode.calls == 1 and started == [manager.bridge]
            await manager.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("preflight_fails", [False, True], ids=["restart-finishes", "preflight-fails"])
def test_a_cancelled_request_does_not_interrupt_the_restart(bridge, caplog, preflight_fails):
    manager, opencode, started = bridge

    async def scenario():
        await manager.resume(start_bridge=True)
        old = manager.worker
        gate = asyncio.Event()
        opencode.during_inspect = gate.wait
        request = asyncio.create_task(handler(manager, "restart")(None))
        await until(lambda: opencode.calls == 2 and manager.lock.locked())  # 重启正等在预检上，占着锁
        request.cancel()  # 页面关掉或连接断开：请求的任务被取消
        with pytest.raises(asyncio.CancelledError):
            await request
        if preflight_fails:
            opencode.error = OpenCodeError("需要可连接的 OpenCode V2 服务")
        gate.set()
        await until(lambda: not manager.lock.locked())
        gc.collect()  # 没人来取的结果：失败的预检也不该留下“异常从未被读取”的日志
        assert "never retrieved" not in caplog.text
        if preflight_fails:
            assert manager.worker is old and started == [manager.bridge]  # 预检没过：旧桥接照常运行
        else:
            assert [worker.finished for worker in started] == [True, False]
            assert manager.worker is not old and manager.bridge is started[1]
        await manager.stop()

    asyncio.run(scenario())


def test_lifecycle_writes_need_auth_same_origin_and_json(bridge):
    manager, opencode, started = bridge

    async def scenario():
        async with client(manager) as browser:
            for path in (START, RESTART):
                assert (await browser.post(path, json={})).status == 401
                foreign = await browser.post(path, json={}, headers={**browser.auth, "Host": "example.test"})
                assert foreign.status == 403
                cross = await browser.post(path, json={}, headers={**browser.auth, "Origin": "https://evil.example"})
                assert cross.status == 403
                form = await browser.post(path, data="x", headers={**browser.auth, "Content-Type": "text/plain"})
                assert form.status == 415
                assert (await browser.get(path, headers=browser.auth)).status == 405
            assert manager.worker is None and started == [] and opencode.calls == 0
            origin = f"http://127.0.0.1:{browser.server.port}"
            browser_headers = {**browser.auth, "Origin": origin, "Sec-Fetch-Site": "same-origin"}
            response = await browser.post(START, json={}, headers=browser_headers)
            assert response.status == 200 and await response.json() == RUNNING
            assert (await browser.post(RESTART, json={}, headers=browser.auth)).status == 200  # 已授权的本机非浏览器客户端
            assert len(started) == 2
            await manager.stop()

    asyncio.run(scenario())
