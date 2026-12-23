"""Bootstrap using the workstation's Python, then start or open the Why Not Ask Bot (wnab) local manager."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
import venv
import webbrowser
from pathlib import Path
from urllib.error import HTTPError

from bridge.admin_auth import BASIC_CHALLENGE
from bridge.platform_paths import HOME_ENV, LEGACY_HOME_ENV, directory_lock, private_directory, resolve_home


ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
REQUIREMENTS = ROOT / "requirements.lock"


def prepare():
    marker = ENV / ".bridge-dependencies"
    fingerprint = hashlib.sha256(REQUIREMENTS.read_bytes() + repr(sys.version_info[:2]).encode()).hexdigest()
    ENV.mkdir(exist_ok=True)
    with directory_lock(ENV, ".bootstrap.lock"):
        if PYTHON.exists() and marker.exists() and marker.read_text(encoding="ascii") == fingerprint:
            return
        venv.EnvBuilder(with_pip=True).create(ENV)
        args = [str(PYTHON), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(REQUIREMENTS)]
        subprocess.run(args, check=True, cwd=ROOT)
        subprocess.run([str(PYTHON), "-m", "pip", "check"], check=True, cwd=ROOT)
        marker.write_text(fingerprint, encoding="ascii")


def manager_url(home):
    try:
        info = json.loads((home / "run" / "admin.json").read_text(encoding="utf-8"))
        port, token = info["port"], info.get("token")
        basic = info.get("auth") == "basic"
        if type(port) is not int or not 1 <= port <= 65535 or (not basic and not isinstance(token, str)):
            return None
        url = f"http://127.0.0.1:{port}"
        headers = {} if basic else {"Authorization": f"Bearer {token}"}
        request = urllib.request.Request(f"{url}/api/status", headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=0.5) as response:
                if not basic and response.status == 200 and "running" in json.load(response):
                    return f"{url}/#{token}"
        except HTTPError as error:
            error.close()
            if basic and error.code == 401 and error.headers.get("WWW-Authenticate") == BASIC_CHALLENGE:
                return f"{url}/"
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return None


def open_manager(url, browser):
    if browser and webbrowser.open(url):
        print("已打开何不问智械 Why Not Ask Bot 本机管理页。")
    else:
        print(f"本机管理链接（仅自己使用）：{url}")


def launch(home, browser):
    url = manager_url(home)
    if url:
        open_manager(url, browser)
        return
    prepare()
    # This runs only after the dependency bootstrap; Windows ACL support is now available.
    if sys.prefix != str(ENV):
        subprocess.run([str(PYTHON), str(ROOT / "start.py"), "--launch", "--home", str(home),
                        *([] if browser else ["--no-browser"])],
                       check=True, cwd=ROOT)
        return
    launch_background(home, browser)


def launch_background(home, browser):
    home = private_directory(home)
    options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    log_path = private_directory(home / "logs") / "launcher.log"
    with log_path.open("ab") as log:
        process = subprocess.Popen([str(PYTHON), str(ROOT / "start.py"), "--serve", "--home", str(home)], cwd=ROOT,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        url = manager_url(home)
        if url:
            open_manager(url, browser)
            return
        if process.poll() not in (None, 0):
            break
        time.sleep(0.15)
    raise RuntimeError(f"后台未能启动，日志：{log_path}")


def main():
    parser = argparse.ArgumentParser(description="启动何不问智械 Why Not Ask Bot 并打开本机管理页")
    parser.add_argument("--home",
                        help=f"应用目录，优先于 {HOME_ENV}（旧变量 {LEGACY_HOME_ENV} 仍可识别），默认 ~/.wnab")
    parser.add_argument("--no-browser", action="store_true", help="只输出本机管理链接")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", action="store_true", help="在前台运行本地管理服务，适用于进程管理器")
    mode.add_argument("--launch", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--prepare", action="store_true", help="只创建虚拟环境并安装锁定依赖")
    parser.add_argument("--start-bridge", action="store_true", help="随 --serve 启动桥接任务，退出由进程管理器控制")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.exit(2, "何不问智械 Why Not Ask Bot 需要 Python 3.11 或更新版本。\n")
    if args.start_bridge and not args.serve:
        parser.error("--start-bridge 必须和 --serve 一起使用")
    os.umask(0o077)
    try:
        home = resolve_home(args.home)
        if args.prepare:
            prepare()
        elif args.serve:
            from bridge.admin import main as serve

            serve(home, start_bridge=args.start_bridge)
        elif args.launch:
            launch_background(home, not args.no_browser)
        else:
            launch(home, not args.no_browser)
    except BlockingIOError:
        if not args.serve:
            parser.exit(2, "已有启动进程，请稍后再运行一次打开管理页。\n")
    except subprocess.CalledProcessError as error:
        return error.returncode or 2
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(2, f"启动失败：{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
