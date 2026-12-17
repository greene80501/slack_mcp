"""Explicit macOS Keychain storage; no alternate or plaintext backend."""

from __future__ import annotations
import json
import sys
import uuid
from typing import Any
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.config import WorkspaceSelection, valid_ref
from slack_mcp.policy import ReaderError

SERVICE = "local-slack-mcp"


def macos_keychain():
    if sys.platform != "darwin":
        raise ReaderError("UNSUPPORTED_PLATFORM")
    from keyring.backends.macOS import Keyring

    return Keyring()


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
        # Keyring's macOS set_password deletes before writing: use a new account every time.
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
            if self._backend.get_password(SERVICE, ref) is not None:
                self._backend.delete_password(SERVICE, ref)
        except Exception:
            raise ReaderError("KEYCHAIN_DENIED") from None
