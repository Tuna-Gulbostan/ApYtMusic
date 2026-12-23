"""Native macOS Keychain SecretStore backend using Security.framework via ctypes.

Secrets are passed strictly in memory (never via CLI argv or temporary files).
Uses kSecAttrAccessibleAfterFirstUnlock so LaunchAgent background startup works reliably.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from typing import Protocol, runtime_checkable

KEYCHAIN_SERVICE = "com.apytmusic.credentials"

ACCOUNT_YTM_BROWSER_AUTH = "ytm_browser_auth"
ACCOUNT_APPLE_MEDIA_USER_TOKEN = "apple_media_user_token"
ACCOUNT_APPLE_BEARER_TOKEN = "apple_bearer_token"

ALL_SECRET_ACCOUNTS: tuple[str, ...] = (
    ACCOUNT_YTM_BROWSER_AUTH,
    ACCOUNT_APPLE_MEDIA_USER_TOKEN,
    ACCOUNT_APPLE_BEARER_TOKEN,
)

# macOS Security.framework OSStatus constants
ERR_SEC_SUCCESS = 0
ERR_SEC_DUPLICATE_ITEM = -25299
ERR_SEC_ITEM_NOT_FOUND = -25300

_K_CF_STRING_ENCODING_UTF8 = 0x08000100


class KeychainError(RuntimeError):
    """Raised when a macOS Keychain operation fails."""

    def __init__(self, message: str, status: int | None = None) -> None:
        self.status = status
        super().__init__(message)


@runtime_checkable
class SecretStore(Protocol):
    """Abstract secret storage interface for credentials."""

    def get(self, account: str) -> str | None:
        """Retrieve a secret by account name, or None if not stored."""
        ...

    def set(self, account: str, value: str) -> None:
        """Create or update a secret for the given account name."""
        ...

    def delete(self, account: str) -> bool:
        """Delete a secret by account name. Returns True if an entry was removed."""
        ...


class InMemorySecretStore:
    """Thread-safe in-memory SecretStore for unit tests and isolated dry-run mode."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, str] = dict(initial) if initial else {}

    def get(self, account: str) -> str | None:
        with self._lock:
            return self._data.get(account)

    def set(self, account: str, value: str) -> None:
        with self._lock:
            self._data[account] = value

    def delete(self, account: str) -> bool:
        with self._lock:
            return self._data.pop(account, None) is not None

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._data.keys())


