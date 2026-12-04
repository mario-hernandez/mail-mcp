"""Draft creation tools — the preferred write path.

Creating a draft is the safest mutating operation offered by this server: the
message lands in the user's Drafts mailbox where a human reviews and sends it
from their own email client. Any automation built on top of this server should
prefer ``save_draft`` / ``reply_draft`` / ``forward_draft`` over
``send_email`` wherever possible.
"""

from __future__ import annotations

from .. import imap_client, quoting, smtp_client
from ..config import AccountModel, Config
from ..credentials import resolve_auth
from ..safety.attachments import resolve_many
from ..safety.validation import ValidationError
from ..signatures import sign_body
from .schemas import (
    ForwardDraftInput,
    ReplyDraftInput,
    SaveDraftInput,
    SendDraftInput,
    UpdateDraftInput,
)

_SIGNATURE_STILL_PRESENT_NOTE = (
    "include_signature=false: mail-mcp did not add the signature, but the body "
    "you passed already contains the account's signature text (possibly inside "
    "quoted material). Remove it from your own text if the message must go "
    "without it."
)


def _signature_fields(status: str) -> dict:
    fields = {"signature": status}
    if status == "still_present":
        fields["signature_note"] = _SIGNATURE_STILL_PRESENT_NOTE
    return fields


_HTML_IN_BODY_WARNING = (
    "body looks like HTML but the message was built as text/plain — the "
    "recipient will see raw markup. Pass the HTML in body_html (and a "
    "plain-text version in body) to have it rendered."
)


def _drafts_mailbox_strict(
    client, account: AccountModel, override: str | None, *, tool: str,
) -> str:
    """Resolve the drafts mailbox and refuse caller-supplied non-drafts overrides.

    ``update_draft`` and ``send_draft`` both end with a permanent delete
    of the source UID. Without this check, a caller (or a prompt-injected
    model on a default-visible draft tool) could pass
    ``mailbox="INBOX"`` plus an arbitrary UID and the handler would
    happily APPEND a copy to Drafts and then UID-expunge the original
    from INBOX — bypassing ``MAIL_MCP_WRITE_ENABLED``,
    ``MAIL_MCP_ALLOW_PERMANENT_DELETE``, and the per-call ``confirm=true``
    that ``delete_emails`` requires for the same primitive. That is a
    trust-boundary violation in a tool the user expects to operate
    only on drafts.

    The strict resolution: always derive the drafts mailbox from server
    state (SPECIAL-USE \\Drafts → configured value → localised list).
    If the caller provided ``override``, it must equal that resolved
    name; anything else raises :class:`ValidationError` with a clear
    explanation. Pre-flight fails before any IMAP fetch / append /
    delete, so a rejected call mutates nothing.
    """
    resolved = imap_client.resolve_drafts_mailbox(client, account)
    if override is not None and override != resolved:
        raise ValidationError(
            f"{tool} only operates on the account's drafts mailbox. "
            f"Resolved drafts mailbox is {resolved!r}; got "
            f"mailbox={override!r}. Pass mailbox=None (the default) to "
            "let the server-side SPECIAL-USE detection pick the right "
            "folder, or pass exactly the resolved name above."
        )
    return resolved


def save_draft(cfg: Config, params: SaveDraftInput) -> dict:
    acct = cfg.account(params.account)
    creds = resolve_auth(acct)
    attachments = resolve_many(params.attachments) if params.attachments else []
    signed = sign_body(cfg, acct, params.include_signature, params.body, params.body_html)
    msg = smtp_client.build_message(
        from_addr=acct.email,
        to=params.to,
        cc=params.cc,
        subject=params.subject,
        body_text=signed.text,
        in_reply_to=params.in_reply_to,
        references=params.references,
        attachments=attachments,
        body_html=signed.html,
    )
    # BCC is deliberately not persisted on a draft: the user's mail client
    # will re-enter BCC at send time. Drafts with BCC headers break some
    # providers' threading.
    with imap_client.connect(acct, creds) as c:
        drafts_mailbox, draft_uid = imap_client.save_draft(
            c, account=acct, message_bytes=bytes(msg),
        )
    response = {
        "account": acct.alias,
        "mailbox": drafts_mailbox,
        "uid": int(draft_uid),
        "message_id": msg["Message-ID"],
        # Derived from the resolved attachments actually attached, not the
        # raw input — mirrors send_email so a caller can verify what shipped.
        "attachments": [
            {"filename": a.filename, "size": a.size, "content_type": a.content_type}
            for a in attachments
        ],
    }
    if params.bcc:
        # BCC is intentionally not persisted on a draft (see above). Surface
        # that explicitly so the caller never assumes the BCC was stored.
        response["bcc_dropped"] = list(params.bcc)
        response["note"] = (
            "BCC was not persisted on the draft (re-enter it at send time). "
            "Use send_email if you need BCC delivered now."
        )
    if not params.body_html and smtp_client.looks_like_html(params.body):
        response["html_warning"] = _HTML_IN_BODY_WARNING
    response.update(_signature_fields(signed.status))
    return response


