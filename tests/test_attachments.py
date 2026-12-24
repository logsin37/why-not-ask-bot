"""任务附件：登记入口与越权拒绝、路径和格式校验、受控副本、逐件投递与取消竞态、清理和派发上下文。

登记入口用真实启动器子进程验收；企微适配器用假通道，只验证服务层对 before_send 边界和回执的处理。
"""
import asyncio
import io
import json
import os
import re
import shlex
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from PIL import Image, features

from bridge import attachments as A
from bridge import attach as attach_module
from bridge import scope
from bridge import service
from bridge.attach import LAUNCHER_NAME, TASK_PLACEHOLDER, launcher_directory, shell_command
from bridge.config import Config
from bridge.domain import Account, DeliveryRejected, InboundMessage, NotSent, RoleBinding
from bridge.review import ReviewDecision
from bridge.scheduled_tasks import ScheduledTask, due_at_startup
from bridge.service import ATTACHMENT_UNAVAILABLE, Bridge, attachment_section, seconds_until_midnight
from bridge.store import Store, attachment_stop_text

HOUR = 3600
DAY = 24 * HOUR


class AllowReviewer:
    async def review(self, message, previous, *, inbox_seq):
        return ReviewDecision(verdict="allow", reason_code="safe")


def make_account(name="alpha"):
    return Account(id=name, bot_id=f"bot-{name}", secret_env="WECOM_BOT_SECRET", channel="wecom", enabled=True,
                   external_tenant=f"tenant-{name}",
                   access={"resources": {}, "roles": {"chat": {"resources": []}}, "default_role": "chat"})


def make_bridge(path: Path, opencode=None):
    """应用 home、状态库和会话目录都在临时目录里，不碰真实的 ~/.wnab。"""
    home = path / "home"
    (home / "state").mkdir(parents=True, mode=0o700)
    config = Config.model_validate({"data_root": str(path / "data"), "accounts": [make_account()]},
                                   context={"home": home})
    store = Store(home / "state" / "bridge.sqlite")
    store.register(config.accounts)
    return Bridge(config, store, AllowReviewer(), opencode)


def incoming(account, text, prefix="m"):
    return InboundMessage(account_id=account.id, message_id=f"{prefix}-{time.time_ns()}", chat_type="single",
                          chat_id="user-1", sender_id="user-1", text=text)


async def running_task(bridge, account):
    """受理一条委托并把任务置为“执行中且已提交”，返回 (任务行, artifacts 目录)。"""
    message = incoming(account, "整理一下")
    assert bridge.receive(message)
    row = bridge.store.db.execute("SELECT * FROM inbox WHERE account_id=? AND message_id=?",
                                  (account.id, message.message_id)).fetchone()
    await bridge.admit(account, row)
    task = bridge.store.db.execute("SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.seq=?",
                                   (row["seq"],)).fetchone()
    assert task is not None and bridge.store.change(task["id"], "queued", "running")
    assert bridge.store.mark_submitted(task["id"])
    artifacts = bridge.task_artifacts(task["id"])
    artifacts.mkdir(parents=True, exist_ok=True)
    bridge.attach_manifest(task["id"]).parent.mkdir(parents=True, exist_ok=True)
    (artifacts / "note.txt").write_text("bridge attachment note\n", encoding="utf-8")
    (artifacts / "second.txt").write_text("second attachment\n", encoding="utf-8")
    return task, artifacts


async def run(bridge, task):
    """像执行循环那样占用并发名额和会话，再运行 run_task。"""
    await bridge.ready.acquire()
    bridge.active_sessions.add(task["session_id"])
    await asyncio.wait_for(bridge.run_task(bridge.accounts["alpha"], task, True), 60)


def issue(bridge, task):
    return bridge.attach.issue(task["id"], bridge.attach_manifest(task["id"]))


async def register(bridge, task, paths):
    """进程内直接调用登记入口，等价于启动器提交的请求；任务还没有票据时先签发。"""
    if task["id"] not in bridge.attach.tickets:
        issue(bridge, task)
    line = (json.dumps({"ticket": bridge.attach.tickets[task["id"]], "paths": paths}) + "\n").encode()
    return await bridge.attach.register(line)


async def run_argv(argv, *, stdin=None):
    process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(process.communicate(stdin), 60)
    return process.returncode, out.decode(), err.decode()


async def run_launcher(bridge, task, paths, command=None):
    manifest = bridge.attach_manifest(task["id"])
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(paths, ensure_ascii=False), encoding="utf-8")
    return await run_argv(shlex.split(command or issue(bridge, task)))


def rows(bridge, task_id):
    return bridge.store.db.execute("SELECT * FROM attachments WHERE task_id=? ORDER BY registered_at, id",
                                   (task_id,)).fetchall()


def status(bridge, task_id):
    return [row["status"] for row in rows(bridge, task_id)]


def leftovers(home):
    return sorted(entry.name for entry in A.staging_root(home).iterdir()
                  if not A.ID.fullmatch(entry.name))


def png_bytes(size=(4, 4), color=(255, 0, 0, 255)):
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def gif_bytes(frames=3):
    buffer = io.BytesIO()
    first, *rest = [Image.new("RGB", (6, 6), (index * 60, 0, 0)) for index in range(frames)]
    first.save(buffer, format="GIF", save_all=True, append_images=rest, duration=50, loop=0)
    return buffer.getvalue()


def succeed(bridge, task, *, notify=True):
    bridge.store.finish(task, "succeeded", f"{task['id']} 已完成。\n答案", result="答案", notify=notify)


async def cancel(bridge, account, task):
    """/取消 走真实的入站与取消路径。"""
    message = incoming(account, f"/取消 {task['id']}", prefix="cancel")
    bridge.receive(message)
    seq = bridge.store.db.execute("SELECT seq FROM inbox WHERE account_id=? AND message_id=?",
                                  (account.id, message.message_id)).fetchone()["seq"]
    bridge.store.cancel(seq, message, task)


async def command_reply(bridge, account, text):
    """发送一条任务命令并返回它的回复文本（受理路径与线上一致，尚未经通道发出）。"""
    message = incoming(account, text, prefix="cmd")
    bridge.receive(message)
    seq = bridge.store.db.execute("SELECT seq FROM inbox WHERE account_id=? AND message_id=?",
                                  (account.id, message.message_id)).fetchone()["seq"]
    await bridge.admit(account, bridge.store.db.execute("SELECT * FROM inbox WHERE seq=?", (seq,)).fetchone())
    return "\n".join(row["text"] for row in bridge.store.db.execute(
        "SELECT text FROM outbox WHERE inbox_seq=? ORDER BY seq", (seq,)))


class Channel:
    """企微适配器的假实现：send_attachment 按给定脚本执行，默认调用 before_send 后视为已发出。"""

    connected = True

    def __init__(self, script=None):
        self.script = script
        self.texts = []
        self.attachments = []

    async def send(self, chat_type, chat_id, text, reply_ref=None):
        self.texts.append(text)

    async def send_attachment(self, chat_type, chat_id, name, media_type, content, *, before_send=None):
        self.attachments.append((chat_type, chat_id, name, media_type, content))
        if self.script is None:
            before_send()
            return
        await self.script(name, before_send)


async def drain(bridge, account, channel):
    while await bridge.deliver_once(account, channel):
        pass


async def deliver_texts(bridge, account, channel):
    """只把受理回执和最终文本发完，附件留待后续步骤。"""
    assert await bridge.deliver_once(account, channel)
    assert await bridge.deliver_once(account, channel)
    assert channel.attachments == []


# ------------------------------------------------------------------ 类型 ----
def test_detect_type_keeps_only_native_images_and_rejects_mismatch():
    png, jpg, gif, webp = b"\x89PNG\r\n\x1a\nx", b"\xff\xd8\xff\xe0", b"GIF89a\x00", b"RIFF\x00\x00\x00\x00WEBPVP8 "
    assert A.detect_type("a.png", png) == ("image/png", "image")
    assert A.detect_type("a.JPG", jpg) == ("image/jpeg", "image")
    assert A.detect_type("a.gif", gif) == ("image/gif", "image")
    assert A.detect_type("a.webp", webp) == ("image/webp", "file")  # 企微原生图片不含 WebP
    assert A.detect_type("report.html", b"<!doctype html>") == ("text/html", "file")
    assert A.detect_type("tool.py", b"print(1)") == ("text/x-python", "file")
    assert A.detect_type("data.bin", b"\x00\x01") == ("application/octet-stream", "file")
    assert A.detect_type("chart.bmp", b"BM\x00\x00") == ("image/bmp", "file")
    for name, head in (("a.jpg", png), ("a.png", jpg), ("a.webp", png), ("a.png", b"<html>"), ("photo.gif", webp)):
        with pytest.raises(ValueError):
            A.detect_type(name, head)


def test_verify_image_rejects_forged_truncated_and_oversized(tmp_path):
    good = tmp_path / "good.png"
    good.write_bytes(png_bytes())
    A.verify_image(good, "image/png")
    animation = tmp_path / "a.gif"
    animation.write_bytes(gif_bytes())
    A.verify_image(animation, "image/gif")
    forged = tmp_path / "forged.png"
    forged.write_bytes(b"\x89PNG\r\n\x1a\n" + b"not an image at all" * 8)
    with pytest.raises(ValueError):
        A.verify_image(forged, "image/png")
    truncated = tmp_path / "cut.png"
    truncated.write_bytes(png_bytes(size=(64, 64))[:60])
    with pytest.raises(ValueError):
        A.verify_image(truncated, "image/png")
    short_gif = tmp_path / "cut.gif"
    short_gif.write_bytes(gif_bytes(frames=4)[:-12])
    with pytest.raises(ValueError):
        A.verify_image(short_gif, "image/gif")
    # 合法的 IHDR 头但尺寸超出像素预算：只有魔数和头部、没有完整图像数据。
    header = struct.pack(">IIBBBBB", 20000, 20000, 8, 6, 0, 0, 0)
    huge = tmp_path / "huge.png"
    huge.write_bytes(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + header + b"\x00\x00\x00\x00")
    with pytest.raises(ValueError):
        A.verify_image(huge, "image/png")
    if features.check("webp"):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), (0, 255, 0)).save(buffer, format="WEBP")
        webp = tmp_path / "a.webp"
        webp.write_bytes(buffer.getvalue())
        A.verify_image(webp, "image/webp")
        webp.write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"junk")
        with pytest.raises(ValueError):
            A.verify_image(webp, "image/webp")


