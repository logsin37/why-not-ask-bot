"""Bot → 附件的管理端只读接口：鉴权与路由、列表投影、受控副本的预览与下载、安全响应头。

受控副本直接写入应用的 state/attachments/<id>，登记行使用 bridge.store 的真实 attachments 表。
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from urllib.parse import unquote

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bridge import admin
from bridge import attachments as staged
from bridge.admin_attachments import ATTACHMENT_FIELDS
from bridge.admin_records import Records
from bridge.config import AdminConfig
from bridge.main import state_directory
from bridge.store import Store


TOKEN = {"Authorization": "Bearer fixture-token"}
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 24
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
MARKDOWN = "# 标题\n\n**正文**".encode()
SVG = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
HTML = b"<!doctype html><script>alert('x')</script><b>report</b>"
NOW = 1_800_000_000.0


def add_account(store, account_id, channel="wecom"):
    store.db.execute("INSERT INTO accounts(id,channel,bot_id) VALUES (?,?,?)", (account_id, channel, f"bot-{account_id}"))


def add_chat(store, account_id, chat_type, chat_id, session_id):
    store.db.execute("INSERT INTO chats VALUES (?,?,?,?,?,?)",
                     (account_id, chat_type, chat_id, f"key-{session_id}", session_id, "OWNER_SECRET"))


def add_task(store, seq, task_id, *, account_id, chat_type, chat_id, session_id, received):
    store.db.execute("""
        INSERT INTO inbox(seq,account_id,message_id,chat_type,chat_id,payload,received) VALUES (?,?,?,?,?,?,?)
    """, (seq, account_id, f"msg-{seq}", chat_type, chat_id, '{"text":"INBOX_SECRET"}', received))
    store.db.execute("""
        INSERT INTO tasks(seq,id,account_id,chat_type,chat_id,sender_id,decision,model,prompt_id,session_id,
                          request_text,target_scope,write_paths,state,submitted)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'succeeded',1)
    """, (seq, task_id, account_id, chat_type, chat_id, "SENDER_SECRET", "{}", "model-a", f"prompt-{seq}",
          session_id, "REQUEST_SECRET", "{}", "[]"))


def add_attachment(store, *, attachment_id, task_id, name, path, mime, status, size, media="file",
                   detail=None, registered_at=NOW):
    store.db.execute("""
        INSERT INTO attachments(id,task_id,name,path,registered_at,mime,status,detail,media,size,sha256,
                                origin,origin_dev,origin_ino,origin_mtime_ns,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (attachment_id, task_id, name, path, registered_at, mime, status, detail, media, size, "SHA_SECRET",
          "ORIGIN_SECRET", 1, 2, 3, registered_at))


def stage(home, attachment_id, content) -> int:
    path = staged.staging_root(home) / attachment_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return len(content)


def update(home, statement, args=()):
    """模拟后台更新登记行：管理端每次查询都新开只读连接，改动立即可见。"""
    with closing(sqlite3.connect(state_directory(home) / "bridge.sqlite")) as db:
        db.execute(statement, args)
        db.commit()


@pytest.fixture
def seeded(tmp_path):
    home = tmp_path.resolve()
    manager = admin.Manager(home)
    manager.path.write_text(json.dumps({"accounts": [{
        "id": "wecom-a", "bot_id": "fixture-bot", "secret": "fixture-secret", "enabled": True,
        "access": {"roles": {"chat": {"resources": []}}, "default_role": "chat"},
        "group_names": {"group-1": "项目群"},
    }]}), encoding="utf-8")
    with closing(Store(state_directory(home) / "bridge.sqlite")) as store, store.db:
        add_account(store, "wecom-a")
        add_chat(store, "wecom-a", "single", "user-1", "ses-single")
        add_chat(store, "wecom-a", "group", "group-1", "ses-group")
        store.db.execute("INSERT INTO im_users VALUES (?,?,?,?,?,?,?,?)",
                         ("wecom-a", "user-1", "张三", None, "[]", None, 1, 1))
        add_task(store, 1, "t-single", account_id="wecom-a", chat_type="single", chat_id="user-1",
                 session_id="ses-single", received=NOW)
        add_task(store, 2, "t-group", account_id="wecom-a", chat_type="group", chat_id="group-1",
                 session_id="ses-group", received=NOW)
        rows = [
            ("a-0000000000000001", "t-single", "图表.png", "out/图表.png", "image/png", "sent", PNG, "image", None),
            ("a-0000000000000002", "t-group", "说明.md", "out/说明.md", "text/markdown", "failed", MARKDOWN, "file", "上传超时"),
            ("a-0000000000000003", "t-single", "页面.html", "out/页面.html", "text/html", "sending", HTML, "file", None),
            ("a-0000000000000004", "t-group", "vector.svg", "out/vector.svg", "image/svg+xml", "unconfirmed", SVG, "file", "未取得送达确认"),
            ("a-0000000000000005", "t-single", "clip.mp4", "out/clip.mp4", "video/mp4", "cancelled", MP4, "file", None),
            ("a-0000000000000006", "t-group", "archive.zip", "out/archive.zip", "application/zip", "pending",
             b"PK\x03\x04" + b"\x00" * 12, "file", None),
        ]
        for offset, (attachment_id, task_id, name, path, mime, status, content, media, detail) in enumerate(rows):
            size = stage(home, attachment_id, content)
            add_attachment(store, attachment_id=attachment_id, task_id=task_id, name=name, path=path, mime=mime,
                           status=status, size=size, media=media, detail=detail, registered_at=NOW + len(rows) - offset)
    return home, manager


