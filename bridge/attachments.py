"""任务附件：受控副本、类型判定、逐件状态和清理，以及管理台只读读取附件的入口。

附件由运行中的任务经任务启动器登记（bridge.attach）。Bridge 把原产物复制为应用 home 下的
``state/attachments/<附件 ID>``（受控副本），并在 SQLite 的 ``attachments`` 行里记录原产物路径、
类型和这一件附件自己的投递状态。管理台只通过这里的 :func:`open_staged` 按登记行打开受控副本，
不接收任何路径。
"""
import hashlib
import mimetypes
import os
import re
import stat
import tempfile
import unicodedata
import warnings
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

ID = re.compile(r"a-[0-9a-f]{16}")
RETENTION = 24 * 60 * 60  # 登记满 24 小时的附件在每日清理时移除；清理前始终在册可用
MAX_PER_TASK = 10
MAX_REQUEST_PATHS = 20
# 企微原生图片消息只接受 PNG、JPEG、GIF；临时素材：图片 ≤10MB、文件 ≤20MB，
# 每片 ≤512KB、最多 100 片（见 bridge.wecom）。
NATIVE_IMAGES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif"}
WEBP = "image/webp"  # 企微不作为原生图片发送的格式：作为普通文件发送，管理台仍可按图片预览
PILLOW_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF", "image/webp": "WEBP"}
IMAGE_SIGNATURES = (
    ("image/png", b"\x89PNG\r\n\x1a\n"),
    ("image/jpeg", b"\xff\xd8\xff"),
    ("image/gif", b"GIF87a"),
    ("image/gif", b"GIF89a"),
    ("image/webp", b"RIFF"),
)
# 这些扩展名声明的是企微能发的图片格式：内容必须与之一致，不当作普通文件放行。
# BMP、TIFF、SVG 等不探测内容，按扩展名推断类型后作为普通文件发送，也不会被当作原生图片。
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024
MIN_FILE_BYTES = 5  # 企微临时素材的官方下限，更小的文件登记后也注定发不出去
MAX_NAME_BYTES = 256  # 企微文件名的 UTF-8 字节上限
COPY_CHUNK = 1024 * 1024
STATUSES = ("pending", "uploading", "sending", "sent", "failed", "unconfirmed", "cancelled")
# 逐件真实状态：pending/uploading/cancelled 未投递，sending 投递中，sent 已投递，failed/unconfirmed 为错误（原因在 detail）。
STATUS_LABEL = {"pending": "未投递", "uploading": "未投递", "sending": "投递中", "sent": "已投递",
                "cancelled": "未投递", "failed": "错误", "unconfirmed": "错误"}
STATUS_GROUP = {"pending": "pending", "uploading": "pending", "sending": "pending", "cancelled": "pending",
                "sent": "sent", "failed": "error", "unconfirmed": "error"}
# 预览只内联图片、音视频和文本源码；HTML、SVG、Markdown 与代码一律按纯文本返回，不在管理台执行。
TEXT_TYPES = frozenset({
    "application/json", "application/xml", "application/xhtml+xml", "application/javascript",
    "application/x-javascript", "application/x-python", "application/x-sh", "application/yaml",
    "application/x-yaml", "application/toml", "application/sql", "image/svg+xml",
})
KNOWN_TYPES = {".md": "text/markdown", ".markdown": "text/markdown", ".htm": "text/html", ".html": "text/html",
               ".csv": "text/csv", ".json": "application/json", ".yaml": "application/yaml",
               ".yml": "application/yaml", ".js": "text/javascript", ".mjs": "text/javascript",
               ".ts": "text/plain", ".tsx": "text/plain", ".jsx": "text/javascript", ".sh": "text/x-sh",
               ".py": "text/x-python", ".log": "text/plain", ".mp4": "video/mp4", ".webm": "video/webm",
               ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}

ATTACHMENT_SELECT = """
    SELECT x.id, x.task_id, x.name, x.path, x.registered_at, x.mime, x.status, x.detail,
           x.media, x.size, x.sha256, x.sent_at, x.attempts,
           t.account_id AS account_id, t.state AS task_state, t.chat_type AS chat_type,
           t.chat_id AS chat_id, c.chat_key AS chat_key, a.channel AS channel, a.bot_id AS bot_id,
           n.name AS chat_name
    FROM attachments x
    JOIN tasks t ON t.id = x.task_id
    LEFT JOIN chats c ON c.session_id = t.session_id
    LEFT JOIN accounts a ON a.id = t.account_id
    LEFT JOIN chat_names n ON n.account_id = t.account_id AND n.chat_type = t.chat_type
        AND n.chat_id = t.chat_id
"""
ATTACHMENT_ORDER = " ORDER BY x.registered_at DESC, x.id DESC"
ATTACHMENT_FIELDS = ("id", "task_id", "name", "path", "registered_at", "mime", "status", "detail", "media",
                     "size", "sha256", "sent_at", "attempts", "account_id", "task_state", "chat_type",
                     "chat_id", "chat_key", "channel", "bot_id", "chat_name")