def test_preview_and_inline_mime_never_serve_active_content():
    assert A.preview_kind("image/png") == A.preview_kind("image/webp") == "image"
    assert A.preview_kind("video/mp4") == "video" and A.preview_kind("audio/mpeg") == "audio"
    for mime in ("text/html", "image/svg+xml", "text/markdown", "text/x-python", "application/json"):
        assert A.preview_kind(mime) == "text"
        assert A.inline_mime(mime) == "text/plain; charset=utf-8"
    assert A.preview_kind("application/pdf") == A.preview_kind("application/octet-stream") == "unsupported"
    assert A.inline_mime("image/png") == "image/png"
    disposition = A.download_disposition('报表(1)".html')
    assert disposition.startswith("attachment; ") and "filename*=UTF-8''%E6%8A%A5%E8%A1%A8" in disposition
    fallback = disposition.split("filename=")[1].split(";")[0]
    assert fallback.startswith('"') and fallback.endswith('"') and '"' not in fallback[1:-1]
    with pytest.raises(ValueError):
        A.staged_path(Path("/home"), "../../etc/passwd")
    with pytest.raises(ValueError):
        A.staged_path(Path("/home"), "a-0123456789abcdeg")


def test_manifest_and_source_path_validation(tmp_path):
    for bad in ("note.txt", [], ["a"] * (A.MAX_REQUEST_PATHS + 1), ["/etc/passwd"], ["../x"], ["a/../b"],
                ["./a"], ["a//b"], ["a/"], ["a\\b"], ["a\nb"], [" a"], ["a", "a"], [1]):
        with pytest.raises(ValueError):
            A.parse_manifest(bad)
    assert A.parse_manifest(["note.txt", "charts/a.png"]) == ["note.txt", "charts/a.png"]
    # 企微文件名上限：UTF-8 不超过 256 字节（120 字符的限制另行保留）。
    long_name = "报" * 100 + ".txt"
    assert len(long_name) <= 120 and len(long_name.encode()) > 256
    artifacts = tmp_path / "artifacts"
    (artifacts / "charts").mkdir(parents=True)
    (artifacts / "note.txt").write_text("hello")
    (artifacts / "charts" / "a.png").write_bytes(png_bytes())
    assert A.source_path(artifacts, "charts/a.png")[1] == "a.png"
    (artifacts / ("报" * 80 + ".txt")).write_text("ok")
    assert A.source_path(artifacts, "报" * 80 + ".txt")[0].is_file()
    # 文件系统本身放不下这么长的名字；文件名校验在解析存在性之前完成。
    with pytest.raises(ValueError, match="256 字节"):
        A.source_path(artifacts, long_name)
    # Windows 盘符、数据流和 UNC 锚定的段在任何打开之前就被拒绝。
    for bad in ("C:/note.txt", "C:note.txt", "charts/a.png:ads", "//server/share/a.png", "\\server\\share\\a.png"):
        with pytest.raises(ValueError):
            A.source_path(artifacts, bad)

    (tmp_path / "outside.txt").write_text("secret")
    os.symlink(tmp_path / "outside.txt", artifacts / "link.txt")
    os.symlink(tmp_path, artifacts / "linked")
    os.mkfifo(artifacts / "pipe")
    for bad, reason in (("link.txt", "符号链接"), ("linked/outside.txt", "符号链接"),
                        ("missing.txt", "不存在"), (".env", "不安全"), ("-x.txt", "不安全"),
                        ('q"uote.txt', "不安全"), ("charts/", "无效")):
        with pytest.raises(ValueError, match=reason):
            A.source_path(artifacts, bad)
    for bad in ("../x", "/x", "a/../b", "a//b"):
        with pytest.raises(ValueError):
            A.source_path(artifacts, bad)


def test_stage_rejects_small_oversize_and_changed_files(tmp_path, monkeypatch):
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    home = tmp_path / "home"
    A.staging_root(home).mkdir(parents=True, mode=0o700)
    (artifacts / "tiny.txt").write_bytes(b"abcd")
    with pytest.raises(ValueError, match="小于 5 字节"):
        A.stage(artifacts, "tiny.txt", home, A.new_id())
    monkeypatch.setattr(A, "MAX_FILE_BYTES", 64)
    (artifacts / "big.html").write_bytes(b"<html>" + b"x" * 100)
    with pytest.raises(ValueError, match="超过 .*MB"):
        A.stage(artifacts, "big.html", home, A.new_id())
    monkeypatch.setattr(A, "MAX_FILE_BYTES", 20 * 1024 * 1024)
    monkeypatch.setattr(A, "MAX_IMAGE_BYTES", 64)
    (artifacts / "big.png").write_bytes(png_bytes(size=(64, 64)))
    with pytest.raises(ValueError, match="图片超过 .*MB"):
        A.stage(artifacts, "big.png", home, A.new_id())
    assert leftovers(home) == []  # 拒绝的登记不留临时文件
    monkeypatch.setattr(A, "MAX_IMAGE_BYTES", 10 * 1024 * 1024)
    staged = A.stage(artifacts, "big.png", home, "a-0123456789abcdef")
    assert staged.media == "image" and staged.sha256 and staged.size == (artifacts / "big.png").stat().st_size
    A.commit(staged)
    with A.open_staged(home, {"id": staged.id, "name": "big.png", "mime": "image/png", "media": "image",
                              "size": staged.size})[0] as handle:
        assert handle.read() == (artifacts / "big.png").read_bytes()
    with pytest.raises(A.AttachmentUnavailable):
        A.read_staged(home, {"id": staged.id, "name": "big.png", "mime": "image/png", "media": "image",
                             "size": staged.size, "sha256": "0" * 64})


def test_cli_entrypoint_shows_help_and_refuses_direct_use():
    root = Path(__file__).resolve().parents[1]
    helped = subprocess.run([sys.executable, "-m", "bridge.attach", "--help"], cwd=root, capture_output=True, text=True)
    assert helped.returncode == 0 and "wnab-attach" in helped.stdout
    refused = subprocess.run([sys.executable, "-m", "bridge.attach"], cwd=root, capture_output=True, text=True)
    assert refused.returncode == 2 and "attach" in refused.stderr and "不接受参数" in refused.stderr
    extra = subprocess.run([sys.executable, "-m", "bridge.attach", "x"], cwd=root, capture_output=True, text=True)
    assert extra.returncode == 2


# ------------------------------------------------------------------ 登记 ----
class HookOpenCode:
    def __init__(self, hooks):
        self.hooks = hooks
        self.permissions = None
        self.text = None

    async def prepare(self, session_id, directory, model, permissions, owner):
        self.permissions = permissions

    async def submit(self, session_id, message_id, text, *, files, before_send):
        self.text = text
        await self.hooks["before_submit"]()
        if not before_send():
            return False
        await self.hooks["after_submit"]()
        return True

    async def result(self, session_id, message_id):
        return "答案"


async def queued_task(bridge, account):
    """只受理、不执行：任务停在排队中，由真实的 run_task 走完派发。"""
    message = incoming(account, "整理一下")
    assert bridge.receive(message)
    row = bridge.store.db.execute("SELECT * FROM inbox WHERE account_id=? AND message_id=?",
                                  (account.id, message.message_id)).fetchone()
    await bridge.admit(account, row)
    task = bridge.store.db.execute("SELECT t.*, i.payload FROM tasks t JOIN inbox i USING(seq) WHERE t.seq=?",
                                   (row["seq"],)).fetchone()
    artifacts = bridge.task_artifacts(task["id"])
    artifacts.mkdir(parents=True, exist_ok=True)
    bridge.attach_manifest(task["id"]).parent.mkdir(parents=True, exist_ok=True)
    (artifacts / "note.txt").write_text("bridge attachment note\n", encoding="utf-8")
    return task, artifacts


async def run(bridge, task, recovering=False):
    """像执行循环那样占用并发名额和会话，再运行 run_task。"""
    await bridge.ready.acquire()
    bridge.active_sessions.add(task["session_id"])
    await asyncio.wait_for(bridge.run_task(bridge.accounts["alpha"], task, recovering), 60)


