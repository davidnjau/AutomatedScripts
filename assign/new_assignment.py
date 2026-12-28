#!/usr/bin/env python3
"""
new_assignment.py
==================
New Assignment — the original core flow: pick a workflow (Stamp Duty or
Land Rent Determination), collect reference numbers (typed or via OCR on
photos), pick or search a valuer, authenticate, confirm, and assign
(/assign or "📋 New Assignment"). Also owns /assignments' history viewer
("📜 Assignments" button).

The workflow choice (Session.workflow, "stamp_duty" or "land_rent") is the
very first step and drives which endpoint recv_confirm assigns through —
Stamp Duty POSTs to STAMP_DUTY_FIX_APPLICATION_URL with a "node" field;
Land Rent Determination (LRD) POSTs to LRD_FIX_PARCEL_NUMBER_URL with no
"node" field (confirmed working shape — narrower body than Stamp Duty's).
Everything else in the flow (input method, OCR, valuer search, credential/
OTP, confirmation) is identical for both workflows. persist_assignment's
saved record gets a "workflow" field so the two are distinguishable in
saved_dlv_records.json — this is separate from "tag" (still defaults to
"Direct" regardless of workflow, unaffected by this).

Reference numbers can be typed manually or extracted from photos via
pytesseract, falling back to Claude Vision (Anthropic API) when OCR finds
nothing. Already-assigned references are detected before proceeding and
the user is asked whether to reassign.

_lookup_one_ref/_post_assignment_report (the post-assignment verification
step shown after a successful run) take a workflow parameter and build on
Lookup Reference's non-county Stamp Duty primitives
(_lu_search_ref/_lu_fetch_detail/_lu_format_result/_lu_extract_context)
or its LRD primitives (_lu_search_ref_lrd/_lu_fetch_detail_lrd/
_lu_format_lrd_result/_lu_extract_context_lrd) accordingly, both imported
directly from lookup_reference.py — LRD auto-routing lives only here,
not in lookup_reference.py's own /lookup conversation, since this module
already knows the workflow from its own picker.

Call register(app) from bot.py's main() to wire this feature in.
"""

import asyncio
import base64
import io
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed as _futures_as_completed
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Dict, List, Optional, Tuple

import anthropic
import pytesseract
import requests
from PIL import Image
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from ardhisasa_auth import AuthTokens, build_session
from common import (
    BTN_ASSIGN,
    BTN_ASSIGNMENTS,
    CRED_LABELS,
    CRED_MAP,
    _CANCEL_FILTER,
    _cred_keyboard,
    _main_menu_for,
    _safe_err,
    allowed,
    cmd_cancel,
    deny,
    fallback,
    get_valid_tokens,
    load_saved_assignments,
    load_saved_valuers,
    logger,
    md_escape,
    not_cancel,
    persist_assignment,
    persist_tokens,
    persist_valuer,
)
from endpoints import (
    ACCOUNTS_LIST_URL,
    AUTH_LOGIN_URL,
    AUTH_OTP_VERIFY_URL,
    LRD_FIX_PARCEL_NUMBER_URL,
    STAMP_DUTY_FIX_APPLICATION_URL,
)
from hold_tasks import auto_hold_ref
from lookup_reference import (
    _lu_extract_context,
    _lu_extract_context_lrd,
    _lu_fetch_detail,
    _lu_fetch_detail_lrd,
    _lu_format_lrd_result,
    _lu_format_result,
    _lu_search_ref,
    _lu_search_ref_lrd,
)
from telegram_report import _send_chunked_report
import ocr_stats
import ocr_audit

# Human-facing labels for Session.workflow's two values, shared by the
# workflow-type picker and the /assignments history viewer.
_WORKFLOW_LABELS = {"stamp_duty": "📋 Stamp Duty", "land_rent": "🏘 Land Rent"}

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# Self-hosted GLM-OCR endpoint (a RunPod serverless endpoint wrapping the
# Digitization Platform's GLM-OCR — see that repo's serverless/ handler). When
# OCR_SERVICE_URL is set it becomes the primary photo-OCR path, so the bot
# needs no ANTHROPIC_API_KEY; Claude Vision stays only as a key-gated last
# resort. OCR_SERVICE_URL is the RunPod endpoint base
# (https://api.runpod.ai/v2/<endpoint_id>); OCR_SERVICE_TOKEN is the RunPod API key.
OCR_SERVICE_URL     = os.getenv("OCR_SERVICE_URL", "").strip().rstrip("/")
OCR_SERVICE_TOKEN   = os.getenv("OCR_SERVICE_TOKEN", "").strip()
_OCR_SERVICE_TIMEOUT = 180   # seconds; generous for a scaled-to-zero cold start


# ──────────────────────────────────────────────────────────
# States
# ──────────────────────────────────────────────────────────
class S(Enum):
    WORKFLOW_TYPE      = auto()   # choose Stamp Duty or Land Rent Determination
    INPUT_METHOD       = auto()   # choose text or photo input
    REF_NUMBERS        = auto()   # typing refs manually
    RECV_PHOTOS        = auto()   # receiving photo(s) for OCR
    CONFIRM_REFS       = auto()   # review extracted refs before proceeding
    REASSIGN_CONFIRM   = auto()   # some refs already assigned — ask what to do
    PICK_VALUER_SOURCE = auto()   # choose saved valuer or search new
    VALUER_NAME        = auto()   # enter name when searching new
    CHOOSE_CRED        = auto()
    WAIT_OTP           = auto()
    SELECT_VALUER      = auto()
    CONFIRM            = auto()


