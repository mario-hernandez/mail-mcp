"""OS keyring access for IMAP/SMTP passwords.

Passwords live in the platform's native credential store
(macOS Keychain, Linux libsecret / KWallet, Windows Credential Manager) and
are accessed through the :mod:`keyring` library. The configuration file stores
only the *alias* that identifies a credential; the password itself never
touches the filesystem managed by this project.

Windows Credential Manager caps a credential blob at 2560 bytes and
``keyring`` stores the value as UTF-16, so anything longer than 1280
characters is rejected with ``WinError 1783`` ("The stub received bad
data"). Microsoft 365 refresh tokens are routinely longer than that, so a
refresh token that does not fit in one entry is split across several: the
main entry holds a ``chunked:<n>`` header and the parts live under
``<service>:0`` … ``<service>:<n-1>``. Tokens that fit keep the single-entry
layout, so existing installs read back unchanged. Every part stays in the OS
keyring; nothing is written to disk.
"""

from __future__ import annotations

from dataclasses import dataclass

import keyring
from keyring.errors import KeyringError

from .safety.validation import ValidationError, validate_alias

SERVICE_PREFIX = "mail-mcp"
# Username used when storing an OAuth refresh token. The real mailbox address
# is stored by the password entry; the refresh-token entry is keyed by a
# sentinel ("oauth2") so the two never collide in the keyring.
REFRESH_TOKEN_USERNAME = "oauth2"  # noqa: S105 — sentinel keyring username, not a credential

# Longest refresh-token piece stored in one keyring entry: 1000 characters is
# 2000 bytes in UTF-16, under Windows Credential Manager's 2560-byte cap.
REFRESH_TOKEN_CHUNK_SIZE = 1000
_CHUNK_HEADER = "chunked:"


@dataclass(frozen=True)
class KeyringRef:
    alias: str

    @property
    def service(self) -> str:
        return f"{SERVICE_PREFIX}:{self.alias}"

    @property
    def refresh_service(self) -> str:
        return f"{SERVICE_PREFIX}:{self.alias}:refresh_token"


def set_password(alias: str, username: str, password: str) -> None:
    """Store ``password`` in the OS keyring under ``alias``."""
    validate_alias(alias)
    if not username or not password:
        raise ValidationError("username and password must not be empty")
    ref = KeyringRef(alias)
    try:
        keyring.set_password(ref.service, username, password)
    except KeyringError as exc:
        raise RuntimeError(f"keyring write failed for alias {alias!r}") from exc


def get_password(alias: str, username: str) -> str:
    """Read the password stored for ``alias``/``username``.

    Raises ``RuntimeError`` if the entry does not exist; the exception does
    not include the alias or username in the rendered message destined to
    the LLM caller.
    """
    validate_alias(alias)
    ref = KeyringRef(alias)
    try:
        password = keyring.get_password(ref.service, username)
    except KeyringError as exc:
        raise RuntimeError("keyring read failed") from exc
    if password is None:
        raise RuntimeError("credential not found in keyring")
    return password


def delete_password(alias: str, username: str) -> None:
    """Remove a stored credential; silently tolerate missing entries."""
    validate_alias(alias)
    ref = KeyringRef(alias)
    try:
        keyring.delete_password(ref.service, username)
    except keyring.errors.PasswordDeleteError:
        return
    except KeyringError as exc:
        raise RuntimeError("keyring delete failed") from exc


def _chunk_count(header: str | None) -> int:
    """Number of parts announced by a ``chunked:<n>`` header, else 0."""
    if header and header.startswith(_CHUNK_HEADER):
        try:
            return int(header[len(_CHUNK_HEADER) :])
        except ValueError:
            return 0
    return 0


def _chunk_service(ref: KeyringRef, index: int) -> str:
    return f"{ref.refresh_service}:{index}"


def _delete_chunks(ref: KeyringRef, start: int, stop: int) -> None:
    for i in range(start, stop):
        try:
            keyring.delete_password(_chunk_service(ref, i), REFRESH_TOKEN_USERNAME)
        except keyring.errors.PasswordDeleteError:
            pass


def set_refresh_token(alias: str, token: str) -> None:
    """Store an OAuth refresh token for ``alias`` in the OS keyring.

    The refresh token lives under a separate service name
    (``mail-mcp:<alias>:refresh_token``) and a sentinel username so a single
    alias can hold both a password (rare) and a refresh token without one
    overwriting the other. Refresh tokens are long-lived secrets; callers
    must never log or print the returned value.

    A token longer than ``REFRESH_TOKEN_CHUNK_SIZE`` is split across several
    entries (see the module docstring); parts left over from a previous,
    longer token are removed.
    """
    validate_alias(alias)
    if not token:
        raise ValidationError("refresh token must not be empty")
    ref = KeyringRef(alias)
    size = REFRESH_TOKEN_CHUNK_SIZE
    parts = [token[i : i + size] for i in range(0, len(token), size)]
    try:
        old_count = _chunk_count(keyring.get_password(ref.refresh_service, REFRESH_TOKEN_USERNAME))
        if len(parts) == 1:
            keyring.set_password(ref.refresh_service, REFRESH_TOKEN_USERNAME, token)
            _delete_chunks(ref, 0, old_count)
            return
        # Parts first, header last: a reader never sees a header that points
        # at parts which have not been written yet.
        for i, part in enumerate(parts):
            keyring.set_password(_chunk_service(ref, i), REFRESH_TOKEN_USERNAME, part)
        keyring.set_password(ref.refresh_service, REFRESH_TOKEN_USERNAME, f"{_CHUNK_HEADER}{len(parts)}")
        _delete_chunks(ref, len(parts), old_count)
    except KeyringError as exc:
        raise RuntimeError(f"keyring write failed for alias {alias!r}") from exc


def get_refresh_token(alias: str) -> str:
    """Read the refresh token stored for ``alias``.

    Raises ``RuntimeError`` if no refresh token has been saved — typically
    because the account was configured with ``auth=password`` or the OAuth
    flow has not completed yet — or if a chunked token is missing a part.
    """
    validate_alias(alias)
    ref = KeyringRef(alias)
    try:
        token = keyring.get_password(ref.refresh_service, REFRESH_TOKEN_USERNAME)
        count = _chunk_count(token)
        if count:
            parts = [keyring.get_password(_chunk_service(ref, i), REFRESH_TOKEN_USERNAME) for i in range(count)]
            if any(part is None for part in parts):
                raise RuntimeError("refresh token in keyring is incomplete")
            token = "".join(part for part in parts if part is not None)
    except KeyringError as exc:
        raise RuntimeError("keyring read failed") from exc
    if token is None:
        raise RuntimeError("refresh token not found in keyring")
    return token


def delete_refresh_token(alias: str) -> None:
    """Remove a stored refresh token, chunked or not; tolerate missing entries."""
    validate_alias(alias)
    ref = KeyringRef(alias)
    try:
        count = _chunk_count(keyring.get_password(ref.refresh_service, REFRESH_TOKEN_USERNAME))
        _delete_chunks(ref, 0, count)
        keyring.delete_password(ref.refresh_service, REFRESH_TOKEN_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return
    except KeyringError as exc:
        raise RuntimeError("keyring delete failed") from exc
