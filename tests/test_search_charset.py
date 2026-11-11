"""Searching for non-ASCII text (``reunión``, ``Begoña``).

Without a charset imapclient encodes every SEARCH criterion as ASCII, so
``search_emails`` crashed with UnicodeEncodeError before reaching the server
as soon as the subject, sender or body text carried an accent.
"""

from __future__ import annotations

import imaplib
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from imapclient import IMAPClient

from mail_mcp import imap_client
from mail_mcp.safety.validation import ValidationError


class _RecordingClient:
    """Fake IMAPClient that records how SEARCH was called."""

    def __init__(self, error: Exception | None = None):
        self.calls: list[tuple[list, str | None]] = []
        self._error = error

    def select_folder(self, *_args, **_kwargs):
        return {}

    def search(self, criteria, charset=None):
        self.calls.append((list(criteria), charset))
        if self._error is not None:
            raise self._error
        return []


def test_ascii_search_sends_no_charset():
    client = _RecordingClient()
    imap_client.search(client, mailbox="INBOX", subject="invoice", since=date(2026, 11, 1))
    [(criteria, charset)] = client.calls
    assert charset is None
    assert criteria[:2] == ["SUBJECT", "invoice"]


@pytest.mark.parametrize(
    "field",
    [{"subject": "reunión"}, {"from_": "Begoña"}, {"to": "José"}, {"body_contains": "año"}],
)
def test_non_ascii_search_declares_utf8(field):
    client = _RecordingClient()
    total, headers = imap_client.search(client, mailbox="INBOX", **field)
    assert (total, headers) == (0, [])
    [(_criteria, charset)] = client.calls
    assert charset == "UTF-8"


class _AsciiOnlyServer:
    """Fake of a server that rejects CHARSET UTF-8 (as Microsoft 365 does).

    Plain SEARCH is a case-insensitive substring match over the decoded
    subject/sender, like a real server; ``fetch`` returns ENVELOPEs.
    """

    def __init__(self, messages: dict[int, tuple[bytes, bytes]]):
        self.messages = messages  # uid -> (subject, sender display name)
        self.plain_searches: list[list] = []
        self.fetched: list[int] = []

    def select_folder(self, *_args, **_kwargs):
        return {}

    def search(self, criteria, charset=None):
        if charset:
            raise imaplib.IMAP4.error("SEARCH failed: [BADCHARSET (US-ASCII)] The specified charset is not supported.")
        self.plain_searches.append(list(criteria))
        hits = []
        for uid, (subject, name) in self.messages.items():
            ok = True
            for key, value in zip(criteria, criteria[1:], strict=False):
                if key == "SUBJECT":
                    ok &= value.lower() in imap_client._decode_mime_header(subject).lower()
                elif key == "FROM":
                    ok &= value.lower() in imap_client._decode_mime_header(name).lower()
            if ok:
                hits.append(uid)
        return hits

    def fetch(self, uids, _items):
        self.fetched.extend(uids)
        out = {}
        for uid in uids:
            subject, name = self.messages[uid]
            sender = SimpleNamespace(mailbox=b"x", host=b"example.com", name=name)
            env = SimpleNamespace(subject=subject, from_=[sender], to=[], cc=None)
            out[uid] = {b"ENVELOPE": env, b"FLAGS": (), b"INTERNALDATE": datetime(2026, 11, 11)}
        return out


_MAILBOX = {
    1: (b"Acta de la =?utf-8?q?reuni=C3=B3n?=", b"=?utf-8?q?Bego=C3=B1a?="),
    2: (b"Acta de la reunion", b"Begona"),  # same words without accents
    3: (b"Factura de octubre", b"Proveedor"),
}


def test_ascii_only_server_falls_back_to_ascii_prefilter_and_local_check():
    server = _AsciiOnlyServer(_MAILBOX)
    total, headers = imap_client.search(server, mailbox="INBOX", subject="reunión")
    assert (total, [h.uid for h in headers]) == (1, [1])
    # The server only ever saw ASCII: the longest ASCII fragment of the value.
    assert server.plain_searches == [["SUBJECT", "reuni"]]


def test_local_check_is_case_insensitive_and_combines_criteria():
    server = _AsciiOnlyServer(_MAILBOX)
    total, headers = imap_client.search(server, mailbox="INBOX", subject="ACTA DE LA REUNIÓN", from_="begoña")
    assert [h.uid for h in headers] == [1]


def test_body_is_sent_accent_folded_without_local_check():
    server = _AsciiOnlyServer(_MAILBOX)
    uids = imap_client._search_uids(server, ["BODY", "través del año"])
    assert server.plain_searches == [["BODY", "traves del ano"]]
    assert sorted(uids) == [1, 2, 3]  # the fake ignores BODY: every message matches
    assert server.fetched == []  # no local ENVELOPE pass for body-only searches


def test_value_without_ascii_fragment_is_checked_only_locally():
    server = _AsciiOnlyServer(_MAILBOX)
    total, headers = imap_client.search(server, mailbox="INBOX", from_="ñ", since=date(2026, 11, 1))
    assert [h.uid for h in headers] == [1]
    assert server.plain_searches == [["SINCE", date(2026, 11, 1)]]


def test_too_many_candidates_asks_to_narrow_the_search(monkeypatch):
    monkeypatch.setattr(imap_client, "MAX_LOCAL_FILTER_CANDIDATES", 1)
    server = _AsciiOnlyServer(_MAILBOX)
    with pytest.raises(ValidationError, match="narrow the search"):
        imap_client.search(server, mailbox="INBOX", subject="reunión")


def test_other_server_errors_are_not_disguised():
    client = _RecordingClient(imaplib.IMAP4.abort("connection reset"))
    with pytest.raises(imaplib.IMAP4.abort):
        imap_client.search(client, mailbox="INBOX", subject="reunión")


def test_imapclient_sends_the_utf8_bytes_instead_of_crashing(monkeypatch):
    # Drive the real imapclient serialisation (the part that used to raise
    # UnicodeEncodeError) and capture what would go on the wire.
    client = IMAPClient.__new__(IMAPClient)
    sent: dict = {}

    def capture(command, args, *_a, **_k):
        sent["command"], sent["args"] = command, args
        return [b""]  # an untagged "* SEARCH" with no matches

    monkeypatch.setattr(client, "_raw_command_untagged", capture, raising=False)
    criteria = imap_client._build_criteria(
        mailbox="INBOX",
        unseen=None,
        flagged=None,
        from_=None,
        to=None,
        subject="Acta de la reunión",
        body_contains=None,
        since=None,
        before=None,
    )
    imap_client._search_uids(client, criteria)
    assert sent["command"] == b"SEARCH"
    assert sent["args"][:2] == [b"CHARSET", b"UTF-8"]
    # imapclient wraps the value in its _quoted type; the 8-bit bytes are then
    # sent as an IMAP literal using the unquoted ``original``.
    values = [getattr(a, "original", a) for a in sent["args"]]
    assert "Acta de la reunión".encode() in values