def reply_draft(cfg: Config, params: ReplyDraftInput) -> dict:
    import email as _email
    import email.policy as _policy

    acct = cfg.account(params.account)
    # Sign the caller's text BEFORE the builder appends the quoted thread, so
    # the signature sits between the reply and the quote — and before
    # connecting, so an undecided signature (SIGNATURE_CHOICE_REQUIRED) is
    # caught without touching the server in the usual case. (An image-only
    # signature can only apply to the HTML part, so a plain-text reply that
    # turns into HTML below raises it after connecting; nothing is saved.)
    signed = sign_body(cfg, acct, params.include_signature, params.body, params.body_html)
    creds = resolve_auth(acct)
    html_from_text = False
    with imap_client.connect(acct, creds) as c:
        raw, headers = imap_client.fetch_raw_message(
            c, mailbox=params.mailbox, uid=params.uid,
        )
        original = _email.message_from_bytes(raw, policy=_policy.default)
        if (
            params.include_original_quote
            and not params.body_html
            and not smtp_client.looks_like_html(params.body)
            and quoting.original_bodies(original)[1] is not None
        ):
            # Answering an HTML message: reply in HTML like Outlook does, so
            # the quoted thread keeps its formatting and images. Same signing
            # decision as above; the HTML part gets the rich signature.
            signed = sign_body(
                cfg, acct, params.include_signature, params.body,
                quoting.text_to_html(params.body),
            )
            html_from_text = True
        msg = smtp_client.build_reply_message(
            from_addr=acct.email,
            original_headers=headers,
            body_text=signed.text,
            extra_to=params.extra_to,
            cc=params.cc,
            reply_all=params.reply_all,
            include_original_quote=params.include_original_quote,
            body_html=signed.html,
            original=original,
        )
        drafts_mailbox, draft_uid = imap_client.save_draft(
            c, account=acct, message_bytes=bytes(msg),
        )
    response = {
        "account": acct.alias,
        "mailbox": drafts_mailbox,
        "uid": int(draft_uid),
        "message_id": msg["Message-ID"],
        "in_reply_to": msg.get("In-Reply-To"),
        "subject": msg.get("Subject"),
        "quoted_thread": params.include_original_quote,
        **_signature_fields(signed.status),
    }
    if html_from_text:
        response["html_from_text"] = True
    if not params.body_html and smtp_client.looks_like_html(params.body):
        response["html_warning"] = _HTML_IN_BODY_WARNING
    return response