def test_registration_requires_submitted_running_task_via_real_launcher(tmp_path):
    """真实启动器子进程：提交前被拒，提交后成功；规则、[Bridge] 与票据边界符合约定。"""
    box, results = {}, {}

    async def before_submit():
        results["before"] = await run_launcher(box["bridge"], box["task"], ["note.txt"], box["command"])

    async def after_submit():
        box["ticket"] = box["bridge"].attach.tickets[box["task"]["id"]]
        results["after"] = await run_launcher(box["bridge"], box["task"], ["note.txt"], box["command"])

    async def scenario():
        account = make_account()
        opencode = HookOpenCode({"before_submit": before_submit, "after_submit": after_submit})
        bridge = make_bridge(tmp_path, opencode)
        box["bridge"] = bridge
        try:
            await bridge.attach.start()
            task, artifacts = await queued_task(bridge, account)
            box["task"] = task
            box["command"] = shell_command(launcher_directory(bridge.config.home, task["id"]) / LAUNCHER_NAME)
            await run(bridge, task)
            assert bridge.store.state(task["id"]) == "succeeded", bridge.store.db.execute(
                "SELECT result, detail FROM tasks WHERE id=?", (task["id"],)).fetchone()[:]
            command = box["command"]
            assert command == f"{sys.executable} -I {launcher_directory(bridge.config.home, task['id']) / LAUNCHER_NAME}"
            code, out, err = results["before"]
            assert "尚未开始执行" in err and "未登记" in err
            code, out, err = results["after"]
            assert code == 0 and "已登记 a-" in out, (out, err)
            assert leftovers(bridge.config.home) == []
            row, = rows(bridge, task["id"])
            assert (row["name"], row["path"], row["mime"], row["media"], row["status"]) == (
                "note.txt", f"tasks/{task['id']}/artifacts/note.txt", "text/plain", "file", "pending")
            # 规则只多出一条逐字放行的 shell 命令，位于最后；没有放行任何目录。
            assert opencode.permissions[-1] == {"action": "shell", "resource": command, "effect": "allow"}
            assert [rule for rule in opencode.permissions if rule["effect"] == "allow" and rule["action"] == "shell"] == [
                opencode.permissions[-1]]
            assert not [rule for rule in opencode.permissions if rule["effect"] == "allow"
                        and rule["action"] == "external_directory"]
            # 每轮消息里没有 attach 行；命令模板在上下文文件里，票据两处都不出现。
            assert "attach:" not in opencode.text and command not in opencode.text and box["ticket"] not in opencode.text
            context_file = bridge.task_artifacts(task["id"]).parents[2] / scope.CONTEXT_FILE
            context = context_file.read_text()
            template = bridge.attach.command_template()
            assert box["ticket"] not in context and command not in context and "不能登记" in context
            assert f"```\n{template}\n```" in context  # Markdown 围栏代码块里的完整命令模板
            # 把模板里的占位符换成本轮任务编号，就是下发的那条逐字规则。
            assert TASK_PLACEHOLDER in template and template.replace(TASK_PLACEHOLDER, task["id"]) == command
            assert opencode.text.count(TASK_PLACEHOLDER) == 0
            # 任务结束：票据注销、启动器删除，再运行旧命令不会登记任何东西。
            assert task["id"] not in bridge.attach.tickets
            assert not launcher_directory(bridge.config.home, task["id"]).exists()
            code, out, err = await run_launcher(bridge, task, ["note.txt"], command)
            assert code != 0 and len(rows(bridge, task["id"])) == 1
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


def test_registration_is_idempotent_and_rejects_another_version(tmp_path):
    async def scenario():
        account = make_account()
        bridge = make_bridge(tmp_path)
        try:
            await bridge.attach.start()
            task, artifacts = await running_task(bridge, account)
            issue(bridge, task)
            first = await register(bridge, task, ["note.txt"])
            registered_at = rows(bridge, task["id"])[0]["registered_at"]
            time.sleep(0.01)
            second = await register(bridge, task, ["note.txt"])
            assert len(rows(bridge, task["id"])) == 1
            assert rows(bridge, task["id"])[0]["registered_at"] == registered_at  # 时间不刷新
            assert second["registered"][0]["duplicate"] is True
            assert second["registered"][0]["id"] == first["registered"][0]["id"]
            (artifacts / "note.txt").write_text("changed content\n")
            third = await register(bridge, task, ["note.txt"])
            assert third["registered"] == [] and "另一个版本" in third["rejected"][0]["error"]
            assert len(rows(bridge, task["id"])) == 1
            assert A.read_staged(bridge.config.home, rows(bridge, task["id"])[0]) == b"bridge attachment note\n"
            assert leftovers(bridge.config.home) == []
            code, out, err = await run_launcher(bridge, task, ["note.txt"])
            assert code == 1 and "另一个版本" in err
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


def test_registration_rejects_bad_ticket_paths_and_formats(tmp_path):
    async def scenario():
        account = make_account()
        bridge = make_bridge(tmp_path)
        try:
            await bridge.attach.start()
            task, artifacts = await running_task(bridge, account)
            issue(bridge, task)
            (artifacts / "charts").mkdir()
            (artifacts / "charts" / "a.png").write_bytes(png_bytes())
            (artifacts / "fake.png").write_bytes(b"<html>not an image</html>")
            (artifacts / "tiny.txt").write_bytes(b"abcd")
            (tmp_path / "outside").write_text("outside")
            os.symlink(tmp_path / "outside", artifacts / "link.txt")
            os.symlink(artifacts / "note.txt", artifacts / "alias.txt")
            for line in ({"ticket": "0" * 64, "paths": ["note.txt"]}, {"ticket": "short", "paths": ["note.txt"]},
                         {"paths": ["note.txt"]}, "not json", ["list"]):
                reply = await bridge.attach.register((json.dumps(line) + "\n").encode())
                assert reply["ok"] is False
            assert rows(bridge, task["id"]) == []
            for bad, reason in (("/etc/passwd", "不能以 / 开头"), ("../outside", "不能以 / 开头"),
                                (["note.txt", "note.txt"], "重复列出")):
                reply = await register(bridge, task, [bad] if isinstance(bad, str) else bad)
                assert reply["ok"] is False and reason in reply["error"], reply
            reply = await register(bridge, task, ["charts", "link.txt", "alias.txt", "fake.png", "tiny.txt",
                                                  "missing.txt", ".env", "报" * 100 + ".txt", "C:note.txt",
                                                  "note.txt:ads"])
            assert reply["ok"] is True and reply["registered"] == []
            reasons = {item["path"]: item["error"] for item in reply["rejected"]}
            assert "不是普通文件" in reasons["charts"]
            assert "符号链接" in reasons["link.txt"] and "符号链接" in reasons["alias.txt"]
            assert "图片扩展名" in reasons["fake.png"] and "小于 5 字节" in reasons["tiny.txt"]
            assert "不存在" in reasons["missing.txt"] and "不安全" in reasons[".env"]
            assert "256 字节" in reasons["报" * 100 + ".txt"]
            assert "冒号" in reasons["C:note.txt"] and "冒号" in reasons["note.txt:ads"]
            assert rows(bridge, task["id"]) == [] and leftovers(bridge.config.home) == []
            assert (tmp_path / "outside").read_text() == "outside"
            reply = await register(bridge, task, ["charts/a.png", "note.txt"])
            assert [item["media"] for item in reply["registered"]] == ["image", "file"]
            assert [row["path"].rsplit("/", 1)[-1] for row in rows(bridge, task["id"])] == ["a.png", "note.txt"]
            # 任务完成后（同一个写边界）再登记被拒，已登记的不受影响。
            succeed(bridge, task)
            reply = await register(bridge, task, ["charts/a.png"])
            assert reply["registered"] == [] and "不能登记附件" in reply["rejected"][0]["error"]
            assert len(rows(bridge, task["id"])) == 2
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


def test_launcher_refuses_symlinked_or_oversized_manifest(tmp_path):
    async def scenario():
        account = make_account()
        bridge = make_bridge(tmp_path)
        try:
            await bridge.attach.start()
            task, artifacts = await running_task(bridge, account)
            command = issue(bridge, task)
            manifest = bridge.attach_manifest(task["id"])
            (tmp_path / "elsewhere.json").write_text('["note.txt"]')
            os.symlink(tmp_path / "elsewhere.json", manifest)
            code, out, err = await run_argv(shlex.split(command))
            assert code == 2 and "无法读取附件清单" in err and rows(bridge, task["id"]) == []
            os.unlink(manifest)
            manifest.write_text("[" + ",".join('"x%d"' % index for index in range(3000)) + "]")
            code, out, err = await run_argv(shlex.split(command))
            assert code == 2 and rows(bridge, task["id"]) == []
            for content in (json.dumps(["note.txt", 7]), "{not json", '["../note.txt"]'):
                manifest.write_text(content)
                code, out, err = await run_argv(shlex.split(command))
                assert code == 2 and "附件清单无效" in err, err
            # 启动器说明被改成远程地址时不连接。
            manifest.write_text('["note.txt"]')
            context = launcher_directory(bridge.config.home, task["id"]) / "task.json"
            spec = json.loads(context.read_text())
            context.write_text(json.dumps({**spec, "endpoint": "tcp://203.0.113.9:80"}))
            code, out, err = await run_argv(shlex.split(command))
            assert code == 2 and "无法完成附件登记（ValueError）" in err and rows(bridge, task["id"]) == []
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


def test_registration_works_when_home_contains_spaces(tmp_path):
    async def scenario():
        account = make_account()
        bridge = make_bridge(tmp_path / "bridge home")
        try:
            await bridge.attach.start()
            task, artifacts = await running_task(bridge, account)
            command = issue(bridge, task)
            assert command == shlex.join([sys.executable, "-I", str(launcher_directory(
                bridge.config.home, task["id"]) / LAUNCHER_NAME)])
            code, out, err = await run_launcher(bridge, task, ["note.txt"], command)
            assert code == 0 and [row["name"] for row in rows(bridge, task["id"])] == ["note.txt"], (out, err)
            # 含 glob 元字符、引号或控制字符的路径不能生成逐字规则：入口报告不可用而不是生成通配规则。
            for path in ("/opt/app [1]/launch.py", "/opt/app*q/launch.py", "/opt/app's/launch.py", '/opt/a"b/launch.py',
                         "/opt/a$b/launch.py", "/opt/a\nb/launch.py"):
                assert shell_command(Path(path)) is None, path
            assert shell_command(Path("/opt/应用 目录/launch.py")).endswith("'/opt/应用 目录/launch.py'")
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


