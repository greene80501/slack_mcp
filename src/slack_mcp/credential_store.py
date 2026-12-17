"""Explicit macOS Keychain storage via native Security.framework (zero external deps)."""

from __future__ import annotations

import ctypes
from ctypes import byref, c_int32, c_uint32, c_void_p
from ctypes.util import find_library
import json
import sys
import uuid
from typing import Any

from slack_mcp.auth import WorkspaceCredential
from slack_mcp.config import WorkspaceSelection, valid_ref
from slack_mcp.policy import ReaderError

SERVICE = "local-slack-mcp"
_ERR_ITEM_NOT_FOUND = -25300
_CF_UTF8 = 0x08000100
_CF_SINT32 = 0x9


class _MacOSKeychainBackend:
    """Direct Security.framework ctypes wrapper compatible with keyring's macOS items."""

    def __init__(self) -> None:
        sec_lib = find_library("Security")
        found_lib = find_library("Foundation")
        if not sec_lib or not found_lib:
            raise ReaderError("UNSUPPORTED_PLATFORM")
        self._sec = ctypes.CDLL(sec_lib)
        self._found = ctypes.CDLL(found_lib)

        self._CFDictionaryCreate = self._found.CFDictionaryCreate
        self._CFDictionaryCreate.restype = c_void_p
        self._CFDictionaryCreate.argtypes = (
            c_void_p,
            c_void_p,
            c_void_p,
            c_int32,
            c_void_p,
            c_void_p,
        )

        self._CFStringCreate = self._found.CFStringCreateWithCString
        self._CFStringCreate.restype = c_void_p
        self._CFStringCreate.argtypes = (c_void_p, ctypes.c_char_p, c_uint32)

        self._CFDataCreate = self._found.CFDataCreate
        self._CFDataCreate.restype = c_void_p
        self._CFDataCreate.argtypes = (c_void_p, ctypes.c_char_p, c_int32)

        self._CFNumberCreate = self._found.CFNumberCreate
        self._CFNumberCreate.restype = c_void_p
        self._CFNumberCreate.argtypes = (c_void_p, c_uint32, c_void_p)

        self._CFDataGetBytePtr = self._found.CFDataGetBytePtr
        self._CFDataGetBytePtr.restype = c_void_p
        self._CFDataGetBytePtr.argtypes = (c_void_p,)

        self._CFDataGetLength = self._found.CFDataGetLength
        self._CFDataGetLength.restype = c_int32
        self._CFDataGetLength.argtypes = (c_void_p,)

        self._CFRelease = self._found.CFRelease
        self._CFRelease.restype = None
        self._CFRelease.argtypes = (c_void_p,)

        self._SecItemAdd = self._sec.SecItemAdd
        self._SecItemAdd.restype = c_int32
        self._SecItemAdd.argtypes = (c_void_p, c_void_p)

        self._SecItemCopyMatching = self._sec.SecItemCopyMatching
        self._SecItemCopyMatching.restype = c_int32
        self._SecItemCopyMatching.argtypes = (c_void_p, c_void_p)

        self._SecItemDelete = self._sec.SecItemDelete
        self._SecItemDelete.restype = c_int32
        self._SecItemDelete.argtypes = (c_void_p,)

    def _k(self, name: str) -> c_void_p:
        return c_void_p.in_dll(self._sec, name)

    def _to_cf(self, val: Any, created: list[c_void_p]) -> c_void_p:
        if isinstance(val, c_void_p):
            return val
        if isinstance(val, bool) or isinstance(val, int):
            num = c_int32(int(val))
            ref = self._CFNumberCreate(None, _CF_SINT32, byref(num))
            created.append(ref)
            return ref
        if isinstance(val, bytes):
            ref = self._CFDataCreate(None, val, len(val))
            created.append(ref)
            return ref
        if isinstance(val, str):
            ref = self._CFStringCreate(None, val.encode("utf-8"), _CF_UTF8)
            created.append(ref)
            return ref
        raise TypeError(f"Unsupported CF value: {type(val)}")

    def _query(self, **kwargs: Any) -> tuple[c_void_p, list[c_void_p]]:
        created: list[c_void_p] = []
        keys = (c_void_p * len(kwargs))(*(self._k(k) for k in kwargs))
        vals = (c_void_p * len(kwargs))(
            *(self._to_cf(v, created) for v in kwargs.values())
        )
        q = self._CFDictionaryCreate(
            None,
            keys,
            vals,
            len(kwargs),
            self._found.kCFTypeDictionaryKeyCallBacks,
            self._found.kCFTypeDictionaryValueCallBacks,
        )
        created.append(q)
        return q, created

    def _release_all(self, refs: list[c_void_p]) -> None:
        for ref in reversed(refs):
            if ref:
                self._CFRelease(ref)

    def get_password(self, service: str, username: str) -> str | None:
        q, refs = self._query(
            kSecClass=self._k("kSecClassGenericPassword"),
            kSecMatchLimit=self._k("kSecMatchLimitOne"),
            kSecAttrService=service,
            kSecAttrAccount=username,
            kSecReturnData=True,
        )
        data = c_void_p()
        try:
            status = self._SecItemCopyMatching(q, byref(data))
            if status == _ERR_ITEM_NOT_FOUND:
                return None
            if status != 0:
                raise RuntimeError(f"Keychain status {status}")
            ptr = self._CFDataGetBytePtr(data)
            length = self._CFDataGetLength(data)
            return ctypes.string_at(ptr, length).decode("utf-8")
        finally:
            if data.value:
                self._CFRelease(data)
            self._release_all(refs)

    def delete_password(self, service: str, username: str) -> None:
        q, refs = self._query(
            kSecClass=self._k("kSecClassGenericPassword"),
            kSecAttrService=service,
            kSecAttrAccount=username,
        )
        try:
            status = self._SecItemDelete(q)
            if status not in (0, _ERR_ITEM_NOT_FOUND):
                raise RuntimeError(f"Keychain delete status {status}")
        finally:
            self._release_all(refs)

    def set_password(self, service: str, username: str, password: str) -> None:
        q, refs = self._query(
            kSecClass=self._k("kSecClassGenericPassword"),
            kSecAttrService=service,
            kSecAttrAccount=username,
            kSecValueData=password.encode("utf-8"),
        )
        try:
            status = self._SecItemAdd(q, None)
            if status == -25299:  # errSecDuplicateItem
                self.delete_password(service, username)
                status = self._SecItemAdd(q, None)
            if status != 0:
                raise RuntimeError(f"Keychain add status {status}")
        finally:
            self._release_all(refs)


