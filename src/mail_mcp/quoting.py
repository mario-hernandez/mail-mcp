"""The quoted thread under a reply, built and kept the way Outlook does it.

``reply_draft`` puts the whole previous message below the caller's text: a
rule, a From / Sent / To / Cc / Subject block, then the message itself — its
HTML when it has one (inline images included), its plain text otherwise.
Because the previous message usually carries its own quoted thread, the reply
keeps the entire conversation, as a reply written in Outlook would.

The quote is assembled here, on the server, from the original's raw bytes. It
never goes back to the model: the tool's response carries ids, not the quoted
content, so a message cannot inject instructions through it any more than
``get_email`` already allows.

``update_draft`` uses :func:`split_text` / :func:`split_html` to find the
quote in an existing draft and keep it below a replaced body, so editing the
text of a reply does not drop the thread.
"""

from __future__ import annotations

import html as _html_lib
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from urllib.parse import unquote

from . import signatures as _sig

# Outlook's plain-text rule: 32 underscores. signatures._TEXT_RULE_RE (10+)
# plus the From/Sent/Subject block below it is what marks the quote.
TEXT_RULE = "_" * 32

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)

_CLOSING_BODY_RE = re.compile(r"</body\s*>", re.IGNORECASE)
# Openings and closings are searched separately and from a moving position —
# never with a ``.*?`` spanning both — so hostile HTML (thousands of unclosed
# ``<head>`` / ``<style>`` tags) costs linear time, not quadratic.
_BODY_OPEN_RE = re.compile(r"<body\b", re.IGNORECASE)
_HEAD_OPEN_RE = re.compile(r"<head\b", re.IGNORECASE)
_HEAD_CLOSE_RE = re.compile(r"</head\s*>", re.IGNORECASE)
_STYLE_OPEN_RE = re.compile(r"<style\b", re.IGNORECASE)
_STYLE_CLOSE_RE = re.compile(r"</style\s*>", re.IGNORECASE)
_SCRIPT_OPEN_RE = re.compile(r"<script\b", re.IGNORECASE)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?html\b[^>]{0,2000}>|<!doctype[^>]{0,2000}>", re.IGNORECASE)
_CID_RE = re.compile(r"""\bcid:([^"'\s)>]+)""", re.IGNORECASE)
# A rule the caller's own HTML part ends with belongs to the quote below it
# (Outlook writes <hr> before divRplyFwdMsg, not inside it).
_TRAILING_HR_RE = re.compile(r"<hr\b[^>]{0,500}>\s*$", re.IGNORECASE)

# Recognising a pasted copy of a draft's quote (update_draft): a copy read
# back with get_email may be truncated anywhere, so it is a PREFIX of the
# quote. Shorter matches are not trusted; a copy whose first characters are
# the quote's but which then differs was edited on purpose.
_MATCH_MIN = 20
_IDENT_LEN = 60
_MAX_CANDIDATES = 50


@dataclass
class Quote:
    """A quoted thread in both flavours, plus the inline images its HTML uses."""

    text: str
    html: str
    inline_parts: list[EmailMessage] = field(default_factory=list)


# --- building the quote of a reply ------------------------------------------


def outlook_date(raw: str) -> str:
    """``Wednesday, 02 December 2026 12:50:55`` in this machine's local time.

    English names written out, so the result never depends on the process
    locale. An unparsable Date header is shown as it came.
    """
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return raw.strip()
    if dt is None:
        return raw.strip()
    if dt.tzinfo is not None:
        try:
            dt = dt.astimezone()
        except (OverflowError, OSError, ValueError):
            pass  # a year 9999 date: show it in its own zone
    return (
        f"{_DAYS[dt.weekday()]}, {dt.day:02d} {_MONTHS[dt.month - 1]} {dt.year} "
        f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
    )