# ──────────────────────────────────────────────────────────
# Per-user session data
# ──────────────────────────────────────────────────────────
@dataclass
class Session:
    workflow:         str = "stamp_duty"   # "stamp_duty" or "land_rent" — set by recv_workflow_type
    refs:             List[str] = field(default_factory=list)
    extracted_refs:   List[str] = field(default_factory=list)   # OCR-extracted refs awaiting confirmation
    uploads:          List[Dict] = field(default_factory=list)  # [{photo_bytes, refs, source}] for OCR History audit
    already_assigned: List[Dict] = field(default_factory=list)  # [{ref, valuer_name, assigned_at}]
    valuer_name:      str = ""
    cred_type:        str = "publicuser"
    session:          Optional[requests.Session] = None
    tokens:           Optional[AuthTokens] = None
    valuers:          List[Dict] = field(default_factory=list)
    selected_idx:     Optional[int] = None
    saved_valuer:     Optional[Dict] = None   # {"name", "uid", "account_number"}


# ──────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────
def get_sess(ctx: ContextTypes.DEFAULT_TYPE) -> Session:
    if "session" not in ctx.user_data:
        ctx.user_data["session"] = Session()
    return ctx.user_data["session"]


def parse_refs(raw: str) -> List[str]:
    return [r.strip() for r in re.split(r"[\n,]+", raw) if r.strip()]


def _confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Confirm & Assign", callback_data="confirm:yes"),
        InlineKeyboardButton("❌ Cancel",           callback_data="confirm:no"),
    ]])


async def _do_valuer_search(message, sess: Session) -> Optional[List[Dict]]:
    """Search for valuers; returns list or None (error already sent)."""
    try:
        headers = {
            "Authorization": f"Bearer {sess.tokens.access_token}",
            "JWTAUTH":       f"Bearer {sess.tokens.jwt}",
        }
        params = {
            "account_type": "STAFF",
            "filter_type":  "ACTIVE",
            "page":         1,
            "search":       sess.valuer_name,
        }
        resp = sess.session.get(
            ACCOUNTS_LIST_URL,
            headers=headers, params=params, timeout=30,
        )
        resp.raise_for_status()
        return resp.json().get("results", [])
    except Exception as e:
        await message.reply_text(f"❌ Valuer search failed: `{e}`", parse_mode="Markdown")
        return None


async def _show_valuer_keyboard(message, sess: Session, results: List[Dict]) -> int:
    sess.valuers = results
    rows = []
    for i, v in enumerate(results):
        sd   = v.get("staff_details", {})
        name = " ".join(filter(None, [sd.get("firstname"), sd.get("middlename"), sd.get("lastname")]))
        rows.append([InlineKeyboardButton(name or f"Valuer {i+1}", callback_data=f"valuer:{i}")])
    await message.reply_text(
        f"Found *{len(results)}* valuer(s). Select one:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return S.SELECT_VALUER


# ──────────────────────────────────────────────────────────
# OCR helpers
# ──────────────────────────────────────────────────────────

# Matches real Ardhisasa application references, anchored on their known
# prefixes: CNTYINV/<code> (County Stamp Duty — one slash) or
# REG|DLA|LAS|STPDT/<TYPE>/<code> (e.g. REG/TSFR/…, REG/LOTL/…, DLA/LEASE/…,
# LAS/ADJ/…, STPDT/APL/…), where <code> is a ~7–12 char uppercase-alnum string.
# Anchoring on the prefix is deliberate: the old generic "2+ slashes" pattern
# both MISSED every CNTYINV ref (only one slash) and FALSELY matched the
# parcel-number column next to it (e.g. "BLOCK46/175/89"). Extend the prefix
# group if a new reference family appears.
_REF_RE = re.compile(r'\b(?:CNTYINV|REG|DLA|LAS|STPDT)(?:/[A-Z]{2,6})?/[A-Z0-9]{7,12}\b')

# OCR frequently line-wraps a reference right after a slash (e.g. real screenshot
# output "REG/TSFR/\nQA5RI1FGZB"), which split the ref across a newline and made
# the contiguous _REF_RE miss a perfectly clear reference. Collapse whitespace
# on either side of every slash before matching so a wrapped ref is rejoined.
_SLASH_WS_RE = re.compile(r'\s*/\s*')


def _extract_refs_from_text(text: str) -> List[str]:
    normalized = _SLASH_WS_RE.sub('/', text.upper())
    return list(dict.fromkeys(_REF_RE.findall(normalized)))  # dedup, preserve order


def _ocr_via_glm_service(photo_bytes: bytes) -> str:
    """Read an image via the self-hosted GLM-OCR RunPod serverless endpoint and
    return its raw OCR text (the caller runs _REF_RE over it). Blocking — call
    via asyncio.to_thread. Uses RunPod's /runsync, falling back to polling
    /status/<id> for a cold-start job that outlives the sync window. Raises on
    any failure so ocr_extract_refs can fall through."""
    b64     = base64.standard_b64encode(photo_bytes).decode()
    headers = {"Content-Type": "application/json"}
    if OCR_SERVICE_TOKEN:
        headers["Authorization"] = f"Bearer {OCR_SERVICE_TOKEN}"
    payload = {"input": {"image_b64": b64}}

    resp = requests.post(f"{OCR_SERVICE_URL}/runsync", json=payload, headers=headers, timeout=120)
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") == "COMPLETED":
        return (data.get("output") or {}).get("text", "")

    # Cold start outlived runsync — poll the job to completion.
    job_id = data.get("id")
    if not job_id:
        raise RuntimeError(f"OCR service returned no job id: {data}")
    deadline = time.monotonic() + _OCR_SERVICE_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(3)
        s  = requests.get(f"{OCR_SERVICE_URL}/status/{job_id}", headers=headers, timeout=30)
        s.raise_for_status()
        sd = s.json()
        status = sd.get("status")
        if status == "COMPLETED":
            return (sd.get("output") or {}).get("text", "")
        if status in ("FAILED", "CANCELLED", "TIMED_OUT"):
            raise RuntimeError(f"OCR job {status}: {sd}")
    raise TimeoutError("OCR service timed out")


async def ocr_extract_refs(photo_bytes: bytes) -> Tuple[List[str], str]:
    """Public OCR entry point — runs the real pipeline, then records the
    outcome once in the OCR usage counter (ocr_stats) so the admin's
    /ocrstats spend/remaining estimate stays current. A counter failure is
    logged and swallowed, never breaking the actual OCR/assignment."""
    refs, source = await _ocr_extract_refs_impl(photo_bytes)
    try:
        ocr_stats.record_extraction(source)
    except Exception as e:
        logger.warning("OCR usage counter bump failed: %s", e)
    return refs, source


async def _ocr_extract_refs_impl(photo_bytes: bytes) -> Tuple[List[str], str]:
    """
    Tesseract first, then the self-hosted GLM-OCR service (OCR_SERVICE_URL),
    then Claude Vision as a key-gated last resort. Returns (refs, source) where
    source is "tesseract", "glm-ocr", "claude", "glm-none", or "none".
    "glm-none" means the GPU *ran* (GLM returned text) but no reference was
    extracted — a GPU run still cost money even though it didn't finalise, so
    it's billed (see ocr_stats._BILLABLE_SOURCES / unfinalised tracking).
    """
    # ── Tesseract ─────────────────────────────────────────
    try:
        img  = Image.open(io.BytesIO(photo_bytes))
        text = pytesseract.image_to_string(img)
        refs = _extract_refs_from_text(text)
        if refs:
            return refs, "tesseract"
    except Exception as e:
        logger.warning("Tesseract failed: %s", e)

    # ── Self-hosted GLM-OCR service (primary once configured) ──
    glm_ran = False
    if OCR_SERVICE_URL:
        try:
            text = await asyncio.to_thread(_ocr_via_glm_service, photo_bytes)
            glm_ran = True   # the GPU actually ran (billable) regardless of result
            refs = _extract_refs_from_text(text)
            if refs:
                return refs, "glm-ocr"
        except Exception as e:
            logger.warning("GLM-OCR service failed: %s", e)

    # ── Claude Vision fallback (only if a key is still set) ────
    if not ANTHROPIC_API_KEY:
        return [], ("glm-none" if glm_ran else "none")
    try:
        client  = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        b64_img = base64.standard_b64encode(photo_bytes).decode()
        resp    = client.messages.create(
            model="claude-opus-4-6",
            max_tokens=1500,   # a County application-list screenshot can hold 20+ rows
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/jpeg", "data": b64_img},
                    },
                    {
                        "type": "text",
                        "text": (
                            "Extract every Ardhisasa application reference number from this image. "
                            "They look like CNTYINV/XXXXXXXXXX or REG/TSFR/XXXXXXXXXX — a prefix "
                            "(CNTYINV, REG/LOTL, REG/TSFR, REG/SECT, DLA/..., LAS/...) followed by a "
                            "slash and a ~10-character code of letters and digits. If the image is a "
                            "table, read ONLY the 'Reference Number' column. Do NOT return parcel or "
                            "property numbers (e.g. 'MAVOKO MUNICIPALITY BLOCK46/175/89'), Ardhisasa "
                            "IDs (e.g. PA0K17H001), dates, amounts, or application types. "
                            "Return ONLY the reference numbers, one per line, nothing else."
                        ),
                    },
                ],
            }],
        )
        text = resp.content[0].text
        refs = _extract_refs_from_text(text)
        if refs:
            return refs, "claude"
        return [], ("glm-none" if glm_ran else "none")
    except Exception as e:
        logger.warning("Claude Vision failed: %s", e)
        return [], ("glm-none" if glm_ran else "none")


