"""Persistent non-secret preferences and OS-backed API credentials."""

from __future__ import annotations

import ctypes
import json
import os
import threading
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any, Protocol

from pipeline.config import normalize_llm_base_url
from web.performance_options import PERFORMANCE_DEFAULTS, normalize_performance_options


SETTINGS_VERSION = 1
DEFAULT_PROXY = "http://127.0.0.1:7890"
LEGACY_CREDENTIAL_TARGET = "PhoebeSubtitleLab/APIKey"
CREDENTIAL_TARGET = "PhoebeSubtitleLab/APIKey/v2"
NON_SECRET_FIELDS = {
    *PERFORMANCE_DEFAULTS, "task_root", "task_disk_limit_gb",
    "proxy",
    "base_url",
    "model",
    "round2_model",
    "batch_size",
    "local_whisper",
}
DEFAULT_SETTINGS: dict[str, Any] = {
    **PERFORMANCE_DEFAULTS, "task_root": "", "task_disk_limit_gb": 20,
    "version": SETTINGS_VERSION,
    "proxy": DEFAULT_PROXY,
    "base_url": "",
    "model": "",
    "round2_model": "",
    "batch_size": 28,
    "local_whisper": False,
}
SESSION_ONLY_WARNING = (
    "系统安全存储不可用，API Key 仅本次会话有效；关闭程序后需要重新输入"
)
ENDPOINT_WARNING = "API Key 未绑定当前接口地址，请确认地址并重新输入 Key；旧凭据未删除"
CREDENTIAL_VERSION = 2
SECURE_READ_WARNING = "系统安全存储不可用，暂时无法读取已保存的 API Key"


class CredentialStore(Protocol):
    def read(self) -> str: ...

    def write(self, secret: str) -> None: ...

    def delete(self) -> None: ...


class CredentialStoreUnavailable(RuntimeError):
    """A safe public error for an unavailable OS credential backend."""

    def __init__(self) -> None:
        super().__init__("系统安全存储不可用，无法完成凭据操作")


