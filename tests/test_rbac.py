import asyncio
import fnmatch
import json
import os
import re
from datetime import datetime
from pathlib import Path, PurePath, PureWindowsPath

import pytest
from pydantic import ValidationError

from bridge.config import Config, load_config
from bridge.domain import InboundMessage, Role, RoleBinding
from bridge.platform_paths import SYSTEM_TEMP
from bridge.policy import ResourceDecision, make_permissions, permitted
from bridge.review import ReviewDecision
from bridge.service import Bridge, write_paths
from bridge.store import Store


TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")
PAST_MTIME_NS = 1_700_000_000_123_456_789


def sample_account():
    config = load_config(Path(__file__).parents[1] / "config/accounts.example.yaml")
    account = config.accounts[0].model_copy(update={"enabled": True})
    return account


class AllowReviewer:
    async def review(self, message, previous, *, inbox_seq):
        return ReviewDecision(verdict="allow", reason_code="safe")


class RecordingOpenCode:
    def __init__(self):
        self.calls = []
        self.permissions = None
        self.session_id = None

    async def verify_owner(self, session_id, owner):
        return None

    async def prepare(self, session_id, directory, model, permissions, owner=None, **kwargs):
        self.session_id = session_id
        self.permissions = permissions

    async def submit(self, session_id, prompt_id, text, **kwargs):
        self.calls.append({
            "session_id": session_id,
            "text": text,
            "permissions": self.permissions,
            "files": kwargs.get("files"),
        })

    async def result(self, session_id, prompt_id, **kwargs):
        return "收到"


def timestamp_ns(raw: str) -> int:
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z", raw)
    assert match, raw
    seconds = int(datetime.fromisoformat(match.group(1) + "+00:00").timestamp())
    fraction = int(((match.group(2) or "").ljust(9, "0")[:9]) or "0")
    return seconds * 1_000_000_000 + fraction


def assert_prompt_reference(prompt: str, path: Path):
    assert path.as_posix() in prompt
    expected = path.stat().st_mtime_ns
    matches = [raw for raw in TIMESTAMP.findall(prompt) if timestamp_ns(raw) == expected]
    assert matches, f"缺少 {path} 的 modified_at={expected}，实际时间戳={TIMESTAMP.findall(prompt)}"
    return matches


def session_scope_file(bridge, account, message: InboundMessage) -> Path:
    chat = bridge.store.chat(message.chat)
    assert chat is not None
    return bridge.root / "conversations" / account.id / chat["chat_key"] / "bridge-scope.json"


def effect(rules, action: str, resource) -> str:
    value = resource.as_posix() if isinstance(resource, PurePath) else resource
    return next(rule["effect"] for rule in reversed(rules)
                if rule["action"] in (action, "*") and fnmatch.fnmatchcase(value, rule["resource"]))


def configure_sample(account, tmp_path):
    root = tmp_path / "data"
    repo = root / "repo"
    account.access.resources["workspace-files"].path = str(root)
    account.access.resources["repo-files"].path = str(repo)
    return root, repo


async def dispatch(bridge, account, incoming: InboundMessage):
    assert bridge.receive(incoming)
    row = bridge.store.db.execute(
        "SELECT * FROM inbox WHERE account_id=? AND message_id=?", (account.id, incoming.message_id)
    ).fetchone()
    assert row is not None
    await bridge.admit(account, row)
    task = bridge.store.db.execute(
        "SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.seq=?", (row["seq"],)
    ).fetchone()
    if task is None:
        reason = bridge.store.db.execute("SELECT reason FROM inbox WHERE seq=?", (row["seq"],)).fetchone()
        pytest.fail(f"任务未受理: {reason['reason'] if reason else None}")
    await bridge.execute_task(account, task)
    return task


