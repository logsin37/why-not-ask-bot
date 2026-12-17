from os.path import relpath
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field

from .config import private_directories
from .platform_paths import DEFAULT_HOME
from .domain import (
    TARGET_INTENTS, Account, Grant, InboundMessage, Intent, Key, McpResource,
    PathResource, Role, RoleBinding, SkillResource, StrictModel, ToolResource,
)

if TYPE_CHECKING:
    from .store import Store


class Decision(StrictModel):
    intents: Annotated[list[Intent], Field(min_length=1, max_length=4)]
    targets: dict[Intent, Annotated[list[Key], Field(min_length=1)]]
    reason_code: Literal["configured", "classified", "complex"]


class ResourceDecision(StrictModel):
    resources: list[Key]
    reason_code: Literal["configured", "classified", "complex"]


def role_for(account: Account | None, message: InboundMessage, store: "Store | None" = None) -> Role | None:
    if not account or not account.enabled or account.id != message.account_id or account.access is None:
        return None
    access = account.access
    if message.chat_type == "single":
        scope, bindings = "user", access.direct_roles
    elif message.chat_type == "group":
        scope, bindings = "group", access.group_roles
    else:
        return None
    binding = store.access_override(account.id, scope, message.chat_id) if store is not None else None
    if isinstance(binding, Grant):
        return None  # Require an explicit role assignment when replacing a legacy binding.
    name = binding.role if binding is not None else bindings.get(message.chat_id, access.default_role)
    if scope == "group" and store is not None:
        member = store.access_override(account.id, "user", message.sender_id)
        if isinstance(member, Grant):
            return None  # The legacy user rule also applied in groups.
    return access.roles.get(name)


def grants_for(account: Account | None, message: InboundMessage, store: "Store | None" = None) -> tuple[Grant, ...]:
    if not account or account.access is not None or not account.enabled or account.id != message.account_id:
        return ()
    database_member = store.access_override(account.id, "user", message.sender_id) if store is not None else None
    if isinstance(database_member, RoleBinding) or database_member is not None and database_member.is_empty():
        return ()
    member = database_member
    if member is None:
        member = account.roles.get(account.members.get(message.sender_id, ""))
    if member is None and account.default_access:
        member = account.default_permissions
    if member is None:
        return ()
    if message.chat_type == "single":
        if account.default_access or database_member is not None or message.chat_id in account.direct_chats:
            return (member,)
    if message.chat_type == "group":
        database_group = store.access_override(account.id, "group", message.chat_id) if store is not None else None
        if isinstance(database_group, RoleBinding) or database_group is not None and database_group.is_empty():
            return ()
        group = database_group if database_group is not None else account.groups.get(message.chat_id)
        if group is not None:
            return member, group
        if account.default_access:
            return member, account.default_permissions
    return ()


def admitted(account: Account | None, message: InboundMessage, store: "Store") -> bool:
    if account is not None and account.access is not None:
        return role_for(account, message, store) is not None
    return bool(grants_for(account, message, store))


def permitted(account: Account, message: InboundMessage, decision: Decision | ResourceDecision,
              store: "Store | None" = None) -> bool:
    if isinstance(decision, ResourceDecision):
        role = role_for(account, message, store)
        requested = set(decision.resources)
        return (role is not None and len(requested) == len(decision.resources)
                and requested.issubset(role.resources) and requested.issubset(account.access.resources))
    if account.access is not None:
        return False
    grants = grants_for(account, message, store)
    intents = set(decision.intents)
    if not grants or len(intents) != len(decision.intents) or intents != decision.targets.keys():
        return False
    return all(len(set(targets)) == len(targets) and
               all(account.allows_target(intent, target) and all(grant.grants(intent, target) for grant in grants)
                   for target in targets)
               for intent, targets in decision.targets.items())


def execution_scope(account: Account, message: InboundMessage, store: "Store") -> Decision | ResourceDecision | None:
    if account.access is not None:
        role = role_for(account, message, store)
        if role is not None:
            return ResourceDecision(resources=sorted(role.resources), reason_code="configured")
        return None

    # Legacy configurations still intersect the member and group grants.
    grants = grants_for(account, message, store)
    if not grants:
        return None
    targets: dict[Intent, list[Key]] = {}
    if all(grant.answer for grant in grants):
        targets["answer"] = ["conversation"]
    for intent in TARGET_INTENTS:
        allowed = [key for key in sorted(account.targets) if account.allows_target(intent, key)
                   and all(grant.grants(intent, key) for grant in grants)]
        if allowed:
            targets[intent] = allowed
    return Decision(intents=list(targets), targets=targets, reason_code="configured") if targets else None