def test_startup_sweeps_ownerless_copies_and_recovery_reissues_ticket(tmp_path):
    async def scenario():
        account = make_account()

        class RecoverOpenCode:
            async def verify_owner(self, session_id, owner):
                assert owner

            async def recover(self, session_id, message_id):
                results["recovered"] = await run_argv(shlex.split(command))
                return "答案"

        results = {}
        bridge = make_bridge(tmp_path, RecoverOpenCode())
        try:
            await bridge.attach.start()
            task, artifacts = await running_task(bridge, account)
            command = issue(bridge, task)
            old_ticket = bridge.attach.tickets[task["id"]]
            assert (await register(bridge, task, ["note.txt"]))["registered"]
            staging = A.staging_root(bridge.config.home)
            (staging / "a-0000000000000000").write_bytes(b"orphan")
            (staging / ".attach-orphan.tmp").write_bytes(b"temp")
            await bridge.attach.stop()
            # 重启：没有登记行的副本和临时文件被清掉，有登记行的保留。
            await bridge.attach.start()
            assert sorted(entry.name for entry in staging.iterdir()) == [rows(bridge, task["id"])[0]["id"]]
            stale = (json.dumps({"ticket": old_ticket, "paths": ["note.txt"]}) + "\n").encode()
            assert (await bridge.attach.register(stale))["ok"] is False
            # 恢复中的任务按同一路径重新签发票据：旧命令可用，接受与否仍看任务状态。
            bridge.attach_manifest(task["id"]).write_text('["note.txt"]', encoding="utf-8")
            assert not launcher_directory(bridge.config.home, task["id"]).exists()
            await run(bridge, task, recovering=True)
            code, out, err = results["recovered"]
            assert code == 0 and "此前已登记同一内容" in out, (out, err)
            assert bridge.store.state(task["id"]) == "succeeded"
            assert task["id"] not in bridge.attach.tickets
            assert not launcher_directory(bridge.config.home, task["id"]).exists()
            assert len(rows(bridge, task["id"])) == 1
            # 任务已结束：再次运行旧命令不会登记。
            code, out, err = await run_argv(shlex.split(command))
            assert code != 0 and len(rows(bridge, task["id"])) == 1
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


# ------------------------------------------------------------------ 投递 ----
class Channel:
    """企微适配器的假实现：send_attachment 按给定脚本执行，默认调用 before_send 后视为已发出。

    脚本签名 (channel, name, before_send)；channel.bridge/account/task 由 ready_for_delivery 填好。
    """
    connected = True

    def __init__(self, script=None):
        self.script = script
        self.texts = []
        self.attachments = []
        self.calls = {}

    async def send(self, chat_type, chat_id, text, reply_ref=None):
        self.texts.append(text)

    async def send_attachment(self, chat_type, chat_id, name, media_type, content, *, before_send=None):
        self.attachments.append((chat_type, chat_id, name, media_type, content))
        self.calls[name] = self.calls.get(name, 0) + 1
        if self.script is None:
            before_send()
            return
        await self.script(self, name, before_send)


async def drain(bridge, account, channel):
    while await bridge.deliver_once(account, channel):
        pass


async def ready_for_delivery(channel, tmp_path, paths=("note.txt",)):
    """任务已成功、附件已登记、受理回执和最终文本已发出，附件留待投递。"""
    bridge = make_bridge(tmp_path)
    account = bridge.accounts["alpha"]
    channel.bridge, channel.account = bridge, account
    await bridge.attach.start()
    channel.task, _ = await running_task(bridge, account)
    assert (await register(bridge, channel.task, list(paths)))["rejected"] == []
    succeed(bridge, channel.task)
    # 受理回执和最终文本先发出去，附件还没有开始。
    assert await bridge.deliver_once(account, channel) is True
    assert await bridge.deliver_once(account, channel) is True
    assert channel.attachments == []
    return bridge, account, channel


async def finish(bridge):
    await bridge.attach.stop()
    bridge.store.close()


@pytest.mark.parametrize(("script", "final", "detail"), [
    ("ok", "sent", None),
    ("rejected", "failed", "errcode=45009"),
    ("upload_rejected", "failed", "errcode=40058"),
    ("unconfirmed", "unconfirmed", "未重发"),
    ("unsent_after", "sent", None),
    ("unsent_before", "sent", None),
    ("upload_error", "sent", None),
], ids=["ok", "rejected", "upload-rejected", "unconfirmed", "unsent-after-boundary", "unsent-before-boundary",
        "upload-error"])
def test_delivery_records_each_attachment_independently(tmp_path, script, final, detail):
    async def behavior(channel, name, before_send):
        if name != "note.txt" or channel.calls[name] > 1:  # 重试时正常发出
            before_send()
            return
        if script in {"ok", "rejected", "unconfirmed", "unsent_after"}:
            before_send()
        if script in {"rejected", "upload_rejected"}:
            error = DeliveryRejected("平台拒绝")
            error.errcode = 45009 if script == "rejected" else 40058
            raise error
        if script == "unconfirmed":
            raise RuntimeError("连接中断")
        if script == "unsent_after":
            raise NotSent("账号未连接")
        if script == "unsent_before":
            raise NotSent("账号未连接")
        if script == "upload_error":
            raise OSError("上传失败")

    async def scenario():
        channel = Channel(behavior)
        bridge, account, channel = await ready_for_delivery(channel, tmp_path, ("note.txt", "second.txt"))
        try:
            task = channel.task
            for _ in range(3):
                bridge.store.db.execute("UPDATE attachments SET due=0 WHERE task_id=?", (task["id"],))
                await drain(bridge, account, channel)
            states = {row["name"]: (row["status"], row["detail"]) for row in rows(bridge, task["id"])}
            assert states["second.txt"][0] == "sent"
            note_status, note_detail = states["note.txt"]
            assert note_status == final
            if detail:
                assert detail in note_detail
            else:
                assert note_detail is None
            if script in {"rejected", "upload_rejected", "unconfirmed"}:
                assert channel.calls["note.txt"] == 1  # 定论的结果不重试
            if script in {"unsent_after", "unsent_before", "upload_error"}:
                assert channel.calls["note.txt"] == 2  # 确定没发出的重试一次后成功
            # 文本在附件之前发出；附件按登记顺序、逐件、带核对过的内容主动推送到原会话。
            assert channel.texts[-1].endswith("答案")
            assert [item[2] for item in channel.attachments[:2]] == ["note.txt", "second.txt"]  # 按登记顺序
            assert channel.attachments[0] == ("single", "user-1", "note.txt", "file", b"bridge attachment note\n")
            assert all(item[:2] == ("single", "user-1") for item in channel.attachments)
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_upload_failure_stops_after_attempt_limit(tmp_path, monkeypatch):
    async def behavior(channel, name, before_send):
        raise OSError("上传失败")

    async def scenario():
        channel = Channel(behavior)
        bridge, account, channel = await ready_for_delivery(channel, tmp_path)
        monkeypatch.setattr("bridge.service.MAX_ATTACHMENT_ATTEMPTS", 2)
        task = channel.task
        try:
            await drain(bridge, account, channel)
            row, = rows(bridge, task["id"])
            assert row["status"] == "pending" and row["attempts"] == 1 and row["due"] > time.time()
            bridge.store.db.execute("UPDATE attachments SET due=0")
            await drain(bridge, account, channel)
            row, = rows(bridge, task["id"])
            assert (row["status"], row["attempts"]) == ("failed", 2) and "已尝试 2 次" in row["detail"]
            assert await bridge.deliver_once(account, channel) is False
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_attachments_wait_for_final_text_and_stop_on_cancel_or_revoke(tmp_path):
    async def scenario():
        try:
            bridge = make_bridge(tmp_path)
            account = bridge.accounts["alpha"]
            await bridge.attach.start()
            channel = Channel()
            task, _ = await running_task(bridge, account)
            assert (await register(bridge, task, ["note.txt"]))["registered"]
            await drain(bridge, account, channel)
            assert channel.attachments == []  # 任务未完成：附件不投递（只发出了受理回执）
            bridge.store.finish(task, "failed", f"{task['id']} 执行失败。", detail="boom")
            assert status(bridge, task["id"]) == ["cancelled"] and "执行失败" in rows(bridge, task["id"])[0]["detail"]
            await drain(bridge, account, channel)
            assert channel.attachments == []

            task2, _ = await running_task(bridge, account)
            assert (await register(bridge, task2, ["note.txt"]))["registered"]
            succeed(bridge, task2, notify=False)
            assert status(bridge, task2["id"]) == ["cancelled"] and "未通知" in rows(bridge, task2["id"])[0]["detail"]

            task3, _ = await running_task(bridge, account)
            assert (await register(bridge, task3, ["note.txt"]))["registered"]
            succeed(bridge, task3)
            assert [await bridge.deliver_once(account, channel) for _ in range(2)] == [True, True]
            assert channel.attachments == []  # 最终文本已发，附件尚未开始
            await cancel(bridge, account, task3)  # 停止尚未开始的附件
            assert status(bridge, task3["id"]) == ["cancelled"] and "已取消" in rows(bridge, task3["id"])[0]["detail"]
            await drain(bridge, account, channel)
            assert channel.attachments == []

            task4, _ = await running_task(bridge, account)
            assert (await register(bridge, task4, ["note.txt"]))["registered"]
            succeed(bridge, task4)
            bridge.store.set_access_override(account.id, "user", "user-1", RoleBinding(role=None))  # 撤权
            await drain(bridge, account, channel)
            assert bridge.store.delivery_status(task4["id"]) == "failed"
            assert status(bridge, task4["id"]) == ["failed"]
            assert rows(bridge, task4["id"])[0]["detail"] == "access_denied" and channel.attachments == []
        finally:
            await finish(bridge)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["NotSent", "DeliveryRejected", "OSError", "boundary", "boundary-raised"])