def test_chat_roles_only_allow_assigned_resources(tmp_path):
    account = sample_account()
    private = InboundMessage(account.id, "msg", "single", "person", "person", "切到 test 分支")
    group = InboundMessage(account.id, "msg", "group", "team", "person", "切到 test 分支")
    switch = ResourceDecision(resources=["repo-switch"], reason_code="classified")
    combined = ResourceDecision(resources=["repo-switch", "repo-files"], reason_code="classified")
    answer = ResourceDecision(resources=[], reason_code="classified")
    account.access.direct_roles["person"] = "repo-investigation"
    assert permitted(account, private, combined)
    assert not permitted(account, group, switch)
    assert permitted(account, group, answer)
    with_override = Store(tmp_path / "bridge.sqlite")
    try:
        with_override.register([account])
        with_override.set_access_override(account.id, "group", "team", RoleBinding(role="repo-investigation"))
        assert permitted(account, group, combined, with_override)
        with_override.set_access_override(account.id, "user", "person", RoleBinding(role=None))
        assert not permitted(account, private, answer, with_override)
        assert permitted(account, group, combined, with_override)
        assert not permitted(account, group, ResourceDecision(resources=["calculator", "repo-switch"],
                                                              reason_code="classified"), with_override)
    finally:
        with_override.close()


def test_shell_switch_permission_independent_of_file_operations(tmp_path):
    account = sample_account()
    switch = ResourceDecision(resources=["repo-switch"], reason_code="classified")
    combined = ResourceDecision(resources=["repo-switch", "repo-files"], reason_code="classified")
    repo = account.access.resources["repo-files"].path
    for decision in (switch, combined):
        permissions = make_permissions(account, decision, tmp_path, tmp_path / "artifacts", tmp_path / "tmp")
        granted = {(rule["action"], rule["resource"]) for rule in permissions if rule["effect"] == "allow"}
        assert ("shell", "git switch test") in granted
        pattern = Path(repo).as_posix() + "/*"
        assert ("external_directory", pattern) in granted
        assert (("read", pattern) in granted) == (decision is combined)
        assert ("edit", pattern) not in granted
        assert ("skill", "calculator") not in granted
        assert write_paths(account, decision) == [repo]


def test_builtin_tool_permissions_are_selected_as_explicit_resources(tmp_path):
    account = sample_account()
    resources = ["shell-git-status", "websearch", "webfetch", "subagent-explore", "question", "execute"]
    decision = ResourceDecision(resources=resources, reason_code="classified")
    assert set(resources).isdisjoint(account.access.roles["chat"].resources)
    rules = make_permissions(account, decision, tmp_path, tmp_path / "artifacts", tmp_path / "tmp")
    assert effect(rules, "shell", "git status --short") == "allow"
    assert effect(rules, "websearch", "最新 Python 版本") == "allow"
    assert effect(rules, "webfetch", "https://example.com/docs") == "allow"
    assert effect(rules, "subagent", "explore") == "allow"
    assert effect(rules, "subagent", "general") == "deny"
    assert effect(rules, "question", "*") == "allow"
    assert effect(rules, "execute", "*") == "allow"
    assert effect(rules, "generate_image", "opencode/seedream-5.5") == "deny"
    assert effect(rules, "glob", "**/*.py") == "deny"
    assert effect(rules, "grep", "secret") == "deny"


@pytest.mark.parametrize(("path", "modes"), [
    ("~/.agents", ["read", "write"]),
    ("~/.agents/skills/example", ["write"]),
    ("~/outside", ["read"]),
    ("/etc", ["read"]),
    ("~/.wnab/config", ["read"]),
    ("~/.wnab/state/bridge.sqlite", ["write"]),
])
def test_file_resource_rejects_out_of_bounds_paths_and_modes(path, modes):
    account = sample_account().model_copy(update={"enabled": False})
    config = Config(accounts=[account]).model_dump()
    config["accounts"][0]["access"]["resources"]["rejected"] = {
        "kind": "path", "description": "Fixture", "path": path, "modes": modes,
    }
    with pytest.raises(ValidationError, match="授权边界|私有目录|绝对路径"):
        Config.model_validate(config)


