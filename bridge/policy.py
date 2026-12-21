from os.path import relpath
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .config import private_directories
from .platform_paths import DEFAULT_HOME
from .domain import (
    Account, InboundMessage, Key, McpResource, PathResource, Role, SkillResource, StrictModel, ToolResource,
)

if TYPE_CHECKING:
    from .store import Store


class ResourceDecision(StrictModel):
    resources: list[Key]
    reason_code: Literal["configured", "classified", "complex"]


def role_for(account: Account | None, message: InboundMessage, store: "Store | None" = None) -> Role | None:
    if not account or not account.enabled or account.id != message.account_id:
        return None
    access = account.access
    if message.chat_type == "single":
        scope, bindings = "user", access.direct_roles
    elif message.chat_type == "group":
        scope, bindings = "group", access.group_roles
    else:
        return None
    binding = store.access_override(account.id, scope, message.chat_id) if store is not None else None
    name = binding.role if binding is not None else bindings.get(message.chat_id, access.default_role)
    return access.roles.get(name)


def admitted(account: Account | None, message: InboundMessage, store: "Store") -> bool:
    return role_for(account, message, store) is not None


def permitted(account: Account, message: InboundMessage, decision: ResourceDecision,
              store: "Store | None" = None) -> bool:
    role = role_for(account, message, store)
    requested = set(decision.resources)
    return (role is not None and len(requested) == len(decision.resources)
            and requested.issubset(role.resources) and requested.issubset(account.access.resources))


def execution_scope(account: Account, message: InboundMessage, store: "Store") -> ResourceDecision | None:
    role = role_for(account, message, store)
    if role is None:
        return None
    return ResourceDecision(resources=sorted(role.resources), reason_code="configured")


def make_permissions(account: Account, decision: ResourceDecision, directory: Path,
                     artifacts: Path, temporary: Path, *, data_root: Path | None = None,
                     app_home: Path = DEFAULT_HOME, config_file: Path | None = None,
                     reply_style_file: Path | None = None, scope_file: Path | None = None) -> list[dict]:
    rules = []
    style_paths = []
    scope_paths = []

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
    if reply_style_file is not None:
        style_paths.append(reply_style_file.as_posix())
        if reply_style_file.drive.lower() == directory.drive.lower():
            # OpenCode uses a path relative to the session for reads inside its Git worktree.
            style_paths.append(Path(relpath(reply_style_file, directory)).as_posix())
        for path in style_paths:
            add("read", path)
        add("external_directory", reply_style_file.parent.as_posix().rstrip("/") + "/*")
    if scope_file is not None:
        if scope_file.parent != directory:
            raise ValueError("scope_file 必须是会话工作目录根下的 bridge-scope.json")
        # OpenCode names the manifest relative to the session; keep both spellings read-only.
        scope_paths.extend((scope_file.as_posix(), scope_file.relative_to(directory).as_posix()))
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
    for path in scope_paths:
        add("read", path)
    for path in (*style_paths, *scope_paths):
        for action in ("edit", "apply_patch"):
            add(action, path, "deny")
    add("shell", "rm *", "deny")
    for action in ("read", "edit", "apply_patch"):
        for resource in (".env", "*/.env", ".env.*", "*/.env.*", ".git", "*/.git", ".git/*", "*/.git/*"):
            add(action, resource, "deny")
    return rules
