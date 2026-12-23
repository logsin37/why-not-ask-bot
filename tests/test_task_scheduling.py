"""任务调度回归：PathResource concurrency、路径冲突、同会话 FIFO、跨 Bot 与真实 execution_loop。"""

import asyncio
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.config import Config
from bridge.domain import Account, InboundMessage
from bridge.platform_paths import SYSTEM_TEMP
from bridge.review import ReviewDecision
from bridge.service import Bridge
from bridge.store import Store, queue_blockers

BCHAT, CCHAT = "chat-blocker", "chat-candidate"
FIELDS = {"kind", "task_id", "state", "path", "blocking_path"}
READ, WRITE = ("read",), ("read", "write")


class AllowReviewer:
    async def review(self, message, previous, *, inbox_seq):
        return ReviewDecision(verdict="allow", reason_code="safe")


class GatedOpenCode:
    def __init__(self):
        self.active = self.peak = 0
        self.gates = []

    async def prepare(self, *args):
        return None

    async def submit(self, *args, before_send, **kwargs):
        assert before_send()
        return True

    async def result(self, session_id, prompt_id):
        self.active += 1
        self.peak = max(self.peak, self.active)
        gate = asyncio.Event()
        self.gates.append(gate)
        try:
            await asyncio.wait_for(gate.wait(), timeout=5)
        finally:
            self.active -= 1
        return f"answer:{session_id}"


def path_res(path, modes=READ, concurrency=None):
    data = {"kind": "path", "description": "调度测试", "path": str(path), "modes": list(modes)}
    if concurrency is not None:
        data["concurrency"] = concurrency
    return data


def shell_res(workdir):
    return {"kind": "tool", "description": "切分支", "action": "shell",
            "pattern": "git switch *", "workdir": str(workdir)}


def make_account(name, resources, *, roles=None, group_roles=None):
    if roles is None:
        roles = {"chat": {"resources": list(resources)}}
    return Account.model_validate({
        "id": name, "bot_id": f"bot-{name}", "secret_env": "WECOM_BOT_SECRET", "channel": "wecom",
        "enabled": True, "external_tenant": f"tenant-{name}",
        "access": {"resources": resources, "roles": roles,
                   "default_role": "chat" if "chat" in roles else None,
                   "direct_roles": {}, "group_roles": group_roles or {}},
    })


def single(name, resource):
    return make_account(name, {"resource": resource})


def pair(name, blocker, candidate):
    return make_account(
        name, {"b": blocker, "c": candidate},
        roles={"b": {"resources": ["b"]}, "c": {"resources": ["c"]}},
        group_roles={BCHAT: "b", CCHAT: "c"},
    )


def make_bridge(tmp_path, accounts, *, parallel_tasks=4, opencode=None):
    config = Config.model_validate(
        {"data_root": str(tmp_path / "data"), "parallel_tasks": parallel_tasks, "accounts": accounts},
        context={"home": tmp_path / "app-home"},
    )
    store = Store(tmp_path / "bridge.sqlite")
    store.register(config.accounts)
    return Bridge(config, store, AllowReviewer(), opencode)


def msg(account, message_id, chat_id, text="整理一下"):
    return InboundMessage(account.id, message_id, "group", chat_id, "user-1", text)


async def admit_message(bridge, account, message):
    assert bridge.receive(message) is True
    row = bridge.store.db.execute(
        "SELECT * FROM inbox WHERE account_id=? AND message_id=?",
        (account.id, message.message_id),
    ).fetchone()
    assert row is not None
    await bridge.admit(account, row)
    return row


async def admit_task(bridge, account, message_id, chat_id):
    row = await admit_message(bridge, account, msg(account, message_id, chat_id))
    task = bridge.store.db.execute("SELECT id FROM tasks WHERE seq=?", (row["seq"],)).fetchone()
    assert task is not None, "任务必须经真实准入流程入库"
    return task["id"]


async def set_state(bridge, account, task_id, chat_id, state):
    if state != "queued":
        assert bridge.store.change(task_id, "queued", "running")
    if state == "cancelling":
        await admit_message(bridge, account, msg(account, f"cancel-{task_id}", chat_id, f"/取消 {task_id}"))
    elif state in {"uncertain", "succeeded", "failed", "cancelled"}:
        row = bridge.store.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        bridge.store.finish(row, state, f"{task_id} 结束",
                            result="ok" if state == "succeeded" else None, notify=False)
    elif state not in {"queued", "running"}:
        raise AssertionError(state)
    assert bridge.store.state(task_id) == state


def blockers(bridge, task_id):
    entries = queue_blockers(bridge.store.db, task_id)
    assert isinstance(entries, list)
    assert all(isinstance(entry, dict) and set(entry) == FIELDS for entry in entries)
    return entries