def test_root_resources_keep_private_paths_and_other_sessions_denied(tmp_path):
    account = sample_account()
    ids = ["workspace-files", "project-code-files", "agents-files", "system-temp-files"]
    assert not set(ids).intersection(account.access.roles["chat"].resources)
    docs = tmp_path / "work"
    app_home = tmp_path / "app"
    account.access.resources["workspace-files"].path = str(docs)
    directory = docs / "conversations/account/chat"
    artifacts = directory / "tasks/task/artifacts"
    temporary = directory / "tasks/task/tmp"
    config_file = tmp_path / "custom-settings.yaml"
    rules = make_permissions(account, ResourceDecision(resources=ids, reason_code="classified"),
                             directory, artifacts, temporary, data_root=docs, app_home=app_home, config_file=config_file)

    for path in (docs / "report.txt", Path.home().resolve() / "code/projects/repo/file.txt", SYSTEM_TEMP / "scratch.txt"):
        assert effect(rules, "read", path) == "allow"
        assert effect(rules, "edit", path) == "allow"
    assert effect(rules, "read", Path.home() / ".agents/skills/example/SKILL.md") == "allow"
    assert effect(rules, "edit", Path.home() / ".agents/skills/example/SKILL.md") == "deny"
    assert effect(rules, "skill", "example") == "deny"
    for path in (Path("/etc/hosts"), docs / "config/accounts.yaml", app_home / "state/bridge.sqlite", config_file,
                 app_home / "logs/bridge.log", app_home / "run/admin.json", docs / "conversations/other-account/chat/report.txt"):
        assert effect(rules, "read", path) == "deny"
        assert effect(rules, "edit", path) == "deny"
    assert effect(rules, "read", directory / "notes.txt") == "allow"
    assert effect(rules, "edit", artifacts / "report.txt") == "allow"
    assert effect(rules, "edit", temporary / "scratch.txt") == "allow"


def test_empty_role_allows_workspace_reads_and_denies_ungranted_paths(tmp_path):
    account = sample_account()
    directory = tmp_path / "conversations/account/chat"
    rules = make_permissions(account, ResourceDecision(resources=[], reason_code="classified"),
                             directory, directory / "artifacts", directory / "tmp", data_root=tmp_path)

    assert effect(rules, "read", directory / "context.txt") == "allow"
    assert effect(rules, "read", "context.txt") == "allow"
    assert effect(rules, "edit", directory / "context.txt") == "deny"
    assert effect(rules, "execute", "*") == "deny"
    for path in ("../other-chat/context.txt", Path("/etc/hosts"), Path.home() / "code/projects/repo/file.txt",
                 Path.home() / ".agents/skills/example/SKILL.md", SYSTEM_TEMP / "unrequested.txt"):
        assert effect(rules, "read", path) == "deny"
        assert effect(rules, "edit", path) == "deny"


def test_windows_drive_paths_are_denied_unless_in_the_session():
    account = sample_account()
    directory = PureWindowsPath("C:/Users/Test User/会话")
    rules = make_permissions(account, ResourceDecision(resources=[], reason_code="classified"),
                             directory, directory / "artifacts", directory / "tmp")

    assert effect(rules, "read", "notes.txt") == "allow"
    assert effect(rules, "read", "C:/Users/Test User/会话/notes.txt") == "allow"
    assert effect(rules, "read", "D:/other/notes.txt") == "deny"
    assert effect(rules, "read", "C:other/notes.txt") == "deny"


def test_scope_file_permission_is_read_only_in_session(tmp_path):
    account = sample_account()
    directory = tmp_path / "session"
    scope_file = directory / "bridge-scope.json"
    rules = make_permissions(account, ResourceDecision(resources=[], reason_code="configured"),
                             directory, directory / "artifacts", directory / "tmp", scope_file=scope_file)
    assert effect(rules, "read", scope_file.as_posix()) == "allow"
    assert effect(rules, "read", "bridge-scope.json") == "allow"
    assert effect(rules, "edit", scope_file.as_posix()) == "deny"
    assert effect(rules, "apply_patch", scope_file.as_posix()) == "deny"


