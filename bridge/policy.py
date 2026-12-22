from os.path import relpath
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .config import private_directories
from .platform_paths import DEFAULT_HOME
from .domain import (
    Account, InboundMessage, Key, McpResource, PathResource, Role, SkillResource, StrictModel, ToolResource,
)
from .scope import CONTEXT_FILE, LEGACY_SCOPE_FILE, context_path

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


def identity_directories(account: Account) -> tuple[Path, ...]:
    """企微身份 CLI 的授权目录与桥接私有目录同样拒绝读写，避免被较宽的资源路径重新开放。"""
    identity = account.wecom_identity
    if identity is None:
        return ()
    path = Path(identity.config_dir)
    resolved = path.resolve()
    return (path,) if resolved == path else (path, resolved)


def make_permissions(account: Account, decision: ResourceDecision, directory: Path,
                     artifacts: Path, temporary: Path, *, data_root: Path | None = None,
                     app_home: Path = DEFAULT_HOME, config_file: Path | None = None,
                     context_file: Path | None = None, reply_style_file: Path | None = None,
                     attach: str | None = None) -> list[dict]:
    rules = []
    context_paths = []
    style_paths = []
    # 旧版 bridge-scope.json 可能留在会话目录：同样只读，不引导模型读取或改写。
    legacy = directory / LEGACY_SCOPE_FILE
    legacy_paths = (legacy.as_posix(), LEGACY_SCOPE_FILE)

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
    if context_file is not None:
        if context_file != context_path(directory):
            raise ValueError(f"context_file 必须是会话工作目录根下的 {CONTEXT_FILE}")
        # OpenCode names the context relative to the session; keep both spellings read-only.
        context_paths.extend((context_file.as_posix(), context_file.relative_to(directory).as_posix()))
    if reply_style_file is not None:
        # 风格正文由桥接器读取并内联：不再放行读取，只保留对风格文件本身的改写拒绝。
        style_paths.append(reply_style_file.as_posix())
        if reply_style_file.drive.lower() == directory.drive.lower():
            # OpenCode uses a path relative to the session inside its Git worktree.
            style_paths.append(Path(relpath(reply_style_file, directory)).as_posix())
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
    for path in context_paths:
        add("read", path)
    # 会话目录可能落在可写资源范围内（如 workspace-files）：上下文文件、旧清单和风格文件的绝对、相对写法都拒绝改写。
    for path in (*context_paths, *legacy_paths, *style_paths):
        for action in ("edit", "apply_patch"):
            add(action, path, "deny")
    add("shell", "rm *", "deny")
    for action in ("read", "edit", "apply_patch"):
        for resource in (".env", "*/.env", ".env.*", "*/.env.*", ".git", "*/.git", ".git/*", "*/.git/*"):
            add(action, resource, "deny")
    # 放在全部放行规则之后：会话目录、产物目录的 read/edit 放行不能覆盖对授权目录的拒绝。
    for path in identity_directories(account):
        for action in ("read", "edit", "apply_patch", "external_directory"):
            path_rules(action, path, "deny")
    if attach is not None:
        # 仅本任务的附件登记命令（bridge.attach）：shell 规则逐字匹配这一条命令，追加或拼接其他命令
        # 都要另行授权。实测 OpenCode v2.6.6 执行 `python -I <工作区外启动器>` 不提出 external_directory
        # 请求，所以不放行解释器目录或桥接私有目录；这里只放行命令本身。
        add("shell", attach, "allow")
    return rules
