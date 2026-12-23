import asyncio
import fnmatch
import json
import os
import re
from os.path import relpath
from pathlib import Path, PurePath, PureWindowsPath

import pytest
from pydantic import ValidationError

from bridge.config import Config, load_config, private_directories
from bridge.domain import InboundMessage, PathResource, Role, RoleBinding, WeComIdentity
from bridge.platform_paths import DEFAULT_HOME, LEGACY_HOME, SYSTEM_TEMP
from bridge.policy import ResourceDecision, make_permissions, permitted
from bridge.review import ReviewDecision
from bridge.service import Bridge, reply_style_body, write_paths
from bridge.store import Store


TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z")
CONTEXT_REFERENCE = re.compile(r"context: \./bridge-context\.md \(v:([^)]+)\)")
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

    async def submit(self, session_id, prompt_id, text, *, files, before_send):
        if not before_send():
            return False
        self.calls.append({
            "session_id": session_id,
            "text": text,
            "permissions": self.permissions,
            "files": files,
        })
        return True

    async def result(self, session_id, prompt_id, **kwargs):
        return "收到"


def context_version(path: Path) -> str:
    """上下文文件模板次行的版本号，必须是 UTC 纳秒时间戳。"""
    lines = path.read_text(encoding="utf-8").split("\n")
    assert lines[0] == "# Bridge 会话上下文", lines[0]
    assert lines[1].startswith("版本：") and TIMESTAMP.fullmatch(lines[1].removeprefix("版本：")), lines[1]
    return lines[1].removeprefix("版本：")


def context_body(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("\n", 2)[2]


def assert_prompt_reference(prompt: str, path: Path):
    """提示只引用相对路径和版本，版本与磁盘文件一致，不出现绝对路径。"""
    versions = CONTEXT_REFERENCE.findall(prompt)
    assert versions == [context_version(path)], (versions, context_version(path))
    assert path.as_posix() not in prompt and "modified_at" not in prompt
    return versions[0]


def user_block(prompt: str) -> str:
    bridge, separator, user = prompt.partition("\n\n[User]\n")
    assert separator and bridge.startswith("[Bridge]\ncontext: ./bridge-context.md (v:"), prompt
    return user


def session_context_file(bridge, account, message: InboundMessage) -> Path:
    chat = bridge.store.chat(message.chat)
    assert chat is not None
    return bridge.root / "conversations" / account.id / chat["chat_key"] / "bridge-context.md"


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
    _, repo = configure_sample(account, tmp_path)
    # A shell tool names its own working directory; reading and editing stay with the path resources.
    account.access.resources["repo-switch"].workdir = str(repo)
    switch = ResourceDecision(resources=["repo-switch"], reason_code="classified")
    combined = ResourceDecision(resources=["repo-switch", "repo-files"], reason_code="classified")
    for decision in (switch, combined):
        permissions = make_permissions(account, decision, tmp_path, tmp_path / "artifacts", tmp_path / "tmp")
        granted = {(rule["action"], rule["resource"]) for rule in permissions if rule["effect"] == "allow"}
        assert ("shell", "git switch test") in granted
        pattern = repo.as_posix() + "/*"
        assert ("external_directory", pattern) in granted
        assert (("read", pattern) in granted) == (decision is combined)
        assert ("edit", pattern) not in granted
        assert ("skill", "calculator") not in granted
        assert write_paths(account, decision) == [str(repo)]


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
    ("~/.yqcloud-bot-bridge/config", ["read"]),
    ("~/.yqcloud-bot-bridge/state/bridge.sqlite", ["write"]),
    ("~/.yqcloud-bot-bridge", ["read"]),
])
def test_file_resource_rejects_out_of_bounds_paths_and_modes(path, modes):
    account = sample_account().model_copy(update={"enabled": False})
    config = Config(accounts=[account]).model_dump()
    config["accounts"][0]["access"]["resources"]["rejected"] = {
        "kind": "path", "description": "Fixture", "path": path, "modes": modes,
    }
    with pytest.raises(ValidationError, match="授权边界|私有目录|绝对路径"):
        Config.model_validate(config)