def test_bridge_dispatches_full_role_independently_of_message_text(tmp_path):
    async def scenario():
        account = sample_account().model_copy(update={"secret": "test-secret"})
        root, repo = configure_sample(account, tmp_path)
        account.access.direct_roles["person"] = "repo-investigation"
        config = Config(data_root=str(root), accounts=[account])
        store = Store(tmp_path / "bridge.sqlite")
        opencode = RecordingOpenCode()
        try:
            store.register([account])
            bridge = Bridge(config, store, AllowReviewer(), opencode)
            group = InboundMessage(account.id, "m1", "group", "team", "person", "切到 test 分支")
            direct = InboundMessage(account.id, "m2", "single", "person", "person", "你好")
            assert bridge.receive(group) and bridge.receive(direct)
            for row in store.pending_inbox(account.id):
                await bridge.admit(account, row)

            tasks = store.runnable(account.id)
            assert {task["chat_type"] for task in tasks} == {"single", "group"}
            group_task = next(task for task in tasks if task["chat_type"] == "group")
            assert set(json.loads(group_task["decision"])) == {"resources", "reason_code"}
            assert json.loads(group_task["decision"])["resources"] == account.access.roles[account.access.default_role].resources == []
            task = next(task for task in tasks if task["chat_type"] == "single")
            assert task["chat_type"] == "single"
            await bridge.execute_task(account, task)
            assert store.state(task["id"]) == "succeeded"
            call = opencode.calls[-1]
            prompt = call["text"]
            assert prompt.splitlines()[0] == "你好"
            scope = session_scope_file(bridge, account, direct)
            assert scope.is_file()
            scope_data = json.loads(scope.read_text(encoding="utf-8"))
            assert {"scope", "resources"} <= set(scope_data)
            assert set(scope_data["resources"]) == {"repo-switch", "repo-files"}
            assert set(scope_data["scope"]["resources"]) == {"repo-switch", "repo-files"}
            assert repo.as_posix() in json.dumps(scope_data, ensure_ascii=False)
            assert_prompt_reference(prompt, scope)
            for marker in ("repo-switch", "repo-files", repo.as_posix()):
                assert marker not in prompt
            allowed = {(rule["action"], rule["resource"]) for rule in call["permissions"] if rule["effect"] == "allow"}
            assert ("shell", "git switch test") in allowed
            assert ("read", f"{repo}/*") in allowed
            assert ("skill", "calculator") not in allowed
            assert {"action": "shell", "resource": "rm *", "effect": "deny"} in call["permissions"]
            assert effect(call["permissions"], "read", scope.as_posix()) == "allow"
            assert effect(call["permissions"], "edit", scope.as_posix()) == "deny"
            assert effect(call["permissions"], "apply_patch", scope.as_posix()) == "deny"
        finally:
            store.close()


    asyncio.run(scenario())