def header_fields(headers: dict[str, str]) -> list[tuple[str, str]]:
    """The From / Sent / To / Cc / Subject block, empty Cc and To left out."""
    fields = [
        ("From", headers.get("From", "") or ""),
        ("Sent", outlook_date(headers.get("Date", "") or "")),
        ("To", headers.get("To", "") or ""),
        ("Cc", headers.get("Cc", "") or ""),
        ("Subject", headers.get("Subject", "") or ""),
    ]
    # Header values are single-line by now; fold anything else so a crafted
    # value cannot fake a line of the block.
    cleaned = [(k, " ".join(v.split())) for k, v in fields]
    return [(k, v) for k, v in cleaned if v or k in ("From", "Sent", "Subject")]


def _searched_pairs(html: str, open_re: re.Pattern, close_re: re.Pattern):
    """(start, end) of each ``<tag>…</tag>`` in order; stops at an unclosed one."""
    pos = 0
    while True:
        opening = open_re.search(html, pos)
        if not opening:
            return
        closing = close_re.search(html, opening.end())
        if not closing:
            yield opening.start(), None
            return
        yield opening.start(), closing.end()
        pos = closing.end()


def _drop_scripts(html: str) -> str:
    out: list[str] = []
    pos = 0
    for start, end in _searched_pairs(html, _SCRIPT_OPEN_RE, _SCRIPT_CLOSE_RE):
        out.append(html[pos:start])
        if end is None:
            return "".join(out)  # an unclosed <script> runs to the end
        pos = end
    out.append(html[pos:])
    return "".join(out)


def _styles(html: str) -> str:
    return "".join(
        html[start:end]
        for start, end in _searched_pairs(html, _STYLE_OPEN_RE, _STYLE_CLOSE_RE)
        if end is not None
    )


def _head_span(html: str) -> tuple[int, int] | None:
    opening = _HEAD_OPEN_RE.search(html)
    if not opening:
        return None
    closing = _HEAD_CLOSE_RE.search(html, opening.end())
    return (opening.start(), closing.end()) if closing else None


def head_styles(html: str) -> str:
    """The ``<style>`` blocks of a document's ``<head>``."""
    span = _head_span(html)
    return _styles(html[span[0]:span[1]]) if span else ""


def html_fragment(html: str) -> str:
    """The inside of a message's ``<body>``, with its ``<style>`` blocks kept.

    Embedding a whole document inside another one is invalid; every mail
    client takes the body out the same way. ``<script>`` is dropped (no mail
    client runs it, and it has no business in a draft). ``<body`` is looked
    for after ``</head>``, so one inside a comment in the head is ignored.
    """
    html = _drop_scripts(html)
    span = _head_span(html)
    styles = _styles(html[span[0]:span[1]]) if span else ""
    opening = _BODY_OPEN_RE.search(html, span[1] if span else 0)
    if opening:
        gt = html.find(">", opening.end())
        if gt != -1:
            closings = list(_CLOSING_BODY_RE.finditer(html, gt + 1))
            return styles + html[gt + 1:closings[-1].start() if closings else len(html)]
    rest = html[:span[0]] + html[span[1]:] if span else html
    return styles + _HTML_TAG_RE.sub("", rest)


def _body_leaves(message: EmailMessage) -> tuple[list[EmailMessage], list[EmailMessage]]:
    """The message's own text/plain and text/html leaves, in order.

    All of them, not only the first: Apple Mail splits a body around an
    attachment inserted mid-text (``mixed[html, pdf, html]``) and the earlier
    thread sits in the last part. Attachments and forwarded ``message/rfc822``
    parts are not the message's body.
    """
    from .imap_client import _is_attachment_leaf  # local: avoid a cycle

    plain: list[EmailMessage] = []
    html: list[EmailMessage] = []

    def visit(part: EmailMessage) -> None:
        ctype = part.get_content_type()
        if ctype == "message/rfc822":
            return
        if part.is_multipart():
            for child in part.iter_parts():
                visit(child)
            return
        if _is_attachment_leaf(part):
            return
        if ctype == "text/html":
            html.append(part)
        elif ctype == "text/plain":
            plain.append(part)

    visit(message)
    return plain, html