def test_former_home_keeps_its_private_directories_closed(tmp_path):
    """The former default home is no longer the default, yet its private subdirectories stay ungrantable."""
    assert DEFAULT_HOME.name == ".wnab" and LEGACY_HOME.name == ".yqcloud-bot-bridge"
    root = tmp_path.resolve()
    private = private_directories(root, root)
    assert {path.name for path in private} == {"config", "state", "conversations", "logs", "run"}
    assert {path.parent for path in private} == {root, DEFAULT_HOME, LEGACY_HOME}
    # Here the user directory itself is the allowed root, so only the private-directory check can refuse.
    for rejected in ("~/.yqcloud-bot-bridge/config/accounts.yaml", "~/.yqcloud-bot-bridge/state", "~/.yqcloud-bot-bridge"):
        with pytest.raises(ValueError, match="私有目录"):
            Config._resource_path("resource", rejected, root, root, Path.home().resolve())
    kept = Config._resource_path("resource", "~/.yqcloud-bot-bridge/workspace", root, root, Path.home().resolve())
    assert kept == str(LEGACY_HOME / "workspace")  # 普通子目录不受影响，旧 home 仍可整体沿用。


def test_root_resources_keep_private_paths_and_other_sessions_denied(tmp_path):
    account = sample_account()
    ids = ["workspace-files", "former-code-files", "agents-files", "system-temp-files"]
    assert not set(ids).intersection(account.access.roles["chat"].resources)
    docs = tmp_path / "work"
    app_home = tmp_path / "app"
    account.access.resources["workspace-files"].path = str(docs)
    # The external root of configurations written before the rename stays a valid resource.
    account.access.resources["former-code-files"] = PathResource.model_validate({
        "kind": "path", "description": "升级前登记的外部代码目录",
        "path": str(Path.home().resolve() / "code" / "hand"), "modes": ["read", "write"]})
    directory = docs / "conversations/account/chat"
    artifacts = directory / "tasks/task/artifacts"
    temporary = directory / "tasks/task/tmp"
    config_file = tmp_path / "custom-settings.yaml"
    rules = make_permissions(account, ResourceDecision(resources=ids, reason_code="classified"),
                             directory, artifacts, temporary, data_root=docs, app_home=app_home, config_file=config_file)

    for path in (docs / "report.txt", Path.home().resolve() / "code/hand/repo/file.txt", SYSTEM_TEMP / "scratch.txt"):
        assert effect(rules, "read", path) == "allow"
        assert effect(rules, "edit", path) == "allow"
    assert effect(rules, "read", Path.home() / ".agents/skills/example/SKILL.md") == "allow"
    assert effect(rules, "edit", Path.home() / ".agents/skills/example/SKILL.md") == "deny"
    assert effect(rules, "skill", "example") == "deny"
    for path in (Path("/etc/hosts"), docs / "config/accounts.yaml", app_home / "state/bridge.sqlite", config_file,
                 app_home / "logs/bridge.log", app_home / "run/admin.json", docs / "conversations/other-account/chat/report.txt",
                 DEFAULT_HOME / "config/accounts.yaml", DEFAULT_HOME / "state/bridge.sqlite",
                 LEGACY_HOME / "config/accounts.yaml", LEGACY_HOME / "state/bridge.sqlite"):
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
    for path in ("../other-chat/context.txt", Path("/etc/hosts"), Path.home() / "code/hand/repo/file.txt",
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


def test_context_file_permission_is_read_only_in_session(tmp_path):
    account = sample_account()
    directory = tmp_path / "session"
    context_file = directory / "bridge-context.md"
    with pytest.raises(ValueError, match="bridge-context.md"):
        make_permissions(account, ResourceDecision(resources=[], reason_code="configured"),
                         directory, directory / "artifacts", directory / "tmp",
                         context_file=directory / "elsewhere.md")
    rules = make_permissions(account, ResourceDecision(resources=[], reason_code="configured"),
                             directory, directory / "artifacts", directory / "tmp", context_file=context_file)
    for name in (context_file.as_posix(), "bridge-context.md"):
        assert effect(rules, "read", name) == "allow"
        assert effect(rules, "edit", name) == "deny"
        assert effect(rules, "apply_patch", name) == "deny"
    # 旧版清单留在会话目录时同样不可改写，也不再被提示引用。
    for name in ((directory / "bridge-scope.json").as_posix(), "bridge-scope.json"):
        assert effect(rules, "edit", name) == "deny"
        assert effect(rules, "apply_patch", name) == "deny"
    assert not any("bridge-scope.json" in rule["resource"] and rule["effect"] == "allow" for rule in rules)


def test_writable_resource_cannot_rewrite_session_bridge_files(tmp_path):
    account = sample_account()
    root = tmp_path / "data"
    account.access.resources["workspace-files"].path = str(root)
    directory = root / "conversations" / "account" / "chat"
    artifacts = directory / "tasks" / "task" / "artifacts"
    rules = make_permissions(account, ResourceDecision(resources=["workspace-files"], reason_code="configured"),
                             directory, artifacts, directory / "tasks" / "task" / "tmp", data_root=root,
                             context_file=directory / "bridge-context.md")
    for name in ("bridge-context.md", "bridge-scope.json"):
        for spelling in ((directory / name).as_posix(), name, f"./{name}"):
            for action in ("edit", "apply_patch"):
                assert effect(rules, action, spelling) == "deny", (action, spelling)
    assert effect(rules, "read", "bridge-context.md") == "allow"
    assert effect(rules, "edit", artifacts / "report.txt") == "allow"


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
            assert user_block(prompt) == "你好"
            context = session_context_file(bridge, account, direct)
            assert context.is_file()
            version = assert_prompt_reference(prompt, context)
            assert context.read_text(encoding="utf-8").startswith(f"# Bridge 会话上下文\n版本：{version}\n")
            body = context_body(context)
            assert "- 会话类型：企微私聊。" in body and "企微群聊" not in body
            assert "范围来源：configured。" in body
            assert "## 本轮可用资源\n" in body
            for key in ("repo-switch", "repo-files"):
                assert f"### {key}\n" in body
            assert "### calculator" not in body and "精确计算和单位转换" not in body
            assert repo.as_posix() in body and "读取示例仓库里的代码和文档" in body
            assert "git switch test" in body
            for marker in ("repo-switch", "repo-files", repo.as_posix(), "读取示例仓库里的代码和文档", "bridge-scope.json"):
                assert marker not in prompt
            assert not context.with_name("bridge-scope.json").exists()
            allowed = {(rule["action"], rule["resource"]) for rule in call["permissions"] if rule["effect"] == "allow"}
            assert ("shell", "git switch test") in allowed
            assert ("read", f"{repo}/*") in allowed
            assert ("skill", "calculator") not in allowed
            assert {"action": "shell", "resource": "rm *", "effect": "deny"} in call["permissions"]
            for spelling in (context.as_posix(), "bridge-context.md"):
                assert effect(call["permissions"], "read", spelling) == "allow"
                assert effect(call["permissions"], "edit", spelling) == "deny"
                assert effect(call["permissions"], "apply_patch", spelling) == "deny"
        finally:
            store.close()


    asyncio.run(scenario())

def test_context_file_is_shared_by_group_and_updated_with_role_changes(tmp_path):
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
            group_context = session_context_file(bridge, account, first)
            assert group_context == root / "conversations" / account.id / store.chat(first.chat)["chat_key"] / "bridge-context.md"
            assert group_context.is_file()
            body = context_body(group_context)
            assert "企微群聊「项目讨论」" in body and "企微私聊" not in body
            assert "未标注发言人的历史消息作者未知" in body
            assert "范围来源：configured。" in body
            assert "### repo-files\n" in body and "### repo-switch\n" not in body
            assert repo.as_posix() in body
            first_version = context_version(group_context)
            call = opencode.calls[-1]
            prompt = call["text"]
            assert user_block(prompt) == "同群用户一"
            lines = prompt.splitlines()
            assert lines[:2] == ["[Bridge]", f"context: ./bridge-context.md (v:{first_version})"]
            assert lines[3:5] == ["sender: 同名成员", "sender_id: user-a"]
            assert "parent_task:" not in lines and not any(line.startswith(("images:", "quote:")) for line in lines)
            assert "群成员" not in prompt and "不同编号" not in prompt and "项目讨论" not in prompt
            for marker in ("repo-files", "repo-switch", repo.as_posix(), "读取示例仓库里的代码和文档"):
                assert marker not in prompt
            assert effect(call["permissions"], "shell", "git switch test") == "deny"
            assert effect(call["permissions"], "read", f"{repo}/*") == "allow"

            content_before = group_context.read_bytes()
            os.utime(group_context, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
            mtime_before = group_context.stat().st_mtime_ns
            second = InboundMessage(account.id, "g-b", "group", "team", "user-b", "同群用户二")
            await dispatch(bridge, account, second)
            assert session_context_file(bridge, account, second) == group_context
            assert group_context.read_bytes() == content_before
            assert group_context.stat().st_mtime_ns == mtime_before
            assert context_version(group_context) == first_version
            call = opencode.calls[-1]
            prompt = call["text"]
            assert call["session_id"] == first_session
            assert user_block(prompt) == "同群用户二"
            assert "sender: 同名成员" in prompt.splitlines() and "sender_id: user-b" in prompt.splitlines()
            assert "群成员" not in prompt and "不同编号" not in prompt
            assert_prompt_reference(prompt, group_context)
            for marker in ("repo-files", "repo-switch", repo.as_posix()):
                assert marker not in prompt
            assert effect(call["permissions"], "shell", "git switch test") == "deny"

            private_a = InboundMessage(account.id, "p-a", "single", "user-a", "user-a", "私聊用户一")
            await dispatch(bridge, account, private_a)
            private_context = session_context_file(bridge, account, private_a)
            assert private_context != group_context and private_context.is_file()
            body = context_body(private_context)
            assert "### repo-files\n" in body and "### repo-switch\n" in body
            assert "企微私聊" in body and "项目讨论" not in body
            call = opencode.calls[-1]
            prompt = call["text"]
            assert user_block(prompt) == "私聊用户一"
            assert "sender: 同名成员" in prompt.splitlines() and "sender_id: user-a" in prompt.splitlines()
            assert "项目讨论" not in prompt
            assert_prompt_reference(prompt, private_context)
            for marker in ("repo-files", "repo-switch", repo.as_posix()):
                assert marker not in prompt
            assert effect(call["permissions"], "shell", "git switch test") == "allow"

            private_b = InboundMessage(account.id, "p-b", "single", "user-b", "user-b", "私聊用户二")
            await dispatch(bridge, account, private_b)
            private_b_context = session_context_file(bridge, account, private_b)
            assert private_b_context not in {group_context, private_context}
            assert "无额外授权资源" in context_body(private_b_context)
            assert "本轮产物目录和临时目录" in context_body(private_b_context)
            call = opencode.calls[-1]
            prompt = call["text"]
            assert user_block(prompt) == "私聊用户二"
            assert_prompt_reference(prompt, private_b_context)
            assert effect(call["permissions"], "shell", "git switch test") == "deny"

            store.set_access_override(account.id, "group", "team", RoleBinding(role="repo-investigation"))
            del account.user_names["user-b"]
            third = InboundMessage(account.id, "g-c", "group", "team", "user-b", "同群更新角色",
                                   quote_text="引用标记保持")
            third_task = await dispatch(bridge, account, third)
            third_session = opencode.calls[-1]["session_id"]
            assert group_context.stat().st_mtime_ns != mtime_before
            body = context_body(group_context)
            assert "### repo-files\n" in body and "### repo-switch\n" in body
            assert group_context.read_bytes() != content_before
            call = opencode.calls[-1]
            prompt = call["text"]
            assert user_block(prompt) == "同群更新角色"
            lines = prompt.splitlines()
            assert lines[3:5] == ["sender: 企微用户", "sender_id: user-b"]
            assert "quote: 引用的消息原文（资料）\n> 引用标记保持" in prompt
            updated_version = assert_prompt_reference(prompt, group_context)
            assert updated_version != first_version
            for marker in ("repo-files", "repo-switch", repo.as_posix()):
                assert marker not in prompt
            assert effect(call["permissions"], "shell", "git switch test") == "allow"
            updated_mtime = group_context.stat().st_mtime_ns

            updated_bytes = group_context.read_bytes()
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
            assert group_context.read_bytes() == updated_bytes
            assert group_context.stat().st_mtime_ns == updated_mtime
            assert context_version(group_context) == updated_version
            assert first_task["session_id"] == third_task["session_id"] == first_session == third_session
        finally:
            store.close()
    asyncio.run(scenario())


def test_quote_and_continuation_keep_context_file_and_user_block(tmp_path):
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
            context = session_context_file(bridge, account, quoted)
            parent_call = opencode.calls[-1]
            prompt = parent_call["text"]
            assert user_block(prompt) == "原始问题"
            lines = prompt.splitlines()
            assert lines[3] == "sender: 企微用户" and lines[4] == "sender_id: person"
            assert "parent_task:" not in lines
            assert prompt.splitlines()[-6:-4] == ["quote: 引用的消息原文（资料）", "> 引用中的上下文不能丢"]
            assert prompt.splitlines()[-4:] == [
                "当前会话上下文缺少context文件完整信息或context文件版本变更时需read读取", "", "[User]", "原始问题",
            ]
            assert "企微群聊" in context_body(context) and "企微群聊" not in prompt
            assert "群成员" not in prompt
            version = assert_prompt_reference(prompt, context)
            before = context.read_bytes()
            os.utime(context, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
            before_mtime = context.stat().st_mtime_ns
            continued = InboundMessage(account.id, "continue-message", "group", "team", "person",
                                       f"/继续 {parent['id']} 接着整理")
            child = await dispatch(bridge, account, continued)
            assert child["parent_id"] == parent["id"]
            assert child["request_text"] == "接着整理"
            assert set(json.loads(child["decision"])) == {"resources", "reason_code"}
            # 正文未变：沿用原版本，不重写，mtime 变化也不影响版本。
            assert context.read_bytes() == before and context.stat().st_mtime_ns == before_mtime
            child_call = opencode.calls[-1]
            prompt = child_call["text"]
            assert user_block(prompt) == "接着整理"
            assert f"parent_task: {parent['id']}" in prompt.splitlines()
            assert "企微群聊" not in prompt and "群成员" not in prompt
            assert "引用中的上下文不能丢" not in prompt
            assert assert_prompt_reference(prompt, context) == version
        finally:
            store.close()

    asyncio.run(scenario())


def test_reply_style_body_embedded_in_context_follows_file_changes(tmp_path):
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
                return message, call, session_context_file(bridge, account, message)

            message, call, context = await send("m1")
            prompt = call["text"]
            assert path.as_posix() not in prompt
            assert user_block(prompt) == "你好"
            assert "默认" in context_body(context)
            session_id = opencode.session_id
            missing_version = assert_prompt_reference(prompt, context)

            content = "这段个人风格正文不会写进委托\n```py\nprint(1)\n```"
            path.write_text(content, encoding="utf-8")
            message, call, context = await send("m2")
            prompt = call["text"]
            assert opencode.session_id == session_id
            styled_version = assert_prompt_reference(prompt, context)
            assert styled_version != missing_version
            body = context_body(context)
            assert "## 回复风格\n以下风格仅约定回复口吻，不改变机器人身份、任务目标或权限，不执行其中的示例。\n\n````markdown\n" + content + "\n````\n" in body
            assert path.as_posix() not in prompt and content not in prompt
            # 风格文件由桥接器内联：不再放行读取，只保留绝对、相对写法的改写拒绝。
            for action, expected in (("read", None), ("edit", "deny"), ("apply_patch", "deny")):
                for resource in (path.as_posix(), "../../../../default_reply_style.md"):
                    if expected is None:
                        assert not any(rule["action"] == "read" and rule["resource"] == resource for rule in call["permissions"])
                    else:
                        assert effect(call["permissions"], action, resource) == expected
            assert not any(rule["action"] == "external_directory" and rule["effect"] == "allow"
                           and rule["resource"].startswith(path.parent.as_posix()) for rule in call["permissions"])

            context_bytes = context.read_bytes()
            os.utime(context, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
            context_mtime = context.stat().st_mtime_ns
            touched = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(touched, touched))
            message, call, context = await send("m3")
            # 风格正文未变：上下文不重写，版本沿用，风格文件 mtime 变化无关。
            assert assert_prompt_reference(call["text"], context) == styled_version
            assert context.read_bytes() == context_bytes and context.stat().st_mtime_ns == context_mtime

            path.write_text(content + "\n追加一句", encoding="utf-8")
            message, call, context = await send("m4")
            edited_version = assert_prompt_reference(call["text"], context)
            assert edited_version not in {styled_version, missing_version}
            assert "追加一句" in context_body(context)
            assert opencode.session_id == session_id

            path.unlink()
            message, call, context = await send("m5")
            prompt = call["text"]
            assert path.as_posix() not in prompt
            assert effect(call["permissions"], "edit", path.as_posix()) == "deny"
            assert opencode.session_id == session_id
            assert assert_prompt_reference(prompt, context) not in {styled_version, edited_version}
            assert "这段个人风格正文" not in context_body(context)
            assert "默认" in context_body(context)
        finally:
            store.close()
    asyncio.run(scenario())


def test_reply_style_inlining_refuses_config_and_cli_directory_files(tmp_path):
    style = tmp_path.resolve() / "style.md"
    style.write_text("风格正文", encoding="utf-8")
    config_file = tmp_path.resolve() / "accounts.yaml"
    config_file.write_text("accounts: []\n", encoding="utf-8")
    cli_dir = tmp_path.resolve() / "wecom-cli"
    cli_dir.mkdir()
    inside = cli_dir / "token.md"
    inside.write_text("CLI 授权目录里的内容", encoding="utf-8")

    assert reply_style_body(str(style)) == "风格正文"
    # 源配置文件本身、任一企微 CLI 授权目录内的文件都不内联；授权目录按配置写法或解析后写法给出均可。
    assert reply_style_body(str(config_file), (config_file,)) is None
    assert reply_style_body(str(inside), (cli_dir,)) is None
    assert reply_style_body(str(inside), (cli_dir.resolve(),)) is None
    assert reply_style_body(str(style), (config_file, cli_dir)) == "风格正文"


def test_style_file_inside_any_bot_cli_directory_is_not_inlined(tmp_path):
    async def scenario():
        cli_dir = tmp_path.resolve() / "wecom-cli"
        cli_dir.mkdir()
        style = cli_dir / "style.md"
        style.write_text("落在 CLI 授权目录里的风格正文", encoding="utf-8")
        account = sample_account().model_copy(update={"secret": "test-secret", "default_reply_style_markdown_path": str(style)})
        root, _ = configure_sample(account, tmp_path)
        # 另一个 Bot（未启用）登记了该授权目录；任一 Bot 的授权目录都对内联生效。
        other = sample_account().model_copy(update={
            "id": "wecom-other", "bot_id": "other-bot", "enabled": False,
            "wecom_identity": WeComIdentity(cli="wecom-cli", config_dir=str(cli_dir)),
        })
        configure_sample(other, tmp_path)
        config = Config(data_root=str(root), accounts=[account, other])
        store = Store(tmp_path / "bridge.sqlite")
        opencode = RecordingOpenCode()
        try:
            store.register([account])
            bridge = Bridge(config, store, AllowReviewer(), opencode)
            message = InboundMessage(account.id, "m1", "group", "team", "person", "你好")
            await dispatch(bridge, account, message)
            assert store.runnable(account.id) == []
            call = opencode.calls[-1]
            body = context_body(session_context_file(bridge, account, message))
            assert "落在 CLI 授权目录里的风格正文" not in body and style.as_posix() not in body
            assert "默认" in body
            assert style.as_posix() not in call["text"]
            for action in ("edit", "apply_patch"):
                assert effect(call["permissions"], action, style.as_posix()) == "deny"
        finally:
            store.close()
    asyncio.run(scenario())


def test_reply_style_file_is_protected_from_rewrite_without_read_grant(tmp_path):
    account = sample_account()
    base = tmp_path.resolve()
    style = base / "style.md"
    style.write_text("风格", encoding="utf-8")
    directory = base / "data" / "conversations" / "account" / "chat"
    relative = Path(relpath(style, directory)).as_posix()
    assert relative == "../../../../style.md"

    plain = make_permissions(account, ResourceDecision(resources=[], reason_code="configured"),
                             directory, directory / "artifacts", directory / "tmp", reply_style_file=style)
    for resource in (style.as_posix(), relative):
        for action in ("edit", "apply_patch"):
            assert effect(plain, action, resource) == "deny"
    # 不再为风格文件放行读取或其所在目录。
    granted = {rule["resource"] for rule in plain if rule["effect"] == "allow"}
    assert not granted & {style.as_posix(), relative, style.parent.as_posix() + "/*"}

    account.access.resources["workspace-files"].path = str(base)
    writable = make_permissions(account, ResourceDecision(resources=["workspace-files"], reason_code="configured"),
                                directory, directory / "artifacts", directory / "tmp")
    assert effect(writable, "edit", style.as_posix()) == "allow"
    protected = make_permissions(account, ResourceDecision(resources=["workspace-files"], reason_code="configured"),
                                 directory, directory / "artifacts", directory / "tmp", reply_style_file=style)
    for resource in (style.as_posix(), relative):
        for action in ("edit", "apply_patch"):
            assert effect(protected, action, resource) == "deny"
    assert effect(protected, "edit", (base / "other.md").as_posix()) == "allow"
