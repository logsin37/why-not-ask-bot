import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
ToolName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,160}$")]
PlatformID = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[^\x00-\x20\x7f]+$")]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80,
                                               pattern=r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029]+$")]
ENV_NAME_PATTERN = r"[A-Z_][A-Z0-9_]*"
EnvName = Annotated[str, StringConstraints(pattern=f"^{ENV_NAME_PATTERN}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PathResource(StrictModel):
    kind: Literal["path"]
    description: str
    path: str
    modes: Annotated[list[Literal["read", "write"]], Field(min_length=1, max_length=2)]
    concurrency: Literal["parallel", "exclusive"] = "exclusive"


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


class WeComIdentity(StrictModel):
    """按 Bot 调用 wecom-cli 的入口；配置后启用企微人员登记门禁，未配置时保持旧行为。"""
    cli: Annotated[str, StringConstraints(min_length=1, max_length=4096)] = "wecom-cli"
    config_dir: Annotated[str, StringConstraints(min_length=1, max_length=4096)]

    @field_validator("cli")
    @classmethod
    def validate_cli(cls, value: str) -> str:
        if value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("wecom_identity.cli 不能含控制字符或首尾空白")
        path = Path(value)
        if path.is_absolute():
            return str(path)
        if "/" in value or "\\" in value or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            raise ValueError("wecom_identity.cli 填命令名（如 wecom-cli）或可执行文件的绝对路径")
        return value

    @field_validator("config_dir")
    @classmethod
    def validate_config_dir(cls, value: str) -> str:
        if value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("wecom_identity.config_dir 不能含控制字符或首尾空白")
        path = Path(value).expanduser()
        if not path.is_absolute() or any(char in path.as_posix() for char in "*?[]"):
            raise ValueError("wecom_identity.config_dir 必须是绝对路径或以 ~/ 开头，不可含通配符")
        if not path.is_dir():
            raise ValueError(f"wecom_identity.config_dir 必须是本机现有目录：{path}")
        return str(path)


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
    access: AccessPolicy
    task_delegates: list[PlatformID] = Field(default_factory=list)
    user_names: dict[PlatformID, DisplayName] = Field(default_factory=dict)
    group_names: dict[PlatformID, DisplayName] = Field(default_factory=dict)
    wecom_identity: WeComIdentity | None = None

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


TASK_STATES = {"queued": "排队中", "running": "执行中", "cancelling": "正在取消", "uncertain": "执行状态待确认",
               "succeeded": "已完成", "failed": "执行失败", "cancelled": "已取消"}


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
    # Set from the original WeCom callback; text-only quotes must not become userInit commands.
    is_plain_text_message: bool | None = field(default=None, compare=False)
    # Freeze the identity gate at receive time so a later userInit cannot release an earlier message.
    identity_registered: bool | None = field(default=None, compare=False)
    message_type: str | None = field(default=None, compare=False)
    callback_rejection: str | None = field(default=None, compare=False)
    binding: bool = field(default=False, compare=False)
    # 入站时按 TASK_COMMAND 判定的控制命令（/任务、/结果、/取消）；只用于记录分类，不改变处理路径。
    task_command: bool = field(default=False, compare=False)

    @property
    def chat(self) -> tuple[str, str, str]:
        return self.account_id, self.chat_type, self.chat_id


class NotSent(Exception):
    """The current attempt did not deliver and can be retried."""


class DeliveryRejected(Exception):
    """The platform definitively rejected delivery."""
