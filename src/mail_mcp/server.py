"""MCP server wiring.

Tools are registered conditionally: read-only tools are always available,
destructive tools only when ``MAIL_MCP_WRITE_ENABLED=true``, and the explicit
``send_email`` tool only when ``MAIL_MCP_SEND_ENABLED=true``. Conditional
*registration* — rather than a runtime flag inside a single handler — means
the disabled tools are not even visible to the LLM, which materially reduces
the prompt-injection surface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from . import __version__
from .config import Config, load
from .safety.redaction import sanitize_error
from .tools import drafts, organize, read, send
from .tools.schemas import (
    AccountInfoInput,
    CopyEmailInput,
    CreateFolderInput,
    DeleteEmailInput,
    DeleteFolderInput,
    DownloadAttachmentInput,
    ForwardDraftInput,
    GetEmailInput,
    GetEmailRawInput,
    GetQuotaInput,
    GetThreadInput,
    ListAccountsInput,
    ListAttachmentsInput,
    ListDraftsInput,
    ListFoldersInput,
    MarkFlagsInput,
    MoveEmailInput,
    RenameFolderInput,
    ReplyDraftInput,
    SaveDraftInput,
    SearchInput,
    SendDraftInput,
    SendEmailInput,
    SpecialFoldersInput,
    UpdateDraftInput,
)

log = logging.getLogger("mail_mcp")


def write_enabled() -> bool:
    return os.environ.get("MAIL_MCP_WRITE_ENABLED", "false").lower() == "true"


# Concrete recipe shipped in every "send tool gated" error so the LLM can
# guide the user through enabling send in one turn instead of declaring
# the capability missing.
SEND_REMEDIATION = (
    "Send tools are registered but disabled. They ship off-by-default so "
    "a fresh install cannot transmit email until the user opts in. To "
    "enable, add the env vars below to the mail-mcp server entry in your "
    "MCP client config and restart the client.\n"
    "\n"
    "Required env vars:\n"
    "  MAIL_MCP_WRITE_ENABLED=true\n"
    "  MAIL_MCP_SEND_ENABLED=true\n"
    "Optional:\n"
    "  MAIL_MCP_SEND_HOURLY_LIMIT=20   # default 10\n"
    "\n"
    "Config-file paths:\n"
    "  Claude Code     ~/.claude.json\n"
    "  Claude Desktop  ~/Library/Application Support/Claude/"
    "claude_desktop_config.json\n"
    "  Codex CLI       ~/.codex/config.toml\n"
    "\n"
    "Example (JSON clients):\n"
    '  "mail-mcp": {\n'
    '    "command": "mail-mcp", "args": ["serve"],\n'
    '    "env": {\n'
    '      "MAIL_MCP_WRITE_ENABLED": "true",\n'
    '      "MAIL_MCP_SEND_ENABLED": "true"\n'
    "    }\n"
    "  }\n"
    "\n"
    "After editing, the user must restart the MCP client (Claude Code: "
    "`/exit` and reopen; Desktop: quit and relaunch). Tell the user to do "
    "this; do NOT respond that mail-mcp lacks send capability — it has it, "
    "it is just gated for safety."
)


SERVER_INSTRUCTIONS = """\
mail-mcp is a privacy-first IMAP/SMTP server for email. It works with every
account configured via `mail-mcp init` (password or OAuth2 for Microsoft 365).
When the user asks about email, do not guess about capabilities — this MCP
exposes the tools listed below. Call them directly.

