"""管理台访问令牌的会话表：与桥接状态库共用 state/bridge.sqlite，单独建表，不走 Repository 的迁移。

令牌是 32 字节随机数的 URL-safe 编码，只在签发时返回一次，库里只存 SHA-256 摘要和元数据。
校验是一次按主键的读，不写库；签发和撤销各用一个短事务。固定 24 小时，不续期，也不限制会话数量。
到期的行不删除：过期只在校验时拒绝，谁在什么时候登录、何时撤销的记录留作审计。

每次操作开一条短连接。校验和撤销不建库、不建表：状态库打不开时抛出异常，由调用方按故障处理，
不能当作令牌失效。
"""

import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path


TOKEN_TTL = 24 * 3600
TOKEN_BYTES = 32
USER_AGENT_LIMIT = 256
# token_urlsafe(32)：32 字节按 6 位一组做 Base64URL 编码，去掉填充后固定是 43 个字符。
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
# token_hash 是令牌的 SHA-256 摘要（十六进制），令牌明文不落盘。
# username 是签发时配置的管理用户名；source 区分网页登录（web）与本机命令签发（cli）。
# user_agent：web 请求的 User-Agent；cli 是命令名。peer：web 取已确认的连接对端地址，不读转发头，
# 经反向代理时记下的就是反代地址；cli 记 local。hostname：cli 签发命令所在的主机名，只是自述的设备信息，
# 未经核验，不是浏览器设备；web 为 NULL。时间都是 Unix 秒；未撤销时 revoked_at 为 NULL。
SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('web', 'cli')),
    user_agent TEXT NOT NULL,
    peer TEXT NOT NULL,
    hostname TEXT,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
)
"""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def storable(text: str) -> str:
    """可以落库的文本：HTTP 头和主机名里可能带着按字节转义出来的孤立代理项或控制字符，SQLite 存不了，写库前去掉。"""
    return "".join(char for char in text if char.isprintable())


class SessionStore:
    """管理台会话表的读写入口；path 是应用目录下的 state/bridge.sqlite。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._prepared = False

    def _connect(self, *, create: bool) -> sqlite3.Connection:
        if create:
            return sqlite3.connect(self.path, timeout=2, isolation_level=None)
        return sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=rw", uri=True, timeout=2, isolation_level=None)

    def prepare(self) -> None:
        """确保会话表存在，状态库文件不存在时一并创建；管理服务启动或搭建应用时调用，之后不再重复。"""
        if self._prepared:
            return
        with closing(self._connect(create=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCHEMA)
        self._prepared = True

    def issue(self, *, username: str, source: str, user_agent: str, peer: str,
              hostname: str | None = None) -> tuple[str, int]:
        """签发一个 24 小时有效的令牌，返回令牌和到期时间（Unix 秒）。历史行一律保留，不在这里清理。"""
        self.prepare()
        token = secrets.token_urlsafe(TOKEN_BYTES)
        issued_at = int(time.time())
        expires_at = issued_at + TOKEN_TTL
        with closing(self._connect(create=False)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO admin_sessions VALUES (?,?,?,?,?,?,?,?,?)",
                       (digest(token), storable(username), source, storable(user_agent)[:USER_AGENT_LIMIT], peer,
                        None if hostname is None else storable(hostname), issued_at, expires_at, None))
        return token, expires_at

    def verify(self, token: str) -> bool:
        """令牌有效返回 True；没见过、已到期或已撤销返回 False。只读，不写库。"""
        with closing(self._connect(create=False)) as db:
            row = db.execute("SELECT expires_at, revoked_at FROM admin_sessions WHERE token_hash = ?",
                             (digest(token),)).fetchone()
        return row is not None and row[1] is None and row[0] > time.time()

    def revoke(self, token: str) -> None:
        """撤销令牌；已经撤销的保留第一次的撤销时间。"""
        with closing(self._connect(create=False)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE admin_sessions SET revoked_at = COALESCE(revoked_at, ?) WHERE token_hash = ?",
                       (int(time.time()), digest(token)))
