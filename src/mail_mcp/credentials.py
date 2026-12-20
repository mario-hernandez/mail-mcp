"""Resolve the credentials for an account (password or OAuth).

This module is the single choke point between the tool layer and the two
authentication mechanisms. Tools call :func:`resolve_auth` and get back an
:class:`AuthCredential`; they then pass it unchanged to the IMAP/SMTP clients,
which know how to log in with either flavour.

Keeping the branching in one place — rather than scattering ``if
account.auth == "oauth"`` checks across every tool — means adding a new auth
method later (Google, generic XOAUTH2 proxy) only needs edits here plus the
two client modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from . import keyring_store
from .config import AccountModel

AuthKind = Literal["password", "oauth2"]


@dataclass(frozen=True)
class AuthCredential:
    """Transport-ready credential for an account.

    ``secret`` is the raw password for ``kind="password"`` or a fresh OAuth
    access token for ``kind="oauth2"``. In both cases the username on the
    wire is the email address; we carry it here so the clients don't need to
    peek at the :class:`AccountModel`.
    """

    kind: AuthKind
    username: str
    secret: str


def _is_stored_refresh_token(alias: str, token: str) -> bool:
    try:
        return keyring_store.get_refresh_token(alias) == token
    except RuntimeError:
        return False  # gone, or another process is writing it right now


def resolve_auth(account: AccountModel) -> AuthCredential:
    """Return a ready-to-use credential for ``account``.

    For password accounts this is a simple keyring read. For OAuth accounts
    we prefer a cached access token; otherwise we refresh silently using
    the stored refresh token. A rotated refresh token (Microsoft sometimes
    returns a new one) is persisted back to the keyring so the next
    invocation keeps working.

    Interactive re-authentication is never triggered from here — that only
    happens in the wizard. If the refresh token is missing or revoked, we
    raise :class:`RuntimeError` with a clear remediation hint.
    """
    if account.auth == "password":
        secret = keyring_store.get_password(account.alias, account.email)
        return AuthCredential(kind="password", username=account.email, secret=secret)

    if account.auth == "oauth-microsoft":
        from . import oauth  # local import so password users never load msal

        # Fast path, OUTSIDE the lock: a warm cache hit is the overwhelming
        # majority of calls and must never serialise on the per-alias lock.
        cached = oauth.get_cached_access_token(account.alias)
        if cached is not None:
            return AuthCredential(kind="oauth2", username=account.email, secret=cached)

        # Config validation needs no shared state — fail fast before locking.
        if not account.oauth_client_id or not account.oauth_tenant:
            raise RuntimeError(
                f"account {account.alias!r} is configured for OAuth but missing "
                "oauth_client_id or oauth_tenant; re-run `mail-mcp init`."
            )

        # Slow path: serialise refreshes per alias so two concurrent callers
        # cannot both consume the same (rotating) refresh token. The lock is
        # held across the MSAL network call deliberately — that is what makes
        # exactly one thread perform the refresh; a different alias uses a
        # different lock and is never blocked.
        with oauth._get_alias_lock(account.alias):
            # Double-checked: a thread that was parked here while another
            # refreshed must NOT refresh again — re-read the cache first.
            cached = oauth.get_cached_access_token(account.alias)
            if cached is not None:
                return AuthCredential(kind="oauth2", username=account.email, secret=cached)

            try:
                refresh = keyring_store.get_refresh_token(account.alias)
            except RuntimeError as exc:
                raise RuntimeError(
                    f"no refresh token stored for {account.alias!r}; re-run `mail-mcp init` "
                    "to sign in again."
                ) from exc

            try:
                bundle = oauth.acquire_token_by_refresh_token(
                    refresh_token=refresh,
                    client_id=account.oauth_client_id,
                    tenant=account.oauth_tenant,
                )
            except oauth.OAuthError as exc:
                # ``invalid_grant`` from Microsoft means the stored refresh token is
                # no longer usable (revoked, password rotated, conditional-access
                # policy tripped). Leaving it in the keyring would loop the user
                # through the same failure on every call; discard it so the next
                # ``mail-mcp init`` run starts clean.
                if getattr(exc, "code", None) == "invalid_grant":
                    # The per-alias lock only covers this process. If another
                    # one replaced the token meanwhile, the stored one is not
                    # the one Microsoft refused: keep it.
                    if not _is_stored_refresh_token(account.alias, refresh):
                        raise RuntimeError(
                            f"the stored sign-in for {account.alias!r} changed while this "
                            "request ran (another mail-mcp process renewed or removed it); "
                            "try again."
                        ) from exc
                    keyring_store.delete_refresh_token(account.alias)
                    oauth.clear_cache(account.alias)
                    raise RuntimeError(
                        f"refresh token for {account.alias!r} is no longer valid "
                        "(revoked or expired). The stored token has been removed; "
                        "re-run `mail-mcp init` to sign in again."
                    ) from exc
                raise
            oauth.cache_access_token(account.alias, bundle)
            if bundle.refresh_token and bundle.refresh_token != refresh:
                # Microsoft rotated the refresh token — persist the new one so
                # we don't fall back to the revoked one next time.
                keyring_store.set_refresh_token(account.alias, bundle.refresh_token)
            secret = bundle.access_token
        return AuthCredential(kind="oauth2", username=account.email, secret=secret)

    raise RuntimeError(f"unknown auth kind {account.auth!r} for account {account.alias!r}")
