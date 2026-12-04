"""Replies keep the whole previous thread (``quoting.py`` + reply/update tools).

Covers: the Outlook-style quote ``reply_draft`` builds (rule, From / Sent /
To / Cc / Subject block, the original's whole body in both alternatives,
inline images re-attached by Content-ID, the original's document shell and
scripts left out, header values escaped); answering an HTML message with a
plain-text body (the reply is written in HTML); a nested thread surviving;
and ``update_draft`` keeping a draft's quote under a replaced body,
replacing a pasted or truncated copy of it, keeping its images once, and
replacing everything with ``keep_quote=false``.

All message content here is synthetic.
"""

from __future__ import annotations

import email
import email.policy
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock

from mail_mcp import imap_client, quoting, smtp_client
from mail_mcp.config import AccountModel, Config, ConfigModel
from mail_mcp.credentials import AuthCredential

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40

ORIGINAL_HEADERS = {
    "From": "Ana García <ana@example.org>",
    "To": "Me <me@example.com>",
    "Cc": "Luis <luis@example.org>",
    "Date": "Wed, 02 Dec 2026 12:50:55 +0100",
    "Subject": "Presupuesto",
    "Message-ID": "<orig@example.org>",
}


def _parse(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[return-value]


def _original(*, html: str | None, text: str | None, image: bool = False) -> EmailMessage:
    msg = EmailMessage()
    for k, v in ORIGINAL_HEADERS.items():
        msg[k] = v
    if text is not None:
        msg.set_content(text)
        if html is not None:
            msg.add_alternative(html, subtype="html")
    elif html is not None:
        msg.set_content(html, subtype="html")
    if image:
        html_part = msg.get_body(("html",))
        html_part.add_related(PNG, maintype="image", subtype="png", cid="<logo@example.org>",
                              filename="logo.png")
    msg.add_attachment(b"%PDF-1.4 not quoted", maintype="application", subtype="pdf",
                       filename="factura.pdf")
    return _parse(bytes(msg))


ORIGINAL_HTML = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<style>p.MsoNormal{margin:0}</style><title>x</title></head>"
    "<body><p class='MsoNormal'>¿Os va bien el <b>martes</b>?</p>"
    "<script>alert(1)</script><img src=\"cid:logo@example.org\">"
    "<div id='divRplyFwdMsg'><b>From:</b> Me</div><p>Primera versión del hilo</p>"
    "</body></html>"
)
ORIGINAL_TEXT = (
    "¿Os va bien el martes?\n\n"
    "________________________________\nFrom: Me <me@example.com>\n"
    "Sent: Monday, 30 November 2026 09:00:00\nSubject: Presupuesto\n\n"
    "Primera versión del hilo\n"
)


def _reply(original: EmailMessage | None, *, body_html: str | None = None, **kw) -> EmailMessage:
    return smtp_client.build_reply_message(
        from_addr="me@example.com", original_headers=ORIGINAL_HEADERS,
        body_text="Sí, el martes.", body_html=body_html, original=original, **kw,
    )


# ---------- the quote of a reply ----------

def test_text_reply_quotes_the_whole_previous_message_outlook_style():
    msg = _reply(_original(html=None, text=ORIGINAL_TEXT))
    plain = msg.get_body(("plain",)).get_content()
    head, _, quote = plain.partition("_" * 32)
    assert head.strip() == "Sí, el martes."
    assert "\nFrom: Ana García <ana@example.org>\n" in quote
    assert "\nSent: Wednesday, 02 December 2026 " in quote
    assert "\nTo: Me <me@example.com>\nCc: Luis <luis@example.org>\nSubject: Presupuesto\n" in quote
    # The previous message AND the earlier level it quoted both survive.
    assert "¿Os va bien el martes?" in quote and "Primera versión del hilo" in quote


def test_html_reply_quotes_the_original_html_in_both_alternatives():
    msg = _reply(_original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT),
                 body_html="<html><body><div>Sí, el martes.</div></body></html>")
    html = msg.get_body(("html",)).get_content()
    plain = msg.get_body(("plain",)).get_content()
    assert html.index("Sí, el martes.") < html.index('id="divRplyFwdMsg"') < html.index("martes</b>")
    assert "Primera versión del hilo" in html and "Primera versión del hilo" in plain
    # One document: the original's shell and its script are gone, its CSS kept.
    assert html.lower().count("<body") == 1 and html.lower().count("</body>") == 1
    assert "<script" not in html.lower() and "<title" not in html.lower()
    assert "p.MsoNormal{margin:0}" in html
    # The attached PDF of the original is not part of a reply.
    assert all(p.get_filename() != "factura.pdf" for p in msg.walk())


