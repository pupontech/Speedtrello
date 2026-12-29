"""Credential storage, private directories, and scheduled task helpers."""
from __future__ import annotations

import ctypes
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path

APP_DIR_NAME = "Speedtrello"
SYNC_TASK_NAME = "SpeedtrelloSync"
ENV_KEY = "TRELLO_API_KEY"
ENV_TOKEN = "TRELLO_TOKEN"
ENV_HOME = "SPEEDTRELLO_HOME"
CREDS_FILE = "creds.dpapi"
POSIX_CREDS_FILE = "creds.json"
DB_FILE = "speedtrello.db"
ROW_INDEX_FILE = "row_index.json"
CRYPTPROTECT_UI_FORBIDDEN = 0x1

_SECURED_DIRS: set[str] = set()


class CredentialsError(RuntimeError):
    """Raised when Trello credentials are missing or unreadable."""


def data_dir() -> Path:
    override = os.environ.get(ENV_HOME, "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "speedtrello"


def db_path() -> Path:
    return data_dir() / DB_FILE


def creds_path() -> Path:
    name = CREDS_FILE if sys.platform == "win32" else POSIX_CREDS_FILE
    return data_dir() / name


def _current_user_principal() -> str:
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["whoami", "/user", "/fo", "csv", "/nh"],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            for part in reversed(result.stdout.strip().replace('"', "").split(",")):
                part = part.strip()
                if part.upper().startswith("S-1-"):
                    return "*" + part
        except Exception:
            pass
    return os.environ.get("USERNAME") or getpass.getuser()


def ensure_private_dir(path) -> Path:
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    key = str(target.resolve())
    if key in _SECURED_DIRS:
        return target
    if sys.platform == "win32":
        principal = _current_user_principal()
        result = subprocess.run(
            ["icacls", str(target), "/inheritance:r", "/grant:r", f"{principal}:(OI)(CI)F"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise OSError(f"icacls failed for {target}: {detail}")
    else:
        os.chmod(target, 0o700)
    _SECURED_DIRS.add(key)
    return target


def restrict_file(path) -> None:
    if sys.platform == "win32":
        return
    try:
        os.chmod(Path(path), 0o600)
    except OSError:
        pass


def write_private_file(path, data: bytes) -> Path:
    target = Path(path)
    ensure_private_dir(target.parent)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(data)
    restrict_file(tmp)
    try:
        os.replace(tmp, target)
    except PermissionError:
        if sys.platform != "win32":
            raise
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        os.rename(tmp, target)
    restrict_file(target)
    return target


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_libs():
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DATA_BLOB)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr,
        ctypes.c_wchar_p,
        blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        blob_ptr,
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr,
        ctypes.c_void_p,
        blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _win_error(code: int) -> str:
    formatter = getattr(ctypes, "FormatError", None)
    if formatter is not None:
        try:
            return f"{formatter(code).strip()} ({code})"
        except Exception:
            pass
    return f"Windows error {code}"


def _make_blob(data: bytes):
    if not data:
        blob = _DATA_BLOB()
        blob.cbData = 0
        blob.pbData = None
        return blob, None
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DATA_BLOB()
    blob.cbData = len(data)
    blob.pbData = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
    return blob, buffer


def dpapi_encrypt(data: bytes) -> bytes:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes")
    crypt32, kernel32 = _dpapi_libs()
    in_blob, _buffer = _make_blob(bytes(data))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "Speedtrello",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        code = ctypes.get_last_error()
        raise OSError(code, f"CryptProtectData failed: {_win_error(code)}")
    try:
        if not out_blob.pbData or out_blob.cbData == 0:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def dpapi_decrypt(blob: bytes) -> bytes:
    if not isinstance(blob, (bytes, bytearray)):
        raise TypeError("blob must be bytes")
    crypt32, kernel32 = _dpapi_libs()
    in_blob, _buffer = _make_blob(bytes(blob))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        code = ctypes.get_last_error()
        raise OSError(code, f"CryptUnprotectData failed: {_win_error(code)}")
    try:
        if not out_blob.pbData or out_blob.cbData == 0:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def save_credentials(api_key: str, token: str) -> Path:
    api_key = (api_key or "").strip()
    token = (token or "").strip()
    if not api_key or not token:
        raise ValueError("API key and token are required")
    ensure_private_dir(data_dir())
    payload = json.dumps({"api_key": api_key, "token": token}, separators=(",", ":")).encode("utf-8")
    blob = dpapi_encrypt(payload) if sys.platform == "win32" else payload
    return write_private_file(creds_path(), blob)


def load_credentials():
    path = creds_path()
    if not path.exists():
        return None
    try:
        blob = path.read_bytes()
    except OSError as exc:
        raise CredentialsError(f"could not read credentials file: {exc}") from None
    try:
        raw = dpapi_decrypt(blob) if sys.platform == "win32" else blob
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        raise CredentialsError(
            "stored credentials could not be decrypted; run 'speedtrello auth --clear' and 'speedtrello auth' again"
        ) from None
    if not isinstance(data, dict):
        raise CredentialsError("stored credentials are invalid; run 'speedtrello auth' again")
    api_key = str(data.get("api_key") or "").strip()
    token = str(data.get("token") or "").strip()
    if not api_key or not token:
        raise CredentialsError("stored credentials are incomplete; run 'speedtrello auth' again")
    return api_key, token


def clear_credentials() -> bool:
    removed = False
    for name in (CREDS_FILE, POSIX_CREDS_FILE):
        path = data_dir() / name
        for candidate in (path, path.with_name(path.name + ".tmp")):
            try:
                candidate.unlink()
                if candidate == path:
                    removed = True
            except FileNotFoundError:
                pass
    return removed


def resolve_credentials():
    env_key = os.environ.get(ENV_KEY, "").strip()
    env_token = os.environ.get(ENV_TOKEN, "").strip()
    if env_key or env_token:
        if env_key and env_token:
            return env_key, env_token, "env"
        raise CredentialsError(f"set both {ENV_KEY} and {ENV_TOKEN}, or neither")
    stored = load_credentials()
    if stored:
        return stored[0], stored[1], "stored"
    raise CredentialsError(
        f"no Trello credentials found; run 'speedtrello auth' or set {ENV_KEY} and {ENV_TOKEN}"
    )


def credential_source() -> str:
    env_key = os.environ.get(ENV_KEY, "").strip()
    env_token = os.environ.get(ENV_TOKEN, "").strip()
    if env_key and env_token:
        return "env"
    if env_key or env_token:
        return "env-incomplete"
    if creds_path().exists():
        return "stored"
    return "none"


def _pythonw_executable() -> str:
    exe = Path(sys.executable).resolve()
    if sys.platform == "win32":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate.resolve())
    return str(exe)


def build_sync_task_command(
    interval_minutes: int = 30,
    python_exe: str | None = None,
    task_name: str = SYNC_TASK_NAME,
) -> list[str]:
    interval = int(interval_minutes)
    if interval < 1:
        raise ValueError("interval must be at least 1 minute")
    exe = str(Path(python_exe).resolve()) if python_exe else _pythonw_executable()
    task_run = f'"{exe}" -m speedtrello sync --all-boards --quiet'
    return [
        "schtasks",
        "/Create",
        "/TN",
        task_name,
        "/TR",
        task_run,
        "/SC",
        "MINUTE",
        "/MO",
        str(interval),
        "/F",
    ]


def build_sync_task_delete_command(task_name: str = SYNC_TASK_NAME) -> list[str]:
    return ["schtasks", "/Delete", "/TN", task_name, "/F"]


def install_sync_task(
    interval_minutes: int = 30,
    python_exe: str | None = None,
    task_name: str = SYNC_TASK_NAME,
) -> str:
    if sys.platform != "win32":
        raise RuntimeError("scheduled sync tasks are supported on Windows only")
    cmd = build_sync_task_command(interval_minutes, python_exe, task_name)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"schtasks failed (exit {result.returncode}): {detail}")
    return cmd[cmd.index("/TR") + 1]


def uninstall_sync_task(task_name: str = SYNC_TASK_NAME) -> bool:
    if sys.platform != "win32":
        raise RuntimeError("scheduled sync tasks are supported on Windows only")
    result = subprocess.run(
        build_sync_task_delete_command(task_name),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 0:
        return True
    detail = ((result.stderr or "") + " " + (result.stdout or "")).lower()
    if "cannot find" in detail or "does not exist" in detail or "not found" in detail:
        return False
    raise RuntimeError(
        f"schtasks failed (exit {result.returncode}): {(result.stderr or result.stdout or '').strip()}"
    )
