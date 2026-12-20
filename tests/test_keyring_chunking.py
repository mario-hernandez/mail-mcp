"""Refresh tokens longer than one Windows Credential Manager entry.

Windows Credential Manager rejects a credential blob over 2560 bytes and the
``keyring`` Windows backend stores UTF-16, so a refresh token over 1280
characters failed with ``WinError 1783`` and ``mail-mcp init`` crashed after a
successful Microsoft 365 sign-in. The fake backend below enforces the same cap
on every platform, so the regression is caught on Linux/macOS CI too.

The split is Windows-only: on macOS and Linux the stored layout must stay
exactly as it was, because processes running older code share the keyring.
"""

from __future__ import annotations

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError, PasswordSetError

from mail_mcp import keyring_store

WINDOWS_BLOB_LIMIT = 2560  # CRED_MAX_CREDENTIAL_BLOB_SIZE, in bytes


class WindowsLikeKeyring(KeyringBackend):
    """In-memory backend with Credential Manager's per-entry size cap."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if len(password.encode("utf-16-le")) > WINDOWS_BLOB_LIMIT:
            raise PasswordSetError("(1783, 'CredWrite', 'The stub received bad data.')")
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        try:
            del self.store[(service, username)]
        except KeyError:
            raise PasswordDeleteError("not found") from None


class UncappedKeyring(WindowsLikeKeyring):
    """macOS Keychain / Secret Service: no per-entry cap worth caring about."""

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password


@pytest.fixture
def backend(monkeypatch):
    previous = keyring.get_keyring()
    monkeypatch.setattr(keyring_store, "_splits_long_tokens", lambda: True)
    fake = WindowsLikeKeyring()
    keyring.set_keyring(fake)
    try:
        yield fake
    finally:
        keyring.set_keyring(previous)


@pytest.fixture
def uncapped_backend():
    previous = keyring.get_keyring()
    fake = UncappedKeyring()
    keyring.set_keyring(fake)
    try:
        yield fake
    finally:
        keyring.set_keyring(previous)


def _refresh_entries(fake: WindowsLikeKeyring, alias: str) -> set[str]:
    prefix = f"{keyring_store.SERVICE_PREFIX}:{alias}:refresh_token"
    return {service for service, _ in fake.store if service.startswith(prefix)}


# Microsoft 365 refresh tokens observed in the wild are ~1.5-2.5k characters.
LONG_TOKEN = "0.AXkA" + "x" * 2600 + "-end"


def test_long_refresh_token_round_trips(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    assert keyring_store.get_refresh_token("work") == LONG_TOKEN
    assert len(_refresh_entries(backend, "work")) == 4  # header + 3 parts


def test_every_entry_fits_the_windows_cap(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    for value in backend.store.values():
        assert len(value.encode("utf-16-le")) <= WINDOWS_BLOB_LIMIT


def test_short_token_keeps_the_single_entry_layout(backend):
    keyring_store.set_refresh_token("work", "short-token")
    assert backend.store == {("mail-mcp:work:refresh_token", keyring_store.REFRESH_TOKEN_USERNAME): "short-token"}
    assert keyring_store.get_refresh_token("work") == "short-token"


def test_token_written_by_older_versions_still_reads(backend):
    backend.store[("mail-mcp:work:refresh_token", "oauth2")] = "legacy-token"
    assert keyring_store.get_refresh_token("work") == "legacy-token"


def test_shrinking_token_removes_leftover_parts(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    keyring_store.set_refresh_token("work", "x" * 1500)  # 2 parts
    assert keyring_store.get_refresh_token("work") == "x" * 1500
    assert len(_refresh_entries(backend, "work")) == 3
    keyring_store.set_refresh_token("work", "short-token")
    assert _refresh_entries(backend, "work") == {"mail-mcp:work:refresh_token"}


def test_delete_removes_every_part(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    keyring_store.delete_refresh_token("work")
    assert _refresh_entries(backend, "work") == set()
    with pytest.raises(RuntimeError, match="not found"):
        keyring_store.get_refresh_token("work")


def test_missing_part_is_reported_not_truncated(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    del backend.store[("mail-mcp:work:refresh_token:1", "oauth2")]
    with pytest.raises(RuntimeError, match="incomplete"):
        keyring_store.get_refresh_token("work")


def test_aliases_do_not_share_parts(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    keyring_store.set_refresh_token("home", "y" * 2100)
    assert keyring_store.get_refresh_token("work") == LONG_TOKEN
    assert keyring_store.get_refresh_token("home") == "y" * 2100


@pytest.mark.parametrize(("platform", "splits"), [("win32", True), ("darwin", False), ("linux", False)])
def test_only_windows_splits_long_tokens(uncapped_backend, monkeypatch, platform, splits):
    monkeypatch.setattr(keyring_store.sys, "platform", platform)
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    entry = uncapped_backend.store[("mail-mcp:work:refresh_token", "oauth2")]
    if splits:
        assert entry == "chunked:3"
    else:
        # What code without the split layout reads is the token itself.
        assert uncapped_backend.store == {("mail-mcp:work:refresh_token", "oauth2"): LONG_TOKEN}
    assert keyring_store.get_refresh_token("work") == LONG_TOKEN


@pytest.mark.parametrize(
    ("length", "header"),
    [(1000, None), (1001, None), (1280, None), (1281, "chunked:2"), (2001, "chunked:3")],
)
def test_windows_splits_only_what_does_not_fit(backend, length, header):
    """A token that fits in one entry is stored exactly as older versions did.

    Older processes still running read the main entry as the token itself; a
    header there for a token that fitted would cost the account its sign-in.
    """
    token = "t" * length
    keyring_store.set_refresh_token("work", token)
    assert backend.store[("mail-mcp:work:refresh_token", "oauth2")] == (header or token)
    assert keyring_store.get_refresh_token("work") == token


def test_token_that_fits_again_drops_the_parts(backend):
    keyring_store.set_refresh_token("work", LONG_TOKEN)
    keyring_store.set_refresh_token("work", "z" * 1280)
    assert _refresh_entries(backend, "work") == {"mail-mcp:work:refresh_token"}
    assert keyring_store.get_refresh_token("work") == "z" * 1280