def original_bodies(original: EmailMessage) -> tuple[str, str | None]:
    """(plain text, HTML fragment or None) of a message's own body.

    The HTML comes back already reduced to body content (see
    :func:`html_fragment`), one fragment per HTML part. An HTML part with no
    visible text and no image counts as absent: quoting it would leave the
    HTML alternative empty while the text one carries the message.
    """
    from .imap_client import _html_to_text, _safe_get_content  # local: avoid a cycle

    plain_parts, html_parts = _body_leaves(original)
    fragments = [html_fragment(_safe_get_content(p)) for p in html_parts]
    html: str | None = "\n".join(fragments) if fragments else None
    if html is not None and not _html_to_text(html).strip() and "<img" not in html.lower():
        html = None
    text = "\n".join(_safe_get_content(p) for p in plain_parts)
    if not text.strip() and html:
        text = _html_to_text(html)
    return text.replace("\r\n", "\n").replace("\r", "\n"), html


def text_to_html(text: str) -> str:
    """A plain-text body as a minimal HTML document, like Outlook writes it."""
    lines = "<br>\n".join(_html_lib.escape(line) for line in text.rstrip().split("\n"))
    return (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        f"</head><body><div>{lines}</div></body></html>"
    )


def _plain_text_as_html(text: str) -> str:
    lines = "<br>\n".join(_html_lib.escape(line) for line in text.rstrip().split("\n"))
    return f'<div class="PlainText" style="font-size: 11pt;">{lines}</div>'


def _html_header_block(fields: list[tuple[str, str]]) -> str:
    rows = "<br>\n".join(
        f"<b>{label}:</b> {_html_lib.escape(value)}" for label, value in fields
    )
    return (
        '<div id="appendonsend"></div>\n'
        '<hr style="display: inline-block; width: 98%;" tabindex="-1">\n'
        '<div id="divRplyFwdMsg" dir="ltr"><span style="font-family: Calibri, sans-serif; '
        f'font-size: 11pt; color: rgb(0, 0, 0);">{rows}</span>\n'
        "<div>&nbsp;</div>\n</div>\n"
    )


def _text_header_block(fields: list[tuple[str, str]]) -> str:
    return TEXT_RULE + "\n" + "\n".join(f"{label}: {value}" for label, value in fields) + "\n"


def _norm_cid(value: str) -> str:
    return unquote(value).strip().strip("<>").strip().lower()


def referenced_cids(html: str) -> set[str]:
    return {_norm_cid(m.group(1)) for m in _CID_RE.finditer(html or "")}


def inline_parts_for(message: EmailMessage, cids: set[str]) -> list[EmailMessage]:
    """Leaf parts of ``message`` whose Content-ID is one of ``cids``."""
    if not cids:
        return []
    found: list[EmailMessage] = []
    seen: set[str] = set()
    for part in message.walk():
        if part.is_multipart() or part.get_content_type() == "message/rfc822":
            continue
        cid = part.get("Content-ID")
        if not cid:
            continue
        key = _norm_cid(str(cid))
        if key in cids and key not in seen:
            seen.add(key)
            found.append(part)
    return found


def build_quote(headers: dict[str, str], original: EmailMessage | None) -> Quote:
    """The Outlook-style quote of ``original`` (or just its header block)."""
    fields = header_fields(headers)
    text = _text_header_block(fields)
    html = _html_header_block(fields)
    parts: list[EmailMessage] = []
    if original is not None:
        body_text, body_html = original_bodies(original)
        if body_text.strip():
            text += "\n" + body_text.rstrip() + "\n"
        if body_html is not None:
            html += f"<div>{body_html}</div>\n"
            parts = inline_parts_for(original, referenced_cids(body_html))
        elif body_text.strip():
            html += _plain_text_as_html(body_text) + "\n"
    return Quote(text=text, html=html, inline_parts=parts)