def test_inline_images_of_the_quote_are_reattached_by_content_id():
    msg = _reply(_original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT, image=True),
                 body_html="<html><body><div>ok</div></body></html>")
    related = [p for p in msg.walk() if p.get_content_type() == "multipart/related"]
    assert len(related) == 1
    images = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert len(images) == 1
    assert images[0]["Content-ID"] == "<logo@example.org>"
    assert images[0].get_payload(decode=True) == PNG


def test_header_values_are_escaped_in_the_html_block():
    headers = dict(ORIGINAL_HEADERS, From='"<img src=x onerror=1>" <evil@example.org>')
    msg = smtp_client.build_reply_message(
        from_addr="me@example.com", original_headers=headers, body_text="ok",
        body_html="<p>ok</p>", original=None,
    )
    html = msg.get_body(("html",)).get_content()
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=1&gt;" in html


def test_plain_text_original_is_quoted_as_text_in_the_html_part():
    msg = _reply(_original(html=None, text="Línea 1\n<b>no es html</b>"),
                 body_html="<p>ok</p>")
    html = msg.get_body(("html",)).get_content()
    assert 'class="PlainText"' in html
    assert "&lt;b&gt;no es html&lt;/b&gt;" in html


def test_no_quote_when_asked_for_none():
    msg = _reply(_original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT), include_original_quote=False)
    assert msg.get_body(("plain",)).get_content().strip() == "Sí, el martes."


def test_unparsable_date_is_shown_as_it_came():
    assert quoting.outlook_date("next Tuesday") == "next Tuesday"


def test_the_quote_is_where_signature_placement_looks_for_it():
    msg = _reply(_original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT),
                 body_html="<html><body><div>Sí, el martes.</div></body></html>")
    own_text, text_quote = quoting.split_text(msg.get_body(("plain",)).get_content(), "me@example.com")
    own_html, html_quote = quoting.split_html(msg.get_body(("html",)).get_content())
    assert own_text.strip() == "Sí, el martes."
    assert "Ana García" in text_quote and "Ana García" in html_quote
    assert "Ana García" not in own_html and own_html.rstrip().endswith("</html>")


# ---------- the tools ----------

def _cfg(tmp_path: Path) -> Config:
    acct = AccountModel(
        alias="t", email="me@example.com", imap_host="imap.example.com",
        smtp_host="smtp.example.com", drafts_mailbox="Drafts", trash_mailbox="Trash",
    )
    return Config(path=tmp_path / "config.json", model=ConfigModel(accounts=[acct]))


@contextmanager
def _fake_connect(account, creds):
    c = MagicMock()
    c.list_folders.return_value = [
        ([b"\\HasNoChildren"], "/", "INBOX"),
        ([b"\\HasNoChildren", b"\\Drafts"], "/", "Drafts"),
    ]
    yield c


def _patch_io(monkeypatch, captured, raw: bytes):
    def fake_save_draft(c, *, account, message_bytes):
        captured["bytes"] = message_bytes
        return "Drafts", 9

    msg = _parse(raw)
    headers = {k: str(msg.get(k, "")) for k in (
        "Message-ID", "References", "In-Reply-To", "Subject", "From", "To", "Cc", "Reply-To", "Date",
    )}
    monkeypatch.setattr(imap_client, "connect", _fake_connect)
    monkeypatch.setattr(imap_client, "save_draft", fake_save_draft)
    monkeypatch.setattr(imap_client, "delete_uids", lambda *a, **k: 1)
    monkeypatch.setattr(imap_client, "fetch_raw_message", lambda c, *, mailbox, uid: (raw, headers))
    monkeypatch.setattr(
        "mail_mcp.tools.drafts.resolve_auth",
        lambda a: AuthCredential(kind="password", username=a.email, secret="x"),
    )


def _reply_draft(tmp_path, monkeypatch, original: EmailMessage, **kw) -> tuple[dict, EmailMessage]:
    from mail_mcp.tools.drafts import reply_draft
    from mail_mcp.tools.schemas import ReplyDraftInput

    captured: dict = {}
    _patch_io(monkeypatch, captured, bytes(original))
    out = reply_draft(_cfg(tmp_path), ReplyDraftInput(account="t", uid=1, **kw))
    return out, _parse(captured["bytes"])


def _update_draft(tmp_path, monkeypatch, draft: EmailMessage, **kw) -> tuple[dict, EmailMessage]:
    from mail_mcp.tools.drafts import update_draft
    from mail_mcp.tools.schemas import UpdateDraftInput

    captured: dict = {}
    _patch_io(monkeypatch, captured, bytes(draft))
    out = update_draft(_cfg(tmp_path), UpdateDraftInput(account="t", uid=5, **kw))
    return out, _parse(captured["bytes"])