def test_cancel_during_upload_is_kept_whatever_the_adapter_reports(tmp_path, failure):
    """上传途中 /取消：之后无论适配器报什么，都保持已取消，不会改回待投递或错误，也不会重发。"""
    async def behavior(channel, name, before_send):
        await cancel(channel.bridge, channel.account, channel.task)
        if failure == "boundary":
            try:
                before_send()
            except NotSent:
                return  # 适配器按约定不发最终帧
            raise AssertionError("边界应当阻止发送")
        if failure == "boundary-raised":
            before_send()
        if failure in {"NotSent", "boundary-raised"}:
            raise NotSent("账号未连接")
        if failure == "DeliveryRejected":
            raise DeliveryRejected("平台拒绝")
        raise OSError("上传失败")

    async def scenario():
        channel = Channel(behavior)
        bridge, account, channel = await ready_for_delivery(channel, tmp_path)
        task = channel.task
        try:
            await drain(bridge, account, channel)  # 附件的那一次尝试，加上 /取消 命令自己的回复
            assert status(bridge, task["id"]) == ["cancelled"]
            assert "已取消" in rows(bridge, task["id"])[0]["detail"]
            assert len(channel.attachments) == 1
        finally:
            await finish(bridge)

    asyncio.run(scenario())


@pytest.mark.parametrize(("outcome", "final", "detail"), [
    ("sent", "sent", None), ("NotSent", "cancelled", "已取消"), ("RuntimeError", "unconfirmed", "未重发"),
    ("DeliveryRejected", "failed", "errcode=45009"),
])
def test_cancel_after_boundary_records_the_real_receipt_without_retry(tmp_path, outcome, final, detail):
    async def behavior(channel, name, before_send):
        before_send()  # 最终帧即将交给 socket
        await cancel(channel.bridge, channel.account, channel.task)
        if outcome == "NotSent":
            raise NotSent("账号未连接")
        if outcome == "RuntimeError":
            raise RuntimeError("回执超时")
        if outcome == "DeliveryRejected":
            error = DeliveryRejected("平台拒绝")
            error.errcode = 45009
            raise error

    async def scenario():
        channel = Channel(behavior)
        bridge, account, channel = await ready_for_delivery(channel, tmp_path)
        task = channel.task
        try:
            for _ in range(3):
                bridge.store.db.execute("UPDATE attachments SET due=0 WHERE task_id=?", (task["id"],))
                await drain(bridge, account, channel)
            row, = rows(bridge, task["id"])
            assert row["status"] == final and len(channel.attachments) == 1  # 已取消、未确认、被拒绝的都不重发
            assert row["stop"] == 0  # 取消标记随本次回执一起清掉
            if final == "cancelled":
                # 只有“明确没有发出”才记已取消：持久 detail 带“已取消”供入站投影识别。
                assert "已取消" in row["detail"] and detail in row["detail"]
            elif final == "sent":
                assert row["detail"] is None  # 确认已发的保持 sent
            else:
                # 平台明确拒绝是“已发出请求并收到定论”：记错误并保留错误码，不改记已取消。
                assert detail in row["detail"] and "已取消" not in row["detail"]
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_cancel_reply_and_task_query_summarize_attachment_states(tmp_path):
    async def scenario():
        bridge = make_bridge(tmp_path)
        account = bridge.accounts["alpha"]
        channel = Channel()
        try:
            await bridge.attach.start()
            task, artifacts = await running_task(bridge, account)
            (artifacts / "third.txt").write_text("third attachment\n", encoding="utf-8")
            assert (await register(bridge, task, ["note.txt", "second.txt", "third.txt"]))["rejected"] == []
            succeed(bridge, task)
            assert [await bridge.deliver_once(account, channel) for _ in range(2)] == [True, True]  # 回执与最终文本
            plain = await command_reply(bridge, account, f"/任务 {task['id']}")
            assert plain == f"{task['id']} 已完成。结果通知已发送。附件 3 件：待投递 3。\n答案", plain
            bridge.store.db.execute("UPDATE attachments SET status='sending' WHERE name='third.txt'")  # 一件正在发送
            reply = await command_reply(bridge, account, f"/取消 {task['id']}")
            assert reply == f"{task['id']} 已完成。已停止发送剩余 2 个附件，1 个附件正在发送，保留实际结果。", reply
            states = {row["name"]: (row["status"], row["stop"], row["detail"]) for row in rows(bridge, task["id"])}
            assert states["third.txt"][:2] == ("sending", 1)  # 在途的只打取消标记，等真实回执
            assert states["note.txt"][:2] == ("cancelled", 0) and "已取消" in states["note.txt"][2]
            for verb in ("任务", "结果"):
                reply = await command_reply(bridge, account, f"/{verb} {task['id']}")
                assert f"附件 3 件：发送中 1，已取消 2。\n答案" in reply, reply
            assert attachment_stop_text(2, 0) == "已停止发送剩余 2 个附件。"
            assert attachment_stop_text(0, 1) == "1 个附件正在发送，保留实际结果。"
            assert attachment_stop_text(0, 0) == ""
            other, _ = await running_task(bridge, account)
            succeed(bridge, other)
            assert "附件" not in await command_reply(bridge, account, f"/任务 {other['id']}")
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_success_after_cancel_request_keeps_text_but_not_attachments(tmp_path):
    async def scenario():
        bridge = make_bridge(tmp_path)
        account = bridge.accounts["alpha"]
        channel = Channel()
        try:
            await bridge.attach.start()
            task, _ = await running_task(bridge, account)
            assert (await register(bridge, task, ["note.txt"]))["registered"]
            assert bridge.store.change(task["id"], "running", "cancelling")
            reply = await register(bridge, task, ["note.txt"])
            assert reply["registered"] == [] and "不能登记附件" in reply["rejected"][0]["error"]
            succeed(bridge, task)  # 执行先于中断结束：任务仍记成功并回传文本
            assert bridge.store.state(task["id"]) == "succeeded"
            assert status(bridge, task["id"]) == ["cancelled"]
            await drain(bridge, account, channel)
            assert channel.texts[-1].endswith("答案") and channel.attachments == []
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_recovery_and_missing_copy_leave_truthful_states(tmp_path):
    async def scenario():
        channel = Channel()
        bridge, account, channel = await ready_for_delivery(channel, tmp_path, ("note.txt", "second.txt"))
        task = channel.task
        try:
            first, second = rows(bridge, task["id"])
            bridge.store.db.execute("UPDATE attachments SET status='uploading' WHERE id=?", (first["id"],))
            bridge.store.db.execute("UPDATE attachments SET status='sending' WHERE id=?", (second["id"],))
            bridge.store.register([account])
            assert {row["id"]: row["status"] for row in rows(bridge, task["id"])} == {
                first["id"]: "pending", second["id"]: "unconfirmed"}
            A.staged_path(bridge.config.home, first["id"]).unlink()  # 受控副本丢失
            assert await bridge.deliver_once(account, channel) is True
            states = {row["id"]: row["status"] for row in rows(bridge, task["id"])}
            assert states == {first["id"]: "failed", second["id"]: "unconfirmed"}
            assert "受控副本" in rows(bridge, task["id"])[0]["detail"] and channel.attachments == []
            assert await bridge.deliver_once(account, channel) is False
        finally:
            await finish(bridge)

    asyncio.run(scenario())


# ------------------------------------------------------------------ 清理 ----
def aged(bridge, account, task, age=DAY + 60):
    bridge.store.db.execute("UPDATE attachments SET registered_at=? WHERE task_id=?", (time.time() - age, task["id"]))


def test_cleanup_removes_original_copy_and_row_together(tmp_path):
    async def scenario():
        channel = Channel()
        bridge, account, channel = await ready_for_delivery(channel, tmp_path)
        task = channel.task
        try:
            artifacts = bridge.task_artifacts(task["id"])
            original = artifacts / "note.txt"
            staged = A.staged_path(bridge.config.home, rows(bridge, task["id"])[0]["id"])
            assert bridge.cleanup_attachments() == 0  # 未满 24 小时不动
            bridge.store.db.execute("UPDATE attachments SET registered_at=?", (time.time() - DAY,))
            assert bridge.cleanup_attachments() == 1  # 满 24 小时即符合
            assert not original.exists() and not staged.exists() and rows(bridge, task["id"]) == []

            task2, artifacts = await running_task(bridge, account)
            assert (await register(bridge, task2, ["note.txt"]))["registered"]
            replacement = artifacts / "note.txt"
            replacement.write_text("user rewrote it\n")
            aged(bridge, account, task2)
            staged = A.staged_path(bridge.config.home, rows(bridge, task2["id"])[0]["id"])
            assert bridge.cleanup_attachments() == 1
            assert replacement.read_text() == "user rewrote it\n" and not staged.exists()  # 替代文件保留
            assert rows(bridge, task2["id"]) == []

            task3, artifacts = await running_task(bridge, account)
            assert (await register(bridge, task3, ["note.txt"]))["registered"]
            (artifacts / "note.txt").unlink()
            aged(bridge, account, task3)
            assert bridge.cleanup_attachments() == 1 and rows(bridge, task3["id"]) == []

            task4, artifacts = await running_task(bridge, account)
            assert (await register(bridge, task4, ["note.txt"]))["registered"]
            bridge.store.db.execute("UPDATE attachments SET status='uploading' WHERE task_id=?", (task4["id"],))
            aged(bridge, account, task4)
            assert bridge.cleanup_attachments() == 0 and len(rows(bridge, task4["id"])) == 1  # 传输中的不动
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


