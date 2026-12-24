"""配置实体的输入模型：管理 API 每次保存都先经这里的 Pydantic 校验。

字段名按前端约定使用 camelCase，同时接受 snake_case；多出的字段一律拒绝。密钥只收不发：
api_key、secret 用 SecretStr 承接，不会出现在 repr 或 model_dump 里。
"""

from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator, model_validator

from .domain import DisplayName, Key, PlatformID, ToolName

DEFAULT_PORTS = {"http": 80, "https": 443}


def to_camel(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(part.capitalize() for part in rest)


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True, alias_generator=to_camel,
                              protected_namespaces=())


class PatchModel(ApiModel):
    """PUT 的增量模型：省略的字段保持不变；NULLABLE 之外的字段显式传 null 一律拒绝（接口返回 400）。"""

    NULLABLE: ClassVar[tuple[str, ...]] = ()

    @model_validator(mode="after")
    def validate_explicit_null(self):
        nulls = sorted(name for name in self.model_fields_set
                       if name not in self.NULLABLE and getattr(self, name) is None)
        if nulls:
            raise ValueError("这些字段不能为 null，省略表示保持不变：" + "、".join(nulls))
        return self


Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
FreeText = Annotated[str, StringConstraints(max_length=500, pattern=r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]*$")]
ModelId = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[^\x00-\x20\x7f]+$")]
Pattern = Annotated[str, StringConstraints(min_length=1, max_length=512)]
MentionPrefix = Annotated[str, StringConstraints(min_length=2, max_length=128, pattern=r"^[@＠][^\r\n\x00]+$")]
Line = Annotated[str, StringConstraints(min_length=1, max_length=4096)]


def api_origin(value: str) -> tuple[str, str, int]:
    """接口来源：协议、主机（不分大小写）与有效端口（未写端口时取协议默认端口）；路径不参与。"""
    url = urlsplit(value)
    try:
        port = url.port
    except ValueError:  # 非整数或超出 0–65535
        raise ValueError("API 地址的端口无效") from None
    return url.scheme.lower(), (url.hostname or "").lower(), port or DEFAULT_PORTS[url.scheme]


def _base_url(value: str) -> str:
    url = urlsplit(value)
    if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
            or url.scheme not in DEFAULT_PORTS or any(ord(char) < 33 for char in value)):
        raise ValueError("API 地址必须使用 http:// 或 https://，且不能带用户名、密码、查询参数、片段或空白")
    api_origin(value)
    return value.rstrip("/")


def _api_key(value: SecretStr) -> SecretStr:
    text = value.get_secret_value()
    if not text or any(not 33 <= ord(char) <= 126 for char in text):
        raise ValueError("API 密钥必须使用无空白的 ASCII 字符")
    return value


def _bot_secret(value: SecretStr) -> SecretStr:
    secret = value.get_secret_value()
    if not secret or secret != secret.strip() or any(ord(char) < 32 for char in secret):
        raise ValueError("企微 Secret 不能有首尾空白或控制字符")
    return value


BaseUrl = Annotated[str, AfterValidator(_base_url)]
ApiKey = Annotated[SecretStr, AfterValidator(_api_key)]
BotSecret = Annotated[SecretStr, AfterValidator(_bot_secret)]
Modes = Annotated[list[Literal["read", "write"]], Field(min_length=1, max_length=2)]
PromptText = Annotated[str, StringConstraints(min_length=1, max_length=200_000)]


def _unique(values: list) -> list:
    if len(set(values)) != len(values):
        raise ValueError("列表中不能有重复项")
    return values


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("内容不能为空白")
    return value


class ModelCreate(ApiModel):
    code: Key
    name: DisplayName
    base_url: BaseUrl
    model_id: ModelId
    api_key: ApiKey


class ModelUpdate(PatchModel):
    """省略的字段保持不变；api_key 为 null 表示清除，其余字段不接受 null。"""

    NULLABLE: ClassVar[tuple[str, ...]] = ("api_key",)
    name: DisplayName | None = None
    base_url: BaseUrl | None = None
    model_id: ModelId | None = None
    api_key: ApiKey | None = None


Scene = Literal["intent_review", "reply_style"]


class PromptCreate(ApiModel):
    """scene 决定提示词的用途：intent_review 给意图审核器用，reply_style 给 Bot 账号绑定回复风格；创建后不能改。"""

    code: Key
    name: DisplayName
    content: PromptText
    scene: Scene = "intent_review"

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        return _non_blank(value)


class PromptUpdate(PatchModel):
    """省略的字段保持不变；name 与 content 不接受 null。"""

    name: DisplayName | None = None
    content: PromptText | None = None

    @field_validator("content")
    @classmethod
    def validate_content(cls, value):
        return None if value is None else _non_blank(value)  # 显式 null 由 PatchModel 拒绝


class ReviewerCreate(ApiModel):
    """意图审核器：code 创建后不变，modelCode 与 promptCode 须引用已存在的模型接入和 intent_review 提示词。"""

    code: Key
    name: DisplayName
    model_code: Key
    prompt_code: Key
    timeout: float = Field(default=20, gt=0, le=120)