def test_scope_file_is_shared_by_group_and_updated_with_role_changes(tmp_path):
    async def scenario():
        account = sample_account().model_copy(update={"secret": "test-secret"})
        root, repo = configure_sample(account, tmp_path)
        account.access.roles["chat"].resources = []
        account.access.roles["reader"] = Role(resources=["repo-files"])
        account.access.roles["repo-investigation"].resources = ["repo-files", "repo-switch"]
        account.access.default_role = "chat"
        account.access.direct_roles = {"user-a": "repo-investigation", "user-b": "chat"}
        account.access.group_roles = {"team": "reader"}
        account.user_names = {"user-a": "同名成员", "user-b": "同名成员"}
        account.group_names = {"team": "项目讨论"}
        config = Config(data_root=str(root), accounts=[account])
        store = Store(tmp_path / "bridge.sqlite")
        opencode = RecordingOpenCode()
        try:
            store.register([account])
            bridge = Bridge(config, store, AllowReviewer(), opencode)

            first = InboundMessage(account.id, "g-a", "group", "team", "user-a", "同群用户一")
            first_task = await dispatch(bridge, account, first)
            first_session = opencode.calls[-1]["session_id"]
            group_scope = session_scope_file(bridge, account, first)
            assert group_scope == root / "conversations" / account.id / store.chat(first.chat)["chat_key"] / "bridge-scope.json"
            assert group_scope.is_file()
            data = json.loads(group_scope.read_text(encoding="utf-8"))
            assert {"scope", "resources"} <= set(data)
            assert set(data["resources"]) == {"repo-files"}
            assert set(data["scope"]["resources"]) == {"repo-files"}
            encoded = json.dumps(data, ensure_ascii=False)
            assert repo.as_posix() in encoded
            call = opencode.calls[-1]
            prompt = call["text"]
            assert prompt.splitlines()[0] == "同群用户一"
            assert '企微群聊「项目讨论」｜本轮发言人：同名成员（企微 user id：user-a）。' in prompt
            assert "群成员" not in prompt and "不同编号" not in prompt
            assert "历史消息未带发言人标注的作者未知" in prompt
            assert_prompt_reference(prompt, group_scope)
            for marker in ("repo-files", "repo-switch", repo.as_posix(), "读取示例仓库里的代码和文档"):
                assert marker not in prompt
            assert effect(call["permissions"], "shell", "git switch test") == "deny"
            assert effect(call["permissions"], "read", f"{repo}/*") == "allow"

            content_before = group_scope.read_bytes()
            os.utime(group_scope, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
            mtime_before = group_scope.stat().st_mtime_ns
            second = InboundMessage(account.id, "g-b", "group", "team", "user-b", "同群用户二")
            await dispatch(bridge, account, second)
            assert session_scope_file(bridge, account, second) == group_scope
            assert group_scope.read_bytes() == content_before
            assert group_scope.stat().st_mtime_ns == mtime_before
            call = opencode.calls[-1]
            assert call["session_id"] == first_session
            assert call["text"].splitlines()[0] == "同群用户二"
            assert '企微群聊「项目讨论」｜本轮发言人：同名成员（企微 user id：user-b）。' in call["text"]
            assert "群成员" not in call["text"] and "不同编号" not in call["text"]
            assert "user id：user-b" in call["text"]
            assert_prompt_reference(call["text"], group_scope)
            for marker in ("repo-files", "repo-switch", repo.as_posix()):
                assert marker not in call["text"]
            assert effect(call["permissions"], "shell", "git switch test") == "deny"

            private_a = InboundMessage(account.id, "p-a", "single", "user-a", "user-a", "私聊用户一")
            await dispatch(bridge, account, private_a)
            private_scope = session_scope_file(bridge, account, private_a)
            assert private_scope != group_scope and private_scope.is_file()
            private_data = json.loads(private_scope.read_text(encoding="utf-8"))
            assert set(private_data["resources"]) == {"repo-files", "repo-switch"}
            assert set(private_data["scope"]["resources"]) == {"repo-files", "repo-switch"}
            call = opencode.calls[-1]
            assert call["text"].splitlines()[0] == "私聊用户一"
            assert '企微私聊｜本轮发言人：同名成员（企微 user id：user-a）。' in call["text"]
            assert "项目讨论" not in call["text"]
            assert_prompt_reference(call["text"], private_scope)
            for marker in ("repo-files", "repo-switch", repo.as_posix()):
                assert marker not in call["text"]
            assert effect(call["permissions"], "shell", "git switch test") == "allow"

            private_b = InboundMessage(account.id, "p-b", "single", "user-b", "user-b", "私聊用户二")
            await dispatch(bridge, account, private_b)
            private_b_scope = session_scope_file(bridge, account, private_b)
            assert private_b_scope not in {group_scope, private_scope}
            private_b_data = json.loads(private_b_scope.read_text(encoding="utf-8"))
            assert set(private_b_data["resources"]) == set()
            assert set(private_b_data["scope"]["resources"]) == set()
            call = opencode.calls[-1]
            assert call["text"].splitlines()[0] == "私聊用户二"
            assert_prompt_reference(call["text"], private_b_scope)
            assert effect(call["permissions"], "shell", "git switch test") == "deny"

            store.set_access_override(account.id, "group", "team", RoleBinding(role="repo-investigation"))
            del account.user_names["user-b"]
            third = InboundMessage(account.id, "g-c", "group", "team", "user-b", "同群更新角色",
                                   quote_text="引用标记保持")
            third_task = await dispatch(bridge, account, third)
            third_session = opencode.calls[-1]["session_id"]
            assert group_scope.stat().st_mtime_ns != mtime_before
            updated = json.loads(group_scope.read_text(encoding="utf-8"))
            assert set(updated["resources"]) == {"repo-files", "repo-switch"}
            assert set(updated["scope"]["resources"]) == {"repo-files", "repo-switch"}
            assert group_scope.read_bytes() != content_before
            call = opencode.calls[-1]
            assert call["text"].splitlines()[0] == "同群更新角色"
            assert '企微群聊「项目讨论」｜本轮发言人：企微用户（企微 user id：user-b）。' in call["text"]
            assert "引用标记保持" in call["text"]
            assert_prompt_reference(call["text"], group_scope)
            for marker in ("repo-files", "repo-switch", repo.as_posix()):
                assert marker not in call["text"]
            assert effect(call["permissions"], "shell", "git switch test") == "allow"
            updated_mtime = group_scope.stat().st_mtime_ns

            updated_bytes = group_scope.read_bytes()
            calls_before = len(opencode.calls)
            store.set_access_override(account.id, "group", "team", RoleBinding(role="reader"))
            fourth = InboundMessage(account.id, "g-d", "group", "team", "user-a", "同群恢复角色")
            assert bridge.receive(fourth)
            fourth_row = store.db.execute(
                "SELECT * FROM inbox WHERE account_id=? AND message_id=?", (account.id, fourth.message_id)
            ).fetchone()
            assert fourth_row is not None
            await bridge.admit(account, fourth_row)
            fourth_task = store.db.execute(
                "SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.seq=?", (fourth_row["seq"],)
            ).fetchone()
            if fourth_task is not None:
                await bridge.execute_task(account, fourth_task)
                assert store.state(fourth_task["id"]) == "failed"
            else:
                reason = store.db.execute("SELECT reason FROM inbox WHERE seq=?", (fourth_row["seq"],)).fetchone()
                assert reason is not None and reason["reason"] != "accepted"
            assert len(opencode.calls) == calls_before
            assert group_scope.read_bytes() == updated_bytes
            assert group_scope.stat().st_mtime_ns == updated_mtime
            assert first_task["session_id"] == third_task["session_id"] == first_session == third_session
        finally:
            store.close()
    asyncio.run(scenario())

def test_quote_and_continuation_keep_scope_file_and_first_line(tmp_path):
    async def scenario():
        account = sample_account().model_copy(update={"secret": "test-secret"})
        root, _ = configure_sample(account, tmp_path)
        config = Config(data_root=str(root), accounts=[account])
        store = Store(tmp_path / "bridge.sqlite")
        opencode = RecordingOpenCode()
        try:
            store.register([account])
            bridge = Bridge(config, store, AllowReviewer(), opencode)
            quoted = InboundMessage(account.id, "quote-message", "group", "team", "person", "原始问题",
                                    quote_text="引用中的上下文不能丢")
            parent = await dispatch(bridge, account, quoted)
            assert parent["parent_id"] is None
            scope = session_scope_file(bridge, account, quoted)
            parent_call = opencode.calls[-1]
            assert parent_call["text"].splitlines()[0] == "原始问题"
            assert "企微群聊｜本轮发言人：企微用户（企微 user id：person）。" in parent_call["text"]
            assert "群成员" not in parent_call["text"]
            assert "引用中的上下文不能丢" in parent_call["text"]
            assert_prompt_reference(parent_call["text"], scope)
            before = scope.read_bytes()
            os.utime(scope, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
            before_mtime = scope.stat().st_mtime_ns
            continued = InboundMessage(account.id, "continue-message", "group", "team", "person",
                                       f"/继续 {parent['id']} 接着整理")
            child = await dispatch(bridge, account, continued)
            assert child["parent_id"] == parent["id"]
            assert child["request_text"] == "接着整理"
            assert set(json.loads(child["decision"])) == {"resources", "reason_code"}
            assert scope.read_bytes() == before and scope.stat().st_mtime_ns == before_mtime
            child_call = opencode.calls[-1]
            assert child_call["text"].splitlines()[0] == "接着整理"
            assert "企微群聊｜本轮发言人：企微用户（企微 user id：person）。" in child_call["text"]
            assert "群成员" not in child_call["text"]
            assert_prompt_reference(child_call["text"], scope)
        finally:
            store.close()

    asyncio.run(scenario())


def test_reply_style_version_follows_file_changes_in_reused_session(tmp_path):
    async def scenario():
        path = tmp_path.resolve() / "default_reply_style.md"
        account = sample_account().model_copy(update={"secret": "test-secret", "default_reply_style_markdown_path": str(path)})
        root, _ = configure_sample(account, tmp_path)
        config = Config(data_root=str(root), accounts=[account])
        store = Store(tmp_path / "bridge.sqlite")
        opencode = RecordingOpenCode()
        try:
            store.register([account])
            bridge = Bridge(config, store, AllowReviewer(), opencode)

            async def send(message_id):
                message = InboundMessage(account.id, message_id, "group", "team", "person", "你好")
                await dispatch(bridge, account, message)
                call = opencode.calls[-1]
                return message, call, session_scope_file(bridge, account, message)

            message, call, scope = await send("m1")
            prompt = call["text"]
            assert path.as_posix() not in prompt
            assert_prompt_reference(prompt, scope)
            assert "默认" in prompt
            session_id = opencode.session_id

            content = "这段个人风格正文不会写进委托"
            path.write_text(content, encoding="utf-8")
            message, call, scope = await send("m2")
            prompt = call["text"]
            style_refs = assert_prompt_reference(prompt, path)
            assert opencode.session_id == session_id
            assert content not in prompt
            for action, expected in (("read", "allow"), ("edit", "deny"), ("apply_patch", "deny")):
                assert effect(call["permissions"], action, path.as_posix()) == expected
            relative = "../../../../default_reply_style.md"
            for action, expected in (("read", "allow"), ("edit", "deny"), ("apply_patch", "deny")):
                for resource, expected_effect in ((relative, expected), ("../../../../other.md", "deny")):
                    assert effect(call["permissions"], action, resource) == expected_effect

            scope_bytes = scope.read_bytes()
            os.utime(scope, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
            scope_mtime = scope.stat().st_mtime_ns
            message, call, scope = await send("m3")
            assert set(assert_prompt_reference(call["text"], path)) == set(style_refs)
            assert_prompt_reference(call["text"], scope)
            assert scope.read_bytes() == scope_bytes and scope.stat().st_mtime_ns == scope_mtime

            updated = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(updated, updated))
            message, call, scope = await send("m4")
            latest_refs = assert_prompt_reference(call["text"], path)
            assert set(latest_refs).isdisjoint(style_refs)
            assert opencode.session_id == session_id

            path.unlink()
            message, call, scope = await send("m5")
            prompt = call["text"]
            assert path.as_posix() not in prompt
            assert opencode.session_id == session_id
            assert all(rule["resource"] != path.as_posix() for rule in call["permissions"])
            assert "默认" in prompt
        finally:
            store.close()
    asyncio.run(scenario())