def update_draft(cfg: Config, params: UpdateDraftInput) -> dict:
    """Replace a draft in place via APPEND-then-DELETE.

    IMAP has no UPDATE. The safe ordering is: build the new message, APPEND
    it (new UID), only then mark the old UID deleted and expunge. A failure
    in the APPEND step leaves the original draft untouched; a failure in the
    delete step leaves a harmless duplicate rather than data loss.

    Attachment semantics:

    * ``attachments`` omitted (``None``) — the original draft's attachments
      are carried over unchanged. This matches the implicit "preserve"
      behaviour that ``preserve_message_id`` / ``in_reply_to`` already use
      for header-bound fields.
    * ``attachments=[]`` — explicitly clear all attachments.
    * ``attachments=[spec, ...]`` — replace the attachment set with the
      supplied list.
    """
    import email as _email
    import email.policy as _policy

    acct = cfg.account(params.account)
    creds = resolve_auth(acct)
    with imap_client.connect(acct, creds) as c:
        mailbox = _drafts_mailbox_strict(c, acct, params.mailbox, tool="update_draft")
        raw, headers = imap_client.fetch_raw_message(
            c, mailbox=mailbox, uid=params.uid,
        )
        original = _email.message_from_bytes(raw, policy=_policy.default)
        if params.to is not None:
            new_to = params.to
        else:
            # getaddresses, not split(","): preserve recipients whose display
            # name contains a comma when carrying them over from the draft.
            new_to = imap_client._header_addresses(original.get("To", ""))
        if params.cc is not None:
            new_cc = params.cc
        else:
            extracted_cc = imap_client._header_addresses(original.get("Cc", ""))
            new_cc = extracted_cc or None
        new_subject = params.subject if params.subject is not None else original.get("Subject", "")
        if params.include_signature is not None and params.body is None:
            raise ValidationError(
                "include_signature only applies when you pass body (a preserved body "
                "is left exactly as it was). To add the signature, pass the draft's "
                "body (from get_email) with include_signature=true; to remove it, pass "
                "the body with the signature deleted and include_signature=false."
            )
        if params.body_html and params.body is None:
            raise ValidationError(
                "body_html requires body in the same call: body is the "
                "plain-text alternative of the multipart/alternative pair. "
                "Omit both to preserve the original draft's body."
            )
        # Default to a plain-text body. When preserving the original body
        # (params.body is None), keep whatever the draft actually had: both
        # alternatives of a multipart/alternative draft (as produced by
        # save_draft with body_html), an HTML-only body (common from Outlook /
        # Apple Mail / Thunderbird), or plain text. Anything less silently
        # loses content — append-then-delete makes that loss permanent.
        new_body_subtype = "plain"
        new_body_html = params.body_html
        signature_status = None
        kept = None
        quote_status = None
        if params.body is not None:
            # A replaced body is a freshly written message: sign it like
            # save_draft would (idempotent, so a body read back from a signed
            # draft is not signed twice). A preserved body is left untouched.
            # In "ask" mode an undecided replacement is rejected like any other
            # write: the decision is the user's, never inferred from the old
            # draft (its content cannot tell a declined signature from one
            # inside quoted text). The agent passes the choice the user made.
            body_text, body_html = params.body, params.body_html
            text_status = html_status = "none"
            if params.keep_quote:
                kept, had_html = _existing_quote(cfg, acct, original)
            if kept is not None:
                # The caller writes only the new text; the draft's quote is put
                # back whole below it. A copy of that quote pasted into the new
                # body (read back with get_email, maybe truncated) is cut
                # first; anything else in the body is the caller's and stays.
                body_text, text_status = quoting.strip_pasted_quote(
                    body_text, quoting.text_variants(kept),
                )
                quote_html = kept.html or quoting.plain_quote_as_html(kept.text)
                if body_html:
                    body_html, html_status = quoting.strip_pasted_html_quote(body_html, quote_html)
                elif (kept.html or had_html) and not smtp_client.looks_like_html(body_text):
                    body_html = quoting.text_to_html(body_text)
                    html_status = text_status
            signed = sign_body(cfg, acct, params.include_signature, body_text, body_html)
            new_body, new_body_html = signed.text, signed.html
            signature_status = signed.status
            if kept is not None:
                if text_status != "edited":
                    new_body = quoting.append_text_quote(new_body, kept.text)
                if new_body_html and html_status != "edited":
                    new_body_html = quoting.append_html_quote(new_body_html, quote_html)
                quote_status = "yours" if "edited" in (text_status, html_status) else "kept"
        else:
            # _safe_get_content, never .get_content(): drafts written by other
            # clients can declare unknown/malformed charsets (LookupError),
            # and a crash here would make the draft un-updatable forever.
            preserved_plain = original.get_body(preferencelist=("plain",))
            preserved_html = original.get_body(preferencelist=("html",))
            if preserved_plain is not None:
                new_body = imap_client._safe_get_content(preserved_plain)
                if preserved_html is not None:
                    new_body_html = imap_client._safe_get_content(preserved_html)
            elif preserved_html is not None:
                new_body = imap_client._safe_get_content(preserved_html)
                new_body_subtype = "html"
            else:
                new_body = ""
        in_reply_to = params.in_reply_to if params.in_reply_to is not None else original.get("In-Reply-To")
        references = params.references if params.references is not None else (
            original.get("References", "").split() or None
        )
        new_attachments = (
            resolve_many(params.attachments) if params.attachments else []
        )
        msg = smtp_client.build_message(
            from_addr=acct.email,
            to=new_to,
            cc=new_cc,
            subject=new_subject,
            body_text=new_body,
            in_reply_to=in_reply_to,
            references=references,
            attachments=new_attachments,
            body_subtype=new_body_subtype,
            body_html=new_body_html,
        )
        # Inline images of a kept quote travel with its HTML (related parts),
        # whatever the caller asked for the attachments.
        quote_images = (
            quoting.inline_parts_for(original, quoting.referenced_cids(new_body_html))
            if kept is not None and new_body_html else []
        )
        quoting.attach_inline_parts(msg, quote_images)
        if params.attachments is None:
            # Preserve the original's attachments — caller did not opt in to
            # a replacement set. Empty list means "explicitly clear", which
            # is honoured by passing ``[]`` to ``resolve_many`` above.
            smtp_client.carry_over_attachments(
                original, msg, skip=set(map(id, quote_images)),
            )
        if params.preserve_message_id and original.get("Message-ID"):
            del msg["Message-ID"]
            msg["Message-ID"] = original["Message-ID"]
        new_drafts_mailbox, new_uid = imap_client.save_draft(
            c, account=acct, message_bytes=bytes(msg),
        )
        warning = _delete_old_draft_uid_safely(
            c, mailbox=mailbox, uid=params.uid, trash_mailbox=acct.trash_mailbox,
        )
    response = {
        "account": acct.alias,
        "mailbox": new_drafts_mailbox,
        "old_uid": params.uid,
        "new_uid": int(new_uid),
        "message_id": msg["Message-ID"],
    }
    if signature_status is not None:
        response.update(_signature_fields(signature_status))
    if quote_status == "kept":
        response["quote"] = "kept"
    elif quote_status == "yours":
        response["quote"] = "yours"
        response["note"] = (
            "The body you passed carries its own copy of the draft's quoted "
            "thread that differs from it, so it was kept exactly as you sent "
            "it. To edit only your text, pass just your new text and the "
            "draft's full quote is put back below it."
        )
    if warning:
        response["warning"] = warning
    return response


