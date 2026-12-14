import os
import plistlib
import subprocess
import sys
from pathlib import Path


NAME = "why-not-ask-bot"


def configure_login(command: list[str], enabled: bool | None = None) -> bool:
    """Manage a login entry for this user; None only checks whether one exists."""
    if os.name == "nt":
        import winreg

        subkey = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            key = (winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) if enabled else
                   winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0,
                                  winreg.KEY_QUERY_VALUE if enabled is None else winreg.KEY_SET_VALUE))
            with key:
                if enabled is None:
                    winreg.QueryValueEx(key, NAME)
                elif enabled:
                    value = subprocess.list2cmdline(command)
                    if len(value.encode("utf-16-le")) > 520:
                        raise ValueError("解压路径太长，Windows 无法注册登录启动项。")
                    winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, value)
                else:
                    winreg.DeleteValue(key, NAME)
        except FileNotFoundError:
            return False
        return enabled is not False

    if sys.platform == "darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{NAME}.plist"
        data = plistlib.dumps({"Label": NAME, "ProgramArguments": command, "RunAtLoad": True})
    else:
        config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = config_dir / "autostart" / f"{NAME}.desktop"
        # Desktop Entry Exec uses double quotes, with a second escaping pass for the value.
        arguments = []
        for arg in command:
            escaped = "".join("\\" + char if char in '\\"`$' else char for char in arg)
            arguments.append('"' + escaped.replace("%", "%%") + '"')
        exec_line = " ".join(arguments).replace("\\", "\\\\")
        data = f"[Desktop Entry]\nType=Application\nName=Why Not Ask Bot\nExec={exec_line}\nTerminal=false\n".encode()
    if enabled is True:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    elif enabled is False:
        path.unlink(missing_ok=True)
    return path.exists()