class AttachmentUnavailable(FileNotFoundError):
    """受控副本缺失、被替换或与登记不一致。登记行保留，由下次清理或人工核对处理。

    只在副本实际不在时出现：清理先删副本再删登记行。读取不按时间判断“过期”，登记满 24 小时但
    尚未被清理的附件照常可读。
    """


class AttachmentRejected(ValueError):
    """登记被拒绝：任务已不在执行、尚未提交或件数超限。文字可以直接说明给调用方。"""


def new_id() -> str:
    return "a-" + uuid4().hex[:16]


def staging_root(home: Path) -> Path:
    return Path(home) / "state" / "attachments"


def staged_path(home: Path, attachment_id: str) -> Path:
    if not isinstance(attachment_id, str) or not ID.fullmatch(attachment_id):
        raise ValueError("附件 ID 无效")
    return staging_root(home) / attachment_id


def detect_type(name: str, head: bytes) -> tuple[str, str]:
    """按真实内容判断图片，其余文件按扩展名推断。返回 (mime, media)，media 是企微的 image 或 file。

    企微原生图片只有 PNG、JPEG、GIF，真实格式必须与扩展名一致；WebP 核对内容后作为普通文件发送。
    其他文件不探测内容流，mime 只按扩展名推断，仅用于管理台预览，企微文件消息只带文件名。
    """
    suffix = Path(name).suffix.lower()
    detected = None
    for mime, signature in IMAGE_SIGNATURES:
        if head.startswith(signature) and (mime != "image/webp" or head[8:12] == b"WEBP"):
            detected = mime
            break
    if detected is not None:
        expected = {".png"} if detected == "image/png" else {".jpg", ".jpeg"} if detected == "image/jpeg" else {
            "." + NATIVE_IMAGES.get(detected, "webp").lstrip(".")}
        if suffix not in expected:
            raise ValueError(f"扩展名 {suffix or '（无）'} 与图片实际格式不一致")
        return detected, "image" if detected in NATIVE_IMAGES else "file"
    if suffix in IMAGE_EXTENSIONS:
        raise ValueError("文件名是图片扩展名，但内容不是受支持的 PNG、JPEG、GIF 或 WebP 图片")
    return KNOWN_TYPES.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream", "file"


def verify_image(path: Path, mime: str) -> None:
    """用 Pillow 有界校验图片：格式与登记一致、结构完整、可解码到最后一帧，尺寸与总像素有上限。

    魔数只能说明开头像图片；这里保证发出去的确实是完整图片。不满足时抛 ValueError。
    """
    from PIL import Image

    from .media import MAX_IMAGE_PIXELS, MODEL_ANIMATION_FRAMES, MODEL_ANIMATION_PIXELS
    image_format = PILLOW_FORMATS[mime]
    try:
        with warnings.catch_warnings():
            # 超过 Pillow 像素预算时默认只告警，这里按错误处理。
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path, formats=(image_format,)) as image:
                if image.format != image_format:
                    raise ValueError("图片实际格式与扩展名不一致")
                width, height = image.size
                frames = getattr(image, "n_frames", 1)
                if width * height > MAX_IMAGE_PIXELS:
                    raise ValueError(f"图片分辨率为 {width} × {height}，超过可发送的上限，请缩小后再发")
                if frames > MODEL_ANIMATION_FRAMES or width * height * frames > MODEL_ANIMATION_PIXELS:
                    raise ValueError("动图帧数或总像素超过可发送的上限，请删减帧或缩小后再发")
                image.verify()
            # verify() 之后对象不可再用；重新打开解码到最后一帧，截断的文件在这里报错。
            with Image.open(path, formats=(image_format,)) as image:
                if getattr(image, "n_frames", 1) > 1:
                    image.seek(image.n_frames - 1)
                image.load()
    except ValueError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("图片分辨率过高，无法校验，请缩小后再发") from None
    except (OSError, SyntaxError, ValueError, OverflowError):
        raise ValueError("图片无法解码或文件已截断，请重新生成后再发") from None