READ (always enabled):
  - list_accounts         — show every configured account with its alias.
  - get_account_info      — host/port/mailbox settings for one account.
  - get_special_folders   — resolve localised Drafts/Sent/Trash/Junk names.
  - list_folders          — list IMAP folders (pattern or subscribed-only).
  - search_emails         — structured IMAP search (from/to/subject/body/date).
  - get_email             — fetch one email (header, body, attachment list).
  - get_thread            — messages in the same thread as a given UID.
  - list_attachments      — attachments metadata only (filename, size, type).
  - download_attachment   — WRITE attachment bytes to
                            ~/Downloads/mail-mcp/<alias>/<file>. Use this
                            for PDFs, invoices, payslips, any binary.
                            No Graph API / browser / manual step needed.
                            For Outlook 'Forward as attachment' the inner
                            forwarded message is exposed as a virtual
                            ``message/rfc822`` attachment and downloads as
                            a ``.eml``.
  - get_email_raw         — escape hatch: full RFC822 source of one email
                            (also saved as .eml on disk). Reach for this
                            when get_email's body is still empty or
                            list_attachments is missing parts you can see
                            in the user's mail client.
  - get_quota             — IMAP QUOTA (used/limit) for a folder.
  - list_drafts           — list messages in the Drafts mailbox.

DRAFTS (always enabled — preferred write path):
  - save_draft, reply_draft, forward_draft, update_draft
  - A draft lands in the user's Drafts mailbox; they review and send from
    their own mail client. Prefer drafts over send_email.
  - Answering a message: ALWAYS use reply_draft (not save_draft with
    in_reply_to). It threads the reply and quotes the whole previous
    message below your text, Outlook-style, so the conversation's history
    travels with it. Pass only YOUR text in body — never paste the earlier
    thread. To change a reply draft's text, call update_draft with only the
    new text: it keeps the quote (keep_quote, default true).
  - Signatures: check get_account_info → signature. If the account has one
    (html or text) and its mode is "ask" (the default), ASK the user whether
    to add it before save_draft / reply_draft / forward_draft / send_email
    and pass include_signature=true or false — omitting it is rejected with
    SIGNATURE_CHOICE_REQUIRED and nothing is saved or sent. Mode "auto"
    signs unless you pass false (only if the user says so). No signature:
    nothing to ask. The tool places it after your text and before any quote
    — do NOT type a sign-off block yourself; pass body_html for the rich
    HTML signature.

DESTRUCTIVE (registered only when MAIL_MCP_WRITE_ENABLED=true):
  - create_folder, rename_folder, delete_folder
  - copy_email, move_email, mark_emails, delete_emails

SEND (always visible, gated at call time):
  - send_email, send_draft — registered unconditionally so you can see
    they exist, but the handlers refuse to transmit until the user sets
    MAIL_MCP_WRITE_ENABLED=true AND MAIL_MCP_SEND_ENABLED=true in their
    MCP client config and restarts the client. A call without those env
    vars returns ``error.code = "SEND_NOT_ENABLED"`` with a step-by-step
    remediation hint (env vars, config-file paths for Claude Code /
    Desktop / Codex CLI, restart instruction). Both also require
    `confirm=true` per call and count against MAIL_MCP_SEND_HOURLY_LIMIT
    (default 10/hour/account). Drafts via save_draft are still the
    recommended path when you don't need direct send.

If you call send_email or send_draft and the response is
``SEND_NOT_ENABLED``, do NOT tell the user "mail-mcp cannot send". The
capability exists; it is gated for safety. Read ``error.hint``, surface
it to the user verbatim or summarised, and tell them to add the two env
vars + restart. Once they confirm, retry the call.

Common patterns:
  * To download an email attachment: call search_emails → get_email (to see
    the attachments array and their indices) → download_attachment with the
    matching index. The tool writes the file and returns the absolute path.
    You then use Read on that path.
  * To work with a specific account pass `account="<alias>"`. Omit it to
    use the default account.
  * IMAP SEARCH is plain-ASCII only; do not pass accented characters in
    subject/body filters — use the unaccented form.
  * Localised folders (Borradores, Papelera, Elementos eliminados, …) are
    auto-detected at setup and stored on the account; the tools work with
    them transparently.

