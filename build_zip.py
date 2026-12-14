"""Build the workstation source release without copying any local runtime files."""

import argparse
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent


def build(output: Path) -> Path:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata["project"]
    name = f"{project['name']}-v{project['version']}"
    files = [ROOT / name for name in ("start.py", "requirements.lock", "README.md", "pyproject.toml",
                                         "config/accounts.example.yaml", "deploy/why-not-ask-bot.service",
                                         "bridge/web/index.html", "bridge/web/app.js", "bridge/web/style.css")]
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
    try:
        print(build(parser.parse_args().output_dir))
    except (OSError, ValueError) as error:
        parser.exit(2, f"构建失败：{error}\n")