# --- placing a quote --------------------------------------------------------


def insert_before_body_end(body_html: str, block: str) -> str:
    """Insert ``block`` before the last ``</body>``, else append it.

    Searched on the original string: a ``.lower()`` copy can change length
    (U+0130) and put the offset mid-tag.
    """
    matches = list(_CLOSING_BODY_RE.finditer(body_html))
    if matches:
        idx = matches[-1].start()
        return body_html[:idx] + block + body_html[idx:]
    return body_html + block


def append_text_quote(body_text: str, quote_text: str) -> str:
    return body_text.rstrip() + "\n\n" + quote_text.lstrip("\n")


def append_html_quote(body_html: str, quote_html: str) -> str:
    return insert_before_body_end(body_html, "\n<br>\n" + quote_html)


def attach_inline_parts(msg: EmailMessage, parts: list[EmailMessage]) -> int:
    """Add ``parts`` to ``msg``'s HTML part as ``multipart/related`` images.

    Content-ID and filename are kept, so ``src="cid:…"`` in the quoted HTML
    still resolves. Returns how many were added.
    """
    if not parts:
        return 0
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is None:
        return 0
    added = 0
    for part in parts:
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        maintype, _, subtype = part.get_content_type().partition("/")
        if not subtype:
            maintype, subtype = "application", "octet-stream"
        html_part.add_related(
            payload, maintype=maintype, subtype=subtype,
            cid=str(part["Content-ID"]).strip(), filename=part.get_filename() or None,
            # Explicit: with a filename the email library would otherwise
            # mark it "attachment" and every client would list the logo of
            # the quoted signature as a file attached to the reply.
            disposition="inline",
        )
        added += 1
    return added


# --- finding the quote in an existing body -----------------------------------


def signature_text(cfg, acct) -> str:
    """The account's signature as plain text, or "" (never raises).

    Only used so the detection never takes a line of the signature itself
    (say, an underscore rule) for the start of a quote.
    """
    try:
        sig = _sig.load_signature(cfg, acct)
    except (_sig.ValidationError, OSError, RuntimeError):
        return ""
    if sig is None:
        return ""
    return sig.text or _sig.normalize_text_signature(_sig._html_visible_text(sig.html or ""))


def split_text(body: str, own_address: str | None = None, sig_text: str = "") -> tuple[str, str]:
    """(the caller's own text, the quoted thread) of a plain-text body.

    Same detection the signature placement uses: only structures mail
    clients write (Outlook's rule + From/Sent/Subject block, "-----Original
    Message-----"), never prose.
    """
    return _sig._split_text_quote(body, sig_text, own_address)


def split_html(body_html: str) -> tuple[str, str]:
    """(the caller's own HTML, the quoted thread) of an HTML body.

    The quote runs from its marker to the last ``</body>``; the closing tags
    stay with the caller's part so it remains a well-formed document. A rule
    right before the marker goes with the quote.
    """
    start = _sig._html_quote_start(body_html)
    if start is None:
        return body_html, ""
    window = max(0, start - 600)
    hr = _TRAILING_HR_RE.search(body_html, window, start)
    if hr:
        start = hr.start()
    closings = [m for m in _CLOSING_BODY_RE.finditer(body_html, start)]
    end = closings[-1].start() if closings else len(body_html)
    return body_html[:start] + body_html[end:], body_html[start:end]


def plain_quote_as_html(text_quote: str) -> str:
    """HTML for a quote found only in a plain-text body."""
    return _plain_text_as_html(text_quote) + "\n"


def text_variants(quote: Quote) -> list[str]:
    """How a draft's quote can read when an agent gets it back as text.

    ``get_email`` returns the text/plain part, or the HTML rendered as text
    for an HTML-only draft (no underscore rule there).
    """
    from .imap_client import _html_to_text  # local: avoid a cycle

    variants = [quote.text]
    lines = quote.text.lstrip("\n").split("\n", 1)
    if lines and _sig._TEXT_RULE_RE.match(lines[0]):
        variants.append(lines[1] if len(lines) > 1 else "")
    if quote.html:
        variants.append(_html_to_text(quote.html))
    return [v for v in variants if v.strip()]