# ──────────────────────────────────────────────────────────
# /assignments — assignment history
# ──────────────────────────────────────────────────────────
async def cmd_assignments(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update): return await deny(update)
    assignments = load_saved_assignments()
    if not assignments:
        await update.message.reply_text(
            "📭 No assignments recorded yet.",
            reply_markup=_main_menu_for(update.effective_user.id),
        )
        return

    # Sort newest first
    sorted_items = sorted(
        assignments.items(),
        key=lambda kv: kv[1].get("assigned_at", ""),
        reverse=True,
    )

    lines = [f"📜 *Assignments ({len(sorted_items)} total)*"]
    for ref, info in sorted_items:
        valuer   = info.get("valuer_name", "Unknown")
        when     = info.get("assigned_at", "—")
        # Every other assignment source (DLV Batch, Receive Tasks, Auto
        # Fetch's sectional auto-route) is Stamp-Duty-only and predates this
        # field, so a missing "workflow" defaults to Stamp Duty rather than
        # showing as unknown.
        workflow = _WORKFLOW_LABELS.get(info.get("workflow"), _WORKFLOW_LABELS["stamp_duty"])
        lines.append(f"• `{ref}`\n  👤 {valuer} | 🕐 {when} | {workflow}")

    async def _send(text, reply_markup):
        await update.message.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)

    await _send_chunked_report(_send, lines, reply_markup=_main_menu_for(update.effective_user.id))


# ──────────────────────────────────────────────────────────
# Step 0 — /assign → ask which workflow this batch belongs to
# ──────────────────────────────────────────────────────────
async def cmd_assign(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update): return await deny(update)
    ctx.user_data["session"] = Session()
    await update.message.reply_text(
        "📋 *New Assignment Flow*\n\n"
        "Assign a valuer to one or more Stamp Duty / Land Rent Determination "
        "reference numbers.\n\n"
        "Step 0 — Which workflow is this?",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        "Choose a workflow:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Stamp Duty",              callback_data="workflow:stamp_duty")],
            [InlineKeyboardButton("🏘 Land Rent Determination", callback_data="workflow:land_rent")],
        ]),
    )
    return S.WORKFLOW_TYPE


