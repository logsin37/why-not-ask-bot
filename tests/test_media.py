import asyncio
import base64
from io import BytesIO
from random import Random

import httpx
import pytest
from PIL import Image
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bridge import media


IMAGE_URL = "https://ww-aibot-img-1258476243.cos.ap-guangzhou.myqcloud.com/test?sign=fixture"


class ImageStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest.mark.parametrize("format", ["GIF", "WEBP", "PNG"])
def test_animation_becomes_one_static_image_with_every_frame(format, monkeypatch):
    frames = [Image.new("RGB", (64, 64), color) for color in ("red", "blue", "lime")]
    with BytesIO() as output:
        frames[0].save(output, format=format, save_all=True, append_images=frames[1:], duration=80, loop=0)
        data = output.getvalue()
    mime, result = media._normalize(data, 1)
    assert mime == "image/png"
    with Image.open(BytesIO(result)) as sheet:
        assert sheet.format == "PNG" and not sheet.is_animated
        pixels = [sheet.getpixel((34, 48)), sheet.getpixel((102, 48)), sheet.getpixel((34, 128))]
        for pixel, dominant in zip(pixels, (0, 2, 1), strict=True):
            assert pixel[dominant] > 240 and sum(pixel) - pixel[dominant] < 25
    monkeypatch.setattr(media, "MODEL_ANIMATION_FRAMES", 2)
    with pytest.raises(media.ImageSizeError, match="2 帧"):
        media._normalize(data, 1)


@pytest.mark.parametrize("error_type", [httpx.ConnectTimeout, httpx.ReadTimeout])
@pytest.mark.parametrize("recover", [False, True])
def test_download_retries_only_the_failed_image_once(error_type, recover):
    urls = []

    def respond(request):
        urls.append(str(request.url))
        if len(urls) == 1 or not recover:
            raise error_type("private transport detail", request=request)
        return httpx.Response(200, stream=ImageStream(bytes(32)))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            if recover:
                assert await media._download(client, IMAGE_URL, 2) == bytes(32)
            else:
                with pytest.raises(media.ImageDownloadTimeout, match="第 2 张企微图片下载[读连][取接]超时（已重试 1 次）") as error:
                    await media._download(client, IMAGE_URL, 2)
                assert "private" not in str(error.value)

    asyncio.run(scenario())
    assert urls == [IMAGE_URL, IMAGE_URL]


def test_download_normalizes_large_images_before_the_model_budget(monkeypatch):
    # PNG with RGB noise stays over the previous 10 MiB per-item cap.
    size = (2800, 1400)
    with Image.frombytes("RGB", size, Random(42).randbytes(size[0] * size[1] * 3)) as source:
        with BytesIO() as output:
            source.save(output, format="PNG", compress_level=0)
            data = output.getvalue()
    assert len(data) > 10 * media.MIB and 2 * len(data) > 20 * media.MIB
    key = bytes(range(32))
    pad = 32 - len(data) % 32
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    encrypted = encryptor.update(data + bytes([pad]) * pad) + encryptor.finalize()

    def respond(request):
        return httpx.Response(200, headers={"Content-Length": str(len(encrypted))}, stream=ImageStream(encrypted))

    client_type = httpx.AsyncClient
    monkeypatch.setattr(media.httpx, "AsyncClient",
                        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs))
    source = {"url": IMAGE_URL, "aeskey": base64.b64encode(key).decode()}
    images = asyncio.run(media.download_images([source, source]))
    assert len(images) == 2 and images[0] == images[1]
    header, data = images[0].split(",", 1)
    processed = base64.b64decode(data, validate=True)
    assert len(processed) <= media.MODEL_IMAGE_BYTES
    with Image.open(BytesIO(processed)) as image:
        assert image.size == (2000, 1000)
        assert header == f"data:image/{image.format.lower()};base64"


@pytest.mark.parametrize("declared", [True, False])
def test_download_reports_image_number_and_oversize_evidence(monkeypatch, declared):
    monkeypatch.setattr(media, "MAX_DOWNLOAD_BYTES", media.MIB)
    image_size = media.MIB + 128
    headers = {"Content-Length": str(image_size)} if declared else {}

    def respond(request):
        return httpx.Response(200, headers=headers, stream=ImageStream(bytes(image_size)))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(media.ImageSizeError) as error:
                await media._download(client, IMAGE_URL, 2)
            message = str(error.value)
            assert "第 2 张图片超过 1 MiB 下载上限" in message
            assert ("下载大小约" if declared else "已接收至少") in message
            assert f"{image_size:,} 字节" in message
            assert "裁剪或压缩" in message and IMAGE_URL not in message

    asyncio.run(scenario())