def client(home, manager):
    return TestClient(TestServer(admin.application(manager, "fixture-token", AdminConfig())))


def test_attachment_routes_require_auth_and_report_invalid_input(tmp_path):
    manager = admin.Manager(tmp_path.resolve())

    async def scenario():
        async with client(tmp_path, manager) as browser:
            routes = ("/api/attachments", "/api/attachments/a-0000000000000001/preview",
                      "/api/attachments/a-0000000000000001/download")
            for route in routes:
                assert (await browser.get(route)).status == 401
                assert (await browser.get(route, headers={**TOKEN, "Host": "example.test"})).status == 403
            # 没有状态库（或尚未迁移）时列表为空，文件端点找不到记录。
            page = await (await browser.get("/api/attachments", headers=TOKEN)).json()
            assert page == {"items": [], "total": 0, "page": 1, "page_size": 20}
            for route in routes[1:]:
                assert (await browser.get(route, headers=TOKEN)).status == 404
            for query in ("page=0", "page=-1", "page=1.5", "page_size=101", "status=bogus", "chat_type=bogus",
                          "status=" + "x" * 513):
                response = await browser.get("/api/attachments?" + query, headers=TOKEN)
                assert response.status == 400 and (await response.json())["error"]
            for bad_id in ("abc", "a-XYZ", "..%2F..%2Fetc", "a-0000000000000001%2Fpreview"):
                response = await browser.get(f"/api/attachments/{bad_id}/download", headers=TOKEN)
                assert response.status == 404
            assert (await browser.post("/api/attachments", json={}, headers=TOKEN)).status == 405
            assert (await browser.delete("/api/attachments/a-0000000000000001/download", headers=TOKEN)).status == 405

    asyncio.run(scenario())


def test_attachment_list_projects_three_states_kinds_and_session_names(seeded):
    home, manager = seeded

    async def scenario():
        async with client(home, manager) as browser:
            page = await (await browser.get("/api/attachments", headers=TOKEN)).json()
            assert page["total"] == 6 and page["page"] == 1 and page["page_size"] == 20
            items = {item["id"]: item for item in page["items"]}
            assert list(page["items"][0].keys()) and set(page["items"][0]) == set(ATTACHMENT_FIELDS)
            assert {(item["name"], item["status"], item["preview_kind"]) for item in page["items"]} == {
                ("图表.png", "sent", "image"), ("说明.md", "error", "markdown"), ("页面.html", "pending", "text"),
                ("vector.svg", "error", "text"), ("clip.mp4", "pending", "video"), ("archive.zip", "pending", "unsupported"),
            }
            first = items["a-0000000000000001"]
            assert first["task_id"] == "t-single" and first["path"] == "out/图表.png" and first["mime"] == "image/png"
            assert first["registered_at"] == NOW + 6 and first["size"] == len(PNG) and first["detail"] is None
            assert (first["session_id"], first["chat_key"], first["channel"]) == ("ses-single", "key-ses-single", "wecom")
            assert (first["account_id"], first["chat_type"], first["chat_id"], first["chat_name"]) == (
                "wecom-a", "single", "user-1", "张三")
            group = items["a-0000000000000004"]
            assert (group["chat_type"], group["chat_id"], group["chat_name"]) == ("group", "group-1", "项目群")
            assert items["a-0000000000000002"]["detail"] == "上传超时"
            dumped = json.dumps(page, ensure_ascii=False)
            for secret in ("ORIGIN_SECRET", "SHA_SECRET", "OWNER_SECRET", "SENDER_SECRET", "INBOX_SECRET",
                           "REQUEST_SECRET", "fixture-secret", "sending", "unconfirmed"):
                assert secret not in dumped

            errors = await (await browser.get("/api/attachments?status=error", headers=TOKEN)).json()
            assert [item["id"] for item in errors["items"]] == ["a-0000000000000002", "a-0000000000000004"]
            assert (await (await browser.get("/api/attachments?status=sent", headers=TOKEN)).json())["total"] == 1
            pending = await (await browser.get("/api/attachments?status=pending", headers=TOKEN)).json()
            assert pending["total"] == 3
            groups = await (await browser.get("/api/attachments?chat_type=group&channel=wecom", headers=TOKEN)).json()
            assert [item["id"] for item in groups["items"]] == ["a-0000000000000002", "a-0000000000000004",
                                                                "a-0000000000000006"]
            assert (await (await browser.get("/api/attachments?account_id=wecom-b", headers=TOKEN)).json())["total"] == 0
            second = await (await browser.get("/api/attachments?page=2&page_size=5", headers=TOKEN)).json()
            assert second["total"] == 6 and [item["id"] for item in second["items"]] == ["a-0000000000000006"]

    asyncio.run(scenario())


