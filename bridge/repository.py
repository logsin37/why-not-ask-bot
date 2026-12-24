"""配置实体的关系表存取。

每一类实体一组显式方法：保存前经 Pydantic 校验，写入在同一事务里完成；被引用的实体由外键
ON DELETE RESTRICT 或事务内的引用检查拦住。配置表不设 JSON 字段，列表和字典拆成子表或布尔列。
运行期需要的只有四个入口：``access``（即时生效的权限快照）、``review_snapshot``（每次审核开始时按本轮消息
原子读取的审核器、模型接入、提示词与超时）、``reply_style_prompt``（执行任务时热读的回复风格正文）和
``runtime``（启动时读出的 Bot 账号，改动须重启）。
"""

import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from pydantic import SecretStr, TypeAdapter
from pydantic import ValidationError

from . import config_models as inputs
from .config import NATIVE_ACTIONS, SPECIAL_ACTIONS, Config
from .crypto import CryptoError, Vault
from .domain import Account, AccessPolicy, InboundMessage, McpResource, PathResource, Resource, Role, SkillResource, ToolResource, WeComIdentity
from .policy import Access
from .platform_paths import SYSTEM_TEMP
from .review import DEFAULT_REVIEW_PROMPT, ReviewSetup
from .settings import Runtime, Settings
from .store import Store

log = logging.getLogger(__name__)

