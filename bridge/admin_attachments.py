"""Bot → 附件：管理台只读投影、在线预览与下载。

HTTP 契约（管理台自有，前端只依赖这些）：
  GET /api/attachments?page&page_size&channel&account_id&status&chat_type
      -> {items, total, page, page_size}，每行字段见 ATTACHMENT_FIELDS；
  GET /api/attachments/{id}/preview
      -> 图片/音视频：登记类型且内容核对过的二进制；文本、代码、HTML、SVG、Markdown：text/plain 源码；
  GET /api/attachments/{id}/download
      -> application/octet-stream，文件名取附件原名，附 Content-Disposition 与 nosniff。

安全边界：登记行里的 path 只是会话相对的逻辑路径，仅用于展示；字节一律经 bridge.attachments 的
open_staged 从受控副本读取，不在这里拼接或打开任何路径。
"""

import asyncio
import logging

from aiohttp import web

from . import attachments as staged


log = logging.getLogger(__name__)

SOURCE_FIELDS = ("id", "task_id", "name", "path", "registered_at", "mime", "size", "status", "detail",
                 "session_id", "account_id", "chat_type", "chat_id", "chat_key", "channel")
ATTACHMENT_FIELDS = SOURCE_FIELDS + ("chat_name", "preview_kind")
ATTACHMENT_STATUSES = ("pending", "sent", "error")
PREVIEW_KINDS = ("image", "video", "audio", "markdown", "text", "unsupported")
MIB = 1024 * 1024
TEXT_PREVIEW_MAX_BYTES = MIB
CHUNK_SIZE = 256 * 1024
# 文件响应只允许被动加载；即使被直接打开也不能执行脚本或加载外部资源。
FILE_CSP = "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'"
# 流式响应在 prepare 时就发出响应头，中间件事后的修改不会生效，所以安全头在这里显式给全。
BASE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": FILE_CSP}
UNSUPPORTED_PREVIEW = "这种类型的附件不支持在线预览，请下载查看。"
MARKDOWN_MIME = "text/markdown"

ATTACHMENT_FROM = """
    FROM attachments a
    JOIN tasks t ON t.id = a.task_id
    LEFT JOIN chats c ON c.session_id = t.session_id
    LEFT JOIN accounts acc ON acc.id = t.account_id
"""
ATTACHMENT_SELECT = (
    "SELECT a.id, a.task_id, a.name, a.path, a.registered_at, a.mime, a.size, a.status, a.detail, a.media,"
    " t.session_id AS session_id, t.account_id AS account_id, t.chat_type AS chat_type, t.chat_id AS chat_id,"
    " c.chat_key AS chat_key, acc.channel AS channel" + ATTACHMENT_FROM
)
ATTACHMENT_ORDER = " ORDER BY a.registered_at DESC, a.id DESC"
# open_staged 需要的登记列。
SOURCE_KEYS = ("id", "name", "mime", "media", "size")


class AttachmentError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def attachment_filters(request):
    values = {name: request.query.get(name) or None for name in ("channel", "account_id", "status", "chat_type")}
    if any(value and len(value) > 512 for value in values.values()):
        raise ValueError("筛选值过长。")
    for name, choices in (("status", ATTACHMENT_STATUSES), ("chat_type", ("single", "group"))):
        if values[name] is not None and values[name] not in choices:
            raise ValueError(f"不支持的筛选值：{name}。")
    return values


def _status_where(group):
    if group == "pending":
        # 尚未进入投递或已取消的都算未投递；未知状态也归到这里而不是漏掉。
        others = sorted(status for status, mapped in staged.STATUS_GROUP.items() if mapped != "pending")
        return f"(a.status IS NULL OR a.status NOT IN ({','.join(repr(status) for status in others)}))"
    statuses = sorted(status for status, mapped in staged.STATUS_GROUP.items() if mapped == group)
    return f"a.status IN ({','.join(repr(status) for status in statuses)})"


def attachment_rows(connection, page_size, offset, *, channel, account_id, status, chat_type):
    """一页登记行与总数，按登记时间倒序；筛选值已由视图层校验。"""
    clauses, args = [], []
    for column, value in (("acc.channel", channel), ("t.account_id", account_id), ("t.chat_type", chat_type)):
        if value is not None:
            clauses.append(f"{column} = ?")
            args.append(value)
    if status is not None:
        clauses.append(_status_where(status))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = connection.execute("SELECT COUNT(*)" + ATTACHMENT_FROM + where, args).fetchone()[0]
    rows = connection.execute(
        ATTACHMENT_SELECT + where + ATTACHMENT_ORDER + " LIMIT ? OFFSET ?", (*args, page_size, offset)
    ).fetchall()
    return rows, total


def attachment_row(connection, attachment_id):
    return connection.execute(ATTACHMENT_SELECT + " WHERE a.id = ?", (attachment_id,)).fetchone()


