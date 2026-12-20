"""OS keyring access for IMAP/SMTP passwords.

Passwords live in the platform's native credential store
(macOS Keychain, Linux libsecret / KWallet, Windows Credential Manager) and
are accessed through the :mod:`keyring` library. The configuration file stores
only the *alias* that identifies a credential; the password itself never
touches the filesystem managed by this project.

Windows Credential Manager caps a credential blob at 2560 bytes and
``keyring`` stores the value as UTF-16, so anything longer than 1280
characters is rejected with ``WinError 1783`` ("The stub received bad
data"). Microsoft 365 refresh tokens are routinely longer than that, so **on
Windows only** a refresh token that does not fit in one entry is split across
several entries: the main entry holds a ``chunked:<n>`` header and the parts
live under
``<service>:0`` … ``<service>:<n-1>``. macOS and Linux have no such cap and
always keep the single entry. That matters beyond tidiness: one entry is
replaced in one write, and a running process that predates the split layout
would send the header to Microsoft as if it were the token, get
``invalid_grant`` back and delete the account's sign-in.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

import keyring
from keyring.errors import KeyringError

from .safety.validation import ValidationError, validate_alias

SERVICE_PREFIX = "mail-mcp"
# Username used when storing an OAuth refresh token. The real mailbox address
# is stored by the password entry; the refresh-token entry is keyed by a
# sentinel ("oauth2") so the two never collide in the keyring.
REFRESH_TOKEN_USERNAME = "oauth2"  # noqa: S105 — sentinel keyring username, not a credential

# Windows Credential Manager's CRED_MAX_CREDENTIAL_BLOB_SIZE, in bytes; the
# ``keyring`` Windows backend stores the value as UTF-16.
_WINDOWS_ENTRY_LIMIT = 2560
# Longest refresh-token piece stored in one keyring entry: 1000 characters is
# 2000 bytes in UTF-16, under that cap.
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


def _splits_long_tokens() -> bool:
    """Whether this platform's keyring caps an entry below a token's length."""
    return sys.platform == "win32"


def _fits_one_windows_entry(token: str) -> bool:
    return len(token.encode("utf-16-le")) <= _WINDOWS_ENTRY_LIMIT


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

    On Windows a token that does not fit in one entry (more than 2560 bytes
    in UTF-16, i.e. 1280 ASCII characters) is split into
    ``REFRESH_TOKEN_CHUNK_SIZE``-character parts (see the module docstring),
    and parts left over from a previous, longer token are removed. A token
    that fits stays in one entry, exactly as older versions stored it, so a
    process still running older code keeps reading it. Elsewhere it is
    always one entry.
    """
    validate_alias(alias)
    if not token:
        raise ValidationError("refresh token must not be empty")
    ref = KeyringRef(alias)
    try:
        if not _splits_long_tokens():
            keyring.set_password(ref.refresh_service, REFRESH_TOKEN_USERNAME, token)
            return
        old_count = _chunk_count(keyring.get_password(ref.refresh_service, REFRESH_TOKEN_USERNAME))
        if _fits_one_windows_entry(token):
            keyring.set_password(ref.refresh_service, REFRESH_TOKEN_USERNAME, token)
            _delete_chunks(ref, 0, old_count)
            return
        size = REFRESH_TOKEN_CHUNK_SIZE
        parts = [token[i : i + size] for i in range(0, len(token), size)]
        # Parts first, header last, so the first split write never exposes a
        # header without its parts. Replacing an already split token is not
        # atomic: a reader in another process can catch a mix of old and new
        # parts. ``resolve_auth`` re-reads before discarding a refused token.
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
