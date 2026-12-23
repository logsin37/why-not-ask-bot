import errno
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


DEFAULT_HOME = Path.home().resolve() / ".wnab"
HOME_ENV = "WNAB_HOME"
# Renamed releases still honour the former variable and keep the former home's private directories closed.
LEGACY_HOME_ENV = "YQCLOUD_BOT_BRIDGE_HOME"
LEGACY_HOME = Path.home().resolve() / ".yqcloud-bot-bridge"
SYSTEM_TEMP = Path(tempfile.gettempdir() if os.name == "nt" else "/tmp").resolve()


def resolve_home(value: str | None = None) -> Path:
    """``--home`` wins, then WNAB_HOME, then the former YQCLOUD_BOT_BRIDGE_HOME, then ~/.wnab."""
    path = Path(value or os.environ.get(HOME_ENV) or os.environ.get(LEGACY_HOME_ENV) or DEFAULT_HOME).expanduser()
    if not path.is_absolute() or path.resolve() != path or Path.home().resolve().is_relative_to(path):
        raise ValueError("应用 home 必须是专用的绝对目录，不能使用符号链接或整个用户目录。")
    return path


def private_directory(path: Path) -> Path:
    if path.resolve() != path:
        raise ValueError(f"私有目录不得经过符号链接：{path}")
    if os.name == "nt":
        _windows_private_directory(path)
    else:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"私有目录必须由当前用户所有且不可被其他用户访问：{path}")
    return path


def _windows_private_directory(path: Path):
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security as security

    try:
        with security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY) as token:
            user, _ = security.GetTokenInformation(token, security.TokenUser)
        trusted = [user, security.CreateWellKnownSid(security.WinLocalSystemSid, None),
                   security.CreateWellKnownSid(security.WinBuiltinAdministratorsSid, None)]
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            owner = security.ConvertSidToStringSid(user)
            # Protected DACL, inherited by the config, SQLite and logs created inside.
            attributes = pywintypes.SECURITY_ATTRIBUTES()
            attributes.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                f"O:{owner}D:P(A;OICI;FA;;;{owner})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", 1)
            try:
                win32file.CreateDirectory(str(path), attributes)
            except pywintypes.error as error:
                if error.winerror != 183:  # ERROR_ALREADY_EXISTS; validate the racing creator below.
                    raise
        descriptor = security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT,
                                                   security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
        acl = descriptor.GetSecurityDescriptorDacl()
        if not path.is_dir() or descriptor.GetSecurityDescriptorOwner() != user or acl is None:
            raise ValueError(f"私有目录必须由当前用户所有并设置 Windows ACL：{path}")
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            kind = ace[0][0]
            sid = ace[-1]
            if kind != security.ACCESS_DENIED_ACE_TYPE and sid not in trusted:
                raise ValueError(f"私有目录允许其他 Windows 用户访问：{path}")
    except pywintypes.error as error:
        raise OSError(f"无法验证 Windows 私有目录权限：{path}（{error.winerror}）") from error


@contextmanager
def directory_lock(directory: Path, name: str = "bridge.lock"):
    path = directory / name
    if path.resolve() != path:
        raise ValueError(f"锁文件不得使用符号链接：{path}")
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                if error.errno != errno.EACCES:
                    raise
                raise BlockingIOError("已有进程使用该状态目录") from error
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