# ──────────────────────────────────────────────────────────
# Step 1 — workflow chosen → ask reference numbers
# ──────────────────────────────────────────────────────────
async def recv_workflow_type(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    sess = get_sess(ctx)
    sess.workflow = query.data.split(":")[1]

    await query.edit_message_text(
        f"✅ Workflow: *{_WORKFLOW_LABELS[sess.workflow]}*\n\n"
        "Step 1 — How would you like to provide the reference numbers?",
        parse_mode="Markdown",
    )
    await query.message.reply_text(
        "Choose an input method:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ Type Reference Numbers", callback_data="input:text")],
            [InlineKeyboardButton("📷 Add Photo(s)",           callback_data="input:photo")],
        ]),
    )
    return S.INPUT_METHOD


# ──────────────────────────────────────────────────────────
# Step 1a — input method chosen
# ──────────────────────────────────────────────────────────
async def recv_input_method(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    method = query.data.split(":")[1]

    if method == "text":
        await query.edit_message_text(
            "✏️ Enter *reference numbers*:\n"
            "_Comma-separated or one per line, e.g._\n"
            "`LS/VAL/2024/001, LS/VAL/2024/002`",
            parse_mode="Markdown",
        )
        return S.REF_NUMBERS
    else:
        await query.edit_message_text(
            "📷 Send a photo of the document.\n"
            "_You can send multiple photos one by one._\n\n"
            "Tap *✅ Done — Review refs* when finished.",
            parse_mode="Markdown",
        )
        return S.RECV_PHOTOS


# ──────────────────────────────────────────────────────────
# Step 1b — receive photo(s) → OCR → accumulate refs
# ──────────────────────────────────────────────────────────
async def recv_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    sess = get_sess(ctx)
    await update.message.reply_text("🔍 Processing photo…")

    photo_file = await update.message.photo[-1].get_file()   # largest size
    photo_bytes = await photo_file.download_as_bytearray()

    refs, source = await ocr_extract_refs(bytes(photo_bytes))

    if not refs:
        await update.message.reply_text(
            "⚠️ Could not extract any reference numbers from this photo.\n"
            "Try a clearer image, or send another photo.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Done — Review refs", callback_data="photo:done"),
            ]]) if sess.extracted_refs else None,
        )
        return S.RECV_PHOTOS

    # Keep this photo's bytes + refs for the OCR History audit (recorded with
    # the chosen valuer once the assignment is confirmed, in recv_confirm).
    sess.uploads.append({"photo_bytes": bytes(photo_bytes), "refs": refs, "source": source})

    # Merge, avoiding duplicates
    new_refs = [r for r in refs if r not in sess.extracted_refs]
    sess.extracted_refs.extend(new_refs)

    source_label = "Tesseract OCR" if source == "tesseract" else "Claude Vision"
    running = "\n".join(f"  • `{r}`" for r in sess.extracted_refs)
    await update.message.reply_text(
        f"✅ *{len(new_refs)} new ref(s) found* via {source_label}.\n\n"
        f"*Running total ({len(sess.extracted_refs)}):*\n{running}\n\n"
        "_Send another photo or tap Done._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Done — Review refs", callback_data="photo:done"),
        ]]),
    )
    return S.RECV_PHOTOS


async def recv_photo_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    sess = get_sess(ctx)

    if not sess.extracted_refs:
        await query.edit_message_text(
            "⚠️ No reference numbers extracted yet. Send at least one photo."
        )
        return S.RECV_PHOTOS

    refs_list = "\n".join(f"  • `{r}`" for r in sess.extracted_refs)
    await query.edit_message_text(
        f"📋 *Extracted Reference Numbers ({len(sess.extracted_refs)}):*\n\n"
        f"{refs_list}\n\n"
        "Are these correct?",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Confirm & Proceed", callback_data="refs:confirm")],
            [InlineKeyboardButton("✏️ Edit (retype manually)", callback_data="refs:edit")],
            [InlineKeyboardButton("❌ Cancel",              callback_data="refs:cancel")],
        ]),
    )
    return S.CONFIRM_REFS


# ──────────────────────────────────────────────────────────
# Step 1c — confirm extracted refs
# ──────────────────────────────────────────────────────────
async def recv_confirm_refs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    sess   = get_sess(ctx)
    choice = query.data.split(":")[1]

    if choice == "cancel":
        await query.edit_message_text("❌ Assignment cancelled.")
        await query.message.reply_text("Use the menu to start again.", reply_markup=_main_menu_for(update.effective_user.id))
        return ConversationHandler.END

    if choice == "edit":
        await query.edit_message_text(
            "✏️ Enter the *correct reference numbers*:\n"
            "_Comma-separated or one per line._",
            parse_mode="Markdown",
        )
        return S.REF_NUMBERS

    # confirm — treat extracted refs as the final list
    sess.refs = sess.extracted_refs[:]
    await query.edit_message_text(
        f"✅ *{len(sess.refs)} reference(s) confirmed.*",
        parse_mode="Markdown",
    )
    return await _check_assignments_and_proceed(query.message, sess)


# ──────────────────────────────────────────────────────────
# Step 2 — receive refs (typed) → check existing assignments
# ──────────────────────────────────────────────────────────
async def recv_refs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    sess = get_sess(ctx)
    refs = parse_refs(update.message.text)
    if not refs:
        await update.message.reply_text("⚠️ No valid references found. Try again.")
        return S.REF_NUMBERS

    sess.refs = refs
    return await _check_assignments_and_proceed(update.message, sess)


async def _check_assignments_and_proceed(message, sess: Session) -> int:
    """Check refs against saved assignments, then route accordingly."""
    refs     = sess.refs
    existing = load_saved_assignments()
    already  = [
        {"ref": r, "valuer_name": existing[r]["valuer_name"], "assigned_at": existing[r]["assigned_at"]}
        for r in refs if r in existing
    ]
    new_refs = [r for r in refs if r not in existing]

    if already:
        sess.already_assigned = already

        already_lines = "\n".join(
            f"  • `{a['ref']}` → *{md_escape(a['valuer_name'])}* _(on {a['assigned_at']})_"
            for a in already
        )
        new_lines = ("\n".join(f"  • `{r}`" for r in new_refs)) if new_refs else "_None_"

        await message.reply_text(
            f"⚠️ *Some references are already assigned:*\n{already_lines}\n\n"
            f"*New (unassigned):*\n{new_lines}\n\n"
            "What would you like to do?",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Reassign existing + assign new", callback_data="reassign:all")],
                [InlineKeyboardButton("⏭ Skip existing, assign new only",  callback_data="reassign:skip")],
                [InlineKeyboardButton("❌ Cancel",                          callback_data="reassign:cancel")],
            ]),
        )
        return S.REASSIGN_CONFIRM

    return await _proceed_to_valuer_pick(message, sess, refs)