def test_reply_draft_to_an_html_message_is_written_in_html(tmp_path, monkeypatch):
    out, msg = _reply_draft(tmp_path, monkeypatch,
                            _original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT, image=True),
                            body="Sí, el martes.\n\nUn saludo")
    assert out["quoted_thread"] is True and out["html_from_text"] is True
    assert "Ana García" not in str(out)  # the quote never goes back to the model
    html = msg.get_body(("html",)).get_content()
    assert "<div>Sí, el martes.<br>\n<br>\nUn saludo</div>" in html
    assert "martes</b>" in html and "Primera versión del hilo" in html
    assert [p["Content-ID"] for p in msg.walk() if p.get_content_type() == "image/png"] == [
        "<logo@example.org>"
    ]


def test_reply_draft_to_a_plain_text_message_stays_plain(tmp_path, monkeypatch):
    out, msg = _reply_draft(tmp_path, monkeypatch, _original(html=None, text=ORIGINAL_TEXT),
                            body="Sí.")
    assert "html_from_text" not in out
    assert msg.get_body(("html",)) is None
    assert "Primera versión del hilo" in msg.get_body(("plain",)).get_content()


def test_reply_draft_without_quote_does_not_switch_to_html(tmp_path, monkeypatch):
    _out, msg = _reply_draft(tmp_path, monkeypatch, _original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT),
                             body="Sí.", include_original_quote=False)
    assert msg.get_body(("html",)) is None
    assert msg.get_body(("plain",)).get_content().strip() == "Sí."


def _reply_as_draft(image: bool = True) -> EmailMessage:
    msg = _reply(_original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT, image=image),
                 body_html=quoting.text_to_html("Primer borrador."))
    return _parse(bytes(msg))


def test_update_draft_keeps_the_quote_under_a_new_body(tmp_path, monkeypatch):
    out, msg = _update_draft(tmp_path, monkeypatch, _reply_as_draft(), body="Texto nuevo.")
    assert out["quote"] == "kept"
    plain = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    assert "Primer borrador." not in plain and "Primer borrador." not in html
    assert plain.index("Texto nuevo.") < plain.index("From: Ana García")
    assert html.index("Texto nuevo.") < html.index('id="divRplyFwdMsg"') < html.index("Primera versión")
    images = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert len(images) == 1 and images[0]["Content-ID"] == "<logo@example.org>"


def test_update_draft_replaces_a_pasted_truncated_quote_with_the_whole_one(tmp_path, monkeypatch):
    draft = _reply_as_draft()
    read_back = draft.get_body(("plain",)).get_content()
    truncated = read_back.replace("Primer borrador.", "Texto nuevo.")[:200]
    assert "Primera versión del hilo" not in truncated
    _out, msg = _update_draft(tmp_path, monkeypatch, draft, body=truncated)
    plain = msg.get_body(("plain",)).get_content()
    assert plain.count("_" * 32 + "\nFrom: Ana García") == 1
    assert "Primera versión del hilo" in plain


def test_update_draft_keeps_quote_images_even_when_attachments_are_cleared(tmp_path, monkeypatch):
    _out, msg = _update_draft(tmp_path, monkeypatch, _reply_as_draft(), body="Nuevo.", attachments=[])
    assert len([p for p in msg.walk() if p.get_content_type() == "image/png"]) == 1


def test_update_draft_keep_quote_false_replaces_everything(tmp_path, monkeypatch):
    out, msg = _update_draft(tmp_path, monkeypatch, _reply_as_draft(image=False),
                             body="Solo esto.", keep_quote=False)
    assert "quote" not in out
    assert msg.get_body(("plain",)).get_content().strip() == "Solo esto."
    assert msg.get_body(("html",)) is None


def test_update_draft_without_a_quote_is_unchanged(tmp_path, monkeypatch):
    draft = EmailMessage()
    draft["From"], draft["To"], draft["Subject"] = "me@example.com", "x@example.org", "Hola"
    draft.set_content("Borrador sin hilo.")
    out, msg = _update_draft(tmp_path, monkeypatch, _parse(bytes(draft)), body="Otro texto.")
    assert "quote" not in out
    assert msg.get_body(("plain",)).get_content().strip() == "Otro texto."
    assert msg.get_body(("html",)) is None


# ---------- cases found in review ----------

def test_quote_images_are_inline_not_attachments():
    msg = _reply(_original(html=ORIGINAL_HTML, text=ORIGINAL_TEXT, image=True),
                 body_html="<html><body><div>ok</div></body></html>")
    image = next(p for p in msg.walk() if p.get_content_type() == "image/png")
    assert image.get_content_disposition() == "inline"
    assert list(imap_client._iter_attachments(msg)) == [image]  # listed, but inline


