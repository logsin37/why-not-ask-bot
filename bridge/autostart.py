import os
import plistlib
import subprocess
import sys
from pathlib import Path


NAME = "wnab"
DISPLAY_NAME = "Why Not Ask Bot"
# A login entry written before the rename still starts the same command: it counts as present and is
# retired together with the current one, so enabling never leaves two entries.
LEGACY_NAME = "yqcloud-bot-bridge"


def _windows_entry(name: str, command: list[str] | None, enabled: bool | None) -> bool:
    """Read, write or remove one Run value; ``command`` is only read when ``enabled`` is True."""
    import winreg

    subkey = r"Software\Microsoft\Windows\CurrentVersion\Run"
    try:
        key = (winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) if enabled
               else winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0,
                                   winreg.KEY_QUERY_VALUE if enabled is None else winreg.KEY_SET_VALUE))
        with key:
            if enabled is None:
                winreg.QueryValueEx(key, name)
            elif enabled:
                value = subprocess.list2cmdline(command)
                if len(value.encode("utf-16-le")) > 520:
                    raise ValueError("解压路径太长，Windows 无法注册登录启动项。")
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            else:
                winreg.DeleteValue(key, name)
    except FileNotFoundError:
        return False
    return enabled is not False


def configure_login(command: list[str], enabled: bool | None = None) -> bool:
    """Manage a login entry for this user; None only checks whether one exists."""
    if os.name == "nt":
        if enabled is not None:
            _windows_entry(LEGACY_NAME, None, False)
        return _windows_entry(NAME, command, enabled) or (
            enabled is None and _windows_entry(LEGACY_NAME, None, None))

    if sys.platform == "darwin":
        entries = Path.home() / "Library" / "LaunchAgents"
        path, legacy = entries / f"{NAME}.plist", entries / f"{LEGACY_NAME}.plist"
        data = plistlib.dumps({"Label": NAME, "ProgramArguments": command, "RunAtLoad": True})
    else:
        config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        entries = config_dir / "autostart"
        path, legacy = entries / f"{NAME}.desktop", entries / f"{LEGACY_NAME}.desktop"
        # Desktop Entry Exec uses double quotes, with a second escaping pass for the value.
        arguments = []
        for arg in command:
            escaped = "".join("\\" + char if char in '\\"`$' else char for char in arg)
            arguments.append('"' + escaped.replace("%", "%%") + '"')
        exec_line = " ".join(arguments).replace("\\", "\\\\")
        data = f"[Desktop Entry]\nType=Application\nName={DISPLAY_NAME}\nExec={exec_line}\nTerminal=false\n".encode()
    if enabled is True:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    elif enabled is False:
        path.unlink(missing_ok=True)
    if enabled is None:
        return path.exists() or legacy.exists()
    legacy.unlink(missing_ok=True)
    return path.exists()