def preview_kind(mime: str) -> str:
    """image / video / audio / text 之一；其余格式不能预览，只能下载。"""
    if mime in NATIVE_IMAGES or mime == WEBP:
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("text/") or mime in TEXT_TYPES:
        return "text"
    return "unsupported"


def inline_mime(mime: str) -> str:
    """管理台预览时实际返回的 Content-Type：文本类一律 text/plain，HTML、SVG 与 Markdown 不作为文档执行。"""
    return "text/plain; charset=utf-8" if preview_kind(mime) == "text" else mime


def download_disposition(name: str) -> str:
    """下载响应的 Content-Disposition：ASCII 回退名加 RFC 5987 的 UTF-8 文件名。"""
    fallback = "".join(char if 32 < ord(char) < 127 and char not in '\\"' else "_" for char in name) or "attachment"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def attachment_item(row) -> dict:
    """管理台列表项：ATTACHMENT_SELECT 的列原样输出，status 保持后台真实值。"""
    return {key: row[key] for key in ATTACHMENT_FIELDS}


@dataclass(frozen=True, slots=True)
class StagedFile:
    """登记行对应的受控副本；只读取 Bridge 自己的 staging 目录，不接触登记时的原产物。"""
    id: str
    name: str
    mime: str
    media: str
    size: int
    path: Path

    @property
    def preview(self) -> str:
        return preview_kind(self.mime)

    @property
    def inline_mime(self) -> str:
        return inline_mime(self.mime)

    def open(self):
        """打开并核验受控副本，返回 (可 seek 的二进制文件对象, 字节数)。

        副本缺失、被符号链接替换或与登记大小不符时抛 :class:`AttachmentUnavailable`。清理删除的是路径，
        已打开的文件对象可以读完正在传输的内容。
        """
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            raise AttachmentUnavailable("受控副本已被清理") from None
        except NotADirectoryError:
            raise AttachmentUnavailable("受控副本目录不可用") from None
        if not stat.S_ISREG(info.st_mode) or self.path.resolve(strict=True) != self.path:
            raise AttachmentUnavailable("受控副本不是普通文件或路径包含符号链接")
        fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, info):
                raise AttachmentUnavailable("受控副本在打开时已被替换")
            if opened.st_size != self.size:
                raise AttachmentUnavailable("受控副本大小与登记不一致")
            return os.fdopen(fd, "rb"), opened.st_size
        except BaseException:
            os.close(fd)
            raise


def staged_file(home: Path, row) -> StagedFile:
    """按登记行定位受控副本（只读、不做 I/O）。row 需含 id、name、mime、media、size 列。

    调用方必须先用请求里的附件 ID 在状态库查出登记行再传入；副本是否仍在以 :meth:`StagedFile.open`
    的结果为准：每日清理先删副本再删登记行，两者之间或行删除失败时行仍在而副本已不在。
    """
    return StagedFile(id=row["id"], name=row["name"], mime=row["mime"], media=row["media"],
                      size=int(row["size"]), path=staged_path(home, row["id"]))


def open_staged(home: Path, row):
    """:func:`staged_file` 加 :meth:`StagedFile.open`：管理台预览与下载共用的只读入口。"""
    return staged_file(home, row).open()


def read_staged(home: Path, row) -> bytes:
    """投递前读取受控副本全文并核对摘要；与登记不一致按副本不可用处理。"""
    with open_staged(home, row)[0] as handle:
        data = handle.read()
    if len(data) != int(row["size"]) or hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise AttachmentUnavailable("受控副本内容与登记不一致")
    return data


# ------------------------------------------------------------------ 登记 ----
UNSAFE_NAME = re.compile(r'[\x00-\x1f\x7f<>:"|?*\\/]')
RELATIVE_PATH = re.compile(r"[^\x00-\x1f\x7f\\]{1,1024}")


@dataclass(frozen=True, slots=True)
class StagedAttachment:
    """已复制到受控目录、尚未写入登记行的附件。"""
    id: str
    name: str
    relative: str
    mime: str
    media: str
    size: int
    sha256: str
    origin: str
    origin_dev: int
    origin_ino: int
    origin_mtime_ns: int
    temporary: Path
    staged: Path

    def columns(self, task_id: str) -> dict:
        """写入 attachments 行的值；path 是会话相对路径。"""
        return {"id": self.id, "task_id": task_id, "name": self.name,
                "path": f"tasks/{task_id}/artifacts/{self.relative}", "mime": self.mime, "media": self.media,
                "size": self.size, "sha256": self.sha256, "origin": self.origin, "origin_dev": self.origin_dev,
                "origin_ino": self.origin_ino, "origin_mtime_ns": self.origin_mtime_ns}