class _SecurityBindings:
    """Lazy-loaded ctypes bindings to macOS Security.framework and CoreFoundation."""

    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise KeychainError("KeychainSecretStore is only supported on macOS (darwin).")

        self.sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        # CoreFoundation function signatures
        self.cf.CFDictionaryCreateMutable.argtypes = [
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self.cf.CFDictionaryCreateMutable.restype = ctypes.c_void_p

        self.cf.CFDictionarySetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self.cf.CFDictionarySetValue.restype = None

        self.cf.CFStringCreateWithBytes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_long,
            ctypes.c_uint32,
            ctypes.c_bool,
        ]
        self.cf.CFStringCreateWithBytes.restype = ctypes.c_void_p

        self.cf.CFDataCreate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long]
        self.cf.CFDataCreate.restype = ctypes.c_void_p

        self.cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetLength.restype = ctypes.c_long

        self.cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetBytePtr.restype = ctypes.c_void_p

        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFRelease.restype = None

        # Security.framework function signatures
        self.sec.SecItemAdd.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.sec.SecItemAdd.restype = ctypes.c_int32

        self.sec.SecItemCopyMatching.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.sec.SecItemCopyMatching.restype = ctypes.c_int32

        self.sec.SecItemUpdate.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.sec.SecItemUpdate.restype = ctypes.c_int32

        self.sec.SecItemDelete.argtypes = [ctypes.c_void_p]
        self.sec.SecItemDelete.restype = ctypes.c_int32

        # Struct callbacks (pass address of exported structs)
        self.key_callbacks = ctypes.byref(ctypes.c_byte.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
        self.val_callbacks = ctypes.byref(ctypes.c_byte.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))

        # Constant pointers
        self.kCFBooleanTrue = self._const_ptr(self.cf, "kCFBooleanTrue")
        self.kSecClass = self._const_ptr(self.sec, "kSecClass")
        self.kSecClassGenericPassword = self._const_ptr(self.sec, "kSecClassGenericPassword")
        self.kSecAttrService = self._const_ptr(self.sec, "kSecAttrService")
        self.kSecAttrAccount = self._const_ptr(self.sec, "kSecAttrAccount")
        self.kSecValueData = self._const_ptr(self.sec, "kSecValueData")
        self.kSecAttrAccessible = self._const_ptr(self.sec, "kSecAttrAccessible")
        self.kSecAttrAccessibleAfterFirstUnlock = self._const_ptr(
            self.sec, "kSecAttrAccessibleAfterFirstUnlock"
        )
        self.kSecReturnData = self._const_ptr(self.sec, "kSecReturnData")
        self.kSecMatchLimit = self._const_ptr(self.sec, "kSecMatchLimit")
        self.kSecMatchLimitOne = self._const_ptr(self.sec, "kSecMatchLimitOne")

    @staticmethod
    def _const_ptr(lib: ctypes.CDLL, name: str) -> int:
        val = ctypes.c_void_p.in_dll(lib, name).value
        if not val:
            raise KeychainError(f"Failed to resolve macOS framework symbol: {name}")
        return int(val)

    def cf_string(self, text: str) -> int:
        raw = text.encode("utf-8")
        ref = self.cf.CFStringCreateWithBytes(None, raw, len(raw), _K_CF_STRING_ENCODING_UTF8, False)
        if not ref:
            raise KeychainError("CFStringCreateWithBytes returned NULL")
        return int(ref)

    def cf_data(self, raw: bytes) -> int:
        ref = self.cf.CFDataCreate(None, raw, len(raw))
        if not ref:
            raise KeychainError("CFDataCreate returned NULL")
        return int(ref)

    def cf_mutable_dict(self) -> int:
        ref = self.cf.CFDictionaryCreateMutable(None, 0, self.key_callbacks, self.val_callbacks)
        if not ref:
            raise KeychainError("CFDictionaryCreateMutable returned NULL")
        return int(ref)

    def cf_dict_set(self, dct: int, key: int, value: int) -> None:
        self.cf.CFDictionarySetValue(dct, key, value)

    def cf_release(self, ref: int | None) -> None:
        if ref:
            self.cf.CFRelease(ref)