def _existing_quote(cfg: Config, acct: AccountModel, draft) -> tuple[quoting.Quote | None, bool]:
    """(the quoted thread already in ``draft``, whether the draft had HTML)."""
    text_part = draft.get_body(preferencelist=("plain",))
    html_part = draft.get_body(preferencelist=("html",))
    text = imap_client._safe_get_content(text_part) if text_part is not None else ""
    html = imap_client._safe_get_content(html_part) if html_part is not None else ""
    text_quote = (
        quoting.split_text(text, acct.email, quoting.signature_text(cfg, acct))[1]
        if text.strip() else ""
    )
    html_quote = quoting.split_html(html)[1] if html.strip() else ""
    if html_quote.strip():
        # A draft from another client styles its quote from <head> (Outlook's
        # MsoNormal rules); the head is replaced, so the rules travel with it.
        html_quote += quoting.head_styles(html)
    if not text_quote.strip() and not html_quote.strip():
        return None, html_part is not None
    if not text_quote.strip() and text.strip():
        # The HTML quote is known; find where the same thread starts in the
        # text part ('>'-quoted by Gmail / Apple Mail, a rule-less block by
        # Outlook desktop — shapes the structural detection leaves alone).
        index, _status = quoting.find_quote_copy(
            text, [imap_client._html_to_text(html_quote)],
        )
        if index is not None:
            text_quote = "\n".join(text.split("\n")[index:])
    if not text_quote.strip():
        text_quote = quoting.TEXT_RULE + "\n" + imap_client._html_to_text(html_quote)
    return quoting.Quote(text=text_quote, html=html_quote), html_part is not None


def _delete_old_draft_uid_safely(
    client, *, mailbox: str, uid: int, trash_mailbox: str,
) -> str | None:
    """Delete the previous draft UID, falling back to mark-deleted on no-UIDPLUS.

    ``update_draft`` and ``send_draft`` both APPEND a new copy and then
    have to remove the old UID. Bare ``EXPUNGE`` would risk wiping
    unrelated ``\\Deleted``-flagged messages in the same folder, and the
    safe ``UID EXPUNGE`` requires RFC 4315 UIDPLUS. When the server does
    not advertise UIDPLUS we fall back to flagging the old UID
    ``\\Deleted`` without expunging — the user sees a duplicate the next
    time their mail client re-syncs, which is recoverable; expunging
    other people's messages is not.
    """
    try:
        imap_client.delete_uids(
            client,
            mailbox=mailbox,
            uids=[uid],
            trash_mailbox=trash_mailbox,
            permanent=True,
        )
        return None
    except imap_client.UIDPlusRequired:
        client.select_folder(mailbox, readonly=False)
        client.add_flags([uid], [b"\\Deleted"])
        return (
            f"server does not advertise UIDPLUS; the previous draft "
            f"(uid={uid}) has been flagged \\Deleted but not expunged "
            "to avoid removing unrelated messages another client may "
            "have flagged. Your mail client will hide it on next sync."
        )