def test_cleanup_keeps_registration_when_original_cannot_be_checked_or_deleted(tmp_path, monkeypatch):
    async def scenario():
        channel = Channel()
        bridge, account, channel = await ready_for_delivery(channel, tmp_path)
        task = channel.task
        try:
            artifacts = bridge.task_artifacts(task["id"])
            row = rows(bridge, task["id"])[0]
            staged = A.staged_path(bridge.config.home, row["id"])
            aged(bridge, account, task)
            # artifacts 目录被换成指向别处的符号链接：不跟随，保留登记。
            moved = tmp_path / "moved"
            shutil_move = os.rename(artifacts, moved)
            os.symlink(moved, artifacts)
            assert bridge.cleanup_attachments() == 0
            kept = rows(bridge, task["id"])[0]
            assert (moved / "note.txt").exists() and staged.exists() and "等待清理" in kept["detail"]
            artifacts.unlink()
            os.rename(moved, artifacts)
            # 删除失败（例如权限）：先删的原产物还在时整条登记都保留，下次再试。
            real_unlink = os.unlink

            def denied(path, *args, **kwargs):
                if os.fspath(path) == str(artifacts / "note.txt"):
                    raise PermissionError(13, "Permission denied")
                return real_unlink(path, *args, **kwargs)

            monkeypatch.setattr(A.os, "unlink", denied)
            assert bridge.cleanup_attachments() == 0
            assert staged.exists() and len(rows(bridge, task["id"])) == 1 and "删除失败" in rows(bridge, task["id"])[0]["detail"]
            monkeypatch.setattr(A.os, "unlink", real_unlink)
            assert bridge.cleanup_attachments() == 1
            assert not staged.exists() and not (artifacts / "note.txt").exists() and rows(bridge, task["id"]) == []
            # 清理后再读到旧行：已不在的原产物和副本都按已处理。
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())


# ------------------------------------------------------------------ 清理记录 ----
def scheduled(bridge):
    """定时任务执行记录，按写入先后。"""
    return [dict(row) for row in bridge.store.db.execute("SELECT * FROM scheduled_tasks ORDER BY id")]


def seed_scheduled(bridge, task_type, started_at, *, status="completed", finished_at=None, detail=None):
    task_id = "st-" + uuid4().hex[:16]
    with bridge.store.db:
        bridge.store.db.execute("""
            INSERT INTO scheduled_tasks(task_id,task_type,started_at,finished_at,status,detail_json)
            VALUES (?,?,?,?,?,?)
        """, (task_id, task_type, started_at, finished_at, status,
              None if detail is None else json.dumps(detail)))
    return task_id


@contextmanager
def local_timezone(name):
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


async def cleanup_round(bridge, monkeypatch):
    """让 cleanup_loop 完整跑一轮：这一轮记完结果后停在等待下一个午夜的位置。"""
    waiting = asyncio.Event()

    def park(now=None):
        waiting.set()
        previous, _ = real_bounds(now)
        return previous, now + HOUR

    real_bounds = service.local_midnight_bounds
    monkeypatch.setattr(service, "local_midnight_bounds", park)
    loop = asyncio.create_task(bridge.cleanup_loop())
    try:
        await asyncio.wait_for(waiting.wait(), 10)
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


def test_cleanup_report_lists_limited_items_and_clips_error_text():
    report = service.CleanupReport()
    # 查到到期登记之前没有扫描数：详情里省略这一项，而不是写成 0。
    assert service.CleanupReport().detail() == {
        "cleaned": 0, "replaced": 0, "unchecked": 0, "delete_failed": 0, "deferred": []}
    for n in range(service.RUN_ITEMS_MAX + 5):
        report.defer(f"a-{n:016x}", "unchecked", "x" * 300)
    report.scanned, report.cleaned, report.replaced = 60, 5, 2
    detail = report.detail()
    assert detail["scanned"] == 60 and detail["unchecked"] == service.RUN_ITEMS_MAX + 5 and detail["delete_failed"] == 0
    assert len(detail["deferred"]) == service.RUN_ITEMS_MAX and len(detail["deferred"][0]["error"]) == 200
    assert (detail["cleaned"], detail["replaced"]) == (5, 2)


def test_cleanup_loop_records_each_round_with_counts_and_deferred_attachments(tmp_path, monkeypatch):
    async def scenario():
        channel = Channel()
        bridge, account, channel = await ready_for_delivery(channel, tmp_path, ("note.txt", "second.txt"))
        task = channel.task
        try:
            def attachment(owner, name):
                return next(row for row in rows(bridge, owner["id"]) if row["path"].endswith("/" + name))

            note, second = attachment(task, "note.txt"), attachment(task, "second.txt")
            artifacts = bridge.task_artifacts(task["id"])
            aged(bridge, account, task)
            real_unlink = os.unlink

            def deny_second(path, *args, **kwargs):
                if os.fspath(path) == str(artifacts / "second.txt"):
                    raise PermissionError(13, "Permission denied")
                return real_unlink(path, *args, **kwargs)

            monkeypatch.setattr(A.os, "unlink", deny_second)
            # 第一轮：note 正常清理；second 的原产物删不掉，登记暂缓。任务本身仍是“已完成”。
            await cleanup_round(bridge, monkeypatch)
            first, = scheduled(bridge)
            assert (first["task_type"], first["status"]) == (service.ATTACHMENT_CLEANUP, "completed")
            assert first["finished_at"] >= first["started_at"] and re.fullmatch(r"st-[0-9a-f]{16}", first["task_id"])
            assert json.loads(first["detail_json"]) == {
                "scanned": 2, "cleaned": 1, "replaced": 0, "unchecked": 0, "delete_failed": 1,
                "deferred": [{"id": second["id"], "reason": "delete_failed", "error": "PermissionError"}]}
            assert [row["id"] for row in rows(bridge, task["id"])] == [second["id"]]
            assert not A.staged_path(bridge.config.home, note["id"]).exists() and not (artifacts / "note.txt").exists()

            # 第二轮：暂缓的 second 这次清掉；另一件的原文件已被替换（替代文件保留）；还有一件的原产物无法核对。
            monkeypatch.setattr(A.os, "unlink", real_unlink)
            replaced, replaced_artifacts = await running_task(bridge, account)
            assert (await register(bridge, replaced, ["note.txt"]))["rejected"] == []
            (replaced_artifacts / "note.txt").write_text("user rewrote it\n")
            aged(bridge, account, replaced)
            unchecked, unchecked_artifacts = await running_task(bridge, account)
            assert (await register(bridge, unchecked, ["note.txt"]))["rejected"] == []
            aged(bridge, account, unchecked)
            unchecked_id = rows(bridge, unchecked["id"])[0]["id"]
            moved = tmp_path / "moved"
            os.rename(unchecked_artifacts, moved)
            os.symlink(moved, unchecked_artifacts)
            # 新一轮按正常周期再执行一次；启动判断放行以复用同一入口。
            monkeypatch.setattr(service, "due_at_startup", lambda *args: True)
            await cleanup_round(bridge, monkeypatch)
            assert len(scheduled(bridge)) == 2 and scheduled(bridge)[0] == first  # 旧记录不被改写
            assert json.loads(scheduled(bridge)[1]["detail_json"]) == {
                "scanned": 3, "cleaned": 2, "replaced": 1, "unchecked": 1, "delete_failed": 0,
                "deferred": [{"id": unchecked_id, "reason": "unchecked",
                              "error": "无法核对登记时的原产物（路径经过符号链接或无权读取）"}]}
            assert rows(bridge, task["id"]) == [] and rows(bridge, replaced["id"]) == []
            assert (replaced_artifacts / "note.txt").read_text() == "user rewrote it\n"
            assert [row["id"] for row in rows(bridge, unchecked["id"])] == [unchecked_id]  # 暂缓的登记还在
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_cleanup_loop_records_errors_and_keeps_raising_database_errors(tmp_path, monkeypatch):
    async def scenario():
        bridge = make_bridge(tmp_path)
        try:
            def broken(*args):
                raise ValueError("boom /home/private/path token=SECRET")

            monkeypatch.setattr(bridge.store, "expired_attachments", broken)
            # 普通异常：记为错误后循环照常继续，下一轮仍按点执行。扫描之前就出错：没有扫描数，其余是实际发生过的 0。
            await cleanup_round(bridge, monkeypatch)
            failed, = scheduled(bridge)
            assert failed["status"] == "error" and failed["finished_at"] >= failed["started_at"]
            assert json.loads(failed["detail_json"]) == {
                "error": "执行异常：ValueError", "cleaned": 0, "replaced": 0,
                "unchecked": 0, "delete_failed": 0, "deferred": []}
            assert "/home/private" not in failed["detail_json"] and "SECRET" not in failed["detail_json"]

            # 状态库错误：同样先记错误，再照旧抛出（由桥接决定是否停止）。
            def corrupt(*args):
                raise sqlite3.OperationalError("disk I/O error")

            monkeypatch.setattr(bridge.store, "expired_attachments", corrupt)
            monkeypatch.setattr(service, "due_at_startup", lambda *args: True)
            with pytest.raises(sqlite3.OperationalError):
                await bridge.cleanup_loop()
            records = scheduled(bridge)
            assert [row["status"] for row in records] == ["error", "error"]
            assert json.loads(records[1]["detail_json"])["error"] == "执行异常：OperationalError"
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_cleanup_loop_keeps_counts_from_before_a_midway_error(tmp_path, monkeypatch):
    async def scenario():
        channel = Channel()
        bridge, account, channel = await ready_for_delivery(channel, tmp_path, ("note.txt", "second.txt"))
        task = channel.task
        try:
            aged(bridge, account, task)
            real_delete = bridge.store.delete_attachment
            deleted = []

            def flaky(attachment_id):
                if deleted:
                    raise RuntimeError("row delete failed")  # 第二件：文件已删，登记行没删掉
                real_delete(attachment_id)
                deleted.append(attachment_id)

            monkeypatch.setattr(bridge.store, "delete_attachment", flaky)
            await cleanup_round(bridge, monkeypatch)
            failed, = scheduled(bridge)
            assert failed["status"] == "error"
            # 出错前已经移除的那一件照常计入，不会因为中途出错显示成 0。
            assert json.loads(failed["detail_json"]) == {
                "scanned": 2, "cleaned": 1, "replaced": 0, "unchecked": 0, "delete_failed": 0, "deferred": [],
                "error": "执行异常：RuntimeError"}
            assert len(deleted) == 1 and len(rows(bridge, task["id"])) == 1
        finally:
            await finish(bridge)

    asyncio.run(scenario())