def preview_kind(mime) -> str:
    """管理台的展示类型：在共享 preview_kind 之上，把 Markdown 单独列出以便渲染。"""
    mime = mime if isinstance(mime, str) else ""
    if mime == MARKDOWN_MIME:
        return "markdown"
    return staged.preview_kind(mime)


def attachment_item(row):
    """登记行 -> API 行：投递状态收敛为三态；会话名称由 Records 按现有规则回填。"""
    item = {field: row[field] for field in SOURCE_FIELDS}
    item["status"] = staged.STATUS_GROUP.get(item["status"], "pending")
    item["name"] = item["name"] if isinstance(item["name"], str) else ""
    item["chat_name"] = None
    item["preview_kind"] = preview_kind(item["mime"])
    return item


def attachment_source(row):
    """open_staged 需要的最小登记列。"""
    return {key: row[key] for key in SOURCE_KEYS}


def sniff_image(head: bytes) -> str | None:
    for mime, signature in staged.IMAGE_SIGNATURES:
        if head.startswith(signature) and (mime != "image/webp" or head[8:12] == b"WEBP"):
            return mime
    return None


def _media_type(handle, item) -> str:
    if item["preview_kind"] != "image":
        return item["mime"]
    head = handle.read(16)
    handle.seek(0)
    # 图片以实际内容为准：内容不是受支持图片时只按 octet-stream 返回，浏览器不会把它当图片解析。
    return sniff_image(head) or "application/octet-stream"


def _text(handle) -> str:
    content = handle.read(TEXT_PREVIEW_MAX_BYTES + 1)
    if len(content) > TEXT_PREVIEW_MAX_BYTES:
        raise AttachmentError(400, f"附件超过 {TEXT_PREVIEW_MAX_BYTES // MIB} MiB，无法在线预览，请下载查看。")
    if b"\x00" in content:
        raise AttachmentError(400, "附件包含二进制内容，无法按文本预览，请下载查看。")
    try:
        return content.decode("utf-8-sig")
    except UnicodeError:
        raise AttachmentError(400, "附件不是有效的 UTF-8 文本，无法在线预览，请下载查看。") from None


def download_name(item) -> str:
    """下载用的文件名：附件原名去掉路径、控制字符和引号。"""
    raw = str(item["name"]).replace("\\", "/").rsplit("/", 1)[-1]
    clean = "".join(char for char in raw if char.isprintable() and char not in '"\\').strip(" .")
    return clean[:120] or f"attachment-{item['id']}"


def _error(error: AttachmentError) -> web.Response:
    return web.json_response({"error": str(error)}, status=error.status)


class AttachmentFiles:
    """把受控副本的字节按预览 / 下载两种方式交给浏览器。"""

    def __init__(self, home):
        self.home = home

    async def serve(self, request, item, source) -> web.Response:
        kind = request.match_info["kind"]
        head = request.method == "HEAD"
        try:
            handle, size = await asyncio.to_thread(staged.open_staged, self.home, source)
        except staged.AttachmentUnavailable as error:
            # 登记还在、受控副本已被清理：给出明确结果而不是 500。
            return _error(AttachmentError(410, f"附件不可用：{error}。"))
        try:
            if kind == "download":
                headers = {"Content-Type": "application/octet-stream",
                           "Content-Disposition": staged.download_disposition(download_name(item))}
            elif item["preview_kind"] in ("image", "video", "audio"):
                content_type = item["mime"]
                if not head and item["preview_kind"] == "image":
                    content_type = await asyncio.to_thread(_media_type, handle, item)
                headers = {"Content-Type": content_type, "Content-Disposition": "inline"}
            elif item["preview_kind"] in ("markdown", "text"):
                # 源码一律 text/plain：HTML、SVG 与 Markdown 都不会作为文档执行。
                # 文本预览最多 1 MiB，HEAD 同样读入以得到与 GET 一致的状态和 Content-Length；aiohttp 不会发送正文。
                text = await asyncio.to_thread(_text, handle)
                return web.Response(text=text, content_type="text/plain", charset="utf-8", headers=BASE_HEADERS)
            else:
                raise AttachmentError(415, UNSUPPORTED_PREVIEW)
            return await self._stream(request, handle, size, headers)
        except AttachmentError as error:
            return _error(error)
        finally:
            handle.close()

    @staticmethod
    async def _stream(request, handle, size: int, headers: dict) -> web.Response:
        # 流式响应在 prepare 时就发出响应头：安全头必须在这里就位，中间件事后的修改不会生效。
        response = web.StreamResponse(headers={**BASE_HEADERS, "Content-Length": str(size), **headers})
        await response.prepare(request)
        if request.method != "HEAD":
            try:
                # 句柄已经打开：清理删除的是路径，正在传输的内容仍可读完。
                while chunk := await asyncio.to_thread(handle.read, CHUNK_SIZE):
                    await response.write(chunk)
            except ConnectionError:
                pass  # 客户端中止下载，响应已开始，无法再返回错误体。
            except OSError:
                log.exception("附件传输中断")
        return response