def send_draft(cfg: Config, params: SendDraftInput) -> dict:
    """Send an existing draft via SMTP, then remove it from Drafts.

    Gated identically to ``send_email`` — requires both env gates plus
    ``confirm=true`` and counts against the per-account rate limit.
    """
    from .send import SendDisabled, _check_rate_limit, is_enabled

    if not is_enabled():
        raise SendDisabled(
            "send_draft is registered but disabled by env-var gate.",
            code=SendDisabled.NOT_ENABLED,
        )
    if not params.confirm:
        raise SendDisabled(
            "send_draft requires confirm=true on the call (per-tool safety, "
            "not a configuration issue).",
            code=SendDisabled.REQUIRES_CONFIRM,
        )

    import email as _email
    import email.policy as _policy
    from email.utils import getaddresses as _getaddresses

    acct = cfg.account(params.account)
    _check_rate_limit(acct.alias)
    creds = resolve_auth(acct)
    with imap_client.connect(acct, creds) as c:
        mailbox = _drafts_mailbox_strict(c, acct, params.mailbox, tool="send_draft")
        raw, _headers = imap_client.fetch_raw_message(
            c, mailbox=mailbox, uid=params.uid,
        )
        msg = _email.message_from_bytes(raw, policy=_policy.default)
        # Strip any X-* or transport headers the IMAP server added
        for hdr in ("X-Mozilla-Draft-Info", "X-Mozilla-Keys"):
            if hdr in msg:
                del msg[hdr]
        # A draft authored without a Message-ID (some clients add it only at
        # send time) would make send() return message_id=None. Inject one so
        # the response and threading always carry a real ID. ``del`` first:
        # it is a no-op when the header is absent, and clears a PRESENT-BUT-
        # EMPTY ``Message-ID:`` header — without it, assigning a second
        # Message-ID raises ValueError ("at most 1 Message-ID headers").
        if not msg.get("Message-ID"):
            from email.utils import make_msgid as _make_msgid
            del msg["Message-ID"]
            msg["Message-ID"] = _make_msgid(domain=acct.email.rsplit("@", 1)[1])
        # A draft authored in a mail client (Outlook / Apple Mail / Thunderbird)
        # can carry a Bcc header. If we left it on the message, send() would
        # (a) NOT deliver to those recipients — it builds the envelope from
        # To/Cc only — and (b) transmit the Bcc header to the To/Cc recipients,
        # leaking the blind addresses. Extract the Bcc addresses, remove every
        # Bcc header, and hand them to send() as true envelope BCC recipients.
        bcc_recipients = [
            addr for _n, addr in _getaddresses(msg.get_all("Bcc", [])) if addr
        ]
        del msg["Bcc"]
        message_id = smtp_client.send(acct, creds, msg, bcc=bcc_recipients or None)
        warning = _delete_old_draft_uid_safely(
            c, mailbox=mailbox, uid=params.uid, trash_mailbox=acct.trash_mailbox,
        )
    response: dict = {
        "account": acct.alias,
        "message_id": message_id,
        "draft_uid": params.uid,
        "status": "sent",
    }
    if warning:
        response["warning"] = warning
    return response


def forward_draft(cfg: Config, params: ForwardDraftInput) -> dict:
    acct = cfg.account(params.account)
    creds = resolve_auth(acct)
    signed = sign_body(cfg, acct, params.include_signature, params.comment, params.comment_html)
    with imap_client.connect(acct, creds) as c:
        raw, headers = imap_client.fetch_raw_message(
            c, mailbox=params.mailbox, uid=params.uid,
        )
        msg, _bcc = smtp_client.build_forward_message(
            from_addr=acct.email,
            to=params.to,
            original_headers=headers,
            original_raw=raw,
            comment=signed.text,
            cc=params.cc,
            bcc=params.bcc,
            comment_html=signed.html,
        )
        drafts_mailbox, draft_uid = imap_client.save_draft(
            c, account=acct, message_bytes=bytes(msg),
        )
    response = {
        "account": acct.alias,
        "mailbox": drafts_mailbox,
        "uid": int(draft_uid),
        "message_id": msg["Message-ID"],
        "subject": msg.get("Subject"),
        "attached": "original message attached as message/rfc822",
        **_signature_fields(signed.status),
    }
    if params.bcc:
        # BCC is not persisted on a draft (same as save_draft) — surface that
        # rather than silently dropping it, so the caller knows to re-enter it
        # at send time or use send_email.
        response["bcc_dropped"] = list(params.bcc)
        response["note"] = (
            "BCC was not persisted on the forwarded draft (re-enter it at "
            "send time). Use send_email if you need BCC delivered now."
        )
    return response