class KeychainSecretStore:
    """Production macOS Keychain backend using direct Security.framework C APIs."""

    def __init__(self, service: str = KEYCHAIN_SERVICE) -> None:
        self._service = service
        self._lock = threading.RLock()
        self._bindings: _SecurityBindings | None = None

    @property
    def service(self) -> str:
        return self._service

    def _ensure_bindings(self) -> _SecurityBindings:
        if self._bindings is None:
            with self._lock:
                if self._bindings is None:
                    self._bindings = _SecurityBindings()
        return self._bindings

    def verify_bindings(self) -> bool:
        """Load and verify native Security.framework & CoreFoundation symbols without touching Keychain."""
        b = self._ensure_bindings()
        return bool(
            b.kSecClass
            and b.kSecClassGenericPassword
            and b.kSecAttrService
            and b.kSecAttrAccount
            and b.kSecValueData
            and b.kSecAttrAccessibleAfterFirstUnlock
            and b.kSecReturnData
            and b.kSecMatchLimitOne
        )

    def get(self, account: str) -> str | None:
        """Read a generic password item from macOS Keychain, returning None if absent."""
        with self._lock:
            b = self._ensure_bindings()
            refs: list[int] = []
            result_ref = ctypes.c_void_p(0)
            try:
                query = b.cf_mutable_dict()
                refs.append(query)
                svc_cf = b.cf_string(self._service)
                refs.append(svc_cf)
                acct_cf = b.cf_string(account)
                refs.append(acct_cf)

                b.cf_dict_set(query, b.kSecClass, b.kSecClassGenericPassword)
                b.cf_dict_set(query, b.kSecAttrService, svc_cf)
                b.cf_dict_set(query, b.kSecAttrAccount, acct_cf)
                b.cf_dict_set(query, b.kSecReturnData, b.kCFBooleanTrue)
                b.cf_dict_set(query, b.kSecMatchLimit, b.kSecMatchLimitOne)

                status = int(b.sec.SecItemCopyMatching(query, ctypes.byref(result_ref)))
                if status == ERR_SEC_ITEM_NOT_FOUND:
                    return None
                if status != ERR_SEC_SUCCESS:
                    raise KeychainError(
                        f"Keychain read failed for account={account!r} (OSStatus {status})",
                        status=status,
                    )

                if not result_ref.value:
                    return None

                refs.append(int(result_ref.value))
                length = int(b.cf.CFDataGetLength(result_ref.value))
                if length <= 0:
                    return ""
                byte_ptr = b.cf.CFDataGetBytePtr(result_ref.value)
                raw = ctypes.string_at(byte_ptr, length)
                return raw.decode("utf-8")
            finally:
                for ref in reversed(refs):
                    b.cf_release(ref)

    def set(self, account: str, value: str) -> None:
        """Add or update a generic password item in macOS Keychain strictly in memory."""
        with self._lock:
            b = self._ensure_bindings()
            refs: list[int] = []
            try:
                svc_cf = b.cf_string(self._service)
                refs.append(svc_cf)
                acct_cf = b.cf_string(account)
                refs.append(acct_cf)
                data_cf = b.cf_data(value.encode("utf-8"))
                refs.append(data_cf)

                add_query = b.cf_mutable_dict()
                refs.append(add_query)
                b.cf_dict_set(add_query, b.kSecClass, b.kSecClassGenericPassword)
                b.cf_dict_set(add_query, b.kSecAttrService, svc_cf)
                b.cf_dict_set(add_query, b.kSecAttrAccount, acct_cf)
                b.cf_dict_set(add_query, b.kSecValueData, data_cf)
                b.cf_dict_set(
                    add_query,
                    b.kSecAttrAccessible,
                    b.kSecAttrAccessibleAfterFirstUnlock,
                )

                status = int(b.sec.SecItemAdd(add_query, None))
                if status == ERR_SEC_SUCCESS:
                    return

                if status == ERR_SEC_DUPLICATE_ITEM:
                    match_query = b.cf_mutable_dict()
                    refs.append(match_query)
                    b.cf_dict_set(match_query, b.kSecClass, b.kSecClassGenericPassword)
                    b.cf_dict_set(match_query, b.kSecAttrService, svc_cf)
                    b.cf_dict_set(match_query, b.kSecAttrAccount, acct_cf)

                    update_attrs = b.cf_mutable_dict()
                    refs.append(update_attrs)
                    b.cf_dict_set(update_attrs, b.kSecValueData, data_cf)
                    b.cf_dict_set(
                        update_attrs,
                        b.kSecAttrAccessible,
                        b.kSecAttrAccessibleAfterFirstUnlock,
                    )

                    upd_status = int(b.sec.SecItemUpdate(match_query, update_attrs))
                    if upd_status != ERR_SEC_SUCCESS:
                        raise KeychainError(
                            f"Keychain update failed for account={account!r} (OSStatus {upd_status})",
                            status=upd_status,
                        )
                    return

                raise KeychainError(
                    f"Keychain write failed for account={account!r} (OSStatus {status})",
                    status=status,
                )
            finally:
                for ref in reversed(refs):
                    b.cf_release(ref)

    def delete(self, account: str) -> bool:
        """Delete a generic password item from macOS Keychain."""
        with self._lock:
            b = self._ensure_bindings()
            refs: list[int] = []
            try:
                query = b.cf_mutable_dict()
                refs.append(query)
                svc_cf = b.cf_string(self._service)
                refs.append(svc_cf)
                acct_cf = b.cf_string(account)
                refs.append(acct_cf)

                b.cf_dict_set(query, b.kSecClass, b.kSecClassGenericPassword)
                b.cf_dict_set(query, b.kSecAttrService, svc_cf)
                b.cf_dict_set(query, b.kSecAttrAccount, acct_cf)

                status = int(b.sec.SecItemDelete(query))
                if status == ERR_SEC_SUCCESS:
                    return True
                if status == ERR_SEC_ITEM_NOT_FOUND:
                    return False
                raise KeychainError(
                    f"Keychain delete failed for account={account!r} (OSStatus {status})",
                    status=status,
                )
            finally:
                for ref in reversed(refs):
                    b.cf_release(ref)