def test_hostile_html_is_reduced_in_linear_time():
    import time

    for hostile in ("<head>" * 40_000, "<head>" + "<style>" * 40_000 + "</head>",
                    "<body " * 40_000, "<script>" * 40_000):
        started = time.perf_counter()
        quoting.html_fragment(hostile)
        assert time.perf_counter() - started < 1.0


def test_body_inside_a_head_comment_is_not_the_body():
    html = "<html><head><!-- <body> --><style>p{}</style></head><body><p>real</p></body></html>"
    assert quoting.html_fragment(html) == "<style>p{}</style><p>real</p>"


def test_apple_mail_body_split_around_an_attachment_is_quoted_whole():
    msg = EmailMessage()
    for k, v in ORIGINAL_HEADERS.items():
        msg[k] = v
    msg.make_mixed()
    first, second = EmailMessage(), EmailMessage()
    first.set_content("<html><body><p>Te mando el PDF</p></body></html>", subtype="html")
    second.set_content("<html><body><blockquote type='cite'>Historia anterior</blockquote>"
                       "</body></html>", subtype="html")
    pdf = EmailMessage()
    pdf.set_content(b"%PDF", maintype="application", subtype="pdf", filename="a.pdf")
    for part in (first, pdf, second):
        msg.attach(part)
    text, html = quoting.original_bodies(_parse(bytes(msg)))
    assert "Te mando el PDF" in html and "Historia anterior" in html
    assert "Historia anterior" in text


def test_html_part_without_visible_content_counts_as_absent():
    _text, html = quoting.original_bodies(_original(html="<html><body> </body></html>",
                                                    text="Contenido real"))
    assert html is None


def test_extreme_dates_do_not_break_the_reply():
    assert quoting.outlook_date("Fri, 31 Dec 9999 23:59:59 -1200").startswith("Friday, 31 December 9999")


def _gmail_draft() -> EmailMessage:
    draft = EmailMessage()
    draft["From"], draft["To"], draft["Subject"] = "me@example.com", "ana@example.org", "Re: Presupuesto"
    draft.set_content("Primer borrador.\n\nOn Wed, 2 Dec 2026 at 12:50, Ana <ana@example.org> wrote:\n"
                      "> ¿Os va bien el martes?\n> Podemos vernos en la planta.\n")
    draft.add_alternative(
        "<html><body><div>Primer borrador.</div><div class='gmail_quote'>"
        "<div class='gmail_attr'>On Wed, 2 Dec 2026 at 12:50, Ana &lt;ana@example.org&gt; wrote:"
        "<br></div><blockquote>¿Os va bien el martes?<br>Podemos vernos en la planta.</blockquote>"
        "</div></body></html>", subtype="html")
    return _parse(bytes(draft))


def test_gmail_draft_read_back_and_pasted_keeps_one_copy(tmp_path, monkeypatch):
    draft = _gmail_draft()
    pasted = draft.get_body(("plain",)).get_content().replace("Primer borrador.", "Mejor el jueves.")
    out, msg = _update_draft(tmp_path, monkeypatch, draft, body=pasted)
    assert out["quote"] == "kept"
    assert msg.get_body(("plain",)).get_content().count("¿Os va bien el martes?") == 1
    assert msg.get_body(("html",)).get_content().count("¿Os va bien el martes?") == 1


def test_own_text_that_looks_like_a_quote_is_never_cut(tmp_path, monkeypatch):
    body = ("Hola Ana, te copio lo que le escribí a Luis:\n\n"
            "________________________________\nFrom: Me <me@example.com>\n"
            "Sent: Monday, 30 November 2026 10:00:00\nTo: Luis\nSubject: Presupuesto\n\n"
            "El presupuesto final es 12.400 euros.\n\nUn saludo")
    out, msg = _update_draft(tmp_path, monkeypatch, _reply_as_draft(image=False), body=body)
    plain = msg.get_body(("plain",)).get_content()
    assert out["quote"] == "kept"
    assert "12.400 euros" in plain and "Un saludo" in plain
    assert plain.index("12.400 euros") < plain.index("From: Ana García")


def test_an_edited_copy_of_the_quote_is_kept_as_sent(tmp_path, monkeypatch):
    draft = _reply_as_draft(image=False)
    edited = draft.get_body(("plain",)).get_content().replace(
        "Primera versión del hilo", "Primera versión del hilo (corregida)")
    out, msg = _update_draft(tmp_path, monkeypatch, draft, body=edited)
    assert out["quote"] == "yours" and "note" in out
    plain = msg.get_body(("plain",)).get_content()
    assert plain.count("From: Ana García") == 1 and "(corregida)" in plain