def test_cleanup_loop_startup_with_nothing_due_records_zero_counts(tmp_path, monkeypatch):
    """启动后第一轮没有到期附件：同样留一条已完成记录，各项是实际统计到的 0。"""
    async def scenario():
        bridge = make_bridge(tmp_path)
        try:
            await cleanup_round(bridge, monkeypatch)
            record, = scheduled(bridge)
            assert (record["task_type"], record["status"]) == (service.ATTACHMENT_CLEANUP, "completed")
            assert record["finished_at"] >= record["started_at"]
            assert json.loads(record["detail_json"]) == {
                "scanned": 0, "cleaned": 0, "replaced": 0, "unchecked": 0, "delete_failed": 0, "deferred": []}
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_attachment_startup_due_boundaries():
    task = ScheduledTask(service.ATTACHMENT_CLEANUP, service.ATTACHMENT_CLEANUP_INTERVAL,
                         service.attachment_cleanup_plan, lambda: None)
    with local_timezone("Asia/Shanghai"):
        tz = ZoneInfo("Asia/Shanghai")

        def at(day, hour):
            return datetime(2026, 12, day, hour, 0, tzinfo=tz).timestamp()

        assert due_at_startup(at(24, 12), None, task)  # 无历史保留启动初次执行
        assert not due_at_startup(at(24, 12), at(24, 11), task)  # 同日重启，当天计划已覆盖
        assert not due_at_startup(at(24, 12), at(24, 0), task)  # 恰在午夜已执行，当天不再补
        assert not due_at_startup(at(24, 0), at(24, 0), task)  # 此刻恰在午夜且刚执行
        assert not due_at_startup(at(24, 12), at(23, 13), task)  # 漏跑但未满 24 小时
        assert due_at_startup(at(24, 12), at(23, 12), task)  # 满 24 小时等号即补一次
        assert due_at_startup(at(24, 0), at(23, 0), task)  # 恰在次日午夜且满 24 小时


def test_attachment_cleanup_plan_uses_local_timezone_across_dst():
    with local_timezone("America/New_York"):
        tz = ZoneInfo("America/New_York")
        noon = datetime(2026, 3, 8, 12, 0, tzinfo=tz).timestamp()
        previous, following = service.attachment_cleanup_plan(noon)
        assert previous == datetime(2026, 3, 8, 0, 0, tzinfo=tz).timestamp()
        assert following == datetime(2026, 3, 9, 0, 0, tzinfo=tz).timestamp()


def test_attachment_cleanup_plan_reports_true_next_midnight_within_last_second():
    with local_timezone("Asia/Shanghai"):
        tz = ZoneInfo("Asia/Shanghai")
        midnight = datetime(2026, 12, 25, 0, 0, tzinfo=tz).timestamp()
        now = midnight - 0.25
        previous, following = service.attachment_cleanup_plan(now)
        assert previous == datetime(2026, 12, 24, 0, 0, tzinfo=tz).timestamp()
        assert following == midnight
        assert seconds_until_midnight(now) == 1.0  # 旧包装保留原有 1 秒下限


@pytest.mark.parametrize(("last_started", "interval", "expected"), [
    (None, 2 * HOUR, True),
    ("base-1", 2 * HOUR + 1, True),
    ("base-1", 2 * HOUR + 2, False),
    ("base+1h", HOUR, False),
], ids=["no-history", "interval-equal", "under-interval", "plan-covered"])
def test_generic_startup_due_uses_declared_plan_and_interval(last_started, interval, expected):
    base = 1_800_000_000.0
    now = base + 2 * HOUR
    if last_started == "base-1":
        last_started = base - 1
    elif last_started == "base+1h":
        last_started = base + HOUR
    task = ScheduledTask("virtual_job", interval, lambda at: (base, base + 5 * HOUR + 17 * 60), lambda: None)
    assert due_at_startup(now, last_started, task) is expected


@pytest.mark.parametrize(("last_local", "expected_runs"), [
    (datetime(2026, 12, 24, 11, 0), 0),
    (datetime(2026, 12, 23, 13, 0), 0),
    (datetime(2026, 12, 23, 12, 0), 1),
    (datetime(2026, 12, 21, 12, 0), 1),
], ids=["same-day", "missed-under-24h", "exact-24h", "missed-multiple-days"])
def test_cleanup_loop_startup_skips_or_catches_up_by_history(tmp_path, monkeypatch, last_local, expected_runs):
    tz = ZoneInfo("Asia/Shanghai")
    fixed_now = datetime(2026, 12, 24, 12, 0, tzinfo=tz).timestamp()
    with local_timezone("Asia/Shanghai"):
        real_due = service.due_at_startup
        monkeypatch.setattr(service, "due_at_startup",
                            lambda _now, last, task: real_due(fixed_now, last, task))

        async def scenario():
            bridge = make_bridge(tmp_path)
            try:
                seed_scheduled(bridge, service.ATTACHMENT_CLEANUP, last_local.replace(tzinfo=tz).timestamp())
                await cleanup_round(bridge, monkeypatch)
                rows = scheduled(bridge)
                assert len(rows) == 1 + expected_runs
                if expected_runs:
                    assert rows[-1]["task_type"] == service.ATTACHMENT_CLEANUP
                    assert rows[-1]["status"] == "completed"
                else:
                    assert rows[0]["status"] == "completed"
            finally:
                bridge.store.close()

        asyncio.run(scenario())


@pytest.mark.parametrize("status", ["completed", "error", "running"])
def test_cleanup_loop_skips_startup_for_any_history_status(tmp_path, monkeypatch, status):
    tz = ZoneInfo("Asia/Shanghai")
    fixed_now = datetime(2026, 12, 24, 12, 0, tzinfo=tz).timestamp()
    with local_timezone("Asia/Shanghai"):
        real_due = service.due_at_startup
        monkeypatch.setattr(service, "due_at_startup",
                            lambda _now, last, task: real_due(fixed_now, last, task))

        async def scenario():
            bridge = make_bridge(tmp_path)
            try:
                seed_scheduled(bridge, service.ATTACHMENT_CLEANUP, fixed_now - HOUR, status=status)
                await cleanup_round(bridge, monkeypatch)
                rows = scheduled(bridge)
                assert len(rows) == 1 and rows[0]["status"] == status
            finally:
                bridge.store.close()

        asyncio.run(scenario())