INTENT_SCENE = "intent_review"
STYLE_SCENE = "reply_style"
SCENES = (INTENT_SCENE, STYLE_SCENE)
DEFAULT_PROMPT = "intent_review"
DEFAULT_PROMPT_NAME = "默认意图审核提示词"
# 旧版全局唯一的意图审核配置迁成的审核器 code。
DEFAULT_REVIEWER = "default"
DEFAULT_REVIEWER_NAME = "默认审核器"
KEY_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,47}")
# prompts 的列定义。scene 的取值范围写在 CHECK 里，SQLite 改不了已有表的 CHECK：取值范围变了要重建表（见 _rebuild_prompts）。
PROMPTS_TABLE = f"""
    code TEXT PRIMARY KEY, scene TEXT NOT NULL CHECK(scene IN ('{INTENT_SCENE}','{STYLE_SCENE}')), name TEXT NOT NULL,
    content TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
    created_at REAL NOT NULL, updated_at REAL NOT NULL
"""
# 配置实体及其关联表，一条建表语句一项，迁移时在同一个事务里逐句执行。除 accounts 是已有的业务表
# （见 ACCOUNT_COLUMNS 的增量列）外都在这里建；除账号的展示名等历史列外不设默认值，所有引用都是
# ON DELETE RESTRICT，从属的明细行随主体级联删除。
CONFIG_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS models (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL, model_id TEXT NOT NULL,
    api_key_ciphertext TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
)""",
    f"""CREATE TABLE IF NOT EXISTS prompts ({PROMPTS_TABLE})""",
    """CREATE TABLE IF NOT EXISTS intent_reviewers (
    code TEXT PRIMARY KEY, name TEXT NOT NULL,
    model_code TEXT NOT NULL REFERENCES models(code) ON DELETE RESTRICT,
    prompt_code TEXT NOT NULL REFERENCES prompts(code) ON DELETE RESTRICT,
    timeout REAL NOT NULL CHECK(timeout > 0), created_at REAL NOT NULL, updated_at REAL NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS roles (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL, updated_at REAL NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS resources (
    code TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('path','tool','mcp')), description TEXT NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS resource_paths (
    resource_code TEXT PRIMARY KEY REFERENCES resources(code) ON DELETE CASCADE,
    path TEXT NOT NULL, read_mode INTEGER NOT NULL CHECK(read_mode IN (0,1)),
    write_mode INTEGER NOT NULL CHECK(write_mode IN (0,1)),
    concurrency TEXT NOT NULL CHECK(concurrency IN ('parallel','exclusive')),
    CHECK(read_mode + write_mode > 0)
)""",
    """CREATE TABLE IF NOT EXISTS resource_tools (
    resource_code TEXT PRIMARY KEY REFERENCES resources(code) ON DELETE CASCADE,
    action TEXT NOT NULL, pattern TEXT NOT NULL, workdir TEXT
)""",
    """CREATE TABLE IF NOT EXISTS resource_mcp (
    resource_code TEXT PRIMARY KEY REFERENCES resources(code) ON DELETE CASCADE, action TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS role_resources (
    role_code TEXT NOT NULL REFERENCES roles(code) ON DELETE CASCADE,
    resource_code TEXT NOT NULL, PRIMARY KEY(role_code, resource_code)
)""",
    """CREATE TABLE IF NOT EXISTS account_roles (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    role_code TEXT NOT NULL REFERENCES roles(code) ON DELETE RESTRICT,
    PRIMARY KEY(account_id, role_code)
)""",
    """CREATE TABLE IF NOT EXISTS account_delegates (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, sender_id TEXT NOT NULL,
    PRIMARY KEY(account_id, sender_id)
)""",
    """CREATE TABLE IF NOT EXISTS account_user_names (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, sender_id TEXT NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY(account_id, sender_id)
)""",
    """CREATE TABLE IF NOT EXISTS account_group_names (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, chat_id TEXT NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY(account_id, chat_id)
)""",
    """CREATE TABLE IF NOT EXISTS session_roles (
    session_id TEXT PRIMARY KEY REFERENCES chats(session_id) ON DELETE CASCADE,
    role_code TEXT NOT NULL REFERENCES roles(code) ON DELETE RESTRICT, updated_at REAL NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS session_reviewers (
    session_id TEXT PRIMARY KEY REFERENCES chats(session_id) ON DELETE CASCADE,
    reviewer_code TEXT NOT NULL REFERENCES intent_reviewers(code) ON DELETE RESTRICT, updated_at REAL NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS account_identities (
    code TEXT PRIMARY KEY, channel TEXT NOT NULL, bot_id TEXT NOT NULL
)""",
)
# accounts 是已有业务表（inbox、chats、im_users 都外键到它）：只增量加列，不动已有数据。
ACCOUNT_COLUMNS = (
    ("name", "TEXT NOT NULL DEFAULT ''"),
    ("secret_ciphertext", "TEXT"),
    ("enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("external_tenant", "TEXT"),
    ("mention_prefix", "TEXT"),
    ("default_role", "TEXT REFERENCES roles(code) ON DELETE RESTRICT"),
    ("wecom_cli", "TEXT"),
    ("wecom_config_dir", "TEXT"),
    ("created_at", "REAL"),
    ("updated_at", "REAL"),
    ("default_reviewer_code", "TEXT REFERENCES intent_reviewers(code) ON DELETE RESTRICT"),
    ("reply_style_prompt_code", "TEXT REFERENCES prompts(code) ON DELETE RESTRICT"),
)
# 旧版把回复风格写成一个 Markdown 文件路径；这一列只作一次性迁移的来源，迁移后删除（见 _import_legacy_review）。
LEGACY_STYLE_COLUMN = "default_reply_style_markdown_path"
LEGACY_REVIEW_TABLE = "intent_review"
CONFIG_TABLES = ("models", "prompts", "intent_reviewers", "roles", "resources", "resource_paths", "resource_tools",
                 "resource_mcp", "role_resources", "account_roles", "account_delegates", "account_user_names",
                 "account_group_names", "session_roles", "session_reviewers", "account_identities")
# 这次升级新建或改过的表：提交前只核对它们的外键。
UPGRADED_TABLES = ("intent_reviewers", "session_reviewers", "accounts")
HISTORY_TABLES = ("inbox", "chats", "im_users")
SPEC_ADAPTER = TypeAdapter(inputs.ResourceSpec)
CREATE_ADAPTER = TypeAdapter(inputs.ResourceCreate)


class ConfigError(ValueError):
    """配置校验未通过。"""


class NotFound(ConfigError):
    """配置实体不存在。"""


class Restricted(ConfigError):
    """实体正在被引用或受保护，不能删除或改动。"""


class Repository:
    def __init__(self, store: Store, vault: Vault, *, root: Path, app_home: Path, skills_dir: Path | None = None):
        self.store = store
        self.db = store.db
        self.vault = vault
        self.root = root
        self.app_home = app_home
        self.skills_dir = Path(skills_dir) if skills_dir is not None else Path.home().resolve() / ".agents" / "skills"
        self.agents_dir = self.skills_dir.parent
        self.code_base = Path.home().resolve() / "code" / "hand"

    @classmethod
    def open(cls, path: Path, vault: Vault, *, root: Path, app_home: Path, skills_dir: Path | None = None) -> "Repository":
        return cls(Store(path), vault, root=root, app_home=app_home, skills_dir=skills_dir).migrate()

    def close(self) -> None:
        self.store.close()

    # ------------------------------------------------------------- 建表与迁移 ----
    def migrate(self) -> "Repository":
        """在一个事务内建表并升级配置；配置升级失败时回滚这一事务。业务表由 Store 单独初始化。

        事务里可能要删掉还是父表的 prompts（见 _rebuild_prompts），开着外键会被 RESTRICT 拦下，所以本连接的
        外键检查在事务外先关、提交后再开；这只影响本连接，别的连接的外键检查照常生效。
        """
        self.db.execute("PRAGMA foreign_keys=OFF")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self._upgrade()
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        finally:
            self.db.execute("PRAGMA foreign_keys=ON")
        return self

    def _upgrade(self) -> None:
        """一次升级的全部读写。调用方已持有写锁：有哪些表、哪些列、prompts 是哪种定义，都在锁内读出来。"""
        db = self.db
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        created = [table for table in CONFIG_TABLES if table not in tables]
        rebuilt = self._rebuild_prompts(tables)
        for statement in CONFIG_SCHEMA:
            db.execute(statement)
        columns = {row[1] for row in db.execute("PRAGMA table_info(accounts)")}
        declarations = dict(ACCOUNT_COLUMNS)
        added = [name for name, _ in ACCOUNT_COLUMNS if name not in columns]
        for name in added:
            db.execute(f"ALTER TABLE accounts ADD COLUMN {name} {declarations[name]}")
        # 旧版只登记 id、channel、bot_id 的账号行：名称先取 code，其余字段留待管理台补齐（默认停用）。
        now = time.time()
        db.execute("UPDATE accounts SET name=id WHERE name=''")
        db.execute("UPDATE accounts SET created_at=? WHERE created_at IS NULL", (now,))
        db.execute("UPDATE accounts SET updated_at=created_at WHERE updated_at IS NULL")
        # 账号 code 登记过的 Bot 身份只增不改不删（不设外键，账号行删除后仍保留）：仍在运行的旧连接按
        # 账号 code 写入消息，这个 code 以后不能再连到另一个 BotID 上。已有账号行在这里补登记。
        db.execute("INSERT OR IGNORE INTO account_identities(code,channel,bot_id) SELECT id,channel,bot_id FROM accounts")
        legacy = self._import_legacy_review(columns)
        # 默认意图审核提示词：缺失时补上；已存在（可能被编辑过）则只保证它仍标记为内置默认。
        db.execute("""
            INSERT INTO prompts(code,scene,name,content,is_default,created_at,updated_at)
            VALUES (?,?,?,?,1,?,?) ON CONFLICT(code) DO NOTHING
        """, (DEFAULT_PROMPT, INTENT_SCENE, DEFAULT_PROMPT_NAME, DEFAULT_REVIEW_PROMPT, now, now))
        db.execute("UPDATE prompts SET is_default=1 WHERE code=?", (DEFAULT_PROMPT,))
        if created or added or rebuilt or legacy:
            # 本连接的外键检查是关着的：这次动过结构的表在提交前核对一遍。业务历史表不在其中，升级不改它们，
            # 也不替它们以前的样子负责。
            broken = [f"{row[0]} 第 {row[1]} 行指向不存在的 {row[2]}" for table in UPGRADED_TABLES
                      for row in db.execute(f"PRAGMA foreign_key_check({table})")]
            if broken:
                raise ConfigError("升级后的引用对不上：" + "、".join(broken) + "；升级已回滚，状态库未改动")

    def _rebuild_prompts(self, tables: set[str]) -> bool:
        """把旧版 prompts（scene 只允许 intent_review）换成现行定义，行、code 与正文原样保留；返回是否重建了。

        SQLite 改不了已有表的 CHECK，只能重建：建新表、复制、删旧表、把新表改名为 prompts。顺序不能反：
        先给旧表改名，别的表里对 prompts 的引用会跟着被改成那个临时名字。引用按表名解析，改名后指向的就是
        重建后的表；本事务提交之前，别的连接看到的仍是旧表。
        """
        if "prompts" not in tables:
            return False
        sql = self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='prompts'").fetchone()[0]
        if all(f"'{scene}'" in sql for scene in SCENES):
            return False
        db = self.db
        db.execute(f"CREATE TABLE prompts_rebuild ({PROMPTS_TABLE})")
        db.execute("""
            INSERT INTO prompts_rebuild(code,scene,name,content,is_default,created_at,updated_at)
            SELECT code,scene,name,content,is_default,created_at,updated_at FROM prompts
        """)
        db.execute("DROP TABLE prompts")
        db.execute("ALTER TABLE prompts_rebuild RENAME TO prompts")
        return True

    def _import_legacy_review(self, columns: set[str]) -> bool:
        """旧版的意图审核配置与回复风格一次性了结，返回是否清掉了旧结构；调用方在写事务内。

        旧版全部账号共用一条意图审核配置（intent_review 单行表）：有这一行就迁成 code=default 的审核器，
        已有的账号都指定它，审核行为不变；没有就不生成任何审核器。旧表和回复风格文件路径列只是迁移来源，
        用完即删，之后不会再被读出，也不会在下次启动时补回。回复风格正文由操作者改存为 reply_style 提示词。
        """
        removed = False
        if LEGACY_STYLE_COLUMN in columns and sqlite3.sqlite_version_info >= (3, 35, 0):
            # SQLite 3.35 起才支持删列；更老的版本留着这一列，代码不再读写它。
            self.db.execute(f"ALTER TABLE accounts DROP COLUMN {LEGACY_STYLE_COLUMN}")
            removed = True
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (LEGACY_REVIEW_TABLE,)).fetchone() is None:
            return removed
        row = self.db.execute(f"""
            SELECT r.model_code, r.prompt_code, r.timeout, r.updated_at,
                   (SELECT 1 FROM models WHERE code=r.model_code) AS has_model,
                   (SELECT 1 FROM prompts WHERE code=r.prompt_code) AS has_prompt
            FROM {LEGACY_REVIEW_TABLE} r WHERE r.scene=?
        """, (INTENT_SCENE,)).fetchone()
        if row is not None:
            if self.db.execute("SELECT 1 FROM intent_reviewers WHERE code=?", (DEFAULT_REVIEWER,)).fetchone():
                raise ConfigError(f"状态库里同时有旧版意图审核配置和 {DEFAULT_REVIEWER} 审核器，无法确定该保留哪一个")
            if not row["has_model"] or not row["has_prompt"]:
                raise ConfigError("旧版意图审核配置引用了不存在的模型接入或提示词，无法迁移")
            self.db.execute("INSERT INTO intent_reviewers VALUES (?,?,?,?,?,?,?)",
                            (DEFAULT_REVIEWER, DEFAULT_REVIEWER_NAME, row["model_code"], row["prompt_code"], row["timeout"],
                             row["updated_at"], row["updated_at"]))
            self.db.execute("UPDATE accounts SET default_reviewer_code=? WHERE default_reviewer_code IS NULL",
                            (DEFAULT_REVIEWER,))
        self.db.execute(f"DROP TABLE {LEGACY_REVIEW_TABLE}")
        return True

    def attach(self) -> "Repository":
        """把状态库交给本仓储管理：迁移后挂到 Store 上，权限判定随即改读状态库。"""
        self.migrate()
        self.store.repository = self
        return self

    @contextmanager
    def _write(self):
        """写事务：进来先取写锁（BEGIN IMMEDIATE），引用校验与写入在同一把锁内完成。

        管理台、桥接进程和命令行各持一个连接：校验若在锁外读，另一个进程可以在校验与写入之间删掉或改动
        被引用的实体。外层已开着事务时沿用外层，由外层提交或回滚。
        """
        nested = self.db.in_transaction
        if not nested:
            self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            if not nested:
                self.db.commit()
        except sqlite3.IntegrityError:
            if not nested:
                self.db.rollback()
            raise Restricted("该配置正在被引用，或与已有配置冲突，不能保存") from None
        except BaseException:
            if not nested:
                self.db.rollback()
            raise

    def _fetch(self, table: str, code: str, label: str, key: str = "code"):
        row = self.db.execute(f"SELECT * FROM {table} WHERE {key}=?", (code,)).fetchone()
        if row is None:
            raise NotFound(f"{label} {code} 不存在")
        return row

    @staticmethod
    def _require_free(row, label: str, value: str) -> None:
        if row is not None:
            raise ConfigError(f"{label} {value} 已存在")

    @staticmethod
    def _restrict(row, message: str) -> None:
        if row is not None:
            raise Restricted(message)

    def _touch(self, table: str, code: str, columns: dict[str, str], changes: dict) -> None:
        """按字段→列的显式映射更新；columns 之外的字段不落库，列名不取自请求。"""
        values = {column: changes[name] for name, column in columns.items() if name in changes}
        if not values:
            return
        assignments = [f"{column}=?" for column in values]
        self.db.execute(f"UPDATE {table} SET {', '.join(assignments)}, updated_at=? WHERE code=?",
                        (*values.values(), time.time(), code))

    # --------------------------------------------------------------- 模型接入 ----
    def models(self) -> list[dict]:
        return [self._model_row(row) for row in self.db.execute("SELECT * FROM models ORDER BY created_at, code")]

    def model(self, code: str) -> dict | None:
        row = self.db.execute("SELECT * FROM models WHERE code=?", (code,)).fetchone()
        return self._model_row(row) if row is not None else None

    @staticmethod
    def _model_row(row) -> dict:
        return {"code": row["code"], "name": row["name"], "baseUrl": row["base_url"], "modelId": row["model_id"],
                "hasApiKey": row["api_key_ciphertext"] is not None,
                "createdAt": row["created_at"], "updatedAt": row["updated_at"]}

    def create_model(self, data: inputs.ModelCreate) -> dict:
        now = time.time()
        with self._write():
            self._require_free(self.db.execute("SELECT 1 FROM models WHERE code=?", (data.code,)).fetchone(),
                               "模型", data.code)
            self.db.execute("INSERT INTO models VALUES (?,?,?,?,?,?,?)",
                            (data.code, data.name, data.base_url, data.model_id,
                             self.vault.encrypt(data.api_key.get_secret_value()), now, now))
        return self.model(data.code)

    def update_model(self, code: str, data: inputs.ModelUpdate) -> dict:
        changes = {name: getattr(data, name) for name in data.model_fields_set}
        with self._write():
            row = self._fetch("models", code, "模型")
            if "api_key" in changes:
                key = changes["api_key"]
                changes["api_key"] = self.vault.encrypt(key.get_secret_value()) if key is not None else None
            # 已保存的密钥只留给原接口来源：协议、主机或有效端口变了（不分大小写），就必须同时提交新的
            # apiKey 或传 null 清除，旧密钥不会发往新的供应商；同一来源下改路径可以沿用。
            if ("base_url" in changes and "api_key" not in changes and row["api_key_ciphertext"] is not None
                    and inputs.api_origin(row["base_url"]) != inputs.api_origin(changes["base_url"])):
                raise ConfigError("接口来源（协议、主机或端口）变更时请同时提交新的 apiKey，或传 null 清除已保存的密钥")
            self._touch("models", code, {"name": "name", "base_url": "base_url", "model_id": "model_id",
                                          "api_key": "api_key_ciphertext"}, changes)
        return self.model(code)

    def delete_model(self, code: str) -> None:
        self._fetch("models", code, "模型")
        with self._write():
            self._restrict(self.db.execute("SELECT 1 FROM intent_reviewers WHERE model_code=?", (code,)).fetchone(),
                           f"模型 {code} 正被意图审核使用，不能删除")
            self.db.execute("DELETE FROM models WHERE code=?", (code,))

    # ----------------------------------------------------------------- 提示词 ----
    def prompts(self) -> list[dict]:
        return [self._prompt_row(row) for row in self.db.execute("SELECT * FROM prompts ORDER BY is_default DESC, code")]

    def prompt(self, code: str) -> dict | None:
        row = self.db.execute("SELECT * FROM prompts WHERE code=?", (code,)).fetchone()
        return self._prompt_row(row) if row is not None else None

    @staticmethod
    def _prompt_row(row) -> dict:
        return {"code": row["code"], "scene": row["scene"], "name": row["name"], "content": row["content"],
                "isDefault": bool(row["is_default"]), "createdAt": row["created_at"], "updatedAt": row["updated_at"]}

    def create_prompt(self, data: inputs.PromptCreate) -> dict:
        now = time.time()
        with self._write():
            self._require_free(self.db.execute("SELECT 1 FROM prompts WHERE code=?", (data.code,)).fetchone(),
                               "提示词", data.code)
            self.db.execute("INSERT INTO prompts VALUES (?,?,?,?,0,?,?)",
                            (data.code, data.scene, data.name, data.content, now, now))
        return self.prompt(data.code)

    def update_prompt(self, code: str, data: inputs.PromptUpdate) -> dict:
        self._fetch("prompts", code, "提示词")
        self._save_prompt(code, {name: getattr(data, name) for name in data.model_fields_set})
        return self.prompt(code)

    def restore_prompt(self, code: str) -> dict:
        if not self._fetch("prompts", code, "提示词")["is_default"]:
            raise ConfigError(f"只有内置默认提示词 {DEFAULT_PROMPT} 可以恢复")
        self._save_prompt(code, {"content": DEFAULT_REVIEW_PROMPT})
        return self.prompt(code)

    def _save_prompt(self, code: str, changes: dict) -> None:
        # 只接受 name 与 content：用途（scene）创建后不能改，改了会让引用它的审核器或回复风格绑定错位。
        with self._write():
            self._touch("prompts", code, {"name": "name", "content": "content"}, changes)

    def delete_prompt(self, code: str) -> None:
        if self._fetch("prompts", code, "提示词")["is_default"]:
            raise Restricted("默认提示词不能删除，可以编辑或恢复")
        with self._write():
            used = [row[0] for row in self.db.execute(
                "SELECT code FROM intent_reviewers WHERE prompt_code=? ORDER BY code", (code,))]
            if used:
                raise Restricted(f"提示词 {code} 正被意图审核使用（审核器：{'、'.join(used)}），不能删除")
            bound = [row[0] for row in self.db.execute(
                "SELECT id FROM accounts WHERE reply_style_prompt_code=? ORDER BY id", (code,))]
            if bound:
                raise Restricted(f"提示词 {code} 是 Bot 账号 {'、'.join(bound)} 的回复风格，不能删除；请先解除绑定")
            self.db.execute("DELETE FROM prompts WHERE code=?", (code,))

    # ------------------------------------------------------------- 意图审核器 ----
    def reviewers(self) -> list[dict]:
        """全部审核器。accounts 是以它为默认审核器的账号，sessions 是覆盖到它的会话数，删除保护按这两项判断。"""
        accounts: dict[str, list[str]] = {}
        for reviewer, account in self.db.execute(
                "SELECT default_reviewer_code, id FROM accounts WHERE default_reviewer_code IS NOT NULL ORDER BY id"):
            accounts.setdefault(reviewer, []).append(account)
        sessions = dict(self.db.execute("SELECT reviewer_code, COUNT(*) FROM session_reviewers GROUP BY reviewer_code"))
        rows = self.db.execute("""
            SELECT r.*, m.api_key_ciphertext FROM intent_reviewers r
            LEFT JOIN models m ON m.code=r.model_code ORDER BY r.created_at, r.code
        """).fetchall()
        return [self._reviewer_row(row, accounts.get(row["code"], []), sessions.get(row["code"], 0)) for row in rows]

    def reviewer(self, code: str) -> dict | None:
        row = self.db.execute("""
            SELECT r.*, m.api_key_ciphertext FROM intent_reviewers r
            LEFT JOIN models m ON m.code=r.model_code WHERE r.code=?
        """, (code,)).fetchone()
        if row is None:
            return None
        accounts = [item[0] for item in self.db.execute(
            "SELECT id FROM accounts WHERE default_reviewer_code=? ORDER BY id", (code,))]
        sessions = self.db.execute("SELECT COUNT(*) FROM session_reviewers WHERE reviewer_code=?", (code,)).fetchone()[0]
        return self._reviewer_row(row, accounts, sessions)

    def _reviewer_row(self, row, accounts: list[str], sessions: int) -> dict:
        """审核器的字段形态。ready 只在模型接入的 API Key 确实解得开时为 true，不靠“密文非空”判断。"""
        return {"code": row["code"], "name": row["name"], "modelCode": row["model_code"],
                "promptCode": row["prompt_code"], "timeout": row["timeout"],
                "ready": self._usable(row["code"], row["model_code"], row["api_key_ciphertext"]),
                "accounts": accounts, "sessions": sessions,
                "createdAt": row["created_at"], "updatedAt": row["updated_at"]}

    def _usable(self, reviewer: str, model: str, api_key_ciphertext: str | None) -> bool:
        """模型接入能否拿去审核。没保存 API Key 是未就绪；密文解不开是错误（通常是加密密钥换了），直接报出来。"""
        if api_key_ciphertext is None:
            return False
        try:
            self.vault.decrypt(api_key_ciphertext)
        except CryptoError as error:
            raise ConfigError(f"审核器 {reviewer} 使用的模型接入 {model} 的 API Key 解不开：{error}；请重新填写该模型的 API Key") from None
        return True

    def _check_reviewer(self, model_code: str, prompt_code: str) -> None:
        if self.db.execute("SELECT 1 FROM models WHERE code=?", (model_code,)).fetchone() is None:
            raise ConfigError(f"模型 {model_code} 不存在，不能用于意图审核")
        prompt = self.db.execute("SELECT scene FROM prompts WHERE code=?", (prompt_code,)).fetchone()
        if prompt is None:
            raise ConfigError(f"提示词 {prompt_code} 不存在，不能用于意图审核")
        if prompt["scene"] != INTENT_SCENE:
            raise ConfigError(f"提示词 {prompt_code} 是回复风格提示词，不能用于意图审核")

    def create_reviewer(self, data: inputs.ReviewerCreate) -> dict:
        now = time.time()
        with self._write():
            self._require_free(self.db.execute("SELECT 1 FROM intent_reviewers WHERE code=?", (data.code,)).fetchone(),
                               "审核器", data.code)
            self._check_reviewer(data.model_code, data.prompt_code)
            self.db.execute("INSERT INTO intent_reviewers VALUES (?,?,?,?,?,?,?)",
                            (data.code, data.name, data.model_code, data.prompt_code, data.timeout, now, now))
        return self.reviewer(data.code)

    def update_reviewer(self, code: str, data: inputs.ReviewerUpdate) -> dict:
        changes = {name: getattr(data, name) for name in data.model_fields_set}
        with self._write():
            row = self._fetch("intent_reviewers", code, "审核器")
            if "model_code" in changes or "prompt_code" in changes:
                self._check_reviewer(changes.get("model_code", row["model_code"]),
                                     changes.get("prompt_code", row["prompt_code"]))
            self._touch("intent_reviewers", code, {"name": "name", "model_code": "model_code",
                                                    "prompt_code": "prompt_code", "timeout": "timeout"}, changes)
        return self.reviewer(code)

    def delete_reviewer(self, code: str) -> None:
        self._fetch("intent_reviewers", code, "审核器")
        with self._write():
            accounts = [row[0] for row in self.db.execute(
                "SELECT id FROM accounts WHERE default_reviewer_code=? ORDER BY id", (code,))]
            if accounts:
                raise Restricted(f"审核器 {code} 是 Bot 账号 {'、'.join(accounts)} 的默认审核器，不能删除；请先给这些账号改选审核器")
            sessions = self.db.execute("SELECT COUNT(*) FROM session_reviewers WHERE reviewer_code=?", (code,)).fetchone()[0]
            if sessions:
                raise Restricted(f"审核器 {code} 正被 {sessions} 个会话的审核器覆盖使用，不能删除；请先清除这些会话的覆盖")
            self.db.execute("DELETE FROM intent_reviewers WHERE code=?", (code,))

    # --------------------------------------------------------- 运行期审核快照 ----
    REVIEWER_SQL = """
        SELECT r.code AS reviewer_code, r.name AS reviewer_name, r.model_code, r.prompt_code, r.timeout,
               m.base_url, m.model_id, m.api_key_ciphertext, p.content, p.is_default
        FROM accounts a
        LEFT JOIN chats c ON c.account_id=a.id AND c.chat_type=? AND c.chat_id=?
        LEFT JOIN session_reviewers x ON x.session_id=c.session_id
        JOIN intent_reviewers r ON r.code=COALESCE(x.reviewer_code, a.default_reviewer_code)
        JOIN models m ON m.code=r.model_code
        JOIN prompts p ON p.code=r.prompt_code AND p.scene=?
        WHERE a.id=?
    """

    def review_snapshot(self, message: InboundMessage) -> ReviewSetup | None:
        """按本轮消息取有效审核器：会话的覆盖优先，没有覆盖时用账号的默认审核器。

        一条 SELECT 同时取出审核器、模型接入、提示词与超时。账号没有指定审核器、模型接入缺少 API Key，或
        绑定的已不是意图审核提示词时返回 None（不放行）；密文解不开时抛错，同样不放行。
        """
        row = self.db.execute(self.REVIEWER_SQL, (message.chat_type, message.chat_id, INTENT_SCENE,
                                                  message.account_id)).fetchone()
        if row is None or row["api_key_ciphertext"] is None:
            return None
        return ReviewSetup(reviewer_code=row["reviewer_code"], reviewer_name=row["reviewer_name"],
                           model_code=row["model_code"], prompt_code=row["prompt_code"], base_url=row["base_url"],
                           model_id=row["model_id"], prompt=row["content"], timeout=row["timeout"],
                           default_prompt=bool(row["is_default"]),
                           api_key=self.vault.decrypt(row["api_key_ciphertext"]))

    def has_ready_reviewer(self, accounts) -> bool:
        """这些账号里是否至少有一个启用的 Bot 能把消息交给可用的审核器；启动前的检查，账号按 code 对应。

        可用的路径有两条：Bot 的默认审核器，或它任一会话上的有效覆盖（即使 Bot 没设默认审核器）。审核器可用
        的条件与 review_snapshot 一致：模型接入保存了 API Key 且密文解得开；解不开时直接报错。
        """
        enabled = [account.id for account in accounts if account.enabled]
        if not enabled:
            return False
        placeholders = ",".join("?" for _ in enabled)
        rows = self.db.execute(f"""
            SELECT r.code, m.code, m.api_key_ciphertext FROM accounts a
            JOIN intent_reviewers r ON r.code=a.default_reviewer_code JOIN models m ON m.code=r.model_code
            WHERE a.id IN ({placeholders})
            UNION
            SELECT r.code, m.code, m.api_key_ciphertext FROM session_reviewers x
            JOIN chats c ON c.session_id=x.session_id
            JOIN intent_reviewers r ON r.code=x.reviewer_code JOIN models m ON m.code=r.model_code
            WHERE c.account_id IN ({placeholders})
        """, (*enabled, *enabled)).fetchall()
        usable = False
        for reviewer, model, ciphertext in {tuple(row) for row in rows}:
            if ciphertext is not None and self._usable(reviewer, model, ciphertext):
                usable = True
        return usable

    def reply_style_prompt(self, account_id: str) -> str | None:
        """账号绑定的回复风格正文，每次执行任务时读当前的；没有绑定，或绑定的已不是回复风格提示词时为 None。"""
        row = self.db.execute("""
            SELECT p.content FROM accounts a JOIN prompts p ON p.code=a.reply_style_prompt_code
            WHERE a.id=? AND p.scene=?
        """, (account_id, STYLE_SCENE)).fetchone()
        return row["content"] if row is not None else None

    # ----------------------------------------------------------------- 资源 ----
    def _stored_resources(self) -> dict[str, Resource]:
        paths = {row["resource_code"]: row for row in self.db.execute("SELECT * FROM resource_paths")}
        tools = {row["resource_code"]: row for row in self.db.execute("SELECT * FROM resource_tools")}
        mcps = {row["resource_code"]: row for row in self.db.execute("SELECT * FROM resource_mcp")}
        resources: dict[str, Resource] = {}
        for row in self.db.execute("SELECT * FROM resources ORDER BY code"):
            code, kind, description = row["code"], row["kind"], row["description"]
            if kind == "path" and code in paths:
                detail = paths[code]
                modes = [mode for mode, flag in (("read", detail["read_mode"]), ("write", detail["write_mode"])) if flag]
                if modes:
                    resources[code] = PathResource(kind="path", description=description, path=detail["path"],
                                                   modes=modes, concurrency=detail["concurrency"])
            elif kind == "tool" and code in tools:
                detail = tools[code]
                resources[code] = ToolResource(kind="tool", description=description, action=detail["action"],
                                               pattern=detail["pattern"], workdir=detail["workdir"])
            elif kind == "mcp" and code in mcps:
                resources[code] = McpResource(kind="mcp", description=description, action=mcps[code]["action"])
            else:
                log.warning("资源 %s 的 %s 明细缺失，按不可用处理", code, kind)
        return resources

    def dynamic_skills(self) -> dict[str, SkillResource]:
        """本机 Skill 目录下的两种形式（OpenCode V2 的约定）：顶层 `*.md` 文件，以及含 `SKILL.md` 的目录。

        code 取文件名（不含扩展名）或目录名，须符合 code 规则；同一 code 两种形式并存时目录形式优先。
        不存表，每次读取；目录不可读时视为没有。
        """
        skills: dict[str, SkillResource] = {}
        try:
            root = self.skills_dir.resolve()
            entries = sorted(root.iterdir())
        except (OSError, RuntimeError):
            return skills
        for entry in entries:
            found = self._skill_entry(root, entry)
            if found is None or found[0] in skills:
                continue
            code, path = found
            skills[code] = SkillResource(kind="skill", description=f"本机 Skill {code}", skill=code, path=path)
        return skills

    @staticmethod
    def _skill_entry(root: Path, entry: Path) -> tuple[str, str] | None:
        """条目对应的 (code, 解析后的路径)；不是受支持的两种形式、含符号链接或解析后越出 Skill 目录时返回 None。

        目录本身或其中的 SKILL.md 是符号链接的一律不下发（保守处理）；路径用解析后的结果核对边界，
        避免链接把这项只读授权引到 Skill 目录之外。
        """
        try:
            if entry.is_symlink():
                return None
            if entry.is_dir():
                document = entry / "SKILL.md"
                if document.is_symlink() or not document.is_file():
                    return None
                code = entry.name
            elif entry.is_file() and entry.suffix == ".md":
                code = entry.stem
            else:
                return None
            resolved = entry.resolve()
        except (OSError, RuntimeError):  # 条目在读取间隙消失、链接成环等：按不可用处理
            return None
        if not KEY_PATTERN.fullmatch(code) or resolved == root or not resolved.is_relative_to(root):
            return None
        return code, str(resolved)

    def catalog(self) -> dict[str, Resource]:
        """当前可授权的资源：本机 Skill 加上手工表；手工表里的同名资源优先。"""
        return {**self.dynamic_skills(), **self._stored_resources()}

    def _roles_using(self, resource_code: str) -> list[str]:
        return [row[0] for row in self.db.execute(
            "SELECT role_code FROM role_resources WHERE resource_code=? ORDER BY role_code", (resource_code,))]

    def _accounts_with(self, table: str, role_column: str, account_column: str) -> dict[str, list[str]]:
        """角色 code -> 以它为可用角色（account_roles）或默认角色（accounts.default_role）的账号 code。"""
        usage: dict[str, list[str]] = {}
        for code, account in self.db.execute(f"SELECT {role_column}, {account_column} FROM {table} ORDER BY 2"):
            usage.setdefault(code, []).append(account)
        return usage

    def resources(self) -> dict:
        stored, skills = self._stored_resources(), self.dynamic_skills()
        items = [self._resource_row(code, item, "stored") for code, item in stored.items()]
        items += [self._resource_row(code, item, "skill") for code, item in skills.items() if code not in stored]
        return {"items": items, "total": len(items), "nativeActions": sorted(NATIVE_ACTIONS)}

    def _resource_row(self, code: str, resource: Resource, source: str) -> dict:
        return {"code": code, **resource.model_dump(mode="json"), "dynamic": source == "skill", "source": source,
                "usedByRoles": self._roles_using(code)}

    def resource(self, code: str) -> dict | None:
        stored = self._stored_resources()
        if code in stored:
            return self._resource_row(code, stored[code], "stored")
        skill = self.dynamic_skills().get(code)
        return self._resource_row(code, skill, "skill") if skill is not None else None

    def create_resource(self, data) -> dict:
        resource = self._check_resource(data.code, data)
        with self._write():
            self._require_free(self.db.execute("SELECT 1 FROM resources WHERE code=?", (data.code,)).fetchone(),
                               "资源", data.code)
            if data.code in self.dynamic_skills():
                raise ConfigError(f"资源 {data.code} 与本机 Skill 重名，请换一个 code")
            now = time.time()
            self.db.execute("INSERT INTO resources VALUES (?,?,?,?,?)",
                            (data.code, resource.kind, resource.description, now, now))
            self._write_detail(data.code, resource)
        return self.resource(data.code)

    def update_resource(self, code: str, spec) -> dict:
        if self._fetch("resources", code, "资源")["kind"] != spec.kind:
            raise ConfigError("资源的类型不能修改")
        resource = self._check_resource(code, spec)
        with self._write():
            self.db.execute("UPDATE resources SET description=?, updated_at=? WHERE code=?",
                            (resource.description, time.time(), code))
            self._write_detail(code, resource)
        return self.resource(code)

    def delete_resource(self, code: str) -> None:
        self._fetch("resources", code, "资源")
        with self._write():
            self._restrict(self.db.execute("SELECT 1 FROM role_resources WHERE resource_code=?", (code,)).fetchone(),
                           f"资源 {code} 正被角色引用，不能删除")
            self.db.execute("DELETE FROM resources WHERE code=?", (code,))

    def _write_detail(self, code: str, resource: Resource) -> None:
        for table in ("resource_paths", "resource_tools", "resource_mcp"):
            self.db.execute(f"DELETE FROM {table} WHERE resource_code=?", (code,))
        if isinstance(resource, PathResource):
            self.db.execute("INSERT INTO resource_paths VALUES (?,?,?,?,?)",
                            (code, resource.path, int("read" in resource.modes), int("write" in resource.modes),
                             resource.concurrency))
        elif isinstance(resource, ToolResource):
            self.db.execute("INSERT INTO resource_tools VALUES (?,?,?,?)",
                            (code, resource.action, resource.pattern, resource.workdir))
        elif isinstance(resource, McpResource):
            self.db.execute("INSERT INTO resource_mcp VALUES (?,?)", (code, resource.action))

    def _check_resource(self, code: str, spec) -> Resource:
        """路径边界、动作与匹配规则沿用 YAML 配置时期的校验，不因搬到状态库而放宽。"""
        if spec.kind == "path":
            bases = [self.root, self.code_base, SYSTEM_TEMP]
            if "write" not in spec.modes:
                bases.append(self.agents_dir)  # 只读资源可以落在 ~/.agents 内
            return PathResource(kind="path", description=spec.description,
                                path=Config._resource_path(code, spec.path, self.root, self.app_home, *bases,
                                                           allow_root=True),
                                modes=list(spec.modes), concurrency=spec.concurrency)
        if spec.kind == "tool":
            if spec.action in SPECIAL_ACTIONS:
                raise ConfigError(f"{code}: 该动作不能直接授权；文件请使用 path 资源，Skill 在角色里直接引用本机 Skill")
            workdir = None
            if spec.workdir is not None:
                if spec.action != "shell":
                    raise ConfigError(f"{code}: workdir 只用于 shell 工具")
                workdir = Config._resource_path(code, spec.workdir, self.root, self.app_home, self.code_base)
            return ToolResource(kind="tool", description=spec.description, action=spec.action, pattern=spec.pattern,
                                workdir=workdir)
        if "_" not in spec.action or spec.action in NATIVE_ACTIONS:
            raise ConfigError(f"{code}: MCP resource 需要填写具体工具动作")
        return McpResource(kind="mcp", description=spec.description, action=spec.action)

    # ----------------------------------------------------------------- 角色 ----
    def roles(self) -> list[dict]:
        assigned = self._accounts_with("account_roles", "role_code", "account_id")
        defaults = self._accounts_with("accounts", "default_role", "id")
        sessions = dict(self.db.execute("SELECT role_code, COUNT(*) FROM session_roles GROUP BY role_code"))
        return [{"code": code, "name": name, "description": description, "resources": self._role_resources(code),
                 "accounts": assigned.get(code, []), "isDefaultFor": defaults.get(code, []),
                 "sessions": sessions.get(code, 0), "createdAt": created, "updatedAt": updated}
                for code, name, description, created, updated in self.db.execute(
                    "SELECT code,name,description,created_at,updated_at FROM roles ORDER BY code")]

    def role(self, code: str) -> dict | None:
        row = self.db.execute("SELECT * FROM roles WHERE code=?", (code,)).fetchone()
        return next((item for item in self.roles() if item["code"] == code), None) if row is not None else None

    def _role_resources(self, code: str) -> list[str]:
        return [row[0] for row in self.db.execute(
            "SELECT resource_code FROM role_resources WHERE role_code=? ORDER BY rowid", (code,))]

    def _check_role_resources(self, codes: list[str]) -> None:
        catalog = self.catalog()
        missing = [code for code in codes if code not in catalog]
        if missing:
            raise ConfigError("角色引用了当前目录里没有的资源：" + "、".join(missing))

    def create_role(self, data: inputs.RoleCreate) -> dict:
        now = time.time()
        with self._write():
            self._check_role_resources(data.resources)
            self._require_free(self.db.execute("SELECT 1 FROM roles WHERE code=?", (data.code,)).fetchone(),
                               "角色", data.code)
            self.db.execute("INSERT INTO roles VALUES (?,?,?,?,?)", (data.code, data.name, data.description, now, now))
            self._write_role_resources(data.code, data.resources)
        return self.role(data.code)

    def update_role(self, code: str, data: inputs.RoleUpdate) -> dict:
        changes = {name: getattr(data, name) for name in data.model_fields_set}
        with self._write():
            self._fetch("roles", code, "角色")
            resources = changes.pop("resources", None)
            if resources is not None:
                self._check_role_resources(resources)
            self._touch("roles", code, {"name": "name", "description": "description"}, changes)
            if resources is not None:
                self._write_role_resources(code, resources)
        return self.role(code)

    def _write_role_resources(self, code: str, resources: list[str]) -> None:
        self.db.execute("DELETE FROM role_resources WHERE role_code=?", (code,))
        self.db.executemany("INSERT INTO role_resources VALUES (?,?)", [(code, item) for item in resources])

    def delete_role(self, code: str) -> None:
        self._fetch("roles", code, "角色")
        with self._write():
            self._restrict(self.db.execute("SELECT 1 FROM account_roles WHERE role_code=?", (code,)).fetchone(),
                           f"角色 {code} 已分配给 Bot 账号，不能删除")
            self._restrict(self.db.execute("SELECT 1 FROM accounts WHERE default_role=?", (code,)).fetchone(),
                           f"角色 {code} 是 Bot 账号的默认角色，不能删除")
            self._restrict(self.db.execute("SELECT 1 FROM session_roles WHERE role_code=?", (code,)).fetchone(),
                           f"角色 {code} 正被会话使用，不能删除")
            self.db.execute("DELETE FROM roles WHERE code=?", (code,))

    # ------------------------------------------------------------- Bot 账号 ----
    def _children(self, account_id: str) -> dict:
        return {
            "roles": [row[0] for row in self.db.execute(
                "SELECT role_code FROM account_roles WHERE account_id=? ORDER BY role_code", (account_id,))],
            "task_delegates": [row[0] for row in self.db.execute(
                "SELECT sender_id FROM account_delegates WHERE account_id=? ORDER BY sender_id", (account_id,))],
            "user_names": dict(self.db.execute(
                "SELECT sender_id, name FROM account_user_names WHERE account_id=? ORDER BY sender_id", (account_id,))),
            "group_names": dict(self.db.execute(
                "SELECT chat_id, name FROM account_group_names WHERE account_id=? ORDER BY chat_id", (account_id,))),
        }

    def _account_data(self, row) -> dict:
        """账号行的字段形态（与 AccountCreate 同名），不含 Secret 明文或密文。"""
        return {"code": row["id"], "name": row["name"], "channel": row["channel"], "bot_id": row["bot_id"],
                "enabled": bool(row["enabled"]), "external_tenant": row["external_tenant"],
                "mention_prefix": row["mention_prefix"],
                "default_reviewer_code": row["default_reviewer_code"],
                "reply_style_prompt_code": row["reply_style_prompt_code"],
                "default_role": row["default_role"],
                "wecom_identity": ({"cli": row["wecom_cli"] or "wecom-cli", "config_dir": row["wecom_config_dir"]}
                                   if row["wecom_config_dir"] else None),
                **self._children(row["id"])}

    @staticmethod
    def _account_row(data: dict, *, has_secret: bool, has_history: bool, created_at, updated_at) -> dict:
        return {"code": data["code"], "name": data["name"], "channel": data["channel"], "botId": data["bot_id"],
                "enabled": data["enabled"], "hasSecret": has_secret, "externalTenant": data["external_tenant"],
                "mentionPrefix": data["mention_prefix"],
                "defaultReviewerCode": data["default_reviewer_code"], "replyStylePromptCode": data["reply_style_prompt_code"],
                "defaultRole": data["default_role"], "roles": data["roles"],
                "taskDelegates": data["task_delegates"], "userNames": data["user_names"],
                "groupNames": data["group_names"],
                "wecomIdentity": ({"cli": data["wecom_identity"]["cli"], "configDir": data["wecom_identity"]["config_dir"]}
                                  if data["wecom_identity"] else None),
                "hasHistory": has_history, "createdAt": created_at, "updatedAt": updated_at}

    def _has_history(self, account_id: str) -> bool:
        return any(self.db.execute(f"SELECT 1 FROM {table} WHERE account_id=? LIMIT 1", (account_id,)).fetchone()
                   for table in HISTORY_TABLES)

    def _view(self, row) -> dict:
        return self._account_row(self._account_data(row), has_secret=row["secret_ciphertext"] is not None,
                                 has_history=self._has_history(row["id"]), created_at=row["created_at"],
                                 updated_at=row["updated_at"])

    def accounts(self) -> list[dict]:
        return [self._view(row) for row in self.db.execute("SELECT * FROM accounts ORDER BY created_at, id")]

    def account(self, code: str) -> dict | None:
        row = self.db.execute("SELECT * FROM accounts WHERE id=?", (code,)).fetchone()
        return self._view(row) if row is not None else None

    def name_maps(self) -> list:
        """管理台只读记录用的账号展示信息：不触发账号运行期校验，也不解密 Secret。"""
        rows = self.db.execute("SELECT * FROM accounts ORDER BY id").fetchall()
        return [SimpleNamespace(id=row["id"], enabled=bool(row["enabled"]), **self._children(row["id"]))
                for row in rows]

    def create_account(self, data: inputs.AccountCreate) -> dict:
        now = time.time()
        with self._write():
            self._require_free(self.db.execute("SELECT 1 FROM accounts WHERE id=?", (data.code,)).fetchone(),
                               "账号", data.code)
            self._validate_account(data, None)
            # 停用的账号可以没有 Secret；启用时的必填校验在 AccountCreate 模型里。
            stored = self.vault.encrypt(data.secret.get_secret_value()) if data.secret is not None else None
            columns = self._account_columns(data, stored=stored)
            self.db.execute(f"""
                INSERT INTO accounts(id,channel,{','.join(columns)},created_at,updated_at)
                VALUES ({','.join('?' for _ in range(len(columns) + 4))})
            """, (data.code, data.channel, *columns.values(), now, now))
            self.db.execute("INSERT INTO account_identities VALUES (?,?,?) ON CONFLICT(code) DO NOTHING",
                            (data.code, data.channel, data.bot_id))
            self._write_children(data)
        return self.account(data.code)

    def update_account(self, code: str, data: inputs.AccountUpdate) -> dict:
        submitted = "secret" in data.model_fields_set
        changes = {name: getattr(data, name) for name in data.model_fields_set}
        secret = changes.pop("secret", None)
        with self._write():
            row = self._fetch("accounts", code, "账号", key="id")  # 锁内重读：合并与校验依据当前这一行
            merged = {**self._account_data(row), **changes}
            # Secret 只收不发：未提交时沿用库里的密文（校验时用占位值表示“已有”），提交 null 表示清除。
            kept = not submitted
            merged["secret"] = (SecretStr("kept") if kept else secret) if (kept and row["secret_ciphertext"] or not kept) else None
            entity = inputs.AccountCreate.model_validate(merged)
            self._validate_account(entity, row)
            stored = row["secret_ciphertext"] if kept else (
                self.vault.encrypt(entity.secret.get_secret_value()) if entity.secret is not None else None)
            columns = self._account_columns(entity, stored=stored)
            self.db.execute(f"UPDATE accounts SET {', '.join(f'{name}=?' for name in columns)}, updated_at=? WHERE id=?",
                            (*columns.values(), time.time(), code))
            self._write_children(entity)
        return self.account(code)

    def _check_bot_id(self, entity) -> None:
        row = self.db.execute("SELECT id FROM accounts WHERE channel=? AND bot_id=?", (entity.channel, entity.bot_id)).fetchone()
        if row is not None and row["id"] != entity.code:
            raise ConfigError(f"BotID 已被账号 {row['id']} 使用")

    @staticmethod
    def _account_columns(entity, *, stored: str | None) -> dict:
        """账号的主体列（不含 code、channel 与时间），新建与更新共用同一顺序；stored 是 Secret 密文。"""
        identity = entity.wecom_identity
        return {"name": entity.name, "bot_id": entity.bot_id, "secret_ciphertext": stored,
                "enabled": int(entity.enabled), "external_tenant": entity.external_tenant,
                "mention_prefix": entity.mention_prefix,
                "default_reviewer_code": entity.default_reviewer_code,
                "reply_style_prompt_code": entity.reply_style_prompt_code,
                "default_role": entity.default_role, "wecom_cli": identity.cli if identity else None,
                "wecom_config_dir": identity.config_dir if identity else None}

    def _write_children(self, entity) -> None:
        code = entity.code
        for table in ("account_roles", "account_delegates", "account_user_names", "account_group_names"):
            self.db.execute(f"DELETE FROM {table} WHERE account_id=?", (code,))
        self.db.executemany("INSERT INTO account_roles VALUES (?,?)", [(code, item) for item in entity.roles])
        self.db.executemany("INSERT INTO account_delegates VALUES (?,?)", [(code, item) for item in entity.task_delegates])
        self.db.executemany("INSERT INTO account_user_names VALUES (?,?,?)",
                            [(code, key, value) for key, value in entity.user_names.items()])
        self.db.executemany("INSERT INTO account_group_names VALUES (?,?,?)",
                            [(code, key, value) for key, value in entity.group_names.items()])

    def _validate_account(self, entity: inputs.AccountCreate, row) -> None:
        code, label = entity.code, f"账号 {entity.code}"
        known = {item[0] for item in self.db.execute("SELECT code FROM roles")}
        if set(entity.roles) - known:
            raise ConfigError(f"{label} 引用了不存在的角色：" + "、".join(sorted(set(entity.roles) - known)))
        if entity.default_role is not None and entity.default_role not in entity.roles:
            raise ConfigError(f"{label} 的 defaultRole 必须是该账号可用的角色（roles 之一）")
        if row is not None:
            # 与旧 Store.register 契约一致：账号 code 登记后 BotID 即不可变。运行中的桥接仍按这个 code 收
            # 旧 Bot 的消息，换绑会让旧连接写进新 Bot；换机器人必须用新的账号 code。
            if (row["channel"], row["bot_id"]) != (entity.channel, entity.bot_id):
                raise Restricted(f"{label} 不能更换 BotID；换机器人请使用新的账号 code")
            # 本次更新要从可用角色里移除、且仍被该账号会话引用的角色不能移，否则这些会话会无声地失去授权。
            # 账号早已不再持有的角色（旧数据里的悬空引用）不算这次移除，由 delete_role 的引用检查兜底。
            assigned = {item[0] for item in self.db.execute(
                "SELECT role_code FROM account_roles WHERE account_id=?", (code,))}
            bound = {item[0] for item in self.db.execute("""
                SELECT x.role_code FROM session_roles x JOIN chats c ON c.session_id=x.session_id WHERE c.account_id=?
            """, (code,))}
            removed = (assigned & bound) - set(entity.roles)
            if removed:
                raise Restricted(f"{label} 的角色 {'、'.join(sorted(removed))} 仍被该账号的会话使用，不能从可用角色里移除；"
                                 "请先清除这些会话的角色覆盖")
        else:
            self._check_bot_id(entity)
            registered = self.db.execute("SELECT channel, bot_id FROM account_identities WHERE code=?", (code,)).fetchone()
            if registered is not None and tuple(registered) != (entity.channel, entity.bot_id):
                raise Restricted(f"{label} 曾以另一个 BotID 登记，不能再用它连接别的机器人；请使用新的账号 code")
        if entity.wecom_identity is not None:
            try:
                identity = WeComIdentity(cli=entity.wecom_identity.cli, config_dir=entity.wecom_identity.config_dir)
            except ValidationError as error:
                raise ConfigError("；".join(f"wecomIdentity.{item['loc'][0]}: {item['msg']}" for item in
                                            error.errors(include_input=False, include_context=False, include_url=False))) from None
            entity.wecom_identity = inputs.WecomIdentityInput(cli=identity.cli, config_dir=identity.config_dir)
            configured = Path(identity.config_dir)
            # 授权目录含 CLI 凭据，不能落在桥接数据目录（会话工作区、状态）或应用目录内。
            if any(path == base or path.is_relative_to(base) for path in (configured, configured.resolve())
                   for base in (self.root, self.app_home)):
                raise ConfigError(f"{label}: wecomIdentity.configDir 不能放在桥接数据目录或应用目录内")
        # 审核器与回复风格提示词都是全局配置，账号只按 code 引用；引用的用途在这里核对，之后提示词的用途不会再变。
        if entity.default_reviewer_code is not None and self.db.execute(
                "SELECT 1 FROM intent_reviewers WHERE code=?", (entity.default_reviewer_code,)).fetchone() is None:
            raise ConfigError(f"{label} 引用了不存在的审核器：{entity.default_reviewer_code}")
        if entity.reply_style_prompt_code is not None:
            prompt = self.db.execute("SELECT scene FROM prompts WHERE code=?", (entity.reply_style_prompt_code,)).fetchone()
            if prompt is None:
                raise ConfigError(f"{label} 引用了不存在的提示词：{entity.reply_style_prompt_code}")
            if prompt["scene"] != STYLE_SCENE:
                raise ConfigError(f"{label} 的 replyStylePromptCode 只能绑定回复风格提示词，"
                                  f"{entity.reply_style_prompt_code} 是意图审核提示词")

    def delete_account(self, code: str) -> None:
        with self._write():
            self._fetch("accounts", code, "账号", key="id")
            if self._has_history(code):
                raise Restricted(f"账号 {code} 已有任务或会话历史，不能删除；请把 enabled 设为 false 停用")
            # account_identities 里的登记保留：这个 code 以后不能再连到另一个 BotID 上。
            self.db.execute("DELETE FROM accounts WHERE id=?", (code,))

    def runtime_accounts(self) -> list[Account]:
        """启动时读出的账号对象：连接与资料字段在重启前保持不变；access 留空，权限每次从状态库读取。"""
        accounts = []
        for row in self.db.execute("SELECT * FROM accounts ORDER BY created_at, id"):
            data = self._account_data(row)
            identity = data["wecom_identity"]
            accounts.append(Account(
                id=row["id"], bot_id=row["bot_id"], channel="wecom", enabled=bool(row["enabled"]),
                secret=SecretStr(self.vault.decrypt(row["secret_ciphertext"])) if row["secret_ciphertext"] else None,
                external_tenant=row["external_tenant"], mention_prefix=row["mention_prefix"], access=AccessPolicy(roles={}),
                task_delegates=data["task_delegates"], user_names=data["user_names"], group_names=data["group_names"],
                wecom_identity=WeComIdentity(cli=identity["cli"], config_dir=identity["config_dir"]) if identity else None))
        return accounts

    def runtime(self, settings: Settings) -> Runtime:
        accounts = self.runtime_accounts()
        enabled = [account for account in accounts if account.enabled]
        if not enabled:
            raise ConfigError("请先配置并启用至少一个企微机器人。")
        return Runtime(settings, accounts, {account.id: account.read_bot_secret() for account in enabled})

    # ------------------------------------------------------------- 会话角色 ----
    def session_role(self, session_id: str) -> dict:
        row = self.db.execute("""
            SELECT c.account_id, c.chat_type, c.chat_id, x.role_code, a.default_role
            FROM chats c JOIN accounts a ON a.id=c.account_id
            LEFT JOIN session_roles x ON x.session_id=c.session_id WHERE c.session_id=?
        """, (session_id,)).fetchone()
        if row is None:
            raise NotFound(f"会话 {session_id} 不存在")
        code = row["role_code"] or row["default_role"]
        if code is not None and not (
                self.db.execute("SELECT 1 FROM roles WHERE code=?", (code,)).fetchone()
                and self.db.execute("SELECT 1 FROM account_roles WHERE account_id=? AND role_code=?",
                                    (row["account_id"], code)).fetchone()):
            code = None  # 角色已不存在或不再分配给该账号：会话拿不到角色
        return {"sessionId": session_id, "accountId": row["account_id"], "chatType": row["chat_type"],
                "chatId": row["chat_id"], "roleCode": row["role_code"], "inherited": row["role_code"] is None,
                "effectiveRoleCode": code}

    def account_session_roles(self, account_id: str) -> list[dict]:
        """某账号下已指定角色覆盖的会话。"""
        return [{"session_id": row["session_id"], "chat_type": row["chat_type"], "chat_id": row["chat_id"],
                 "role_code": row["role_code"]} for row in self.db.execute("""
            SELECT c.session_id, c.chat_type, c.chat_id, x.role_code FROM session_roles x
            JOIN chats c ON c.session_id=x.session_id WHERE c.account_id=? ORDER BY c.chat_type, c.chat_id
        """, (account_id,))]

    def session_of(self, account_id: str, chat_type: str, chat_id: str) -> str | None:
        """账号、会话类型与平台会话 ID 对应的桥接会话；会话产生后才存在。"""
        row = self.db.execute("SELECT session_id FROM chats WHERE account_id=? AND chat_type=? AND chat_id=?",
                              (account_id, chat_type, chat_id)).fetchone()
        return row["session_id"] if row is not None else None

    def _assign_role(self, session_id: str, account_id: str, role_code: str | None) -> None:
        """写会话的角色覆盖；调用方已在写事务内确认会话行属于 account_id。role_code 为空即清除，回落到账号默认角色。

        角色 code 就是普通 code：叫 deny 的角色按它自己的资源生效，不表示“显式禁用会话”。
        """
        if role_code is None:
            self.db.execute("DELETE FROM session_roles WHERE session_id=?", (session_id,))
            return
        if self.db.execute("SELECT 1 FROM roles WHERE code=?", (role_code,)).fetchone() is None:
            raise ConfigError(f"角色 {role_code} 不存在")
        if not self.db.execute("SELECT 1 FROM account_roles WHERE account_id=? AND role_code=?",
                               (account_id, role_code)).fetchone():
            raise ConfigError(f"角色 {role_code} 未分配给该会话所属的 Bot 账号")
        self.db.execute("""
            INSERT INTO session_roles VALUES (?,?,?) ON CONFLICT(session_id) DO UPDATE SET
                role_code=excluded.role_code, updated_at=excluded.updated_at
        """, (session_id, role_code, time.time()))

    def set_session_role(self, session_id: str, role_code: str | None) -> dict:
        with self._write():
            chat = self.db.execute("SELECT account_id FROM chats WHERE session_id=?", (session_id,)).fetchone()
            if chat is None:
                raise NotFound(f"会话 {session_id} 不存在")
            self._assign_role(session_id, chat["account_id"], role_code)
        return self.session_role(session_id)

    def set_chat_role(self, account_id: str, chat_type: str, chat_id: str, role_code: str | None) -> dict:
        """按平台会话指定或清除角色覆盖；会话还没有记录时先登记会话行，首条消息到达时沿用这一行。

        账号没有默认角色时，会话必须在第一条消息之前拿到角色才可能被受理。这里只写状态库：不创建
        OpenCode 会话，也不建会话目录。chat_key、session_id 与 owner 由 Store.register_chat 生成，与之后
        受理任务时写入的是同一行，已有会话的 ID 不变。清除覆盖只删 session_roles，不改账号默认角色。
        role_code 为空且会话从未出现过时没有可清除的覆盖，按不存在处理。
        """
        if chat_type not in {"single", "group"}:
            raise ConfigError("会话类型必须是 single（私聊）或 group（群聊）")
        if not chat_id or len(chat_id) > 256 or any(ord(char) < 33 or ord(char) == 127 for char in chat_id):
            raise ConfigError("成员或群 ID 无效")
        with self._write():
            if self.db.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone() is None:
                raise NotFound(f"账号 {account_id} 不存在")
            chat = self.store.chat((account_id, chat_type, chat_id))
            if chat is None:
                if role_code is None:
                    raise NotFound(f"账号 {account_id} 下没有会话 {chat_type} {chat_id}，没有可清除的角色覆盖")
                chat = self.store.register_chat((account_id, chat_type, chat_id))
            self._assign_role(chat["session_id"], account_id, role_code)
        return self.session_role(chat["session_id"])

    # ------------------------------------------------------------- 会话审核器 ----
    def session_reviewer(self, session_id: str) -> dict:
        """会话的审核器：有覆盖就是覆盖的 code；inherited 为 true 表示没有覆盖，沿用账号的 defaultReviewerCode。"""
        row = self.db.execute("""
            SELECT c.account_id, c.chat_type, c.chat_id, x.reviewer_code, a.default_reviewer_code
            FROM chats c JOIN accounts a ON a.id=c.account_id
            LEFT JOIN session_reviewers x ON x.session_id=c.session_id WHERE c.session_id=?
        """, (session_id,)).fetchone()
        if row is None:
            raise NotFound(f"会话 {session_id} 不存在")
        return {"sessionId": session_id, "accountId": row["account_id"], "chatType": row["chat_type"],
                "chatId": row["chat_id"], "reviewerCode": row["reviewer_code"], "inherited": row["reviewer_code"] is None,
                "effectiveReviewerCode": row["reviewer_code"] or row["default_reviewer_code"]}

    def set_session_reviewer(self, session_id: str, reviewer_code: str | None) -> dict:
        """写会话的审核器覆盖，下一条消息就按它审核；reviewer_code 为空即清除，回落到账号的默认审核器。

        审核器是全局配置，不按账号分配：任何存在的审核器都可以指定给任何会话。
        """
        with self._write():
            chat = self.db.execute("SELECT account_id FROM chats WHERE session_id=?", (session_id,)).fetchone()
            if chat is None:
                raise NotFound(f"会话 {session_id} 不存在")
            if reviewer_code is None:
                self.db.execute("DELETE FROM session_reviewers WHERE session_id=?", (session_id,))
            else:
                if self.db.execute("SELECT 1 FROM intent_reviewers WHERE code=?", (reviewer_code,)).fetchone() is None:
                    raise ConfigError(f"审核器 {reviewer_code} 不存在")
                self.db.execute("""
                    INSERT INTO session_reviewers VALUES (?,?,?) ON CONFLICT(session_id) DO UPDATE SET
                        reviewer_code=excluded.reviewer_code, updated_at=excluded.updated_at
                """, (session_id, reviewer_code, time.time()))
        return self.session_reviewer(session_id)

    # --------------------------------------------------------- 运行期权限快照 ----
    def access(self, account_id: str, scope: str, external_id: str) -> Access:
        """一次读取里取齐：会话覆盖、账号默认角色与可用角色、角色资源和当前资源目录。

        会话没有覆盖时回落到账号默认角色；默认角色为空、或已不在该账号可用角色内，会话拿不到角色。
        角色引用的本机 Skill 此刻不在目录里时不下发（不授权）。
        """
        chat_type = "single" if scope == "user" else "group"
        db = self.db
        nested = db.in_transaction
        if not nested:
            db.execute("BEGIN")
        try:
            override = db.execute("""
                SELECT x.role_code FROM session_roles x JOIN chats c ON c.session_id=x.session_id
                WHERE c.account_id=? AND c.chat_type=? AND c.chat_id=?
            """, (account_id, chat_type, external_id)).fetchone()
            account = db.execute("SELECT default_role FROM accounts WHERE id=?", (account_id,)).fetchone()
            available = {row[0] for row in db.execute("SELECT role_code FROM account_roles WHERE account_id=?", (account_id,))}
            resources = self.catalog()
            roles = {}
            for code, resource in db.execute("SELECT role_code, resource_code FROM role_resources ORDER BY rowid"):
                if resource in resources:
                    roles.setdefault(code, Role(resources=[])).resources.append(resource)
            for code in (row[0] for row in db.execute("SELECT code FROM roles")):
                roles.setdefault(code, Role(resources=[]))
        except BaseException:
            if not nested:
                db.execute("ROLLBACK")
            raise
        if not nested:
            db.execute("COMMIT")
        code = (override[0] if override else None) or (account[0] if account else None)
        role = roles.get(code) if code in available else None
        return Access(resources=resources, roles=roles, role=role)