def test_attachment_preview_returns_source_as_text_and_checks_media_content(seeded):
    home, manager = seeded
    base = "/api/attachments/"

    async def scenario():
        async with client(home, manager) as browser:
            for attachment_id, source in (("a-0000000000000003", HTML), ("a-0000000000000004", SVG), ("a-0000000000000002", MARKDOWN)):
                response = await browser.get(base + attachment_id + "/preview", headers=TOKEN)
                assert response.status == 200
                assert response.headers["Content-Type"].startswith("text/plain")
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["Content-Security-Policy"] == "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'"
                assert await response.read() == source

            image = await browser.get(base + "a-0000000000000001/preview", headers=TOKEN)
            assert image.status == 200 and image.headers["Content-Type"] == "image/png"
            assert image.headers["Content-Disposition"] == "inline"
            assert image.headers["Cache-Control"] == "no-store" and image.headers["Referrer-Policy"] == "no-referrer"
            assert await image.read() == PNG
            video = await browser.get(base + "a-0000000000000005/preview", headers=TOKEN)
            assert video.headers["Content-Type"] == "video/mp4" and (await video.read())[:4] == b"\x00\x00\x00\x18"
            # 登记为图片、内容却是 HTML：只按 octet-stream 返回，绝不作为图片或 HTML 解析。
            stage(home, "a-0000000000000001", HTML)
            update(home, "UPDATE attachments SET size=? WHERE id='a-0000000000000001'", (len(HTML),))
            disguised = await browser.get(base + "a-0000000000000001/preview", headers=TOKEN)
            assert disguised.status == 200 and disguised.headers["Content-Type"] == "application/octet-stream"

            unsupported = await browser.get(base + "a-0000000000000006/preview", headers=TOKEN)
            assert unsupported.status == 415
            assert (await unsupported.json())["error"] == "这种类型的附件不支持在线预览，请下载查看。"

    asyncio.run(scenario())


