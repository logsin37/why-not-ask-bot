import asyncio
import fnmatch
import json
from pathlib import Path, PurePath, PureWindowsPath

import httpx
import pytest
from pydantic import ValidationError

from bridge.config import Config, load_config
from bridge.domain import InboundMessage, RoleBinding
from bridge.platform_paths import SYSTEM_TEMP
from bridge.policy import Classifier, ResourceDecision, make_permissions, permitted
from bridge.service import Bridge, write_paths
from bridge.store import Store


def sample_account():
    config = load_config(Path(__file__).parents[1] / "config/accounts.example.yaml")
    account = config.accounts[0].model_copy(update={"enabled": True})
    return account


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

    def effect(action, value):
        return next(rule["effect"] for rule in reversed(rules)
                    if rule["action"] in (action, "*") and fnmatch.fnmatchcase(value, rule["resource"]))

    assert effect("shell", "git status --short") == "allow"
    assert effect("websearch", "最新 Python 版本") == "allow"
    assert effect("webfetch", "https://example.com/docs") == "allow"
    assert effect("subagent", "explore") == "allow"
    assert effect("subagent", "general") == "deny"
    assert effect("question", "*") == "allow"
    assert effect("execute", "*") == "allow"
    assert effect("generate_image", "opencode/seedream-5.5") == "deny"
    assert effect("glob", "**/*.py") == "deny"
    assert effect("grep", "secret") == "deny"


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

    def effect(action, path):
        value = path.as_posix() if isinstance(path, PurePath) else path
        return next(rule["effect"] for rule in reversed(rules)
                    if rule["action"] in (action, "*") and fnmatch.fnmatchcase(value, rule["resource"]))

    for path in (docs / "report.txt", Path.home().resolve() / "code/projects/repo/file.txt", SYSTEM_TEMP / "scratch.txt"):
        assert effect("read", path) == "allow"
        assert effect("edit", path) == "allow"
    assert effect("read", Path.home() / ".agents/skills/example/SKILL.md") == "allow"
    assert effect("edit", Path.home() / ".agents/skills/example/SKILL.md") == "deny"
    assert effect("skill", "example") == "deny"
    for path in (Path("/etc/hosts"), docs / "config/accounts.yaml", app_home / "state/bridge.sqlite", config_file,
                 app_home / "logs/bridge.log", app_home / "run/admin.json", docs / "conversations/other-account/chat/report.txt"):
        assert effect("read", path) == "deny"
        assert effect("edit", path) == "deny"
    assert effect("read", directory / "notes.txt") == "allow"
    assert effect("edit", artifacts / "report.txt") == "allow"
    assert effect("edit", temporary / "scratch.txt") == "allow"


def test_empty_role_allows_workspace_reads_and_denies_ungranted_paths(tmp_path):
    account = sample_account()
    directory = tmp_path / "conversations/account/chat"
    rules = make_permissions(account, ResourceDecision(resources=[], reason_code="classified"),
                             directory, directory / "artifacts", directory / "tmp", data_root=tmp_path)

    def effect(action, path):
        value = path.as_posix() if isinstance(path, PurePath) else path
        return next(rule["effect"] for rule in reversed(rules)
                    if rule["action"] in (action, "*") and fnmatch.fnmatchcase(value, rule["resource"]))

    assert effect("read", directory / "context.txt") == "allow"
    assert effect("read", "context.txt") == "allow"
    assert effect("edit", directory / "context.txt") == "deny"
    assert effect("execute", "*") == "deny"
    for path in ("../other-chat/context.txt", Path("/etc/hosts"), Path.home() / "code/projects/repo/file.txt",
                 Path.home() / ".agents/skills/example/SKILL.md", SYSTEM_TEMP / "unrequested.txt"):
        assert effect("read", path) == "deny"
        assert effect("edit", path) == "deny"


def test_windows_drive_paths_are_denied_unless_in_the_session():
    account = sample_account()
    directory = PureWindowsPath("C:/Users/Test User/会话")
    rules = make_permissions(account, ResourceDecision(resources=[], reason_code="classified"),
                             directory, directory / "artifacts", directory / "tmp")

    def read_effect(path):
        return next(rule["effect"] for rule in reversed(rules)
                    if rule["action"] in ("read", "*") and fnmatch.fnmatchcase(path, rule["resource"]))

    assert read_effect("notes.txt") == "allow"
    assert read_effect("C:/Users/Test User/会话/notes.txt") == "allow"
    assert read_effect("D:/other/notes.txt") == "deny"
    assert read_effect("C:other/notes.txt") == "deny"


def test_classifier_can_select_shell_without_legacy_intents():
    account = sample_account()
    account.access.direct_roles["person"] = "repo-investigation"
    message = InboundMessage(account.id, "msg", "single", "person", "person", "切到 test 分支")

    def classify(request):
        payload = json.loads(request.content)
        catalog = json.loads(payload["messages"][1]["content"])["resource_catalog"]
        assert set(catalog) == {"repo-switch", "repo-files"}
        assert catalog["repo-switch"]["action"] == "shell"
        content = '{"resources":["repo-switch"],"reason_code":"classified"}'
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    async def run():
        async with httpx.AsyncClient(base_url="https://test.example", transport=httpx.MockTransport(classify)) as client:
            decision = await Classifier(client, "test").classify(account, message, None)
            assert isinstance(decision, ResourceDecision)
            assert decision.resources == ["repo-switch"]
            assert permitted(account, message, decision)

    asyncio.run(run())


def test_bridge_dispatches_only_resources_selected_for_the_turn(tmp_path):
    class ClassifierStub:
        async def classify(self, account, message, previous):
            return ResourceDecision(resources=["repo-switch"], reason_code="classified")

    class OpenCodeStub:
        async def prepare(self, session_id, directory, model, permissions, owner):
            self.permissions = permissions

        async def submit(self, session_id, prompt_id, text):
            self.prompt = json.loads(text.split("\n", 1)[1])

        async def result(self, session_id, prompt_id):
            return "已切换"

    async def scenario():
        account = sample_account().model_copy(update={"secret": "test-secret"})
        account.access.resources["workspace-files"].path = str(tmp_path / "data")
        account.access.direct_roles["person"] = "repo-investigation"
        config = Config(data_root=str(tmp_path / "data"), accounts=[account])
        store = Store(tmp_path / "bridge.sqlite")
        opencode = OpenCodeStub()
        try:
            store.register([account])
            bridge = Bridge(config, store, ClassifierStub(), opencode)
            group = InboundMessage(account.id, "m1", "group", "team", "person", "切到 test 分支")
            direct = InboundMessage(account.id, "m2", "single", "person", "person", "切到 test 分支")
            assert bridge.receive(group) and bridge.receive(direct)
            for row in store.pending_inbox(account.id):
                await bridge.admit(account, row)

            (task,) = store.runnable(account.id)
            assert task["chat_type"] == "single"
            await bridge.execute_task(account, task)
            assert store.state(task["id"]) == "succeeded"
            assert set(opencode.prompt["resources"]) == {"repo-switch"}
            repo = account.access.resources["repo-files"].path
            allowed = {(rule["action"], rule["resource"]) for rule in opencode.permissions if rule["effect"] == "allow"}
            assert ("shell", "git switch test") in allowed
            assert ("read", f"{repo}/*") not in allowed
        finally:
            store.close()

    asyncio.run(scenario())