def parse_manifest(paths) -> list[str]:
    """清单：JSON 字符串数组，每项是相对本任务 artifacts 的路径。"""
    if not isinstance(paths, list) or not paths or len(paths) > MAX_REQUEST_PATHS:
        raise ValueError(f"清单需列 1 到 {MAX_REQUEST_PATHS} 个相对 artifacts 的文件路径")
    seen = set()
    for relative in paths:
        if not isinstance(relative, str) or not RELATIVE_PATH.fullmatch(relative) or relative.strip() != relative:
            raise ValueError(f"附件路径无效：{relative!r}")
        if any(part in ("", ".", "..") for part in relative.split("/")):
            raise ValueError(f"附件路径无效，需是相对 artifacts 的路径，不能以 / 开头或包含 .、..：{relative}")
        if relative in seen:
            raise ValueError(f"清单里重复列出：{relative}")
        seen.add(relative)
    return list(paths)


def source_path(artifacts: Path, relative: str) -> tuple[Path, str]:
    """把清单里的相对路径解析为本任务 artifacts 内的普通文件路径，拒绝越界、符号链接和不安全文件名。"""
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"附件路径无效，不能包含空段、. 或 ..：{relative}")
    if any(":" in part for part in parts):
        raise ValueError(f"附件路径无效，不能含冒号（Windows 盘符或数据流）：{relative}")
    name = parts[-1]
    try:
        encoded = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        encoded = MAX_NAME_BYTES + 1
    if (not 1 <= len(name) <= 120 or encoded > MAX_NAME_BYTES or UNSAFE_NAME.search(name)
            or name[0] in ".- " or name[-1] in " ."
            or any(unicodedata.category(char) in ("Cc", "Cf") for char in name)):
        raise ValueError(f"文件名不安全（1 到 120 字符、UTF-8 不超过 {MAX_NAME_BYTES} 字节，"
                         f"不含控制字符、引号或路径分隔符）：{name!r}")
    try:
        if artifacts.resolve(strict=True) != artifacts:
            raise ValueError("任务产物目录包含符号链接")
        source = artifacts.joinpath(*parts)
        # Windows 上以盘符或 UNC 锚定的段会让 joinpath 丢掉前面的部分；打开任何东西之前先确认仍在 artifacts 内。
        if not source.is_relative_to(artifacts):
            raise ValueError(f"附件路径超出本任务 artifacts：{relative}")
        if source.resolve(strict=True) != source:
            raise ValueError(f"附件路径包含符号链接：{relative}")
    except FileNotFoundError:
        raise ValueError(f"文件不存在：{relative}") from None
    except NotADirectoryError:
        raise ValueError(f"路径不是文件：{relative}") from None
    except (OSError, RuntimeError):
        raise ValueError(f"无法解析附件路径：{relative}") from None
    return source, name


