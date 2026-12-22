"""会话目录里的 bridge-context.md：桥接器为每个桥接会话维护的唯一低频上下文文件。

模板首行 `# Bridge 会话上下文`，次行 `版本：<UTC 纳秒时间戳>`，其后是正文。
版本在正文变化时生效为新时间戳并原子写入；正文（去掉版本行）不变时沿用原版本、不重写，
mtime 变化不影响版本。每轮提示引用同一版本，模型据此复用已读内容。
旧的 bridge-scope.json 不再生成；磁盘上已有的旧清单保留为历史产物，由原工作区处理。
"""

import contextlib
import os
import re
import stat
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

CONTEXT_FILE = "bridge-context.md"
# v0.4.5 及更早版本写入会话目录的旧清单；不再生成，磁盘上已有的仍按只读保护。
LEGACY_SCOPE_FILE = "bridge-scope.json"
TITLE = "# Bridge 会话上下文"
VERSION = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z")
HEADER = re.compile(re.escape(TITLE) + r"\n版本：(?P<version>[^\n]+)\n")


def context_path(directory: Path) -> Path:
    return directory / CONTEXT_FILE


def utc_timestamp(nanoseconds: int) -> str:
    """纳秒 Unix 时间 → 保留纳秒的 UTC 时间，与文件 modified_at 同一格式。"""
    seconds, fraction = divmod(nanoseconds, 1_000_000_000)
    return f"{datetime.fromtimestamp(seconds, UTC).strftime('%Y-%m-%dT%H:%M:%S')}.{fraction:09d}Z"


def modified_at(info: os.stat_result) -> str:
    """文件修改时间的 UTC 纳秒格式；管理台预览回复风格文件时用作版本号。"""
    return utc_timestamp(info.st_mtime_ns)


def next_version(previous: str | None = None) -> str:
    """正文变化时生效的新版本：当前 UTC 时间，且与被替换的版本不同。"""
    now = time.time_ns()
    if utc_timestamp(now) == previous:
        now += 1
    return utc_timestamp(now)


def context_bytes(body: str, version: str) -> bytes:
    """模板首行、版本行和正文合成文件内容。"""
    return f"{TITLE}\n版本：{version}\n{body}".encode("utf-8")


def parse(content: bytes) -> tuple[str, str] | None:
    """拆出 (版本, 正文)；不是本模板的文件（含旧格式或损坏内容）返回 None。"""
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        return None
    match = HEADER.match(text)
    if match is None or VERSION.fullmatch(match["version"]) is None:
        return None
    return match["version"], text[match.end():]


def publish(directory: Path, body: str) -> dict:
    """发布上下文并返回 {"path", "relative", "version"}。

    正文与磁盘上现有文件一致时沿用其版本，不写、不改 mtime；正文变化时取新版本，
    在同一目录写临时文件后原子替换。会话目录或上下文位置已是符号链接（或其他非常规文件）时
    明确失败，不跟随写出会话。
    """
    if directory.resolve() != directory:
        raise ValueError("会话工作目录包含符号链接")
    path = context_path(directory)
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    existing = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{CONTEXT_FILE} 不是普通文件（可能是符号链接），拒绝覆盖")
        existing = parse(path.read_bytes())
        if existing is not None and existing[1] == body:
            return {"path": path.as_posix(), "relative": CONTEXT_FILE, "version": existing[0]}
    content = context_bytes(body, next_version(existing[0] if existing else None))
    _replace(path, content)
    return {"path": path.as_posix(), "relative": CONTEXT_FILE, "version": parse(content)[0]}


def _replace(path: Path, content: bytes) -> None:
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".bridge-context-", suffix=".tmp")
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
        raise ValueError(f"{CONTEXT_FILE} 发布后与本轮上下文不一致")


def upgrade(directory: Path, block: str, anchor: str, *legacy: str, section: str | None = None) -> bool:
    """给已存在的上下文正文换成新的静态区块，其余正文不动，按同样方式换新版本并原子写入。

    正文里已有 block 时不写。legacy 是已发布版本的旧块：正文里还有旧块时整块换成 block，旧块只应出现一次，
    万一重复，第一处换成新块、其余删掉，不会留下两段。给了 section（区块的标题行）而正文里有这一节却
    既不是新块也不是旧块时，把这一节整节换成 block。都没有时插在最后一次出现的 anchor（某一节的标题行）
    之前，找不到 anchor 就接在正文末尾。文件不存在或不是本模板时不写；会话目录或上下文位置是符号链接时
    明确失败。
    """
    if directory.resolve() != directory:
        raise ValueError("会话工作目录包含符号链接")
    path = context_path(directory)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{CONTEXT_FILE} 不是普通文件（可能是符号链接），拒绝覆盖")
    existing = parse(path.read_bytes())
    if existing is None or block in existing[1]:
        return False
    version, body = existing
    updated = None
    for old in legacy:
        if old and old in body:
            updated = body.replace(old, block, 1).replace(old, "")
            break
    if updated is None and section is not None:
        start = body.rfind("\n" + section + "\n")
        if start >= 0:
            # 从标题行起到下一节标题之前是同一节；换掉整节，节后的空行由新块自带的空行补上。
            start += 1
            end = body.find("\n## ", start)
            updated = body[:start] + block + (body[end + 1:] if end >= 0 else "")
    if updated is None:
        position = body.rfind(anchor)
        if position >= 0:
            updated = body[:position] + block + body[position:]
        else:
            updated = body.rstrip("\n") + "\n\n" + block.rstrip("\n") + "\n"
    _replace(path, context_bytes(updated, next_version(version)))
    return True
