import os
import re
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
ToolName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,160}$")]
PlatformID = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[^\x00-\x20\x7f]+$")]
ENV_NAME_PATTERN = r"[A-Z_][A-Z0-9_]*"
EnvName = Annotated[str, StringConstraints(pattern=f"^{ENV_NAME_PATTERN}$")]
Intent = Literal["answer", "business_read", "code_read", "code_edit"]
TARGET_INTENTS = ("business_read", "code_read", "code_edit")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Grant(StrictModel):
    answer: bool = False
    business_read: list[Key] = Field(default_factory=list)
    code_read: list[Key] = Field(default_factory=list)
    code_edit: list[Key] = Field(default_factory=list)

    def grants(self, intent: Intent, target: str) -> bool:
        return self.answer and target == "conversation" if intent == "answer" else target in getattr(self, intent)

    def is_empty(self) -> bool:
        return not (self.answer or self.business_read or self.code_read or self.code_edit)


class Target(StrictModel):
    kind: Literal["business", "code", "reference"]
    description: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    path: str | None = None
    writable: bool = False
    tools: list[ToolName] = Field(default_factory=list)


class PathResource(StrictModel):
    kind: Literal["path"]
    description: str
    path: str
    modes: Annotated[list[Literal["read", "write"]], Field(min_length=1, max_length=2)]


class ToolResource(StrictModel):
    kind: Literal["tool"]
    description: str
    action: ToolName
    pattern: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    workdir: str | None = None


class SkillResource(StrictModel):
    kind: Literal["skill"]
    description: str
    skill: Key
    path: str


class McpResource(StrictModel):
    kind: Literal["mcp"]
    description: str
    action: ToolName


Resource = Annotated[PathResource | ToolResource | SkillResource | McpResource, Field(discriminator="kind")]


class Role(StrictModel):
    resources: list[Key] = Field(default_factory=list)


class RoleBinding(StrictModel):
    role: Key | None


class AccessPolicy(StrictModel):
    resources: dict[Key, Resource] = Field(default_factory=dict)
    roles: dict[Key, Role]
    default_role: Key | None = None
    direct_roles: dict[PlatformID, Key | None] = Field(default_factory=dict)
    group_roles: dict[PlatformID, Key | None] = Field(default_factory=dict)


class Account(StrictModel):
    id: Key
    bot_id: PlatformID
    secret: SecretStr | None = Field(default=None, repr=False, exclude=True)
    secret_env: SecretStr | None = Field(default=None, repr=False, exclude=True)
    channel: Literal["wecom"] = "wecom"
    enabled: bool = False
    external_tenant: str | None = None
    mention_prefix: Annotated[str, StringConstraints(min_length=2, max_length=128, pattern=r"^[@＠][^\r\n\x00]+$")] | None = None
    default_reply_style_markdown_path: str | None = None
    access: AccessPolicy | None = None
    default_access: bool = False
    default_permissions: Grant = Field(default_factory=lambda: Grant(answer=True))
    members: dict[PlatformID, Key] = Field(default_factory=dict)
    roles: dict[Key, Grant] = Field(default_factory=dict)
    direct_chats: list[PlatformID] = Field(default_factory=list)
    groups: dict[PlatformID, Grant] = Field(default_factory=dict)
    targets: dict[Key, Target] = Field(default_factory=dict)
    task_delegates: list[PlatformID] = Field(default_factory=list)
    skills: dict[Key, str] = Field(default_factory=dict)

    def allows_target(self, intent: Intent, key: str) -> bool:
        if intent == "answer":
            return key == "conversation"
        target = self.targets.get(key)
        if target is None:
            return False
        if intent == "business_read":
            return target.kind == "business"
        if intent == "code_read":
            return target.kind in {"code", "reference"}
        return target.kind == "code" and target.writable

    @field_validator("secret", "secret_env")
    @classmethod
    def validate_secret_value(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return value
        secret = value.get_secret_value()
        if not secret or secret != secret.strip() or any(ord(char) < 32 for char in secret):
            raise ValueError("企微 Secret 不能有首尾空白或控制字符，请用 null 表示留空")
        return value

    @field_validator("secret_env")
    @classmethod
    def validate_secret_env(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            source = value.get_secret_value()
            if source.startswith("env:") and not re.fullmatch(f"env:{ENV_NAME_PATTERN}", source):
                raise ValueError("Secret 环境变量引用格式为 env:WECOM_BOT_SECRET")
        return value

    @model_validator(mode="after")
    def validate_secret_source(self):
        if self.enabled and self.secret is None and self.secret_env is None:
            raise ValueError("启用企微账号前请填写 secret 或 secret_env")
        return self

    @property
    def secret_env_name(self) -> str | None:
        if self.secret_env is None:
            return None
        source = self.secret_env.get_secret_value()
        if source.startswith("env:"):
            return source[4:]
        if re.fullmatch(ENV_NAME_PATTERN, source) and source in os.environ:
            return source
        return None

    def read_bot_secret(self) -> str:
        if self.secret is not None:
            return self.secret.get_secret_value()
        if self.secret_env is None:
            raise ValueError(f"{self.id}: 请填写企微 secret 或 secret_env")
        name = self.secret_env_name
        return read_secret(name) if name is not None else self.secret_env.get_secret_value()


def read_secret(name: str) -> str:
    value = os.environ.get(name)
    if not value or value != value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError(f"缺少或无效的环境变量 {name}")
    return value


@dataclass(frozen=True, slots=True)
class InboundMessage:
    account_id: str
    message_id: str
    chat_type: Literal["single", "group"]
    chat_id: str
    sender_id: str
    text: str
    reply_ref: str | None = None
    quote_text: str | None = None
    quoted_message_id: str | None = None
    has_images: bool = False
    image_sources: list[dict[str, str]] | None = field(default=None, repr=False, compare=False)

    @property
    def chat(self) -> tuple[str, str, str]:
        return self.account_id, self.chat_type, self.chat_id


class NotSent(Exception):
    """The current attempt did not deliver and can be retried."""


class DeliveryRejected(Exception):
    """The platform definitively rejected delivery."""
