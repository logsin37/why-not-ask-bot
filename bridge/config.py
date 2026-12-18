import os
import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, Field, PrivateAttr, SecretStr, ValidationInfo, field_validator, model_validator
from ruamel.yaml import YAML, YAMLError

from .domain import TARGET_INTENTS, Account, EnvName, McpResource, PathResource, SkillResource, StrictModel, ToolResource, read_secret
from .platform_paths import DEFAULT_HOME, SYSTEM_TEMP, resolve_home

MODEL = r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+(?:#[a-zA-Z0-9_.-]+)?"
FILE_ACTIONS = {"read", "edit", "glob", "grep", "list", "patch", "write", "apply_patch", "external_directory"}
NATIVE_ACTIONS = FILE_ACTIONS | {"skill", "shell", "subagent", "question", "webfetch", "websearch", "execute",
                                  "generate_image", "browser", "opencode_read_mcp_resource", "opencode_list_mcp_resources"}
SPECIAL_ACTIONS = FILE_ACTIONS | {"skill"}


def absolute_path(value: str) -> Path:
    if value == "@system-temp":
        return SYSTEM_TEMP
    path = Path(value).expanduser()
    if not path.is_absolute() or not valid_permission_path(path):
        raise ValueError("权限路径必须为绝对路径，不可含通配符")
    resolved = path.resolve()
    if not valid_permission_path(resolved):
        raise ValueError("权限路径解析后包含不支持的字符")
    return resolved


def valid_permission_path(path: Path) -> bool:
    if any(c in path.as_posix() for c in "*?[]\\\n\r\x00"):
        return False
    if os.name == "nt":
        return bool(re.fullmatch(r"[A-Za-z]:", path.drive)) and all(
            not any(c in part for c in ':<>"|') and not part.endswith((" ", ".")) and not Path(part).is_reserved()
            for part in path.parts[1:] if part != ".."
        )
    return True


def inside(path: Path, base: Path) -> bool:
    return path != base and path.is_relative_to(base)


def private_directories(root: Path, app_home: Path) -> tuple[Path, ...]:
    paths = {base / name for base in (root, app_home, DEFAULT_HOME) for name in ("config", "state", "conversations", "logs", "run")}
    return tuple(sorted(paths))


class ClassifierConfig(StrictModel):
    base_url: str = "https://api.deepseek.com"
    key_env: EnvName = "DEEPSEEK_API_KEY"
    api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    model: str = "deepseek-flash"
    timeout: float = Field(default=20, gt=0, le=120)
    prompt: str | None = None

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("审核提示词不能为空；省略此项可使用内置规则")
        return value

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and any(not 33 <= ord(char) <= 126 for char in value.get_secret_value()):
            raise ValueError("分类 API 密钥必须使用无空白的 ASCII 字符")
        return value

    def read_api_key(self) -> str:
        if self.api_key:
            return self.api_key.get_secret_value()
        return read_secret(self.key_env)


class OpenCodeConfig(StrictModel):
    cli: str = Field(default="opencode", min_length=1, max_length=4096)
    default_model: str = "provider/model"
    complex_model: str | None = None  # Accepted for compatibility with older startup YAML.
    timeout: float = Field(default=900, ge=10, le=7200)


class AdminConfig(StrictModel):
    port: int = Field(default=0, ge=0, le=65535)
    username: str = Field(default="admin", min_length=1, max_length=128)
    password: SecretStr | None = Field(default=None, max_length=512, repr=False, exclude=True)
    public_origin: AnyHttpUrl | None = None

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        if ":" in value or any(ord(char) < 32 or ord(char) == 127 for char in value) or not value.strip():
            raise ValueError("管理用户名不能为空、含冒号或控制字符")
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            password = value.get_secret_value()
            if not password.strip() or any(ord(char) < 32 or ord(char) == 127 for char in password):
                raise ValueError("管理密码不能为空白或含控制字符；关闭 Basic 认证请省略 password 或设为 null")
        return value

    @field_validator("public_origin")
    @classmethod
    def validate_public_origin(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is not None and (value.scheme != "https" or value.username is not None or value.password is not None
                                  or value.path not in (None, "/") or value.query is not None
                                  or value.fragment is not None or value.port == 0):
            raise ValueError("公网地址必须是 HTTPS 源地址，例如 https://bridge.example.com，不能包含路径、凭据或参数")
        return value

    @model_validator(mode="after")
    def validate_public_access(self):
        if self.public_origin is not None and (self.password is None or self.port == 0):
            raise ValueError("配置 admin.public_origin 时必须同时设置 admin.password 和固定 admin.port")
        return self


class Config(StrictModel):
    data_root: str | None = None
    admin: AdminConfig = Field(default_factory=AdminConfig)
    classifier: ClassifierConfig = Field(default_factory=ClassifierConfig)
    opencode: OpenCodeConfig = Field(default_factory=OpenCodeConfig)
    accounts: list[Account]
    parallel_tasks: int = Field(default=4, ge=1, le=32)
    _source_path: Path | None = PrivateAttr(default=None)
    _home: Path = PrivateAttr(default=DEFAULT_HOME)

    @model_validator(mode="after")
    def validate_boundaries(self, info: ValidationInfo):
        if info.context is not None:
            self._home = info.context["home"]
        url = urlsplit(self.classifier.base_url)
        if (not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment or url.scheme not in {"http", "https"}):
            raise ValueError("分类 API 必须使用 http:// 或 https://，且地址不能带用户名、密码、查询参数或片段")
        if not re.fullmatch(MODEL, self.opencode.default_model):
            raise ValueError("OpenCode 模型格式为 provider/model[#variant]")
        root = self.root
        if absolute_path(str(self.home)) != self.home:
            raise ValueError("应用 home 不能使用符号链接。")
        home = Path.home().resolve()
        code = home / "code" / "projects"
        skills = home / ".agents"
        if (not any(inside(root, base) for base in (home, SYSTEM_TEMP))
                or any(root.is_relative_to(base) for base in (code, skills))
                or any(root.is_relative_to(path) for path in private_directories(self.home, self.home))):
            raise ValueError("data_root 应为用户目录或系统临时目录下的桥接专用目录")
        ids, bots = set(), set()
        for account in self.accounts:
            if account.id in ids or account.bot_id in bots:
                raise ValueError(f"重复账号或 BotID: {account.id}")
            ids.add(account.id)
            bots.add(account.bot_id)
            self._validate_account(account, root, self.home, code, skills)
        return self

    @staticmethod
    def _validate_account(account: Account, root: Path, app_home: Path, code: Path, skills: Path):
        if account.default_reply_style_markdown_path is not None:
            path = absolute_path(account.default_reply_style_markdown_path)
            if path.suffix.lower() not in {".md", ".markdown"}:
                raise ValueError(f"{account.id}: 回复风格路径必须指向 Markdown 文件（.md 或 .markdown）")
            if any(path.is_relative_to(private) for private in private_directories(root, app_home)):
                raise ValueError(f"{account.id}: 回复风格文件不能放在桥接私有目录中")
            account.default_reply_style_markdown_path = str(path)
        if account.access is not None:
            legacy = {"default_access", "default_permissions", "roles", "members", "direct_chats", "groups", "targets", "skills"}
            defaults = Account(id="legacy-default", bot_id="placeholder")
            if any(getattr(account, key) != getattr(defaults, key) for key in legacy):
                raise ValueError(f"{account.id}: access 与旧版权限字段不能混用")
            Config._validate_access(account, root, app_home, code, skills)
            return
        if set(account.members.values()) - account.roles.keys():
            raise ValueError(f"{account.id}: 成员引用了未知角色")
        if set(account.task_delegates) - account.members.keys():
            raise ValueError(f"{account.id}: 任务代管人必须是已登记成员")
        if "conversation" in account.targets:
            raise ValueError("conversation 是保留目标")
        for target_id, target in account.targets.items():
            if target.kind == "business":
                if target.path is not None or target.writable:
                    raise ValueError(f"{target_id}: 业务目标不可配置本地写入或目录")
                if any("_" not in tool or tool in NATIVE_ACTIONS for tool in target.tools):
                    raise ValueError(f"{target_id}: tools 只能填写具体的 MCP 工具动作")
                continue
            if target.tools:
                raise ValueError(f"{target_id}: tools 仅用于业务查询目标")
            if target.path is None:
                raise ValueError(f"{target_id}: 缺少路径")
            base = code if target.kind == "code" else root
            if target.writable and target.kind != "code":
                raise ValueError(f"{target_id}: 路径或写入权限不在授权边界内")
            target.path = Config._resource_path(target_id, target.path, root, app_home, base)
        for name, value in account.skills.items():
            path = absolute_path(value)
            if not inside(path, skills):
                raise ValueError(f"{name}: Skill 路径不在 ~/.agents/ 内")
            account.skills[name] = str(path)
        for grant in [account.default_permissions, *account.roles.values(), *account.groups.values()]:
            for intent in TARGET_INTENTS:
                for target_id in getattr(grant, intent):
                    if not account.allows_target(intent, target_id):
                        raise ValueError(f"{account.id}: 无效授权 {intent}/{target_id}")

    @staticmethod
    def _resource_path(key: str, value: str, root: Path, app_home: Path, *allowed: Path, allow_root: bool = False) -> str:
        path = absolute_path(value)
        if not any(inside(path, base) or (allow_root and path == base) for base in allowed):
            raise ValueError(f"{key}: 路径或写入权限不在授权边界内")
        for private in private_directories(root, app_home):
            if path.is_relative_to(private) or (not allow_root and private.is_relative_to(path)):
                raise ValueError(f"{key}: 路径与桥接私有目录重叠")
        return str(path)

    @staticmethod
    def _validate_access(account: Account, root: Path, app_home: Path, code: Path, skills: Path):
        access = account.access
        assigned = {access.default_role, *access.direct_roles.values(), *access.group_roles.values()} - {None}
        if assigned - access.roles.keys():
            raise ValueError(f"{account.id}: 会话引用了未知角色")
        for name, role in access.roles.items():
            if set(role.resources) - access.resources.keys() or len(set(role.resources)) != len(role.resources):
                raise ValueError(f"{account.id}: 角色 {name} 引用了不存在或重复的资源")
        for key, resource in access.resources.items():
            if not resource.description.strip():
                raise ValueError(f"{key}: 资源需要填写 description")
            if isinstance(resource, PathResource):
                bases = (root, code, SYSTEM_TEMP)
                if "write" not in resource.modes:
                    bases += (skills,)
                resource.path = Config._resource_path(key, resource.path, root, app_home, *bases, allow_root=True)
                if len(set(resource.modes)) != len(resource.modes):
                    raise ValueError(f"{key}: modes 中不能重复填写 read 或 write")
            elif isinstance(resource, SkillResource):
                path = absolute_path(resource.path)
                if not inside(path, skills):
                    raise ValueError(f"{key}: Skill 路径不在 ~/.agents/ 内")
                resource.path = str(path)
            elif isinstance(resource, McpResource):
                if "_" not in resource.action or resource.action in NATIVE_ACTIONS:
                    raise ValueError(f"{key}: MCP resource 需要填写具体工具动作")
            elif isinstance(resource, ToolResource):
                if resource.action in SPECIAL_ACTIONS:
                    raise ValueError(f"{key}: 该动作不能直接授权；文件与 Skill 请使用 path/skill 资源")
                if any(ord(char) < 32 for char in resource.pattern):
                    raise ValueError(f"{key}: 工具匹配规则不能含控制字符")
                if resource.workdir is not None:
                    if resource.action != "shell":
                        raise ValueError(f"{key}: workdir 只用于 shell 工具")
                    resource.workdir = Config._resource_path(key, resource.workdir, root, app_home, code)

    @property
    def home(self) -> Path:
        return self._home

    @property
    def root(self) -> Path:
        return self.home if self.data_root is None else absolute_path(self.data_root)

    @property
    def source_path(self) -> Path | None:
        return self._source_path


def load_config(path: Path, *, home: Path | None = None, connection_only: bool = False) -> Config:
    if path.suffix == ".toml":
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    elif path.suffix in {".yaml", ".yml"}:
        data = read_yaml(path)
    else:
        raise ValueError("配置文件需要使用 .yaml、.yml 或 .toml 扩展名")
    if connection_only and isinstance(data, dict):
        # ID discovery and permission management do not use execution settings.
        data = {key: value for key, value in data.items() if key not in {"classifier", "opencode"}}
    config = Config.model_validate(data, context={"home": home or resolve_home()})
    config._source_path = path.resolve()
    return config


def read_yaml(path: Path):
    try:
        with path.open(encoding="utf-8") as handle:
            return YAML(typ="safe", pure=True).load(handle)
    except (YAMLError, UnicodeError) as error:
        mark = getattr(error, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""
        raise ValueError(f"YAML 配置无法读取{location}，请检查缩进、引号和重复字段") from None