def expect_path(entries, task_id, state, path_a, path_b):
    assert len(entries) == 1, entries
    entry = entries[0]
    assert (entry["kind"], entry["task_id"], entry["state"]) == ("path", task_id, state)
    assert {entry["path"], entry["blocking_path"]} == {
        str(Path(path_a).resolve()), str(Path(path_b).resolve()),
    }


def expect_session(entries, task_id, state):
    assert entries == [{"kind": "session", "task_id": task_id, "state": state, "path": None, "blocking_path": None}]


async def path_case(tmp_path, blocker_res, candidate_res, state="running"):
    bridge = make_bridge(tmp_path, [pair("alpha", blocker_res, candidate_res)])
    alpha = bridge.accounts["alpha"]
    blocker = await admit_task(bridge, alpha, "blocker", BCHAT)
    await set_state(bridge, alpha, blocker, BCHAT, state)
    candidate = await admit_task(bridge, alpha, "candidate", CCHAT)
    return bridge, blocker, blockers(bridge, candidate)


async def wait_until(predicate, *, timeout=5):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.02)


def test_path_resource_concurrency_config_validation(tmp_path):
    repo = tmp_path / "repo"
    for concurrency in ("parallel", "exclusive"):
        config = Config.model_validate(
            {"data_root": str(tmp_path / "data"),
             "accounts": [single("alpha", path_res(repo, WRITE, concurrency))]},
            context={"home": tmp_path / "app-home"})
        assert config.accounts[0].access.resources["resource"].concurrency == concurrency
    with pytest.raises(ValidationError):
        single("alpha", path_res(repo, READ, "serial"))


@pytest.mark.parametrize(("b_template", "c_template", "modes", "conc"), [
    ("{tmp}/repo", "{tmp}/repo", READ, None),
    ("{tmp}/repo", "{tmp}/repo/sub", READ, "exclusive"),
    ("{tmp}/repo", "{tmp}/repo", WRITE, "parallel"),
    ("{tmp}/repo", "{tmp}/repo/sub", WRITE, "parallel"),
    ("{temp}", "{temp}", WRITE, "parallel"),
    ("~/wnab-data", "~/wnab-data/repo", WRITE, "parallel"),
    ("{tmp}/repo", "{tmp}/repo-other", WRITE, None),
    ("{tmp}/repo/a", "{tmp}/repo/ab", WRITE, None),
    ("~/wnab-data", "~/wnab-data-archive", WRITE, None),
], ids=["read-read", "exclusive-read-read", "parallel-write-same", "parallel-write-nested", "parallel-tmp", "parallel-home",
        "adjacent-repo-prefix", "adjacent-child-prefix", "adjacent-home-prefix"])
def test_non_blocking_read_read_parallel_and_adjacent_paths(
        tmp_path, monkeypatch, b_template, c_template, modes, conc):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    blocker_path = b_template.format(temp=str(SYSTEM_TEMP), tmp=tmp_path.as_posix())
    candidate_path = c_template.format(temp=str(SYSTEM_TEMP), tmp=tmp_path.as_posix())

    async def scenario():
        bridge, _, entries = await path_case(
            tmp_path, path_res(blocker_path, modes, conc), path_res(candidate_path, modes, conc),
        )
        try:
            assert entries == []
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("state", "b_rel", "c_rel", "b_spec", "c_spec"), [
    ("running", "repo", "repo/sub", (WRITE, None), (READ, None)),
    ("running", "repo/sub", "repo", (READ, None), (WRITE, None)),
    ("running", "repo", "repo", (READ, None), (WRITE, None)),
    ("running", "repo", "repo/sub", (WRITE, None), (WRITE, "parallel")),
    ("running", "repo/sub", "repo", (WRITE, "parallel"), (WRITE, None)),
    ("running", "repo", "repo", (WRITE, "exclusive"), (WRITE, "parallel")),
    ("cancelling", "repo", "repo", (WRITE, None), (WRITE, None)),
    ("uncertain", "repo", "repo", (WRITE, None), (WRITE, None)),
], ids=["write-blocks-read-descendant", "read-descendant-blocks-write-ancestor", "write-blocks-read-same",
        "write-blocks-parallel-write-descendant", "parallel-write-blocks-write-ancestor",
        "explicit-exclusive-write-blocks-parallel-write", "cancelling-keeps-path-lock", "uncertain-keeps-path-lock"])