def _read(fd: int, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = os.read(fd, count - len(data))
        if not chunk:
            break
        data += chunk
    return bytes(data)


def _digest_file(path: str, size: int) -> str | None:
    """按登记大小读取并计算摘要；文件打不开或大小已不同时返回 None。"""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return None
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = _read(fd, min(COPY_CHUNK, remaining))
            if not chunk:
                return None
            digest.update(chunk)
            remaining -= len(chunk)
        return digest.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def stage(artifacts: Path, relative: str, home: Path, attachment_id: str) -> StagedAttachment:
    """把原产物复制为受控副本并校验。任何一项不满足都抛 ValueError 并不留临时文件。

    复制前后核对原产物没有被改写；复制期间原文件被替换、变大或截断都拒绝登记。
    """
    source, name = source_path(artifacts, relative)
    try:
        info = source.lstat()
    except (FileNotFoundError, NotADirectoryError):
        raise ValueError(f"文件不存在：{relative}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"不是普通文件：{relative}")
    if info.st_size < MIN_FILE_BYTES:
        raise ValueError(f"文件小于 {MIN_FILE_BYTES} 字节，企微无法发送：{relative}")
    if info.st_size > MAX_FILE_BYTES:
        raise ValueError(f"文件超过 {MAX_FILE_BYTES // (1024 * 1024)} MB 上限：{relative}")
    directory = staging_root(home)
    temporary = final = None
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, info):
            raise ValueError(f"文件在读取时已被替换：{relative}")
        head = _read(fd, 16)
        mime, media = detect_type(name, head)
        limit = MAX_IMAGE_BYTES if media == "image" else MAX_FILE_BYTES
        if info.st_size > limit:
            raise ValueError(f"{'图片' if media == 'image' else '文件'}超过 {limit // (1024 * 1024)} MB 上限：{relative}")
        digest = hashlib.sha256(head)
        size = len(head)
        handle, name_tmp = tempfile.mkstemp(dir=directory, prefix=".attach-", suffix=".tmp")
        temporary = Path(name_tmp)
        with os.fdopen(handle, "wb") as output:
            output.write(head)
            remaining = limit - size
            while True:
                chunk = _read(fd, min(COPY_CHUNK, remaining + 1))
                if not chunk:
                    break
                if len(chunk) > remaining:
                    raise ValueError(f"文件在登记时超过大小上限：{relative}")
                output.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                remaining -= len(chunk)
            after = os.fstat(fd)
            current = source.lstat()
            if (size != info.st_size or after.st_size != info.st_size or after.st_mtime_ns != info.st_mtime_ns
                    or not os.path.samestat(after, info) or not os.path.samestat(current, info)
                    or current.st_mtime_ns != info.st_mtime_ns):
                raise ValueError(f"文件在登记时被修改，请写完后再登记：{relative}")
            output.flush()
            os.fsync(output.fileno())
        if mime in PILLOW_FORMATS:
            verify_image(temporary, mime)
    except BaseException:
        if temporary is not None:
            with warnings.catch_warnings():
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        raise
    finally:
        os.close(fd)
    final = directory / attachment_id
    return StagedAttachment(
        id=attachment_id, name=name, relative=relative, mime=mime, media=media, size=size,
        sha256=digest.hexdigest(), origin=source.as_posix(), origin_dev=info.st_dev, origin_ino=info.st_ino,
        origin_mtime_ns=info.st_mtime_ns, temporary=temporary, staged=final)


def commit(staged: StagedAttachment) -> None:
    """把校验完的快照换到受控副本的正式位置；失败时抛 OSError，由调用方收尾。"""
    os.replace(staged.temporary, staged.staged)


def remove_staged(home: Path, attachment_id: str) -> None:
    """删除受控副本；已不在时静默返回。"""
    try:
        os.unlink(staged_path(home, attachment_id))
    except FileNotFoundError:
        pass


def discard(staged: StagedAttachment) -> None:
    """快照尚未完成时删除临时文件。"""
    try:
        os.unlink(staged.temporary)
    except OSError:
        pass


# ------------------------------------------------------------------ 清理 ----
GONE, SAME, REPLACED, UNCHECKABLE = "gone", "same", "replaced", "unknown"


class OriginalUnchecked(Exception):
    """无法核对登记时的原产物（路径上有符号链接或无权读取），保留登记等待下次清理。"""


def original_state(row) -> str:
    """登记时的原产物现在的情况：已不在、仍是登记的那一份、已被别的文件替换，或无法核对。

    只按登记时记下的绝对路径检查，路径上任一级目录被换成符号链接时不去跟随。
    """
    origin = Path(row["origin"])
    if f"/tasks/{row['task_id']}/artifacts/" not in row["origin"]:
        return UNCHECKABLE
    try:
        info = origin.lstat()
    except FileNotFoundError:
        return GONE
    except (NotADirectoryError, OSError):
        return UNCHECKABLE
    if not stat.S_ISREG(info.st_mode):
        return REPLACED
    try:
        if origin.parent.resolve(strict=True) != origin.parent:
            return UNCHECKABLE
    except (OSError, RuntimeError):
        return UNCHECKABLE
    if ((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            != (row["origin_dev"], row["origin_ino"], row["size"], row["origin_mtime_ns"])):
        return REPLACED
    digest = _digest_file(row["origin"], row["size"])
    if digest is None:
        return UNCHECKABLE
    return SAME if digest == row["sha256"] else REPLACED


def remove_files(home: Path, row) -> str:
    """清理一条已到期的登记：先删登记时的原产物，再删受控副本。返回原产物的情况。

    原产物已被替换时保留替代文件；无法核对或删除失败时抛异常、不动任何东西，登记行留给下次清理。
    """
    state = original_state(row)
    if state == UNCHECKABLE:
        raise OriginalUnchecked("无法核对登记时的原产物（路径经过符号链接或无权读取）")
    if state == SAME:
        os.unlink(row["origin"])
    remove_staged(home, row["id"])
    return state
