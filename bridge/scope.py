"""会话目录里的 bridge-scope.json：桥接器为每个桥接会话维护的唯一授权范围清单。"""

import contextlib
import json
import os
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

SCOPE_FILE = "bridge-scope.json"


def scope_path(directory: Path) -> Path:
    return directory / SCOPE_FILE


def modified_at(info: os.stat_result) -> str:
    """保留纳秒的 UTC 修改时间，用作清单版本号。"""
    seconds, nanoseconds = divmod(info.st_mtime_ns, 1_000_000_000)
    return f"{datetime.fromtimestamp(seconds, UTC).strftime('%Y-%m-%dT%H:%M:%S')}.{nanoseconds:09d}Z"


def scope_bytes(decision, resources: dict) -> bytes:
    """同一获准范围始终生成相同的 UTF-8 内容。"""
    document = {"resources": resources, "scope": decision.model_dump()}
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def publish(directory: Path, content: bytes) -> dict:
    """发布清单并返回 {"path", "modified_at"}。

    内容一致时不写、不改 mtime；内容变化时在同一目录写临时文件后原子替换。
    会话目录或清单位置已是符号链接（或其他非常规文件）时明确失败，不跟随写出会话。
    """
    if directory.resolve() != directory:
        raise ValueError("会话工作目录包含符号链接")
    path = scope_path(directory)
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{SCOPE_FILE} 不是普通文件（可能是符号链接），拒绝覆盖")
        if path.read_bytes() == content:
            return {"path": path.as_posix(), "modified_at": modified_at(info)}
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=".bridge-scope-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.read_bytes() != content:
        raise ValueError(f"{SCOPE_FILE} 发布后与本轮获准范围不一致")
    return {"path": path.as_posix(), "modified_at": modified_at(info)}