_QUOTE_PREFIX_RE = re.compile(r"^\s*(?:>\s?)+")


def _line_fp(line: str) -> str:
    """Fingerprint of one line, '>' quote markers ignored (Gmail, Apple Mail)."""
    return _sig._fingerprint(_QUOTE_PREFIX_RE.sub("", line))


def _text_fp(text: str) -> str:
    return " ".join(fp for fp in (_line_fp(line) for line in text.split("\n")) if fp)


def find_quote_copy(body: str, variants: list[str]) -> tuple[int | None, str]:
    """Line where a copy of a quote starts in ``body``, and what kind of copy.

    * ``"pasted"`` — from that line on, ``body`` is the quote itself or a
      truncated copy of it (``get_email`` cuts long bodies anywhere).
    * ``"edited"`` — ``body`` carries the quote's first characters but then
      differs from every variant.
    * ``"none"`` (index ``None``) — no copy. Text that merely looks like a
      quote (a header block of some other message) is not a copy.
    """
    quotes = [q for q in (_text_fp(v) for v in variants) if q]
    if not quotes:
        return None, "none"
    longest = max(len(q) for q in quotes)
    lines = body.split("\n")
    fps = [_line_fp(line) for line in lines]
    # Offset of each line in the joined fingerprint of the whole body, so a
    # tail is a slice, not a re-join per candidate.
    offsets: list[int] = []
    parts: list[str] = []
    length = 0
    for fp in fps:
        offsets.append(length)
        if fp:
            parts.append(fp)
            length += len(fp) + 1
    joined = " ".join(parts)
    checked = 0
    for i, fp in enumerate(fps):
        if not fp or not any(q.startswith(fp) for q in quotes):
            continue
        checked += 1
        if checked > _MAX_CANDIDATES:
            break
        tail_len = len(joined) - offsets[i]
        if _MATCH_MIN <= tail_len <= longest:
            tail = joined[offsets[i]:]
            if any(q.startswith(tail) for q in quotes):
                return i, "pasted"
        head = joined[offsets[i]:offsets[i] + _IDENT_LEN]
        if len(head) == _IDENT_LEN and any(q[:_IDENT_LEN] == head for q in quotes):
            return i, "edited"
    return None, "none"


def strip_pasted_quote(body: str, variants: list[str]) -> tuple[str, str]:
    """Cut a pasted copy of a draft's quote off the end of ``body``.

    Returns ``(body, status)`` with the statuses of :func:`find_quote_copy`.
    Only a ``"pasted"`` copy is cut (the caller re-appends the complete
    quote); an ``"edited"`` one was changed on purpose and the body is
    returned untouched, as it is when there is no copy at all.
    """
    index, status = find_quote_copy(body, variants)
    if status == "pasted" and index is not None:
        return "\n".join(body.split("\n")[:index]).rstrip(), status
    return body, status


def strip_pasted_html_quote(body_html: str, quote_html: str) -> tuple[str, str]:
    """HTML counterpart of :func:`strip_pasted_quote`, same statuses.

    The quote in ``body_html`` is found by structure and compared with the
    draft's by visible text.
    """
    from .imap_client import _html_to_text  # local: avoid a cycle

    own, found = split_html(body_html)
    if not found:
        return body_html, "none"
    mine = _text_fp(_html_to_text(found))
    theirs = _text_fp(_html_to_text(quote_html))
    if len(mine) >= _MATCH_MIN and theirs.startswith(mine):
        return own, "pasted"
    if len(mine) >= _IDENT_LEN and mine[:_IDENT_LEN] == theirs[:_IDENT_LEN]:
        return body_html, "edited"
    return body_html, "none"