If an LLM tells the user "mail-mcp cannot download attachments" or suggests
using Graph API / manual download, it is wrong — call download_attachment.
"""


def build_server(cfg: Config | None = None) -> Server:
    cfg = cfg or load()
    server: Server = Server("mail-mcp", instructions=SERVER_INSTRUCTIONS)

    readonly_tools: list[tuple[Tool, type, Any]] = [
        (
            Tool(
                name="list_accounts",
                description="List configured accounts with their default marker.",
                inputSchema=ListAccountsInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            ListAccountsInput,
            read.list_accounts,
        ),
        (
            Tool(
                name="get_account_info",
                description="Return connection config and resolved mailboxes for a specific account.",
                inputSchema=AccountInfoInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            AccountInfoInput,
            read.get_account_info,
        ),
        (
            Tool(
                name="get_special_folders",
                description=(
                    "Detect the server's Drafts, Sent, Trash, Junk, Archive folders "
                    "using RFC 6154 SPECIAL-USE flags."
                ),
                inputSchema=SpecialFoldersInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            SpecialFoldersInput,
            read.get_special_folders,
        ),
        (
            Tool(
                name="get_quota",
                description=(
                    "Report storage quota (used_kb / limit_kb) for the given folder, "
                    "or nulls if the server does not expose QUOTA."
                ),
                inputSchema=GetQuotaInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            GetQuotaInput,
            read.get_quota,
        ),
        (
            Tool(
                name="list_drafts",
                description="List messages in the account's Drafts mailbox (resolved automatically).",
                inputSchema=ListDraftsInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            ListDraftsInput,
            read.list_drafts,
        ),
        (
            Tool(
                name="get_thread",
                description=(
                    "Return the UIDs and header summaries of the conversation a "
                    "message belongs to. Uses IMAP THREAD=REFERENCES when available."
                ),
                inputSchema=GetThreadInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            GetThreadInput,
            read.get_thread,
        ),
        (
            Tool(
                name="list_folders",
                description="List all IMAP folders for the account.",
                inputSchema=ListFoldersInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            ListFoldersInput,
            read.list_folders,
        ),
        (
            Tool(
                name="search_emails",
                description=(
                    "Search emails in a mailbox. Criteria are passed to IMAP "
                    "as structured tokens to prevent injection."
                ),
                inputSchema=SearchInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            SearchInput,
            read.search,
        ),
        (
            Tool(
                name="get_email",
                description=(
                    "Fetch one email. The body is wrapped in an untrusted-content "
                    "block to resist prompt injection."
                ),
                inputSchema=GetEmailInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            GetEmailInput,
            read.get_email,
        ),
        (
            Tool(
                name="list_attachments",
                description="List attachments (metadata only) for an email.",
                inputSchema=ListAttachmentsInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            ListAttachmentsInput,
            read.list_attachments,
        ),
        (
            Tool(
                name="get_email_raw",
                description=(
                    "Escape hatch: return the message's full RFC822 source. "
                    "Use when get_email returns an empty body or "
                    "list_attachments is missing parts visible in the user's "
                    "mail client (most often Outlook 'Forward as attachment' "
                    "with a nested message/rfc822 part). Bytes are also saved "
                    "to ~/Downloads/mail-mcp/<account>/raw-uid-<uid>.eml."
                ),
                inputSchema=GetEmailRawInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            GetEmailRawInput,
            read.get_email_raw,
        ),
        (
            Tool(
                name="download_attachment",
                description=(
                    "Download an attachment to the local mail-mcp downloads "
                    "directory (~/Downloads/mail-mcp/<account>/)."
                ),
                inputSchema=DownloadAttachmentInput.model_json_schema(),
                annotations={"readOnlyHint": True},
            ),
            DownloadAttachmentInput,
            read.download_attachment,
        ),
        (
            Tool(
                name="save_draft",
                description=(
                    "Build a MIME message and store it in the Drafts mailbox. "
                    "Preferred write path — the human reviews the draft in "
                    "their own email client before sending. For rich/formatted "
                    "email pass the HTML in body_html (with a plain-text "
                    "version in body); HTML placed in body ships as raw text. "
                    "If the account has a signature in mode 'ask' (see "
                    "get_account_info), ask the user whether to add it and pass "
                    "include_signature."
                ),
                inputSchema=SaveDraftInput.model_json_schema(),
                annotations={"readOnlyHint": False, "destructiveHint": False},
            ),
            SaveDraftInput,
            drafts.save_draft,
        ),
        (
            Tool(
                name="update_draft",
                description=(
                    "Edit an existing draft in place. Safely replaces the draft via "
                    "APPEND-then-DELETE, preserving the Message-ID by default. "
                    "A reply draft keeps its quoted thread below a new body "
                    "(keep_quote): pass only your new text."
                ),
                inputSchema=UpdateDraftInput.model_json_schema(),
                annotations={"readOnlyHint": False, "destructiveHint": False},
            ),
            UpdateDraftInput,
            drafts.update_draft,
        ),
        (
            Tool(
                name="reply_draft",
                description=(
                    "Draft a reply to an existing message, keeping the whole "
                    "thread. Threading headers (In-Reply-To, References, "
                    "Subject 'Re: …') are derived from the original, and the "
                    "previous message is quoted below your text Outlook-style "
                    "(From / Sent / To / Cc / Subject + its full body with "
                    "inline images), so the earlier history travels with the "
                    "reply. The quote is built server-side and never returned "
                    "to you. Pass only your own text; replying to an HTML "
                    "message with plain `body` produces an HTML reply."
                ),
                inputSchema=ReplyDraftInput.model_json_schema(),
                annotations={"readOnlyHint": False, "destructiveHint": False},
            ),
            ReplyDraftInput,
            drafts.reply_draft,
        ),
        (
            Tool(
                name="forward_draft",
                description=(
                    "Draft a forward of an existing message. The original is "
                    "attached verbatim as message/rfc822 — its body and "
                    "attachments are never re-parsed through the LLM, "
                    "neutralising prompt-injection carried inside forwarded "
                    "content."
                ),
                inputSchema=ForwardDraftInput.model_json_schema(),
                annotations={"readOnlyHint": False, "destructiveHint": False},
            ),
            ForwardDraftInput,
            drafts.forward_draft,
        ),
    ]

    write_tools: list[tuple[Tool, type, Any]] = [
        (
            Tool(
                name="copy_email",
                description=(
                    "Copy messages to another folder without removing them from the "
                    "source. Use when you want the same email filed in two places."
                ),
                inputSchema=CopyEmailInput.model_json_schema(),
                annotations={"destructiveHint": False},
            ),
            CopyEmailInput,
            organize.copy_email,
        ),
        (
            Tool(
                name="move_email",
                description="Move one or more messages between mailboxes.",
                inputSchema=MoveEmailInput.model_json_schema(),
                annotations={"destructiveHint": True},
            ),
            MoveEmailInput,
            organize.move_email,
        ),
        (
            Tool(
                name="mark_emails",
                description="Set or clear read/flagged state on messages.",
                inputSchema=MarkFlagsInput.model_json_schema(),
                annotations={"destructiveHint": False},
            ),
            MarkFlagsInput,
            organize.mark,
        ),
        (
            Tool(
                name="delete_emails",
                description=(
                    "Move messages to Trash (default) or permanently delete "
                    "them. Permanent deletion requires "
                    "MAIL_MCP_ALLOW_PERMANENT_DELETE=true plus confirm=true."
                ),
                inputSchema=DeleteEmailInput.model_json_schema(),
                annotations={"destructiveHint": True},
            ),
            DeleteEmailInput,
            organize.delete_email,
        ),
        (
            Tool(
                name="create_folder",
                description=(
                    "Create an IMAP folder. Idempotent: succeeds silently if "
                    "the folder already exists."
                ),
                inputSchema=CreateFolderInput.model_json_schema(),
                annotations={"destructiveHint": False, "idempotentHint": True},
            ),
            CreateFolderInput,
            organize.create_folder,
        ),
        (
            Tool(
                name="rename_folder",
                description="Rename an IMAP folder. Fails if the destination already exists.",
                inputSchema=RenameFolderInput.model_json_schema(),
                annotations={"destructiveHint": False},
            ),
            RenameFolderInput,
            organize.rename_folder,
        ),
        (
            Tool(
                name="delete_folder",
                description=(
                    "Delete an IMAP folder. Refuses non-empty folders unless "
                    "confirm=true is passed — deleting a folder with messages "
                    "is irreversible on most providers."
                ),
                inputSchema=DeleteFolderInput.model_json_schema(),
                annotations={"destructiveHint": True},
            ),
            DeleteFolderInput,
            organize.delete_folder,
        ),
    ]

    send_tool: list[tuple[Tool, type, Any]] = [
        (
            Tool(
                name="send_draft",
                description=(
                    "Send an existing draft via SMTP and remove it from Drafts. "
                    "Gated by MAIL_MCP_SEND_ENABLED + confirm=true."
                ),
                inputSchema=SendDraftInput.model_json_schema(),
                annotations={"destructiveHint": True, "openWorldHint": True},
            ),
            SendDraftInput,
            drafts.send_draft,
        ),
        (
            Tool(
                name="send_email",
                description=(
                    "Send an email via SMTP. Gated by environment variables "
                    "and requires confirm=true. Prefer save_draft unless you "
                    "really intend to send without human review. For rich/"
                    "formatted email pass the HTML in body_html (with a "
                    "plain-text version in body)."
                ),
                inputSchema=SendEmailInput.model_json_schema(),
                annotations={"destructiveHint": True, "openWorldHint": True},
            ),
            SendEmailInput,
            send.send_email,
        ),
    ]

    # Send tools are registered unconditionally so the LLM always sees that
    # ``send_email`` / ``send_draft`` exist and can guide the user through
    # enabling them when needed. The security gate is unchanged: each handler
    # checks ``MAIL_MCP_WRITE_ENABLED`` + ``MAIL_MCP_SEND_ENABLED`` at call
    # time and raises :class:`SendDisabled`, which the classifier maps to a
    # ``SEND_NOT_ENABLED`` error with the exact remediation receipt. Without
    # this, agents that don't read the ``instructions`` block end up telling
    # users "mail-mcp can't send email" and recommending other servers.
    registered = list(readonly_tools)
    if write_enabled():
        registered.extend(write_tools)
    registered.extend(send_tool)

    tool_map = {tool.name: (schema, handler) for tool, schema, handler in registered}

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [tool for tool, _s, _h in registered]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        entry = tool_map.get(name)
        if entry is None:
            payload = {
                "error": {
                    **sanitize_error(RuntimeError(f"unknown tool {name!r}")),
                    "code": "UNKNOWN_TOOL",
                }
            }
            return [TextContent(type="text", text=json.dumps(payload))]
        schema, handler = entry
        started = time.perf_counter()
        try:
            parsed = schema.model_validate(arguments or {})
            # Hand the synchronous IMAP/SMTP work off to a worker thread so
            # the stdio event loop can dispatch other tool calls in parallel.
            result = await asyncio.to_thread(handler, cfg, parsed)
        except Exception as exc:  # noqa: BLE001 - surfaced to caller sanitised
            duration = int((time.perf_counter() - started) * 1000)
            log.warning(
                "tool=%s outcome=error duration_ms=%d type=%s",
                name, duration, exc.__class__.__name__,
            )
            payload = {"error": _classify(exc)}
            return [TextContent(type="text", text=json.dumps(payload))]
        duration = int((time.perf_counter() - started) * 1000)
        log.info("tool=%s outcome=ok duration_ms=%d", name, duration)
        return [TextContent(type="text", text=json.dumps(result, default=str))]

    return server


def _classify(exc: BaseException) -> dict[str, Any]:
    """Tag an exception with a stable error code and a remediation hint.

    The LLM sees the returned dict inside ``{"error": ...}``. A stable
    ``code`` lets agents branch programmatically without sniffing free-text
    messages, and ``hint`` gives them a concrete next action to try.
    """
    base = sanitize_error(exc)
    cls = exc.__class__.__name__
    lower = str(exc).lower()
    code = "INTERNAL_ERROR"
    hint: str | None = None
    retryable = False

    if cls == "RateLimited":
        code = "RATE_LIMITED"
        hint = (
            "The per-account hourly send ceiling was reached. "
            "Raise MAIL_MCP_SEND_HOURLY_LIMIT or wait ~1 hour."
        )
        # NOT retryable: the limit uses a sliding 1-hour window, so an
        # immediate retry just re-trips it and burns another rejected
        # attempt. An agent honouring retryable=True would busy-retry
        # against its own hint to "wait ~1 hour".
        retryable = False
    elif cls == "PartialDeliveryError":
        code = "PARTIAL_DELIVERY"
        hint = (
            "The SMTP server accepted the message for some recipients but "
            "refused others. The message may already have been delivered to "
            "the accepted recipients — do NOT blindly resend to everyone or "
            "you will double-send. Tell the user which recipients were "
            "refused (see the error message) and resend only to those after "
            "fixing the addresses."
        )
    elif cls == "SendDisabled":
        send_code = getattr(exc, "code", "SEND_NOT_ENABLED")
        if send_code == "SEND_REQUIRES_CONFIRM":
            code = "SEND_REQUIRES_CONFIRM"
            hint = (
                "Re-issue the call with confirm=true. This is a per-call "
                "safety, not a configuration issue. The user has already "
                "enabled send via the env-var gate; you just need to pass "
                "confirm=true in the arguments."
            )
        else:
            code = "SEND_NOT_ENABLED"
            hint = SEND_REMEDIATION
    elif cls == "SignatureChoiceRequired":
        code = "SIGNATURE_CHOICE_REQUIRED"
        hint = (
            "The account has a signature and asks before using it. Ask the "
            "user whether to add their signature to this message, then call "
            "the same tool again with include_signature=true or "
            "include_signature=false. Nothing was saved or sent."
        )
    elif cls == "OperationDisabled":
        code = "PERMISSION_DENIED"
        hint = (
            "This tool is gated behind an environment flag. "
            "Start the server with the required env var, e.g. "
            "MAIL_MCP_WRITE_ENABLED=true, and re-register the MCP client."
        )
    elif cls == "ValidationError" or "validation" in lower:
        code = "VALIDATION_ERROR"
        hint = "Review the tool schema and resubmit with corrected arguments."
    elif "authentication" in lower or "badcredentials" in lower or cls in {"LoginError", "SMTPAuthenticationError"}:
        code = "AUTH_FAILED"
        hint = (
            "Credentials were rejected. For Gmail / iCloud / Outlook.com "
            "generate an app-specific password; re-run `mail-mcp init` if "
            "unsure."
        )
    elif "certificate" in lower or "ssl" in lower or "tls" in lower:
        code = "TLS_ERROR"
        hint = (
            "The server's TLS certificate could not be validated. Fix the "
            "certificate chain on the server side; mail-mcp does not offer "
            "a verification bypass."
        )
    elif "timeout" in lower or cls == "TimeoutError":
        code = "TIMEOUT"
        hint = "The network call timed out. Retry; if it persists the server may be offline."
        retryable = True
    elif "not found" in lower or cls == "RuntimeError" and "uid" in lower:
        code = "NOT_FOUND"
        hint = "The UID or mailbox does not exist. Call search_emails or list_folders first."
    elif "unreachable" in lower or "resolve" in lower or "nodename" in lower:
        code = "NETWORK_UNREACHABLE"
        hint = "Host could not be resolved or reached. Check connectivity and host configuration."
        retryable = True

    return {**base, "code": code, "hint": hint, "retryable": retryable}


async def run_stdio() -> None:
    logging.basicConfig(
        level=os.environ.get("MAIL_MCP_LOG_LEVEL", "WARNING").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    cfg = load()
    try:
        default_alias = cfg.account().alias
    except RuntimeError:
        default_alias = "(none)"
    log.warning(
        "mail-mcp %s ready on stdio | account=%s | write=%s | send=%s",
        __version__,
        default_alias,
        write_enabled(),
        send.is_enabled(),
    )
    server = build_server(cfg=cfg)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