def test_attachment_download_streams_octet_stream_with_original_name(seeded):
    home, manager = seeded
    large = bytes(range(256)) * (3 * 1024 * 1024 // 256)
    stage(home, "a-0000000000000005", large)
    update(home, "UPDATE attachments SET size=? WHERE id='a-0000000000000005'", (len(large),))
    route = "/api/attachments/a-0000000000000005/download"

    async def scenario():
        async with client(home, manager) as browser:
            response = await browser.get(route, headers=TOKEN)
            assert response.status == 200 and await response.read() == large
            assert response.headers["Content-Type"] == "application/octet-stream"
            assert response.headers["Content-Disposition"] == "attachment; filename=\"clip.mp4\"; filename*=UTF-8''clip.mp4"
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["Cache-Control"] == "no-store" and response.headers["Referrer-Policy"] == "no-referrer"
            assert response.headers["Content-Security-Policy"].startswith("default-src 'none'")
            assert "script-src" not in response.headers["Content-Security-Policy"]

            update(home, "UPDATE attachments SET name=? WHERE id='a-0000000000000005'",
                   ("dir/季度 报告（终版）\r\nX-Injected: 1.txt",))
            renamed = await browser.get(route, headers=TOKEN)
            disposition = renamed.headers["Content-Disposition"]
            assert "\r" not in disposition and "\n" not in disposition
            # ASCII 回退名去掉了目录、控制字符和非 ASCII 字符；UTF-8 文件名保留原名（去掉控制字符与路径）。
            fallback = disposition.split('filename="')[1].split('"')[0]
            assert fallback == "_________X-Injected:_1.txt"
            assert unquote(disposition.split("filename*=UTF-8''")[1]) == "季度 报告（终版）X-Injected: 1.txt"
            assert await renamed.read() == large

    asyncio.run(scenario())


def test_attachment_get_and_head_agree_on_headers_and_bytes(seeded):
    home, manager = seeded
    base = "/api/attachments/"
    security = ("Cache-Control", "Referrer-Policy", "X-Content-Type-Options", "Content-Security-Policy")

    async def scenario():
        async with client(home, manager) as browser:
            for attachment_id, kind, content_type, body in (
                ("a-0000000000000001", "preview", "image/png", PNG),
                ("a-0000000000000005", "download", "application/octet-stream", MP4),
                ("a-0000000000000003", "preview", "text/plain; charset=utf-8", HTML),
            ):
                route = base + attachment_id + "/" + kind
                first = await browser.get(route, headers=TOKEN)
                second = await browser.get(route, headers=TOKEN)
                assert first.status == second.status == 200
                assert await first.read() == await second.read() == body
                head = await browser.head(route, headers=TOKEN)
                assert head.status == 200 and await head.read() == b""
                for name in (*security, "Content-Type", "Content-Length"):
                    assert head.headers[name] == first.headers[name], name
                if "Content-Disposition" in first.headers:
                    assert head.headers["Content-Disposition"] == first.headers["Content-Disposition"]
                assert first.headers["Content-Length"] == str(len(body))
                for response in (first, head):
                    assert response.headers["Cache-Control"] == "no-store"
                    assert response.headers["X-Content-Type-Options"] == "nosniff"
                    assert response.headers["Referrer-Policy"] == "no-referrer"
                assert head.headers["Content-Type"] == content_type

    asyncio.run(scenario())


def test_attachment_file_endpoints_report_cleaned_or_mismatched_copies(seeded):
    home, manager = seeded
    base = "/api/attachments/"

    async def scenario():
        async with client(home, manager) as browser:
            staged.staged_path(home, "a-0000000000000002").unlink()
            for kind in ("preview", "download"):
                response = await browser.get(base + "a-0000000000000002/" + kind, headers=TOKEN)
                assert response.status == 410
                assert (await response.json()) == {"error": "附件不可用：受控副本已被清理。"}

            stage(home, "a-0000000000000003", HTML + b"extra")
            response = await browser.get(base + "a-0000000000000003/download", headers=TOKEN)
            assert response.status == 410
            assert (await response.json())["error"] == "附件不可用：受控副本大小与登记不一致。"

            outside = home / "outside.png"
            outside.write_bytes(PNG)
            target = staged.staged_path(home, "a-0000000000000001")
            target.unlink()
            target.symlink_to(outside)
            response = await browser.get(base + "a-0000000000000001/preview", headers=TOKEN)
            assert response.status == 410
            assert "符号链接" in (await response.json())["error"]

            # 登记行被清理后：明确的 404，而不是 500。
            update(home, "DELETE FROM attachments WHERE id='a-0000000000000006'")
            for kind in ("preview", "download"):
                response = await browser.get(base + "a-0000000000000006/" + kind, headers=TOKEN)
                assert response.status == 404 and (await response.json())["error"] == "未找到这条记录。"
            assert (await (await browser.get("/api/attachments", headers=TOKEN)).json())["total"] == 5

    asyncio.run(scenario())


def test_old_database_without_attachment_table_lists_nothing(tmp_path):
    home = tmp_path.resolve()
    path = state_directory(home) / "bridge.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("CREATE TABLE accounts (id TEXT PRIMARY KEY, channel TEXT, bot_id TEXT);"
                         "CREATE TABLE chats (account_id TEXT, chat_type TEXT, chat_id TEXT, chat_key TEXT,"
                         " session_id TEXT, owner TEXT);")
    records = Records(path)
    assert records.attachments(1, 20) == {"items": [], "total": 0, "page": 1, "page_size": 20}
    assert records.attachment("a-0000000000000001") is None
    with closing(sqlite3.connect(path)) as db:
        db.executescript("CREATE TABLE attachments (id TEXT PRIMARY KEY);")
    assert records.attachments(1, 20)["total"] == 0


def test_admin_page_serves_attachments_route_and_allows_blob_media_only(tmp_path):
    manager = admin.Manager(tmp_path.resolve())

    async def scenario():
        async with client(tmp_path, manager) as browser:
            page = await browser.get("/attachments", headers=TOKEN)
            assert page.status == (await browser.get("/", headers=TOKEN)).status
            csp = page.headers["Content-Security-Policy"]
            assert "default-src 'self'" in csp
            assert "img-src 'self' blob:; media-src 'self' blob:;" in csp
            assert "script-src 'unsafe-inline'" not in csp and "frame-src" not in csp and "object-src" not in csp
            assert page.headers["X-Content-Type-Options"] == "nosniff"

    asyncio.run(scenario())