class WindowsCredentialStore:
    """Store a UTF-16 credential payload as a Windows Generic Credential."""

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    def __init__(self, target: str = CREDENTIAL_TARGET):
        self.target = target

    @staticmethod
    def _advapi32():
        if os.name != "nt":
            raise OSError("Windows Credential Manager is unavailable")
        return ctypes.WinDLL("Advapi32.dll", use_last_error=True)

    def read(self) -> str:
        api = self._advapi32()
        pointer = ctypes.POINTER(self._CREDENTIALW)()
        api.CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(self._CREDENTIALW)),
        ]
        api.CredReadW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        if not api.CredReadW(
            self.target, self.CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)
        ):
            error = ctypes.get_last_error()
            if error == self.ERROR_NOT_FOUND:
                return ""
            raise OSError(error, "Credential Manager read failed")
        try:
            credential = pointer.contents
            blob = ctypes.string_at(
                credential.CredentialBlob, credential.CredentialBlobSize
            )
            return blob.decode("utf-16-le")
        finally:
            api.CredFree(pointer)

    def write(self, secret: str) -> None:
        api = self._advapi32()
        blob = secret.encode("utf-16-le")
        buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        credential = self._CREDENTIALW()
        credential.Type = self.CRED_TYPE_GENERIC
        credential.TargetName = self.target
        credential.CredentialBlobSize = len(blob)
        credential.CredentialBlob = ctypes.cast(
            buffer, ctypes.POINTER(ctypes.c_ubyte)
        )
        credential.Persist = self.CRED_PERSIST_LOCAL_MACHINE
        credential.UserName = "PhoebeSubtitleLab"
        api.CredWriteW.argtypes = [ctypes.POINTER(self._CREDENTIALW), wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        if not api.CredWriteW(ctypes.byref(credential), 0):
            raise OSError(ctypes.get_last_error(), "Credential Manager write failed")

    def delete(self) -> None:
        api = self._advapi32()
        api.CredDeleteW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        api.CredDeleteW.restype = wintypes.BOOL
        if not api.CredDeleteW(self.target, self.CRED_TYPE_GENERIC, 0):
            error = ctypes.get_last_error()
            if error != self.ERROR_NOT_FOUND:
                raise OSError(error, "Credential Manager delete failed")


def default_settings_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "PhoebeSubtitleLab" / "settings.json"
    return Path.home() / ".local" / "share" / "PhoebeSubtitleLab" / "settings.json"


class UserSettingsStore:
    def __init__(
        self,
        path: str | Path | None = None,
        *,
        credential_store: CredentialStore | None = None,
        legacy_credential_store: CredentialStore | None = None,
    ):
        self.path = Path(path) if path is not None else default_settings_path()
        self.credential_store = credential_store or WindowsCredentialStore()
        # Separate target prevents older app versions sending a v2 JSON record as a key.
        self.legacy_credential_store = legacy_credential_store
        if credential_store is None and legacy_credential_store is None:
            self.legacy_credential_store = WindowsCredentialStore(LEGACY_CREDENTIAL_TARGET)
        self._lock = threading.RLock()
        self._session_api_key = ""
        self._session_endpoint = ""
        self._session_base_url: str | None = None
        self._credential_warning = ""

    @staticmethod
    def _normalize(raw: Any) -> dict[str, Any]:
        result = dict(DEFAULT_SETTINGS)
        if not isinstance(raw, dict) or raw.get("version") != SETTINGS_VERSION:
            return result
        for field in ("proxy", "base_url", "model", "round2_model"):
            value = raw.get(field)
            if isinstance(value, str):
                result[field] = value
        batch_size = raw.get("batch_size")
        if isinstance(batch_size, int) and not isinstance(batch_size, bool):
            if 1 <= batch_size <= 100:
                result["batch_size"] = batch_size
        local_whisper = raw.get("local_whisper")
        if isinstance(local_whisper, bool):
            result["local_whisper"] = local_whisper
        result.update(normalize_performance_options(raw))
        if isinstance(raw.get("task_root"), str):
            result["task_root"] = raw["task_root"].strip()
        quota = raw.get("task_disk_limit_gb")
        if isinstance(quota, int) and not isinstance(quota, bool) and 1 <= quota <= 2048:
            result["task_disk_limit_gb"] = quota
        return result

    def read_task_root(self) -> str:
        return self._read_non_secret()["task_root"]

    def read_task_disk_limit_gb(self) -> int:
        return self._read_non_secret()["task_disk_limit_gb"]

    def _read_non_secret(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return dict(DEFAULT_SETTINGS)
        return self._normalize(raw)

    def _write_non_secret(self, settings: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            f".{self.path.name}.{uuid.uuid4().hex}.tmp"
        )
        payload = json.dumps(
            self._normalize(settings), ensure_ascii=False, indent=2
        ) + "\n"
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def _read_secure_key(self) -> str:
        try:
            secret = self.credential_store.read().strip()
            if not secret and self.legacy_credential_store is not None:
                if self.legacy_credential_store.read().strip():
                    self._credential_warning = ENDPOINT_WARNING
                    return ""
        except OSError:
            self._credential_warning = SECURE_READ_WARNING
            return ""
        if self._credential_warning == SECURE_READ_WARNING:
            self._credential_warning = ""
        return secret

    def _effective_settings(self) -> dict[str, Any]:
        settings = self._read_non_secret()
        if self._session_base_url is not None:
            settings["base_url"] = self._session_base_url
        return settings

    def _bound_secure_key(self, endpoint: str) -> str:
        raw = self._read_secure_key()
        if not raw:
            return ""
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            record = None
        # Legacy or damaged records must never inherit a user-editable endpoint.
        if not (
            isinstance(record, dict)
            and record.get("version") == CREDENTIAL_VERSION
            and isinstance(record.get("key"), str)
            and record.get("endpoint") == endpoint
            and endpoint
        ):
            self._credential_warning = ENDPOINT_WARNING
            return ""
        return record["key"].strip()

    def resolve_api_key(self, transient: str = "", *, base_url: str | None = None) -> str:
        with self._lock:
            endpoint = normalize_llm_base_url(
                self._effective_settings()["base_url"] if base_url is None else base_url,
                required=False,
            )
            candidate = str(transient or "").strip()
            if candidate:
                # An explicitly supplied key authorizes only this request's endpoint.
                return candidate if endpoint else ""
            if self._credential_warning == ENDPOINT_WARNING:
                self._credential_warning = ""
            if self._session_api_key:
                if endpoint and endpoint == self._session_endpoint:
                    return self._session_api_key
                self._credential_warning = ENDPOINT_WARNING
                return ""
            return self._bound_secure_key(endpoint)

    def get_public_settings(self) -> dict[str, Any]:
        with self._lock:
            settings = self._effective_settings()
            configured = bool(self.resolve_api_key(base_url=settings["base_url"]))
            persistence = (
                "session" if configured and self._session_api_key
                else "secure" if configured else "none"
            )
            return {
                **settings,
                "api_key_configured": configured,
                "api_key_persistence": persistence,
                "credential_warning": self._credential_warning,
            }

    def update(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("设置必须是对象")
        with self._lock:
            stored = self._read_non_secret()
            settings = self._effective_settings()
            for field in NON_SECRET_FIELDS:
                if field in updates:
                    settings[field] = updates[field]
            settings = self._normalize(settings)
            secret = str(updates.get("api_key") or "").strip()
            storage = updates.get("api_key_storage", "secure")
            if storage not in {"secure", "session"}:
                raise ValueError("API Key 保存方式无效")
            endpoint = normalize_llm_base_url(settings["base_url"], required=bool(secret))
            settings["base_url"] = endpoint
            if secret:
                if storage == "secure":
                    try:
                        # Binding and key share one atomic OS credential record.
                        self.credential_store.write(json.dumps({
                            "version": CREDENTIAL_VERSION,
                            "endpoint": endpoint,
                            "key": secret,
                        }, ensure_ascii=False))
                        self._session_api_key = ""
                        self._session_endpoint = ""
                        self._session_base_url = None
                        self._credential_warning = ""
                    except OSError:
                        storage = "session"
                        self._credential_warning = SESSION_ONLY_WARNING
                else:
                    self._credential_warning = ""
                if storage == "session":
                    self._session_api_key = secret
                    self._session_endpoint = endpoint
                    self._session_base_url = endpoint
            elif self._session_base_url is not None:
                self._session_base_url = endpoint

            persistent = dict(settings)
            if self._session_base_url is not None:
                # A session endpoint must not survive its associated session key.
                persistent["base_url"] = stored["base_url"]
            self._write_non_secret(persistent)
            return self.get_public_settings()

    def delete_api_key(self) -> dict[str, Any]:
        with self._lock:
            session_only = bool(self._session_api_key) and (
                self._credential_warning == SESSION_ONLY_WARNING
            )
            self._session_api_key = ""
            self._session_endpoint = ""
            self._session_base_url = None
            try:
                self.credential_store.delete()
                if self.legacy_credential_store is not None:
                    self.legacy_credential_store.delete()
            except OSError as error:
                if session_only:
                    self._credential_warning = SECURE_READ_WARNING
                    return self.get_public_settings()
                self._credential_warning = "系统安全存储不可用，无法删除已保存的 API Key"
                raise CredentialStoreUnavailable() from error
            self._credential_warning = ""
            return self.get_public_settings()