def test_cleanup_loop_uses_recovered_error_started_at_not_recovery_finished_at(tmp_path, monkeypatch):
    async def scenario():
        bridge = make_bridge(tmp_path)
        try:
            old_started = time.time() - 3 * DAY
            task_id = seed_scheduled(bridge, service.ATTACHMENT_CLEANUP, old_started, status="running")
            bridge.store.register([])
            recovered, = scheduled(bridge)
            assert (recovered["task_id"], recovered["status"]) == (task_id, "error")
            assert recovered["started_at"] == old_started
            assert recovered["finished_at"] is not None and recovered["finished_at"] > old_started
            await cleanup_round(bridge, monkeypatch)
            rows = scheduled(bridge)
            assert len(rows) == 2
            assert rows[0]["status"] == "error"
            assert (rows[1]["task_type"], rows[1]["status"]) == (service.ATTACHMENT_CLEANUP, "completed")
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_cleanup_loop_runs_at_normal_midnight_without_startup_interval(tmp_path, monkeypatch):
    async def scenario():
        bridge = make_bridge(tmp_path)
        try:
            sleeps = []
            parked = asyncio.Event()
            real_bounds = service.local_midnight_bounds

            def night(now):
                sleeps.append(now)
                previous, _ = real_bounds(now)
                if len(sleeps) == 1:
                    return previous, now
                parked.set()
                return previous, now + HOUR

            monkeypatch.setattr(service, "local_midnight_bounds", night)
            loop = asyncio.create_task(bridge.cleanup_loop())
            try:
                await asyncio.wait_for(parked.wait(), 10)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
            rows = scheduled(bridge)
            assert [row["task_type"] for row in rows] == [service.ATTACHMENT_CLEANUP, service.ATTACHMENT_CLEANUP]
            assert [row["status"] for row in rows] == ["completed", "completed"]
            assert len(sleeps) == 2  # 启动后等待下一次午夜；午夜执行后再等下一轮，不回放多天
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_generic_scheduled_loop_uses_task_declaration(tmp_path):
    async def scenario():
        virtual_type = "virtual_poll"
        virtual_interval = 2 * HOUR
        period = 5 * HOUR + 17 * 60  # 非午夜、非 24 小时计划
        anchor = time.time() - 2 * HOUR

        def plans(now):
            previous = anchor + ((now - anchor) // period) * period
            return previous, previous + period

        # 1) 声明类型独立查历史，且按声明的 2 小时间隔（远小于 24 小时）补跑一次。
        bridge = make_bridge(tmp_path / "run")
        try:
            seed_scheduled(bridge, service.ATTACHMENT_CLEANUP, time.time() - HOUR)
            seed_scheduled(bridge, virtual_type, anchor - HOUR, status="error")
            fired = asyncio.Event()

            def work():
                fired.set()

            task = ScheduledTask(virtual_type, virtual_interval, plans, work, lambda: {"kind": "virtual"})
            loop = asyncio.create_task(bridge.scheduled_loop(task))
            try:
                await asyncio.wait_for(fired.wait(), 10)
                await asyncio.sleep(0)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
            rows = scheduled(bridge)
            assert [row["task_type"] for row in rows] == [service.ATTACHMENT_CLEANUP, virtual_type, virtual_type]
            assert rows[1]["status"] == "error"
            assert (rows[2]["status"], json.loads(rows[2]["detail_json"])) == ("completed", {"kind": "virtual"})
        finally:
            bridge.store.close()

        # 2) 计划点已覆盖但已满声明间隔：仍跳过且不写新记录（证明判断看任务声明的计划点）。
        bridge = make_bridge(tmp_path / "skip")
        try:
            seed_scheduled(bridge, virtual_type, anchor + 30 * 60)
            settled = asyncio.Event()
            plan_calls = 0

            def tracked_plans(now):
                nonlocal plan_calls
                plan_calls += 1
                if plan_calls >= 2:
                    settled.set()
                return plans(now)

            task = ScheduledTask(virtual_type, HOUR, tracked_plans, lambda: None)
            loop = asyncio.create_task(bridge.scheduled_loop(task))
            try:
                await asyncio.wait_for(settled.wait(), 10)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
            rows = scheduled(bridge)
            assert len(rows) == 1 and rows[0]["status"] == "completed"
        finally:
            bridge.store.close()

        # 3) 错过计划点但未满声明间隔（3 小时 < 声明的 4 小时）：同样跳过不写记录。
        bridge = make_bridge(tmp_path / "short")
        try:
            seed_scheduled(bridge, virtual_type, anchor - HOUR)
            settled = asyncio.Event()
            plan_calls = 0

            def tracked_plans(now):
                nonlocal plan_calls
                plan_calls += 1
                if plan_calls >= 2:
                    settled.set()
                return plans(now)

            task = ScheduledTask(virtual_type, 4 * HOUR, tracked_plans, lambda: None)
            loop = asyncio.create_task(bridge.scheduled_loop(task))
            try:
                await asyncio.wait_for(settled.wait(), 10)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
            assert len(scheduled(bridge)) == 1
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_run_scheduled_does_not_hide_database_errors_while_recording(tmp_path, monkeypatch):
    async def scenario():
        bridge = make_bridge(tmp_path)
        try:
            def broken(*args):
                raise ValueError("boom")

            def refuse(*args, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(bridge.store, "expired_attachments", broken)
            monkeypatch.setattr(bridge.store, "scheduled_task_finish", refuse)
            # 任务异常是普通异常、记录又写不进状态库：状态库错误照常抛出（因果指向任务异常），不被吞掉。
            with pytest.raises(sqlite3.OperationalError) as caught:
                await bridge.cleanup_loop()
            assert isinstance(caught.value.__cause__, ValueError)
            leftover, = scheduled(bridge)
            assert leftover["status"] == "running"  # 没能写下结果，留给下次启动的恢复处理

            # 任务异常本身是状态库错误、补记也失败：抛出的仍是任务自己的原始错误。
            def corrupt(*args):
                raise sqlite3.DatabaseError("disk I/O error")

            monkeypatch.setattr(bridge.store, "expired_attachments", corrupt)
            monkeypatch.setattr(service, "due_at_startup", lambda *args: True)
            with pytest.raises(sqlite3.DatabaseError, match="^disk I/O error$"):
                await bridge.cleanup_loop()
            assert [row["status"] for row in scheduled(bridge)] == ["running", "running"]
        finally:
            bridge.store.close()

    asyncio.run(scenario())


def test_seconds_until_midnight_follows_local_timezone(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    try:
        noon = datetime(2026, 12, 22, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert seconds_until_midnight(noon.timestamp()) == 12 * HOUR
        just_after = datetime(2026, 12, 22, 0, 0, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert seconds_until_midnight(just_after.timestamp()) == 24 * HOUR - 1
    finally:
        time.tzset()


# ------------------------------------------------------------------ 上下文 ----
TEMPLATE_HOME = Path("/home/context-tester/.wnab")
TEMPLATE = attach_module.command_template(TEMPLATE_HOME)


def test_context_command_template_matches_the_rule_and_carries_no_ticket():
    assert TEMPLATE == f"{sys.executable} -I {TEMPLATE_HOME.as_posix()}/run/attachments/{TASK_PLACEHOLDER}/launch.py"
    assert "ticket" not in TEMPLATE and not A.ID.fullmatch("")  # 模板里没有任何真实任务或附件编号
    task_id = "t-0123456789abcdef"
    assert TEMPLATE.replace(TASK_PLACEHOLDER, task_id) == shell_command(
        launcher_directory(TEMPLATE_HOME, task_id) / LAUNCHER_NAME)
    # home 含空格时整段路径被引用，占位符仍在引号内，替换后与真实命令逐字相同。
    spaced = attach_module.command_template(Path("/home/some one/bridge home"))
    assert spaced == shlex.join([sys.executable, "-I", f"/home/some one/bridge home/run/attachments/{TASK_PLACEHOLDER}/launch.py"])
    assert spaced.replace(TASK_PLACEHOLDER, task_id) == shell_command(
        launcher_directory(Path("/home/some one/bridge home"), task_id) / LAUNCHER_NAME)
    assert attach_module.command_template(Path('/home/we"ird')) is None
    assert attach_module.command_template(Path("/home/a*b")) is None


def test_context_section_is_stable_and_unavailable_is_explicit():
    section = "\n".join(attachment_section(TEMPLATE))
    assert section.count("## 附件") == 1 and section.endswith("```")
    assert f"```\n{TEMPLATE}\n```" in section and "本轮 [Bridge] 的 attach 命令" not in section
    other = "\n".join(attachment_section(attach_module.command_template(Path("/home/other"))))
    assert other == section.replace(
        TEMPLATE_HOME.as_posix(), "/home/other")  # 只随解释器和 home 变化，不随会话或轮次变化
    unavailable = "\n".join(attachment_section(None))
    assert ATTACHMENT_UNAVAILABLE in unavailable and "```" not in unavailable and TEMPLATE not in unavailable
    assert unavailable.count("## 附件") == 1 and "只能登记本任务 artifacts 内的普通文件" in unavailable


def test_context_command_template_is_stable_across_turns_of_one_session(tmp_path):
    """同一会话连续两轮：规则各是本轮的逐字命令，上下文命令模板不变，版本不换。"""
    turns = []
    hooks = {}
    opencode = HookOpenCode(hooks)
    bridge = make_bridge(tmp_path, opencode)
    account = make_account()

    async def scenario():
        await bridge.attach.start()
        template = bridge.attach.command_template()
        for _ in range(2):
            seen = {}

            async def before_submit(seen=seen):
                seen["permissions"] = list(opencode.permissions)
                seen["text"] = opencode.text

            async def after_submit(seen=seen):
                return None

            hooks["before_submit"], hooks["after_submit"] = before_submit, after_submit
            task, artifacts = await queued_task(bridge, account)
            await run(bridge, task)
            assert bridge.store.state(task["id"]) == "succeeded"
            rule = [rule for rule in seen["permissions"] if rule["effect"] == "allow" and rule["action"] == "shell"]
            assert rule == [{"action": "shell", "resource": template.replace(TASK_PLACEHOLDER, task["id"]), "effect": "allow"}]
            assert "attach:" not in seen["text"] and template not in seen["text"]
            context_file = artifacts.parents[2] / scope.CONTEXT_FILE
            turns.append((task["id"], context_file.read_bytes()))
        assert turns[0][1] == turns[1][1]  # 第二轮沿用同一版本，上下文没有重写
        version, body = scope.parse(turns[1][1])
        assert f"```\n{template}\n```" in body
        await bridge.attach.stop()
        bridge.store.close()

    asyncio.run(scenario())


def test_unsafe_command_path_disables_registration_but_not_the_task(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(sys, "executable", '/opt/we"ird/python')

        async def noop():
            return None

        opencode = HookOpenCode({"before_submit": noop, "after_submit": noop})
        bridge = make_bridge(tmp_path, opencode)
        account = make_account()
        try:
            await bridge.attach.start()
            assert bridge.attach.command_template() is None
            task, artifacts = await queued_task(bridge, account)
            await run(bridge, task)
            assert bridge.store.state(task["id"]) == "succeeded"
            assert not [rule for rule in opencode.permissions if rule["action"] == "shell" and rule["effect"] == "allow"]
            context = (artifacts.parents[2] / scope.CONTEXT_FILE).read_text()
            assert ATTACHMENT_UNAVAILABLE in context and "```" not in context
            assert not (bridge.config.home / "run" / "attachments" / task["id"]).exists()
            assert bridge.attach.issue(task["id"], bridge.attach_manifest(task["id"])) is None
        finally:
            await bridge.attach.stop()
            bridge.store.close()

    asyncio.run(scenario())