def make_permissions(account: Account, decision: Decision | ResourceDecision, directory: Path,
                     artifacts: Path, temporary: Path, *, data_root: Path | None = None,
                     app_home: Path = DEFAULT_HOME, config_file: Path | None = None,
                     reply_style_file: Path | None = None) -> list[dict]:
    rules = []
    style_paths = []

    def add(action: str, resource: str, effect: str = "allow"):
        rules.append({"action": action, "resource": resource, "effect": effect})

    def path_rules(action: str, path: Path, effect: str = "allow"):
        for resource in (path.as_posix(), path.as_posix().rstrip("/") + "/*"):
            add(action, resource, effect)
        if path != directory and path.is_relative_to(directory):
            relative = path.relative_to(directory).as_posix()
            add(action, relative, effect)
            add(action, relative + "/*", effect)

    def allow_external(path: Path):
        path_rules("external_directory", path)
        if not path.is_dir():
            # OpenCode checks the containing directory before the individual file.
            add("external_directory", path.parent.as_posix().rstrip("/") + "/*")

    add("*", "*", "deny")
    # OpenCode passes location-relative paths for native reads within the workspace.
    add("read", "*")
    add("read", "/*", "deny")
    if directory.drive:
        add("read", "?:*", "deny")  # Drive-qualified paths are not location-relative.
    add("read", "..", "deny")
    add("read", "../*", "deny")
    if isinstance(decision, ResourceDecision):
        for key in decision.resources:
            resource = account.access.resources[key]
            if isinstance(resource, PathResource):
                path = Path(resource.path)
                allow_external(path)
                if "read" in resource.modes:
                    path_rules("read", path)
                if "write" in resource.modes:
                    path_rules("edit", path)
            elif isinstance(resource, SkillResource):
                path = Path(resource.path)
                allow_external(path)
                path_rules("read", path)
                add("skill", resource.skill)
            elif isinstance(resource, ToolResource):
                if resource.workdir is not None:
                    path_rules("external_directory", Path(resource.workdir))
                add(resource.action, resource.pattern)
            elif isinstance(resource, McpResource):
                add(resource.action, "*")
    else:
        add_legacy_permissions(account, decision, add, path_rules, allow_external)
    if reply_style_file is not None:
        style_paths.append(reply_style_file.as_posix())
        if reply_style_file.drive.lower() == directory.drive.lower():
            # OpenCode uses a path relative to the session for reads inside its Git worktree.
            style_paths.append(Path(relpath(reply_style_file, directory)).as_posix())
        for path in style_paths:
            add("read", path)
        add("external_directory", reply_style_file.parent.as_posix().rstrip("/") + "/*")
    for path in private_directories(data_root or app_home, app_home):
        for action in ("read", "edit", "apply_patch", "external_directory"):
            path_rules(action, path, "deny")
    path_rules("read", directory)
    for path in (artifacts, temporary):
        path_rules("edit", path)
        path_rules("apply_patch", path)
    if config_file is not None:
        for action in ("read", "edit", "apply_patch"):
            path_rules(action, config_file, "deny")
    for path in style_paths:
        for action in ("edit", "apply_patch"):
            add(action, path, "deny")
    add("shell", "rm *", "deny")
    for action in ("read", "edit", "apply_patch"):
        for resource in (".env", "*/.env", ".env.*", "*/.env.*", ".git", "*/.git", ".git/*", "*/.git/*"):
            add(action, resource, "deny")
    return rules


def add_legacy_permissions(account: Account, decision: Decision, add, allow_path, allow_external):
    for target_id in sorted(set(decision.targets.get("code_read", []) + decision.targets.get("code_edit", []))):
        target = Path(account.targets[target_id].path)
        allow_external(target)
        allow_path("read", target)
        if target_id in decision.targets.get("code_edit", []):
            allow_path("edit", target)
            allow_path("apply_patch", target)
    for skill, value in sorted(account.skills.items()):
        path = Path(value)
        allow_external(path)
        allow_path("read", path)
        add("skill", skill)
    for name in ("general", "explore"):
        add("subagent", name)
    add("execute", "*")
    for target_id in decision.targets.get("business_read", []):
        for tool in account.targets[target_id].tools:
            add(tool, "*")
    # Shell checks inspect invocations. Configured build tools still run as the workstation user.
    for resource in ("pwd", "git status *", "git diff *", "git log *", "git show *"):
        add("shell", resource)
    if "code_edit" in decision.intents:
        for resource in ("pytest", "pytest *", "python -m pytest *", "python -m unittest *",
                         "npm test", "npm test *", "npm run build", "pnpm test *", "pnpm build",
                         "go test *", "cargo test *", "mvn test *", "make test", "make check"):
            add("shell", resource)
