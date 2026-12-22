"""下载企业微信长连接回调中的加密图片。"""

import asyncio
import base64
import logging
import math
from contextvars import ContextVar
from io import BytesIO
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageDraw, ImageOps
from aibot.crypto_utils import decrypt_file


MAX_IMAGES = 5
MIB = 1024 * 1024
MAX_DOWNLOAD_BYTES = 100 * MIB
MAX_IMAGE_PIXELS = 64_000_000
DOWNLOAD_TIMEOUT = 45.0
# OpenCode 的默认图像处理预算：最长边 2000 像素，Base64 部分 5 MiB。
MODEL_IMAGE_EDGE = 2000
MODEL_IMAGE_BYTES = (5 * MIB // 4) * 3
MODEL_ANIMATION_BYTES = 20 * MIB
MODEL_ANIMATION_EDGE = 8192
MODEL_ANIMATION_FRAMES = 120
MODEL_ANIMATION_PIXELS = 160_000_000  # 每帧按完整画布计，约束解码总量。
MODEL_BATCH_BYTES = 35 * MIB  # Base64 后约 46.7 MiB，给正文和 JSON 留余量。
MODEL_IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")

# 仅允许接收消息文档中的图片域名（含图文混排）：
# https://developer.work.weixin.qq.com/document/path/100719
_IMAGE_HOST = "ww-aibot-img-1258476243.cos.ap-guangzhou.myqcloud.com"
_IMAGE_AUTHORITIES = {_IMAGE_HOST, f"{_IMAGE_HOST}:443"}
_DOWNLOADING = ContextVar("wecom_media_downloading", default=False)


class ImageError(ValueError):
    """图片来源、下载或格式无效，错误文字不携带图片凭据。"""


class ImageSizeError(ImageError):
    """可向发送者说明的图片过大错误。"""


class ImageDownloadTimeout(ImageError):
    """可向发送者说明的企微图片下载超时。"""


class _MediaLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _DOWNLOADING.get()


# HTTPX 在 INFO 级别记录完整的签名 URL，HTTP/1.1 传输层还会在 DEBUG 级别记录响应头。
# 仅过滤当前下载任务的底层请求日志，其他任务的 HTTP 日志不受影响。
for _logger_name in ("httpx", "httpcore.connection", "httpcore.http11"):
    logging.getLogger(_logger_name).addFilter(_MediaLogFilter())


def valid_image_source(url: str, key: str) -> bool:
    if not isinstance(url, str) or not 0 < len(url) <= 8192:
        return False
    if any(not 33 <= ord(char) <= 126 or char in "\\#" for char in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc.lower() not in _IMAGE_AUTHORITIES or parsed.path in ("", "/"):
        return False
    # 32 字节密钥；SDK 支持标准 Base64 带或不带末尾的等号。
    if not isinstance(key, str) or len(key) not in (43, 44):
        return False
    padded_key = key + "=" if len(key) == 43 else key
    try:
        return len(base64.b64decode(padded_key, validate=True)) == 32
    except ValueError:
        return False


def _download_size_error(number: int, size: int, *, partial: bool) -> ImageSizeError:
    hundredths = size * 100 // MIB
    whole, remainder = divmod(hundredths, 100)
    amount = f"{whole}.{remainder:02d} MiB" if hundredths > MAX_DOWNLOAD_BYTES * 100 // MIB else f"{size:,} 字节"
    prefix = "已接收至少" if partial else "下载大小约"
    return ImageSizeError(f"第 {number} 张图片超过 {MAX_DOWNLOAD_BYTES // MIB} MiB 下载上限"
                          f"（{prefix} {amount}）。请裁剪或压缩后再发。")


async def _download_once(client: httpx.AsyncClient, url: str, number: int) -> bytes:
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise ImageError(f"第 {number} 张企微图片下载失败（HTTP {response.status_code}）")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ImageError("企业微信图片响应使用了不支持的编码")

        length = response.headers.get("content-length")
        if length is not None:
            try:
                declared_bytes = int(length)
            except ValueError:
                raise ImageError("企业微信图片响应的长度无效") from None
            if declared_bytes <= 0:
                raise ImageError("企业微信图片响应的长度无效")
            if declared_bytes > MAX_DOWNLOAD_BYTES:
                raise _download_size_error(number, declared_bytes, partial=False)

        data = bytearray()
        async for chunk in response.aiter_raw():
            received_bytes = len(data) + len(chunk)
            if received_bytes > MAX_DOWNLOAD_BYTES:
                raise _download_size_error(number, received_bytes, partial=True)
            data.extend(chunk)
        if not data or len(data) % 16:
            raise ImageError("企业微信图片的加密数据不完整")
        return bytes(data)


async def _download(client: httpx.AsyncClient, url: str, number: int) -> bytes:
    try:
        return await _download_once(client, url, number)
    except (httpx.ConnectTimeout, httpx.ReadTimeout) as error:
        # 同一已校验 URL 的幂等 GET；只重试下载，不重跑审核或下发。
        logging.getLogger(__name__).info("企微图片首次下载超时，重试第 %d 张：%s", number, type(error).__name__)
        try:
            return await _download_once(client, url, number)
        except (httpx.ConnectTimeout, httpx.ReadTimeout) as error:
            stage = "连接" if isinstance(error, httpx.ConnectTimeout) else "读取"
            raise ImageDownloadTimeout(f"第 {number} 张企微图片下载{stage}超时（已重试 1 次）。") from None


def _animation_sheet(source: Image.Image, data_size: int, number: int) -> Image.Image:
    width, height = source.size
    if data_size > MODEL_ANIMATION_BYTES or max(width, height) > MODEL_ANIMATION_EDGE:
        raise ImageSizeError(f"第 {number} 张动图超过单张 {MODEL_ANIMATION_BYTES // MIB} MiB 或最长边 "
                             f"{MODEL_ANIMATION_EDGE} 像素的处理上限。请缩小后再发。")
    limit = min(MODEL_ANIMATION_FRAMES, MODEL_ANIMATION_PIXELS // (width * height))
    # 有界计数，避免用 n_frames 扫描任意长度的动图。APNG 的封面也作为一帧保留。
    for frame in range(1, limit + 1):
        try:
            source.seek(frame)
        except EOFError:
            count = frame
            break
    else:
        raise ImageSizeError(f"第 {number} 张动图超过此分辨率下的 {limit} 帧处理上限。请缩小或截短后再发。")

    caption, gap, min_width = 16, 4, 36
    min_columns = math.ceil(count / (MODEL_IMAGE_EDGE // (caption + 1)))
    columns = min(count, MODEL_IMAGE_EDGE // min_width,
                  max(min_columns, math.ceil(math.sqrt(count * height / width))))
    rows = math.ceil(count / columns)
    scale = min(1, (MODEL_IMAGE_EDGE // columns - gap) / width,
                (MODEL_IMAGE_EDGE // rows - caption) / height)
    frame_size = max(1, int(width * scale)), max(1, int(height * scale))
    cell_width = max(min_width, frame_size[0] + gap)
    cell_height = frame_size[1] + caption
    sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), "#e9e9e9")
    draw = ImageDraw.Draw(sheet)
    for frame in range(count):
        source.seek(frame)
        with source.convert("RGBA") as rgba:
            image = rgba.resize(frame_size, Image.Resampling.LANCZOS)
        x, y = frame % columns * cell_width, frame // columns * cell_height
        draw.text((x + 2, y + 1), str(frame + 1), fill="black")
        left, top = x + (cell_width - image.width) // 2, y + caption
        draw.rectangle((left, top, left + image.width - 1, top + image.height - 1), fill="white")
        sheet.paste(image, (left, top), image)
    return sheet


def _normalize(data: bytes, number: int) -> tuple[str, bytes]:
    try:
        with Image.open(BytesIO(data), formats=MODEL_IMAGE_FORMATS) as source:
            mime = f"image/{source.format.lower()}"
            width, height = source.size
            if width * height > MAX_IMAGE_PIXELS:
                limit = MAX_IMAGE_PIXELS // 1_000_000
                raise ImageSizeError(f"第 {number} 张图片分辨率为 {width} × {height}，超过可处理的 {limit} 百万像素。"
                                     "请缩小或裁剪后再发。")
            if getattr(source, "is_animated", False):
                image = _animation_sheet(source, len(data), number)
                mime = "image/png"
            elif len(data) <= MODEL_IMAGE_BYTES and max(width, height) <= MODEL_IMAGE_EDGE:
                return mime, data
            else:
                source.thumbnail((MODEL_IMAGE_EDGE, MODEL_IMAGE_EDGE), Image.Resampling.LANCZOS)
                image = ImageOps.exif_transpose(source)
            if mime == "image/png" or "A" in image.getbands() or "transparency" in image.info:
                with BytesIO() as output:
                    image.save(output, format="PNG")
                    if output.tell() <= MODEL_IMAGE_BYTES:
                        return "image/png", output.getvalue()

            # 在尺寸相同的情况下先换高质量 JPEG，避免进一步把截图里的小字缩小。
            if "A" in image.getbands() or "transparency" in image.info:
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = image.convert("RGB")
            for edge in (MODEL_IMAGE_EDGE, 1500, 1000):
                image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                with BytesIO() as output:
                    image.save(output, format="JPEG", quality=90, optimize=True)
                    if output.tell() <= MODEL_IMAGE_BYTES:
                        return "image/jpeg", output.getvalue()
    except ImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageSizeError(f"第 {number} 张图片分辨率过高，无法自动缩小。请裁剪后再发。") from None
    except (OSError, SyntaxError, ValueError, OverflowError):
        raise ImageError("企业微信图片无法解码") from None
    raise ImageSizeError(f"第 {number} 张图片自动缩小后仍超出模型的图片大小限制。请裁剪或压缩后再发。")


def _decode_image(data: bytes, key: str, number: int) -> tuple[str, bytes]:
    try:
        image = decrypt_file(data, key)
    except (ValueError, RuntimeError):
        raise ImageError("企业微信图片解密失败") from None
    return _normalize(image, number)


async def download_images(sources: list[dict[str, str]]) -> list[str]:
    """按顺序下载并处理图片，审核和执行共用同一份图像。"""
    if not isinstance(sources, list) or len(sources) > MAX_IMAGES:
        raise ImageError("企业微信图片列表无效或数量超过限制")
    if not sources:
        return []

    images = []
    for source in sources:
        if not isinstance(source, dict):
            raise ImageError("企业微信图片来源无效")
        url, key = source.get("url", ""), source.get("aeskey", "")
        if not valid_image_source(url, key):
            raise ImageError("企业微信图片来源无效")
        images.append((url, key))

    result = []
    prepared_bytes = 0
    logging_token = _DOWNLOADING.set(True)
    try:
        async with asyncio.timeout(DOWNLOAD_TIMEOUT):
            async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=5.0), follow_redirects=False,
                                         trust_env=False, headers={"Accept-Encoding": "identity"}) as client:
                for number, (url, key) in enumerate(images, 1):
                    data = await _download(client, url, number)
                    mime, image = await asyncio.to_thread(_decode_image, data, key, number)
                    del data
                    prepared_bytes += len(image)
                    if prepared_bytes > MODEL_BATCH_BYTES:
                        raise ImageSizeError(f"加上第 {number} 张后，图片处理后合计约 {prepared_bytes / MIB:.2f} MiB，"
                                             f"超过单次审核的 {MODEL_BATCH_BYTES // MIB} MiB 图片预算。请分成几条消息发送。")
                    result.append(f"data:{mime};base64,{base64.b64encode(image).decode('ascii')}")
    except TimeoutError:
        raise ImageDownloadTimeout(f"企微图片下载和处理超过 {DOWNLOAD_TIMEOUT} 秒总时限。") from None
    except httpx.TimeoutException:
        raise ImageDownloadTimeout("企微图片下载超时。") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise ImageError("企业微信图片下载失败") from None
    finally:
        _DOWNLOADING.reset(logging_token)
    return result