_MACOS_BACKEND: _MacOSKeychainBackend | None = None


def macos_keychain():
    global _MACOS_BACKEND
    if sys.platform != "darwin":
        raise ReaderError("UNSUPPORTED_PLATFORM")
    if _MACOS_BACKEND is None:
        _MACOS_BACKEND = _MacOSKeychainBackend()
    return _MACOS_BACKEND


class CredentialStore:
    def __init__(self, backend: Any = None):
        self._backend = backend if backend is not None else macos_keychain()

    def save(self, credential: WorkspaceCredential) -> str:
        ref = credential.workspace_id + "-" + uuid.uuid4().hex
        if (
            not valid_ref(ref)
            or not credential.token.startswith("xoxc-")
            or not credential.d_cookie.startswith("xoxd-")
        ):
            raise ReaderError("INVALID_SESSION")
        # Keychain set_password deletes before writing: use a new versioned ref every time.
        payload = json.dumps(
            {"token": credential.token, "d_cookie": credential.d_cookie}
        )
        try:
            self._backend.set_password(SERVICE, ref, payload)
        except Exception:
            try:
                self._backend.delete_password(SERVICE, ref)
            except Exception:
                pass
            raise ReaderError("KEYCHAIN_DENIED") from None
        return ref

    def load(self, workspace: WorkspaceSelection) -> WorkspaceCredential:
        if not valid_ref(
            workspace.credential_ref
        ) or not workspace.credential_ref.startswith(workspace.workspace_id + "-"):
            raise ReaderError("INVALID_CONFIG")
        try:
            payload = self._backend.get_password(SERVICE, workspace.credential_ref)
        except Exception:
            raise ReaderError("KEYCHAIN_DENIED") from None
        if not payload:
            raise ReaderError("SESSION_MISSING")
        try:
            data = json.loads(payload)
            token, cookie = data["token"], data["d_cookie"]
            if (
                not isinstance(token, str)
                or not isinstance(cookie, str)
                or not token.startswith("xoxc-")
                or not cookie.startswith("xoxd-")
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise ReaderError("INVALID_SESSION") from None
        return WorkspaceCredential(
            workspace.name, workspace.url, token, cookie, workspace.workspace_id
        )

    def delete(self, ref: str) -> None:
        if not valid_ref(ref):
            raise ReaderError("INVALID_CONFIG")
        try:
            # Delete directly without calling get_password() first (avoids macOS Keychain
            # decrypt prompts on retired items created by a previous Python binary).
            self._backend.delete_password(SERVICE, ref)
        except Exception:
            raise ReaderError("KEYCHAIN_DENIED") from None
