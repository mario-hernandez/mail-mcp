"""Pydantic input schemas for MCP tools.

Keeping schema definitions out of the tool-handler files makes it easy to
audit the full external surface of the server in one place.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field, model_validator


class _AccountScoped(BaseModel):
    account: str | None = Field(
        default=None,
        description="Account alias. Defaults to the configured default account.",
    )


class ListFoldersInput(_AccountScoped):
    pattern: str | None = Field(
        default=None,
        description=(
            "IMAP LIST pattern. Defaults to '*' (everything). "
            "Use '%' to list only top-level folders, 'INBOX/%' to list children of INBOX, etc."
        ),
        max_length=255,
    )
    subscribed_only: bool = Field(
        default=False,
        description="If true, list only mailboxes the user has subscribed to.",
    )


class SearchInput(_AccountScoped):
    mailbox: str = Field(
        default="INBOX",
        description="IMAP mailbox to search in.",
        max_length=255,
    )
    limit: int = Field(
        default=50, ge=1, le=500,
        description="Maximum number of headers to return in this page.",
    )
    offset: int = Field(
        default=0, ge=0, le=10_000,
        description="Skip this many matches before returning; use for pagination.",
    )
    unseen: bool | None = Field(default=None, description="True for UNSEEN, False for SEEN.")
    flagged: bool | None = Field(default=None, description="True for FLAGGED, False for UNFLAGGED.")
    from_: str | None = Field(default=None, alias="from", description="Match the From header.")
    to: str | None = Field(default=None, description="Match the To header.")
    subject: str | None = Field(default=None, description="Match a substring in the Subject.")
    body_contains: str | None = Field(default=None, description="Match a substring in the body.")
    since: date | None = Field(default=None, description="Only messages received on or after this date.")
    before: date | None = Field(default=None, description="Only messages received before this date.")

    model_config = {"populate_by_name": True}


class GetEmailInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255)
    uid: int = Field(ge=1)
    max_chars: int = Field(default=16_000, ge=100, le=64_000)


class GetEmailRawInput(_AccountScoped):
    """Inputs for ``get_email_raw`` — escape hatch for unusual MIME structures.

    Returns the message's full RFC822 source (decoded as UTF-8 with replace
    fallback) wrapped in the untrusted-content envelope. Use when
    ``get_email`` returns an empty body or ``list_attachments`` is missing
    parts you can see in the user's mail client — most often forwarded
    messages embedded as ``message/rfc822``.
    """

    mailbox: str = Field(default="INBOX", max_length=255)
    uid: int = Field(ge=1)
    max_bytes: int = Field(default=256_000, ge=1_000, le=2_000_000)


class ListAttachmentsInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255)
    uid: int = Field(ge=1)


class DownloadAttachmentInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255)
    uid: int = Field(ge=1)
    index: int = Field(ge=0)
    filename: str = Field(min_length=1, max_length=255)


class SaveDraftInput(_AccountScoped):
    to: list[str] = Field(min_length=1, max_length=50)
    subject: str = Field(max_length=998)
    body: str = Field(max_length=200_000)
    body_html: str | None = Field(
        default=None,
        max_length=500_000,
        description=(
            "HTML body. When set, the message is built as "
            "multipart/alternative with `body` as the text/plain fallback "
            "for clients that don't render HTML — so `body` should carry a "
            "real plain-text version of the same content, not be empty. "
            "When omitted the message stays text/plain exactly as before. "
            "Do NOT put HTML in `body`: it would deliver as raw source."
        ),
    )
    cc: list[str] | None = None
    bcc: list[str] | None = Field(
        default=None,
        description=(
            "Blind-carbon-copy recipients. NOTE: on the DRAFT tools "
            "(save_draft / reply_draft / forward_draft) BCC is deliberately "
            "NOT persisted — IMAP drafts with a Bcc header break threading on "
            "some providers, and the user re-enters BCC in their mail client "
            "at send time. The save_draft response echoes a 'bcc_dropped' note "
            "when you pass it so this is visible. BCC IS honoured by send_email "
            "(added as envelope recipients, never as a header)."
        ),
    )
    include_signature: bool | None = Field(
        default=None,
        description=(
            "Add the account's signature (see get_account_info → signature)? "
            "If the account has one and its mode is 'ask' (the default), ask "
            "the user and pass true or false — omitting it is rejected with "
            "SIGNATURE_CHOICE_REQUIRED and nothing is saved or sent. Mode "
            "'auto' defaults to true. No signature: leave it out. The HTML "
            "signature goes into body_html and the text one, after a '-- ' "
            "line, into body — pass body_html to get the rich signature. "
            "Not added twice if your text already ends with it; false never "
            "adds it (and does not remove one already in the body you pass — "
            "the response then says 'still_present')."
        ),
    )
    in_reply_to: str | None = None
    references: list[str] | None = None
    attachments: list[AttachmentSpec] | None = Field(
        default=None,
        description="Files to attach from local disk. Each path must resolve under an allowed directory.",
    )


class SendEmailInput(SaveDraftInput):
    confirm: bool = Field(
        default=False,
        description="Must be true to actually send. Acts as an explicit guard.",
    )


class AttachmentSpec(BaseModel):
    path: str = Field(
        min_length=1, max_length=4096,
        description="Absolute path to the file to attach. Must resolve under an allowed directory.",
    )
    filename: str | None = Field(
        default=None, max_length=255,
        description="Override the filename shown in the email (defaults to the path's basename).",
    )
    content_type: str | None = Field(
        default=None, max_length=255,
        description="MIME type override. When omitted it is inferred from the filename.",
    )
    raw_passthrough: bool = Field(
        default=False,
        description=(
            "Forensic mode: send the file's bytes byte-for-byte, no parsing. "
            "Useful when SHA-256 byte-identity matters (chain-of-custody, "
            "eIDAS sealing, evidence preservation). Forces "
            "``application/octet-stream`` with base64 CTE regardless of the "
            "file's actual type — Python and most mail libraries "
            "re-canonicalize ``message/rfc822`` and other structured parts "
            "on parse, which would break the byte-identity guarantee. The "
            "recipient receives opaque bytes they can save and hash against "
            "the original. Default ``False`` keeps semantic content types "
            "(``.eml`` arrives as ``message/rfc822`` and renders as a "
            "forwarded message, etc.)."
        ),
    )


class ListAccountsInput(BaseModel):
    pass


class AccountInfoInput(_AccountScoped):
    pass


class SpecialFoldersInput(_AccountScoped):
    pass


class GetQuotaInput(_AccountScoped):
    folder: str = Field(default="INBOX", max_length=255)


class CopyEmailInput(_AccountScoped):
    source: str = Field(default="INBOX", max_length=255)
    destination: str = Field(max_length=255)
    uids: list[int] = Field(min_length=1, max_length=100)


class GetThreadInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255)
    uid: int = Field(ge=1, description="Any UID belonging to the target thread.")
    max_messages: int = Field(default=20, ge=1, le=50)
    since_days: int = Field(default=90, ge=1, le=365)


class ListDraftsInput(_AccountScoped):
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0, le=10_000)


class UpdateDraftInput(_AccountScoped):
    mailbox: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "Mailbox holding the draft. Defaults to the account's "
            "drafts mailbox auto-detected via SPECIAL-USE (so localised "
            "names like ``Borradores`` / ``Brouillons`` / ``Entwürfe`` "
            "work without explicit configuration). Pass an explicit "
            "value to override."
        ),
    )
    uid: int = Field(ge=1)
    to: list[str] | None = None
    cc: list[str] | None = None
    subject: str | None = Field(default=None, max_length=998)
    body: str | None = Field(default=None, max_length=200_000)
    body_html: str | None = Field(
        default=None,
        max_length=500_000,
        description=(
            "New HTML body. Requires `body` (the plain-text alternative) in "
            "the same call. When both `body` and `body_html` are omitted the "
            "original draft's body — including an existing HTML alternative — "
            "is preserved unchanged."
        ),
    )
    in_reply_to: str | None = None
    references: list[str] | None = None
    attachments: list[AttachmentSpec] | None = Field(
        default=None,
        description=(
            "Attachment policy. Omit (default) to PRESERVE the original "
            "draft's attachments unchanged. Pass a list of specs to REPLACE "
            "the attachments with the new set. Pass an empty list ``[]`` to "
            "explicitly clear all attachments."
        ),
    )
    include_signature: bool | None = Field(
        default=None,
        description=(
            "Only valid together with body (rejected otherwise). Add the "
            "account's signature to the new body? In mode 'ask' (the "
            "default) pass the same choice the user made for this draft — "
            "omitting it is rejected with SIGNATURE_CHOICE_REQUIRED; mode "
            "'auto' defaults to true. Not added twice if the body already "
            "ends with it; to remove it, pass the body with the signature "
            "deleted and false. A preserved body is left exactly as it was."
        ),
    )
    preserve_message_id: bool = Field(
        default=True,
        description="Keep the original Message-ID so threaded replies still reference it.",
    )
    keep_quote: bool = Field(
        default=True,
        description=(
            "When the draft carries a quoted thread (a reply_draft, or a "
            "reply written in Outlook / Gmail / Apple Mail), keep that quote "
            "below the new body. Pass only your own new text in `body`; a "
            "quote pasted into it (e.g. read back with get_email, possibly "
            "truncated) is replaced by the draft's complete one. Set false "
            "to replace the whole body, quote included."
        ),
    )


class SendDraftInput(_AccountScoped):
    mailbox: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "Mailbox holding the draft. Defaults to the account's drafts "
            "mailbox auto-detected via SPECIAL-USE."
        ),
    )
    uid: int = Field(ge=1)
    confirm: bool = Field(default=False, description="Must be true to actually send.")


class ReplyDraftInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255, description="Mailbox holding the original message.")
    uid: int = Field(ge=1, description="UID of the original message within the mailbox.")
    body: str = Field(
        max_length=200_000,
        description=(
            "Only YOUR reply text. Do not paste the previous message: the "
            "server quotes the whole thread below it (include_original_quote)."
        ),
    )
    body_html: str | None = Field(
        default=None,
        max_length=500_000,
        description=(
            "HTML reply body. When set, the reply is multipart/alternative "
            "with `body` as the text/plain fallback. Optional even for HTML "
            "threads: when the original is HTML and you pass only `body`, "
            "the reply is written in HTML from your text, like Outlook does. "
            "The quoted thread goes into both alternatives automatically."
        ),
    )
    reply_all: bool = Field(
        default=False,
        description="If true, address all recipients of the original (minus your own address).",
    )
    extra_to: list[str] | None = Field(default=None, description="Extra recipients to append to the reply's To field.")
    cc: list[str] | None = Field(default=None, description="Explicit Cc list when reply_all is false.")
    include_original_quote: bool = Field(
        default=True,
        description=(
            "Quote the previous message below your reply, Outlook-style: a "
            "rule, its From / Sent / To / Cc / Subject block and its whole "
            "body (HTML with inline images, or plain text), which carries "
            "the earlier thread — so the recipient keeps the entire "
            "conversation. Built server-side; never returned to you. Set "
            "false only for a fresh message without history."
        ),
    )
    include_signature: bool | None = Field(
        default=None,
        description=(
            "Add the account's signature after your text and before the "
            "quoted thread, like Outlook? If the account has one in mode "
            "'ask' (the default), ask the user and pass true or false "
            "(SIGNATURE_CHOICE_REQUIRED otherwise); mode 'auto' defaults to "
            "true. Never added twice. Pass body_html for the rich signature."
        ),
    )


class ForwardDraftInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255, description="Mailbox holding the original message.")
    uid: int = Field(ge=1, description="UID of the message to forward.")
    to: list[str] = Field(min_length=1, max_length=50, description="Recipients of the forward.")
    comment: str = Field(
        default="",
        max_length=50_000,
        description="Optional note prepended as the forward's body. The original is attached as message/rfc822.",
    )
    comment_html: str | None = Field(
        default=None,
        max_length=500_000,
        description=(
            "HTML version of comment. When set, the forward's body is "
            "multipart/alternative with comment as the text/plain fallback."
        ),
    )
    include_signature: bool | None = Field(
        default=None,
        description=(
            "Add the account's signature to the comment? If the account has "
            "one in mode 'ask' (the default), ask the user and pass true or "
            "false (SIGNATURE_CHOICE_REQUIRED otherwise); mode 'auto' "
            "defaults to true. Never added twice. Pass comment_html for the "
            "rich signature."
        ),
    )
    cc: list[str] | None = None
    bcc: list[str] | None = None


class MoveEmailInput(_AccountScoped):
    source: str = Field(default="INBOX", max_length=255)
    destination: str = Field(max_length=255)
    uids: list[int] = Field(min_length=1, max_length=100)


class MarkFlagsInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255)
    uids: list[int] = Field(min_length=1, max_length=100)
    mark_read: bool | None = None
    mark_flagged: bool | None = None

    @model_validator(mode="after")
    def _require_at_least_one_flag(self) -> MarkFlagsInput:
        # Reject the no-op call (both flags None) at the boundary instead of
        # round-tripping to IMAP and returning a confident affected-count for
        # an operation that changed nothing.
        if self.mark_read is None and self.mark_flagged is None:
            raise ValueError(
                "mark_emails requires at least one of mark_read / mark_flagged "
                "to be set (true to add the flag, false to clear it). Both "
                "were omitted, which would be a no-op."
            )
        return self


class CreateFolderInput(_AccountScoped):
    mailbox: str = Field(max_length=255, description="Folder path to create (e.g. 'Archive/2026').")


class RenameFolderInput(_AccountScoped):
    old_name: str = Field(max_length=255, description="Existing folder path to rename.")
    new_name: str = Field(max_length=255, description="New folder path.")


class DeleteFolderInput(_AccountScoped):
    mailbox: str = Field(max_length=255, description="Folder path to delete.")
    confirm: bool = Field(
        default=False,
        description=(
            "Required when the folder still contains messages. Deleting a non-empty "
            "folder is irreversible on most IMAP providers; treat with care."
        ),
    )


class DeleteEmailInput(_AccountScoped):
    mailbox: str = Field(default="INBOX", max_length=255)
    uids: list[int] = Field(min_length=1, max_length=100)
    permanent: bool = Field(
        default=False,
        description=(
            "When false (default) messages are moved to Trash. When true the "
            "messages are expunged and cannot be recovered; additionally the "
            "server must be started with MAIL_MCP_ALLOW_PERMANENT_DELETE=true."
        ),
    )
    confirm: bool = Field(default=False)