def test_exclusive_path_conflicts_both_directions_and_any_side(
        tmp_path, state, b_rel, c_rel, b_spec, c_spec):
    async def scenario():
        blocker_path, candidate_path = tmp_path / b_rel, tmp_path / c_rel
        bridge, blocker, entries = await path_case(
            tmp_path, path_res(blocker_path, *b_spec), path_res(candidate_path, *c_spec), state=state,
        )
        try:
            expect_path(entries, blocker, state, candidate_path, blocker_path)
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("b_shell", "c_shell", "c_spec"), [
    (True, False, (READ, None)),
    (False, True, None),
    (True, False, (WRITE, "parallel")),
], ids=["shell-blocks-read", "read-blocks-shell", "shell-blocks-parallel-write"])
def test_shell_workdir_is_exclusive_write(tmp_path, monkeypatch, b_shell, c_shell, c_spec):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    async def scenario():
        root = home / "code" / "projects" / "repo"
        child = root / "sub"
        blocker_res = shell_res(root) if b_shell else path_res(root, READ)
        candidate_res = shell_res(child) if c_shell else path_res(child, *c_spec)
        bridge, blocker, entries = await path_case(tmp_path, blocker_res, candidate_res)
        try:
            expect_path(entries, blocker, "running", child, root)
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["queued", "running", "cancelling", "uncertain"])
def test_same_session_fifo_blocks_all_active_and_queued_states(tmp_path, state):
    async def scenario():
        bridge = make_bridge(
            tmp_path, [single("alpha", path_res(tmp_path / "repo", WRITE, "parallel"))],
        )
        alpha = bridge.accounts["alpha"]
        try:
            blocker = await admit_task(bridge, alpha, "blocker", "same-chat")
            await set_state(bridge, alpha, blocker, "same-chat", state)
            candidate = await admit_task(bridge, alpha, "candidate", "same-chat")
            expect_session(blockers(bridge, candidate), blocker, state)
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("order", "same_path"), [
    (("alpha", "beta"), True),
    (("beta", "alpha"), True),
    (("alpha", "beta"), False),
], ids=["alpha-blocks-beta", "beta-blocks-alpha", "same-chat-no-overlap"])
def test_cross_bot_path_lock_and_session_isolation(tmp_path, order, same_path):
    async def scenario():
        path, other = tmp_path / "repo", tmp_path / "other-repo"
        accounts = [
            single("alpha", path_res(path, WRITE)),
            single("beta", path_res(path if same_path else other, WRITE)),
        ]
        bridge = make_bridge(tmp_path, accounts)
        blocker_name, candidate_name = order
        blocker_account, candidate_account = bridge.accounts[blocker_name], bridge.accounts[candidate_name]
        try:
            blocker = await admit_task(bridge, blocker_account, "blocker", "shared-group")
            await set_state(bridge, blocker_account, blocker, "shared-group", "running")
            candidate = await admit_task(bridge, candidate_account, "candidate", "shared-group")
            entries = blockers(bridge, candidate)
            if same_path:
                expect_path(entries, blocker, "running", path, path)
            else:
                assert entries == []
        finally:
            bridge.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("path_concurrency", "parallel_tasks", "expected_peak"), [
    ("parallel", 2, 2),
    ("parallel", 1, 1),
    ("exclusive", 2, 1),
], ids=["parallel-concurrent", "global-limit-one", "exclusive-serial"])
def test_execution_loop_global_limit_and_path_scheduling(
        tmp_path, path_concurrency, parallel_tasks, expected_peak):
    async def scenario():
        shared = tmp_path / "data" / "shared-repo"
        accounts = [
            single(name, path_res(shared, WRITE, path_concurrency)) for name in ("alpha", "beta")
        ]
        fake = GatedOpenCode()
        bridge = make_bridge(tmp_path, accounts, parallel_tasks=parallel_tasks, opencode=fake)
        try:
            tasks = [
                await admit_task(bridge, bridge.accounts[name], f"{name}-task", "shared-group")
                for name in ("alpha", "beta")
            ]
            async with asyncio.TaskGroup() as workers:
                loop = workers.create_task(bridge.execution_loop(workers))
                try:
                    await wait_until(lambda: len(fake.gates) >= 1)
                    if expected_peak == 2:
                        await wait_until(lambda: len(fake.gates) >= 2)
                    else:
                        await asyncio.sleep(0.7)
                        assert len(fake.gates) == 1
                    assert fake.peak == expected_peak
                    if expected_peak == 1:
                        fake.gates[0].set()
                        await wait_until(lambda: len(fake.gates) >= 2)
                    for gate in list(fake.gates):
                        gate.set()
                    await wait_until(lambda: all(bridge.store.state(t) == "succeeded" for t in tasks))
                    assert fake.peak == expected_peak
                finally:
                    for gate in list(fake.gates):
                        gate.set()
                    loop.cancel()
                    await asyncio.gather(loop, return_exceptions=True)
        finally:
            bridge.store.close()

    asyncio.run(scenario())