async def _proceed_to_valuer_pick(message, sess: Session, refs: List[str]) -> int:
    """Show valuer picker after refs are finalised."""
    bullet_list = "\n".join(f"  • `{r}`" for r in refs)
    saved = load_saved_valuers()

    if saved:
        rows = [
            [InlineKeyboardButton(f"👤 {sv['name']}", callback_data=f"src:{i}")]
            for i, sv in enumerate(saved)
        ]
        rows.append([InlineKeyboardButton("🔍 Search new valuer", callback_data="src:new")])
        await message.reply_text(
            f"✅ *{len(refs)} reference(s)* queued:\n{bullet_list}\n\n"
            "Step 2 — Select a saved valuer or search for a new one:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return S.PICK_VALUER_SOURCE
    else:
        await message.reply_text(
            f"✅ *{len(refs)} reference(s)* queued:\n{bullet_list}\n\n"
            "Step 2 — Enter the *valuer name* to search:\n"
            "_Partial names work, e.g._ `JOHN KAMAU`",
            parse_mode="Markdown",
        )
        return S.VALUER_NAME


# ──────────────────────────────────────────────────────────
# Step 2a — handle reassign choice
# ──────────────────────────────────────────────────────────
async def recv_reassign_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    choice = query.data.split(":")[1]
    sess   = get_sess(ctx)

    if choice == "cancel":
        await query.edit_message_text("❌ Assignment cancelled.")
        await query.message.reply_text("Use the menu to start again.", reply_markup=_main_menu_for(update.effective_user.id))
        return ConversationHandler.END

    if choice == "skip":
        new_refs = [r for r in sess.refs if r not in {a["ref"] for a in sess.already_assigned}]
        if not new_refs:
            await query.edit_message_text(
                "ℹ️ All references are already assigned. Nothing to do."
            )
            await query.message.reply_text("Use the menu to start again.", reply_markup=_main_menu_for(update.effective_user.id))
            return ConversationHandler.END
        sess.refs = new_refs
        await query.edit_message_text(
            f"⏭ Skipping already-assigned refs.\n"
            f"Proceeding with *{len(new_refs)}* new reference(s).",
            parse_mode="Markdown",
        )
    else:  # "all"
        await query.edit_message_text(
            f"🔄 Reassigning all *{len(sess.refs)}* reference(s).",
            parse_mode="Markdown",
        )

    return await _proceed_to_valuer_pick(query.message, sess, sess.refs)


# ──────────────────────────────────────────────────────────
# Step 2b — pick saved valuer or "search new"
# ──────────────────────────────────────────────────────────
async def recv_valuer_source(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    sess = get_sess(ctx)
    data = query.data.split(":")[1]

    if data == "new":
        await query.edit_message_text(
            "Step 2 — Enter the *valuer name* to search:\n"
            "_Partial names work, e.g._ `JOHN KAMAU`",
            parse_mode="Markdown",
        )
        return S.VALUER_NAME
    else:
        saved = load_saved_valuers()
        idx = int(data)
        if idx >= len(saved):
            await query.edit_message_text(
                "⚠️ That saved valuer no longer exists. Please start over.",
                reply_markup=_main_menu_for(update.effective_user.id),
            )
            return ConversationHandler.END
        sv = saved[idx]
        sess.saved_valuer = sv
        await query.edit_message_text(
            f"✅ Valuer: *{md_escape(sv['name'])}*\n\n"
            "Step 3 — Choose *credential profile*:",
            parse_mode="Markdown",
            reply_markup=_cred_keyboard(),
        )
        return S.CHOOSE_CRED


# ──────────────────────────────────────────────────────────
# Step 2c — receive valuer name (search new path)
# ──────────────────────────────────────────────────────────
async def recv_valuer_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    sess = get_sess(ctx)
    sess.valuer_name = update.message.text.strip()
    await update.message.reply_text(
        f"✅ Searching for: *{md_escape(sess.valuer_name)}*\n\n"
        "Step 3 — Choose *credential profile*:",
        parse_mode="Markdown",
        reply_markup=_cred_keyboard(),
    )
    return S.CHOOSE_CRED


# ──────────────────────────────────────────────────────────
# Step 3 — credential chosen → use cache or full login
# ──────────────────────────────────────────────────────────
async def recv_cred_choice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    sess = get_sess(ctx)
    cred_type = query.data.split(":")[1]
    sess.cred_type = cred_type
    creds = CRED_MAP[cred_type]

    # ── Cached tokens path ────────────────────────────────
    cached = get_valid_tokens(cred_type)
    if cached:
        sess.tokens  = cached
        sess.session = build_session()
        logger.info("Using cached tokens for %s", cred_type)

        if sess.saved_valuer:
            # Saved valuer + cached tokens → jump straight to confirm
            sv = sess.saved_valuer
            refs_list = "\n".join(f"  • `{r}`" for r in sess.refs)
            await query.edit_message_text(
                f"🔑 Cached login: *{CRED_LABELS[cred_type]}*\n\n"
                f"📋 *Assignment Summary*\n\n"
                f"*Valuer:* {md_escape(sv['name'])}\n"
                f"*User ID:* `{sv['uid']}`\n\n"
                f"*References ({len(sess.refs)}):*\n{refs_list}\n\n"
                f"Proceed?",
                parse_mode="Markdown",
                reply_markup=_confirm_keyboard(),
            )
            return S.CONFIRM
        else:
            # Cached tokens + new search → search valuers
            await query.edit_message_text(
                f"🔑 Cached login: *{CRED_LABELS[cred_type]}*\n\n"
                f"🔍 Searching for valuer *{md_escape(sess.valuer_name)}*…",
                parse_mode="Markdown",
            )
            results = await _do_valuer_search(query.message, sess)
            if results is None:
                await query.message.reply_text(
                    "Use the menu to start again.", reply_markup=_main_menu_for(update.effective_user.id)
                )
                return ConversationHandler.END
            if not results:
                await query.message.reply_text(
                    f"⚠️ No valuers found matching *{md_escape(sess.valuer_name)}*.",
                    parse_mode="Markdown",
                    reply_markup=_main_menu_for(update.effective_user.id),
                )
                return ConversationHandler.END
            return await _show_valuer_keyboard(query.message, sess, results)

    # ── Full login path ───────────────────────────────────
    await query.edit_message_text(
        f"✅ Credential: *{CRED_LABELS[cred_type]}* (`{creds['username']}`)\n\n"
        "Step 4 — 🔐 Sending login request…",
        parse_mode="Markdown",
    )

    sess.session = build_session()
    try:
        resp = sess.session.post(
            AUTH_LOGIN_URL,
            json={
                "username": creds["username"],
                "password": creds["password"],
                "usertype": creds["usertype"],
                "otpcode":  "",
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("success") is False and "error" in data:
            raise RuntimeError(data.get("error") or data.get("message"))
    except Exception as e:
        await query.message.reply_text(
            f"❌ Login failed: `{e}`\n\nUse the menu to retry.",
            parse_mode="Markdown",
            reply_markup=_main_menu_for(update.effective_user.id),
        )
        return ConversationHandler.END

    await query.message.reply_text(
        "📲 OTP has been sent to the registered device.\n\n"
        "Step 4 — Please *reply with the OTP code* now:",
        parse_mode="Markdown",
    )
    return S.WAIT_OTP


# ──────────────────────────────────────────────────────────
# Step 4 — receive OTP → verify → cache tokens → search / confirm
# ──────────────────────────────────────────────────────────
async def recv_otp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    sess  = get_sess(ctx)
    otp   = update.message.text.strip()
    creds = CRED_MAP[sess.cred_type]

    await update.message.reply_text("🔄 Verifying OTP…")

    try:
        resp = sess.session.post(
            AUTH_OTP_VERIFY_URL,
            json={
                "username": creds["username"],
                "password": creds["password"],
                "otpcode":  otp,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        details      = data.get("details", {})
        access_token = details.get("access_token")
        jwt          = details.get("jwt")
        refresh_token = details.get("refresh_token", "")
        if not access_token or not jwt:
            raise RuntimeError(f"Tokens missing. Keys: {list(data.keys())}")

        sess.tokens = AuthTokens(access_token=access_token, jwt=jwt)
        persist_tokens(sess.cred_type, access_token, jwt, refresh_token)

    except Exception as e:
        await update.message.reply_text(
            f"❌ OTP verification failed: `{e}`\n\nSend the OTP again or tap 🛑 Cancel.",
            parse_mode="Markdown",
        )
        return S.WAIT_OTP

    await update.message.reply_text("✅ Authenticated!")

    if sess.saved_valuer:
        # Saved valuer selected earlier → jump to confirm
        sv = sess.saved_valuer
        refs_list = "\n".join(f"  • `{r}`" for r in sess.refs)
        await update.message.reply_text(
            f"📋 *Assignment Summary*\n\n"
            f"*Valuer:* {md_escape(sv['name'])}\n"
            f"*User ID:* `{sv['uid']}`\n\n"
            f"*References ({len(sess.refs)}):*\n{refs_list}\n\n"
            f"Proceed?",
            parse_mode="Markdown",
            reply_markup=_confirm_keyboard(),
        )
        return S.CONFIRM

    await update.message.reply_text(
        f"🔍 Searching for valuer *{md_escape(sess.valuer_name)}*…", parse_mode="Markdown"
    )
    results = await _do_valuer_search(update.message, sess)
    if results is None:
        await update.message.reply_text(
            "Use the menu to start again.", reply_markup=_main_menu_for(update.effective_user.id)
        )
        return ConversationHandler.END
    if not results:
        await update.message.reply_text(
            f"⚠️ No valuers found matching *{md_escape(sess.valuer_name)}*.",
            parse_mode="Markdown",
            reply_markup=_main_menu_for(update.effective_user.id),
        )
        return ConversationHandler.END
    return await _show_valuer_keyboard(update.message, sess, results)


# ──────────────────────────────────────────────────────────
# Step 5 — valuer selected → confirm
# ──────────────────────────────────────────────────────────
async def recv_valuer_select(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    sess = get_sess(ctx)
    idx  = int(query.data.split(":")[1])
    sess.selected_idx = idx
    v    = sess.valuers[idx]
    sd   = v.get("staff_details", {})
    name = " ".join(filter(None, [sd.get("firstname"), sd.get("middlename"), sd.get("lastname")]))
    uid  = sd.get("user_id", v.get("id", "?"))

    refs_list = "\n".join(f"  • `{r}`" for r in sess.refs)
    await query.edit_message_text(
        f"📋 *Assignment Summary*\n\n"
        f"*Valuer:* {md_escape(name)}\n"
        f"*User ID:* `{uid}`\n\n"
        f"*References ({len(sess.refs)}):*\n{refs_list}\n\n"
        f"Proceed?",
        parse_mode="Markdown",
        reply_markup=_confirm_keyboard(),
    )
    return S.CONFIRM


# ──────────────────────────────────────────────────────────
# Post-assignment verification — built on Lookup Reference's primitives
# ──────────────────────────────────────────────────────────
def _lookup_one_ref(tokens: AuthTokens, ref: str, workflow: str) -> Tuple[str, Dict]:
    """Search + detail-fetch for a single ref, via the Stamp Duty or LRD
    primitives per workflow. Returns (formatted result string for display,
    raw context dict for persist_assignment enrichment).

    Only ever called (via _post_assignment_report) for a ref the direct
    assign POST just returned success for — so a Stamp Duty "not found"
    result here is a specific, meaningful signal, not a generic miss: the
    assign call has no "is this ref actually at the assignable node yet"
    check of its own (unlike dlv_batch.py's queue, which only ever calls
    the same endpoint once a ref is confirmed to be there), so a 200
    response doesn't guarantee the assignment actually took effect. If
    _lu_search_ref can't find the ref in DLV's own list moments later, the
    most likely explanation is it hasn't been forwarded there from the
    assessor stage yet — meaning this assignment has nothing to attach to,
    and whoever the assessor's stage eventually forwards it to (a human
    DLV officer, same as it would be for any ref) may pick a different
    valuer entirely before this bot gets another chance. The warning
    below calls this out explicitly and points at 📥 DLV Batch, which
    exists specifically to retry until a ref actually reaches that node."""
    if workflow == "land_rent":
        item = _lu_search_ref_lrd(tokens, ref)
        if not item:
            return f"⚠️ `{ref}` — not found in post-assignment lookup", {}
        detail = _lu_fetch_detail_lrd(tokens, item["id"])
        return _lu_format_lrd_result(ref, item, detail), _lu_extract_context_lrd(item, detail)

    item = _lu_search_ref(tokens, ref)
    if not item:
        return (
            f"⚠️ `{ref}` — not found in DLV yet (likely still at the assessor stage). "
            "This assignment may not take effect until it's forwarded — consider "
            "queuing via 📥 DLV Batch instead, so it's assigned automatically the "
            "moment it arrives, before it can be forwarded to a different valuer.",
            {},
        )
    detail = _lu_fetch_detail(tokens, item["id"])
    return _lu_format_result(ref, item, detail), _lu_extract_context(item, detail)


def _post_assignment_report(tokens: AuthTokens, ok_refs: List[str], workflow: str) -> Tuple[List[str], Dict[str, Dict]]:
    """
    Run lookups for all successfully assigned refs in parallel. Returns
    (chunked message pages ready for Telegram, each ok ref's raw
    enrichment context for its saved_dlv_records.json record — see
    recv_confirm). workflow picks Stamp Duty vs LRD lookup primitives,
    same as _lookup_one_ref.
    """
    results: Dict[str, str] = {}
    extras:  Dict[str, Dict] = {}
    workers = min(len(ok_refs), 10)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {pool.submit(_lookup_one_ref, tokens, ref, workflow): ref for ref in ok_refs}
        for fut in _futures_as_completed(fut_map):
            ref = fut_map[fut]
            try:
                results[ref], extras[ref] = fut.result()
            except Exception as e:
                results[ref] = f"⚠️ `{ref}` — lookup error: {e}"
                extras[ref] = {}

    # Build paginated messages — start each page with the header
    header    = "📋 *Post-Assignment Verification*\n"
    divider   = "\n" + "─" * 30 + "\n"
    messages  = []
    current   = header

    for ref in ok_refs:
        block = results.get(ref, f"⚠️ `{ref}` — no result")
        chunk = divider + block if current != header else "\n" + block
        if len(current) + len(chunk) > 4000:
            messages.append(current.rstrip())
            current = header + "\n" + block
        else:
            current += chunk

    if current.strip() and current.strip() != header.strip():
        messages.append(current.rstrip())

    pages = messages if messages else [header + "\nNo results returned."]
    return pages, extras


# ──────────────────────────────────────────────────────────
# Step 6 — confirmed → run assignments → save valuer → show results
# ──────────────────────────────────────────────────────────
async def recv_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "confirm:no":
        await query.edit_message_text("❌ Assignment cancelled.")
        await query.message.reply_text("Use the menu to start again.", reply_markup=_main_menu_for(update.effective_user.id))
        return ConversationHandler.END

    sess = get_sess(ctx)

    if sess.saved_valuer:
        sv   = sess.saved_valuer
        name = sv["name"]
        uid  = sv["uid"]
        acct = sv["account_number"]
    else:
        v    = sess.valuers[sess.selected_idx]
        sd   = v.get("staff_details", {})
        uid  = sd.get("user_id", v.get("id"))
        name = " ".join(filter(None, [sd.get("firstname"), sd.get("middlename"), sd.get("lastname")]))
        acct = v.get("account_number", "?")

    await query.edit_message_text(
        f"⚙️ Assigning *{md_escape(name)}* to {len(sess.refs)} reference(s)…",
        parse_mode="Markdown",
    )

    headers = {
        "Authorization": f"Bearer {sess.tokens.access_token}",
        "JWTAUTH":       f"Bearer {sess.tokens.jwt}",
    }
    # Land Rent Determination's fix_parcel_number endpoint takes a narrower
    # body than Stamp Duty's — no "node" field, per confirmed working usage.
    if sess.workflow == "land_rent":
        url = LRD_FIX_PARCEL_NUMBER_URL
    else:
        url = STAMP_DUTY_FIX_APPLICATION_URL

    ok_refs, fail_refs = [], []
    result_lines = []

    for ref in sess.refs:
        try:
            if sess.workflow == "land_rent":
                body = {"reference_number": ref, "valuation_officer": uid}
            else:
                body = {"reference_number": ref, "valuation_officer": uid, "node": "VALUATION_STAMP_DUTY_VALUER_REPORT"}
            r = sess.session.post(url, headers=headers, json=body, timeout=30)
            r.raise_for_status()
            ok_refs.append(ref)
            result_lines.append(f"✅ `{ref}`")
        except Exception as e:
            logger.error("Assignment failed for %s: %s", ref, e)
            fail_refs.append(ref)
            result_lines.append(f"❌ `{ref}` — {_safe_err(e)}")

    if ok_refs:
        persist_valuer(name, uid, acct)          # auto-save valuer for future assignments
        for ref in ok_refs:
            # "Direct" distinguishes this from DLV Batch's queue-assigned refs
            # (tagged "Queue" or a user-chosen dlv_core.DLV_TAGS value) — New
            # Assignment always assigns immediately, never via a queue. "workflow"
            # is separate from "tag" — it's Stamp Duty vs Land Rent, not queue-vs-direct.
            persist_assignment(ref, name, uid, extra={
                "valuer_acct": acct, "tag": "Direct", "workflow": sess.workflow,
                "added_by": update.effective_user.id,
            })
            # Guard it against takeover from the instant it's assigned — see
            # hold_tasks.auto_hold_ref's docstring.
            auto_hold_ref(ref, name, uid)

    # Audit each uploaded screenshot (image → blob_store, metadata → saved_ocr_audit),
    # tagging each ref on the photo with its outcome. Best-effort — a counter/
    # store hiccup never affects the assignment just recorded above.
    for up in sess.uploads:
        up_assignments = [
            {"ref": r, "mode": "assigned" if r in ok_refs else ("failed" if r in fail_refs else "pending")}
            for r in up["refs"]
        ]
        try:
            await asyncio.to_thread(
                ocr_audit.record_upload, up["photo_bytes"],
                channel="new_assignment", uploaded_by=update.effective_user.id, ocr_source=up["source"],
                valuer_name=name, valuer_uid=uid, assignments=up_assignments,
            )
        except Exception as e:
            logger.error("OCR audit record failed (new assignment): %s", e)

    header = (
        f"🏁 *Assignment Complete*\n\n"
        f"*Valuer:* {md_escape(name)}\n"
        f"*Success:* {len(ok_refs)} / {len(sess.refs)}\n"
        f"*Failed:*  {len(fail_refs)} / {len(sess.refs)}\n"
    )

    async def _send_summary(text, reply_markup):
        await query.message.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)

    await _send_chunked_report(_send_summary, [header] + result_lines, join="\n")

    if fail_refs:
        await query.message.reply_text(
            "⚠️ Some assignments failed. Tap *📋 New Assignment* to retry failed refs.",
            parse_mode="Markdown",
        )

    if ok_refs:
        await query.message.reply_text("🔍 Fetching post-assignment status…", parse_mode="Markdown")
        pages, extras = await asyncio.to_thread(_post_assignment_report, sess.tokens, ok_refs, sess.workflow)
        for i, page in enumerate(pages):
            markup = _main_menu_for(update.effective_user.id) if i == len(pages) - 1 else None
            await query.message.reply_text(page, parse_mode="Markdown", reply_markup=markup)

        # Enrich each already-persisted assignment with whatever the
        # post-assignment lookup found (parcel/consideration/registry/county
        # for Stamp Duty, or parcel_number/child_parcels/node_code for LRD)
        # now that it's available — best-effort, so a lookup/write hiccup
        # here doesn't affect the assignment itself, already recorded above.
        for ref in ok_refs:
            ctx_extra = extras.get(ref)
            if not ctx_extra:
                continue
            try:
                # persist_assignment merges onto the existing record rather
                # than replacing it, so valuer_acct/tag/workflow from the
                # first call already survive without being repeated here —
                # re-passed anyway for explicitness/defensiveness, harmless
                # since the values are identical either way.
                persist_assignment(ref, name, uid, extra={
                    "valuer_acct": acct, "tag": "Direct", "workflow": sess.workflow, **ctx_extra,
                })
            except Exception as e:
                logger.error("persist_assignment enrichment failed for %s: %s", ref, e)

    return ConversationHandler.END


# ──────────────────────────────────────────────────────────
# Registration
# ──────────────────────────────────────────────────────────

def register(app: Application) -> None:
    """Wire the New Assignment conversation + /assignments into the given
    Application."""
    conv = ConversationHandler(
        entry_points=[
            CommandHandler("assign", cmd_assign),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_ASSIGN)}$"), cmd_assign),
        ],
        states={
            S.WORKFLOW_TYPE:      [CallbackQueryHandler(recv_workflow_type, pattern=r"^workflow:")],
            S.INPUT_METHOD:       [CallbackQueryHandler(recv_input_method, pattern=r"^input:")],
            S.REF_NUMBERS:        [MessageHandler(not_cancel, recv_refs)],
            S.RECV_PHOTOS:        [
                MessageHandler(filters.PHOTO, recv_photo),
                CallbackQueryHandler(recv_photo_done, pattern=r"^photo:done$"),
            ],
            S.CONFIRM_REFS:       [CallbackQueryHandler(recv_confirm_refs, pattern=r"^refs:")],
            S.REASSIGN_CONFIRM:   [CallbackQueryHandler(recv_reassign_confirm, pattern=r"^reassign:")],
            S.PICK_VALUER_SOURCE: [CallbackQueryHandler(recv_valuer_source, pattern=r"^src:")],
            S.VALUER_NAME:        [MessageHandler(not_cancel, recv_valuer_name)],
            S.CHOOSE_CRED:        [CallbackQueryHandler(recv_cred_choice, pattern=r"^cred:")],
            S.WAIT_OTP:           [MessageHandler(not_cancel, recv_otp)],
            S.SELECT_VALUER:      [CallbackQueryHandler(recv_valuer_select, pattern=r"^valuer:")],
            S.CONFIRM:            [CallbackQueryHandler(recv_confirm, pattern=r"^confirm:")],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            MessageHandler(_CANCEL_FILTER, cmd_cancel),
            MessageHandler(filters.TEXT, fallback),
        ],
        allow_reentry=True,
        per_message=False,
    )
    app.add_handler(conv)
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_ASSIGNMENTS)}$"), cmd_assignments))
