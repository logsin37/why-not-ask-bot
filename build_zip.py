"""Build the workstation source release without copying any local runtime files."""

import argparse
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent


def build(output: Path) -> Path:
    assets = ROOT / "bridge" / "web" / "dist"
    bundles = sorted(path for path in (assets / "assets").glob("*")
                     if path.is_file() and path.suffix in {".js", ".css", ".webp"})
    logos = sorted(path for path in assets.glob("logo-*.png") if path.is_file())
    notices = assets / "THIRD_PARTY_LICENSES.md"
    if not (assets / "index.html").is_file() or not notices.is_file() or not any(path.suffix == ".js" for path in bundles):
        raise ValueError("缺少前端构建产物，请先运行 npm --prefix webui ci 和 npm --prefix webui run build。")
    # The page names its icons by URL: a release without them would answer 404 where the browser looks.
    page = (assets / "index.html").read_text(encoding="utf-8")
    missing = sorted(set(re.findall(r'(?:src|href)="(/logo-[0-9]+\.png)"', page)) - {f"/{path.name}" for path in logos})
    if missing:
        raise ValueError(f"缺少页面引用的 logo：{' '.join(missing)}。请准备 webui/public/logo-<尺寸>.png 并重新构建前端。")
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata["project"]
    name = f"{project['name']}-v{project['version']}"
    files = [ROOT / name for name in ("start.py", "requirements.lock", "README.md", "AGENTS.md", "AI_INSTALL.md",
                                         "LICENSE", "pyproject.toml", "config/settings.example.yaml", "deploy/wnab.service",
                                         "webui/package.json", "webui/package-lock.json", "webui/tsconfig.json",
                                         "webui/vite.config.ts", "webui/index.html", "build_zip.py")]
    # Keep the login illustration with the frontend sources so a release ZIP can also be rebuilt.
    files.extend(sorted(path for path in (ROOT / "webui" / "src").rglob("*")
                        if path.suffix in {".ts", ".tsx", ".css", ".webp"} and path.is_file()))
    # The logo sources travel with the frontend, so a rebuild from the ZIP keeps them.
    files.extend(sorted((ROOT / "webui" / "public").glob("logo-*.png")))
    files.extend([assets / "index.html", notices, *bundles, *logos])
    files.extend(sorted((ROOT / "bridge").glob("*.py")))
    if any(not path.is_file() or path.resolve() != path for path in files):
        raise ValueError("发布清单包含缺失的文件或符号链接。")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"{name}.zip"
    with ZipFile(archive, "x", compression=ZIP_DEFLATED) as release:
        for path in files:
            release.write(path, f"{name}/{path.relative_to(ROOT).as_posix()}")
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="构建脱离 Git 和开发环境运行的源码 ZIP")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--build-web", action="store_true", help="先通过 npm ci 和 npm run build 构建前端")
    try:
        args = parser.parse_args()
        if args.build_web:
            npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
            if npm is None:
                raise ValueError("构建前端需要 Node.js 和 npm。发布 ZIP 已内含产物，运行不需要 Node.js。")
            subprocess.run([npm, "ci", "--no-fund"], cwd=ROOT / "webui", check=True)
            subprocess.run([npm, "run", "build"], cwd=ROOT / "webui", check=True)
        print(build(args.output_dir))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(2, f"构建失败：{error}\n")
