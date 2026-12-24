"""启动配置 settings.yaml：只含 data_root、admin、opencode、parallel_tasks、encryption_key。

账号、权限、模型与审核配置都在状态库的关系表里，由管理 API 维护；这个文件只管进程启动所需的内容。
admin 是管理台的登录用户名和密码，两项都必须填写；缺少时启动失败，说明里只有字段名和提示。
"""

import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field, PrivateAttr, SecretStr, ValidationError, ValidationInfo, field_validator, model_validator

from .config import MODEL, AdminCredentials, OpenCodeConfig, absolute_path, inside, private_directories, read_yaml
from .crypto import parse_key
from .domain import Account, StrictModel
from .platform_paths import DEFAULT_HOME, SYSTEM_TEMP, resolve_home


def default_cli() -> str:
    """settings.yaml 没写 opencode.cli 时，使用本机能找到的 OpenCode CLI。"""
    executable = "opencode.exe" if os.name == "nt" else "opencode"
    candidates = (shutil.which(executable), Path.home() / ".opencode" / "bin" / executable,
                  Path("/opt/homebrew/bin/opencode"), Path("/usr/local/bin/opencode"))
    return next((str(path) for path in candidates if path and Path(path).is_file()), executable)


class Settings(StrictModel):
    data_root: str | None = None
    admin: AdminCredentials
    opencode: OpenCodeConfig = Field(default_factory=OpenCodeConfig)
    parallel_tasks: int = Field(default=4, ge=1, le=32)
    encryption_key: SecretStr = Field(repr=False, exclude=True)
    _source_path: Path | None = PrivateAttr(default=None)
    _home: Path = PrivateAttr(default=DEFAULT_HOME)

    @field_validator("encryption_key")
    @classmethod
    def validate_encryption_key(cls, value: SecretStr) -> SecretStr:
        parse_key(value.get_secret_value())  # 不合要求时抛 CryptoError（ValueError），由 Pydantic 归入校验错误。
        return value

    @model_validator(mode="before")
    @classmethod
    def require_admin(cls, value):
        """没写 admin 段或写成 null 时按空段校验，由 AdminCredentials 报出要填写的两项。"""
        if isinstance(value, dict) and value.get("admin") is None:
            return {**value, "admin": {}}
        return value

    @model_validator(mode="after")
    def validate_boundaries(self, info: ValidationInfo):
        if info.context is not None:
            self._home = info.context["home"]
        if not re.fullmatch(MODEL, self.opencode.default_model):
            raise ValueError("OpenCode 模型格式为 provider/model[#variant]")
        root = self.root
        if absolute_path(str(self.home)) != self.home:
            raise ValueError("应用 home 不能使用符号链接。")
        home = Path.home().resolve()
        if (not any(inside(root, base) for base in (home, SYSTEM_TEMP))
                or any(root.is_relative_to(base) for base in (home / "code" / "hand", home / ".agents"))
                or any(root.is_relative_to(path) for path in private_directories(self.home, self.home))):
            raise ValueError("data_root 应为用户目录或系统临时目录下的桥接专用目录")
        return self

    @property
    def home(self) -> Path:
        return self._home

    @property
    def root(self) -> Path:
        return self.home if self.data_root is None else absolute_path(self.data_root)

    @property
    def source_path(self) -> Path | None:
        return self._source_path


def load_settings(path: Path, *, home: Path | None = None) -> Settings:
    if not path.is_file():
        raise ValueError(f"缺少启动配置 {path}：请参照 config/settings.example.yaml 创建，并填写 admin.username、"
                         "admin.password 和 encryption_key。")
    if path.suffix == ".toml":
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    elif path.suffix in {".yaml", ".yml"}:
        data = read_yaml(path)
    else:
        raise ValueError("配置文件需要使用 .yaml、.yml 或 .toml 扩展名")
    if not isinstance(data, dict):
        raise ValueError("配置文件的顶层必须是映射。")
    opencode = data.get("opencode")
    if opencode is None:
        data = {**data, "opencode": {"cli": default_cli()}}
    elif isinstance(opencode, dict) and "cli" not in opencode:
        data = {**data, "opencode": {"cli": default_cli(), **opencode}}
    try:
        settings = Settings.model_validate(data, context={"home": home or resolve_home()})
    except ValidationError as error:
        # 只报字段与说明：Pydantic 的原始错误带输入值，里面有管理密码和加密密钥。
        details = "；".join(f"{'.'.join(map(str, item['loc']))}: {item['msg'].removeprefix('Value error, ')}" for item in
                            error.errors(include_input=False, include_context=False, include_url=False))
        raise ValueError(f"启动配置无效（{path}）：{details}") from None
    settings._source_path = path.resolve()
    return settings


@dataclass(frozen=True)
class Runtime:
    """一次桥接运行期间的启动配置。

    Bot 账号在启动时从状态库读出（含解密后的 Secret，只留在内存），改动须重启才生效；
    角色、资源、会话角色与意图审核配置不在这里，每次使用时从状态库读取。
    """

    settings: Settings
    accounts: list[Account]
    secrets: dict[str, str] = field(repr=False)

    @property
    def home(self) -> Path:
        return self.settings.home

    @property
    def root(self) -> Path:
        return self.settings.root

    @property
    def parallel_tasks(self) -> int:
        return self.settings.parallel_tasks

    @property
    def opencode(self) -> OpenCodeConfig:
        return self.settings.opencode

    @property
    def source_path(self) -> Path | None:
        return self.settings.source_path