class ReviewerUpdate(PatchModel):
    """省略的字段保持不变；四个字段都不接受 null。"""

    name: DisplayName | None = None
    model_code: Key | None = None
    prompt_code: Key | None = None
    timeout: float | None = Field(default=None, gt=0, le=120)


class SessionReviewerUpdate(ApiModel):
    """reviewer_code 为 null 表示清除覆盖，回落到账号的默认审核器。"""

    reviewer_code: Key | None


class _PathSpec(ApiModel):
    kind: Literal["path"]
    description: Description
    path: Line
    modes: Modes
    concurrency: Literal["parallel", "exclusive"] = "exclusive"

    @model_validator(mode="after")
    def validate_modes(self):
        if len(set(self.modes)) != len(self.modes):
            raise ValueError("modes 中不能重复填写 read 或 write")
        return self


class _ToolSpec(ApiModel):
    kind: Literal["tool"]
    description: Description
    action: ToolName
    pattern: Pattern
    workdir: Line | None = None

    @field_validator("pattern")
    @classmethod
    def validate_pattern(cls, value: str) -> str:
        if any(ord(char) < 32 for char in value):
            raise ValueError("工具匹配规则不能含控制字符")
        return value


class _McpSpec(ApiModel):
    kind: Literal["mcp"]
    description: Description
    action: ToolName


ResourceSpec = Annotated[_PathSpec | _ToolSpec | _McpSpec, Field(discriminator="kind")]
PathResourceSpec, ToolResourceSpec, McpResourceSpec = _PathSpec, _ToolSpec, _McpSpec


class PathResourceCreate(_PathSpec):
    code: Key


class ToolResourceCreate(_ToolSpec):
    code: Key


class McpResourceCreate(_McpSpec):
    code: Key


ResourceCreate = Annotated[PathResourceCreate | ToolResourceCreate | McpResourceCreate, Field(discriminator="kind")]


class RoleCreate(ApiModel):
    code: Key
    name: DisplayName
    description: FreeText = ""
    resources: Annotated[list[Key], Field(max_length=500)] = Field(default_factory=list)

    @field_validator("resources")
    @classmethod
    def validate_resources(cls, value: list) -> list:
        return _unique(value)


class RoleUpdate(PatchModel):
    """省略的字段保持不变；name、description 与 resources 不接受 null。"""

    name: DisplayName | None = None
    description: FreeText | None = None
    resources: Annotated[list[Key], Field(max_length=500)] | None = None

    @field_validator("resources")
    @classmethod
    def validate_resources(cls, value):
        return None if value is None else _unique(value)  # 显式 null 由 PatchModel 拒绝


class WecomIdentityInput(ApiModel):
    """按 Bot 调用 wecom-cli 的入口；路径与格式在仓储里按运行环境再核对一次。"""

    cli: Line = "wecom-cli"
    config_dir: Line


class AccountCreate(ApiModel):
    code: Key
    name: DisplayName
    channel: Literal["wecom"] = "wecom"
    bot_id: PlatformID
    secret: BotSecret | None = None
    enabled: bool = False
    external_tenant: Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")] | None = None
    mention_prefix: MentionPrefix | None = None
    default_role: Key | None = None
    # 消息所在会话没有覆盖时使用的意图审核器；回复风格只能绑定 scene=reply_style 的提示词。
    default_reviewer_code: Key | None = None
    reply_style_prompt_code: Key | None = None
    roles: Annotated[list[Key], Field(max_length=200)] = Field(default_factory=list)
    task_delegates: Annotated[list[PlatformID], Field(max_length=500)] = Field(default_factory=list)
    user_names: dict[PlatformID, DisplayName] = Field(default_factory=dict)
    group_names: dict[PlatformID, DisplayName] = Field(default_factory=dict)
    wecom_identity: WecomIdentityInput | None = None

    @field_validator("roles", "task_delegates")
    @classmethod
    def validate_unique(cls, value: list) -> list:
        return _unique(value)

    @model_validator(mode="after")
    def validate_secret(self):
        if self.enabled and self.secret is None:
            raise ValueError("启用企微账号前请填写 secret")
        return self


class AccountUpdate(ApiModel):
    """省略的字段保持不变；可为 null 的字段传 null 表示清空。channel 与 code 不能修改。"""

    name: DisplayName | None = None
    bot_id: PlatformID | None = None
    secret: BotSecret | None = None
    enabled: bool | None = None
    external_tenant: Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")] | None = None
    mention_prefix: MentionPrefix | None = None
    default_role: Key | None = None
    default_reviewer_code: Key | None = None
    reply_style_prompt_code: Key | None = None
    roles: Annotated[list[Key], Field(max_length=200)] | None = None
    task_delegates: Annotated[list[PlatformID], Field(max_length=500)] | None = None
    user_names: dict[PlatformID, DisplayName] | None = None
    group_names: dict[PlatformID, DisplayName] | None = None
    wecom_identity: WecomIdentityInput | None = None

    @field_validator("roles", "task_delegates")
    @classmethod
    def validate_unique(cls, value):
        return None if value is None else _unique(value)


class SessionRoleUpdate(ApiModel):
    """role_code 为 null 表示清除覆盖，回落到账号默认角色。"""

    role_code: Key | None
