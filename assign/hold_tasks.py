#!/usr/bin/env python3
"""
hold_tasks.py
=============
Hold Tasks (✋ Hold Tasks button / /holdtasks) — guard specific assigned DLV
refs against being reassigned to someone else. Pick tasks (from this bot's
own tracked assignments, a live DLV query, or by typing ref number(s) and
picking a saved valuer) and a background job keeps re-checking them: if the
ref is still at the "valuer report pending" stage but the current valuer
differs from who it was held for, it's reassigned back automatically. Once
a held ref moves past that stage for any reason (completed, returned, back
to unassigned, or simply no longer found), it's released from the hold
queue on its own — no manual cleanup needed. The guard job's default check
interval is 1 minute (adjustable 1-10 min from the Held Queue viewer).

The manual-entry source (✏️ Manual Entry) only offers a pick from
saved_valuers.json — it never searches the live accounts API or asks for a
login, unlike New Assignment/Receive Tasks. A ref not yet in tracked
assignments or the live queue can still be held as long as its intended
valuer has been saved at least once (New Assignment/Receive Tasks auto-save
every valuer they use).

The by-parcel source (🏞 By Parcel Number) searches a parcel number across
the Valuation department (DLV + VALUER roles) via parcel_lookup.py's
_pl_search_parcel, lets the user pick one of the matching reference-number
tasks, then a saved valuer — same saved_valuers.json-only pick as Manual
Entry. If the selected ref isn't currently held by anyone (or is already
held by the picked valuer), it's added straight to the hold queue, same as
Manual Entry. If it's currently held by someone else, this module never
calls the reassignment endpoint directly — after a confirm step, the ref is
instead queued into DLV Batch's own queue (dlv_core.save_dlv_batch) for the
picked valuer; it only starts being guarded once DLV Batch actually assigns
it and the user adds it via Hold Tasks' Tracked Assignments source. This
deliberately avoids Hold Tasks making an unreviewed live reassignment call
against a ref it didn't originate the hold for.

Tasks can be held two ways: explicit user selection (➕ Add Tasks to Hold /
🗑 Release Task(s) below), or automatically — auto_hold_ref() is called the
moment ANY assignment succeeds, direct or via a queue (see its docstring and
the call sites in new_assignment.py/quick_assign.py/dlv_batch.py), so every
assignment is guarded against takeover from the instant it's made, without
a separate manual step. Release is always automatic either way (see above).

load_hold_tasks/save_hold_tasks are adapters over dlv_core's consolidated
ref-keyed DLV-lifecycle store (Group A JSON consolidation, the last of its
three phases) — a held ref's `hold` sub-object lives on the same record as
its queue/assignment/closed state rather than in a separate file. Both
release paths (auto-release in _process_hold_item, manual release in
recv_ht_release_confirm) call dlv_core.clear_hold_and_remove before
save_hold_tasks, since save_hold_tasks itself never removes a ref — it
only ever adds/refreshes, same rule as dlv_core.save_dlv_batch.

Call register(app) from bot.py's main() to wire this feature in.
"""

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor, as_completed as _futures_as_completed
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Dict, List, Optional

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
    report_recipients,
    BTN_HOLD_TASKS,
    CPARAMS_DLV,
    CRED_LABELS,
    _any_valid_tokens,
    _be_cred_keyboard,
    _CANCEL_FILTER,
    _DLV_STORE_LOCK,
    _main_menu_for,
    _parse_list_input,
    allowed,
    cmd_cancel,
    deny,
    fallback,
    get_valid_tokens,
    is_admin,
    is_ict_admin,
    load_saved_assignments,
    load_saved_valuers,
    load_user_names,
    logger,
    md_escape,
    not_cancel,
)
from dlv_core import (
    _classify_dlv_detail,
    _fetch_ref_detail_dlv,
    _load_consolidated,
    _save_consolidated,
    _search_ref_dlv,
    clear_hold_and_remove,
    load_dlv_batch,
    save_dlv_batch,
)
from endpoints import (
    STAMP_DUTY_APPLICATION_DETAIL_URL,
    STAMP_DUTY_APPLICATION_LIST_URL,
    STAMP_DUTY_FIX_APPLICATION_URL,
)
from lookup_reference import _LU_CRED_DEFAULT
from parcel_lookup import _pl_search_parcel
from task_block import assessor_field, consideration_field, format_labeled_block
from token_rotator import _AllTokensExhausted, _TokenRotator, fetch_with_rotation

_HT_WORKERS = 5   # worker pool size for both live-candidate detail lookups and the guard job

# (label, seconds) options for the check-interval picker — every whole minute from 1 to 10
_HT_INTERVAL_OPTIONS = [(f"{m} min", m * 60) for m in range(1, 11)]

# Current guard-job interval in seconds (default 1 min); changed via the Held Queue viewer
_hold_tasks_interval: int = 60


# ──────────────────────────────────────────────────────────
# States — Hold Tasks conversation
# ──────────────────────────────────────────────────────────
class HT(Enum):
    MENU                    = auto()   # "Add Tasks to Hold" vs "View Held Queue"
    CHOOSE_SOURCE           = auto()   # (Add) tracked assignments vs live DLV query vs manual entry vs by-parcel
    LIVE_CRED               = auto()   # (Add + live) pick a credential with a cached token
    SELECT_CANDIDATES       = auto()   # multi-select which candidate tasks to hold
    MANUAL_REF              = auto()   # (Add + manual) type one or more reference numbers
    MANUAL_VALUER           = auto()   # (Add + manual) pick a saved valuer to hold the typed ref(s) for
    PARCEL_INPUT            = auto()   # (Add + by-parcel) type a single parcel number
    PARCEL_SELECT           = auto()   # (Add + by-parcel) pick one matching reference-number task
    PARCEL_VALUER           = auto()   # (Add + by-parcel) pick a saved valuer for the selected ref
    PARCEL_CONFLICT_CONFIRM = auto()   # (Add + by-parcel) confirm queuing to DLV Batch when held by someone else
    VIEW_QUEUE              = auto()   # held items + interval/check-now/release buttons
    RELEASE_SELECT          = auto()   # multi-select which held refs to manually release
    SEARCH_REF              = auto()   # type a reference number to look up in the (scoped) held queue
    SEARCH_DECISION         = auto()   # found-ref detail shown — Release or Keep Holding


@dataclass
class HTSession:
    cred_type:             str          = ""
    candidates:            List[Dict]   = field(default_factory=list)   # [{ref, valuer_name, valuer_uid}]
    selected:               set         = field(default_factory=set)    # refs selected to hold
    manual_refs:           List[str]    = field(default_factory=list)   # (manual entry) refs awaiting a valuer pick
    parcel_matches:        List[Dict]   = field(default_factory=list)   # (by-parcel) search results awaiting ref pick
    parcel_ref:            str          = ""                            # (by-parcel) the selected reference number
    parcel_app_id:         str          = ""                            # (by-parcel) internal application id for the selected ref
    parcel_current_valuer: Optional[Dict] = None                        # (by-parcel) {"id", "names"} or None if unheld
    parcel_valuer:         Optional[Dict] = None                        # (by-parcel) the saved valuer picked to hold it for
    release_items:         List[Dict]   = field(default_factory=list)   # held-queue snapshot for release
    release_selected:       set         = field(default_factory=set)    # refs selected for release
    search_items:          List[Dict]   = field(default_factory=list)   # held-queue snapshot a 🔍 search may look up (scoped to the viewer)


def _get_ht_sess(ctx: ContextTypes.DEFAULT_TYPE) -> HTSession:
    # Lazily create and cache this chat's Hold Tasks session on the PTB user_data dict.
    if "ht_session" not in ctx.user_data:
        ctx.user_data["ht_session"] = HTSession()
    return ctx.user_data["ht_session"]


# ──────────────────────────────────────────────────────────
# Persistence — adapters over dlv_core's consolidated ref-keyed store
# (Group A JSON consolidation), preserving the original list-of-dicts
# shape so every call site in this module is unaffected.
# ──────────────────────────────────────────────────────────

def load_hold_tasks() -> List[Dict]:
    """Every ref currently held (has a `hold` sub-object and isn't
    status=="removed"), projected to the legacy saved_hold_tasks.json item
    shape: {ref, held_valuer_name, held_valuer_uid, held_at, last_checked,
    last_error}, plus `added_by`/`added_by_name` from the record's top level
    (NOT the hold sub-object — see save_hold_tasks) when present, so
    _ht_visible_items can scope the Held Queue to who added each ref. Only
    included when actually set, so a ref with no attribution (most records
    predating this, or any assignment path that doesn't track it) doesn't
    grow a None-valued key on every item."""
    store = _load_consolidated()
    out = []
    for ref, r in store.items():
        if not r.get("hold") or r.get("status") == "removed":
            continue
        item = {"ref": ref, **r["hold"]}
        if r.get("added_by") is not None:
            item["added_by"] = r["added_by"]
        if r.get("added_by_name"):
            item["added_by_name"] = r["added_by_name"]
        out.append(item)
    return out


def auto_hold_ref(ref: str, valuer_name: str, valuer_uid: str) -> None:
    """Enroll `ref` into the Hold Tasks guard queue immediately after ANY
    successful assignment to valuer_name/valuer_uid — direct (New Assignment,
    Quick Assign's direct-assign branch) or via a queue (DLV Batch's
    processing job, for every queue source: its own recv_db_confirm, Quick
    Assign's queue-fallback, Parcel Watch, etc.). This is what makes every
    assignment automatically guarded against takeover until its status/node
    moves past the valuer-report-pending stage (see this module's docstring),
    rather than requiring the explicit ➕ Add Tasks to Hold step. Logs rather
    than raises on failure, since the assignment itself already succeeded and
    this is best-effort follow-up bookkeeping."""
    try:
        save_hold_tasks([{
            "ref":              ref,
            "held_valuer_name": valuer_name,
            "held_valuer_uid":  valuer_uid,
            "held_at":          datetime.now().isoformat(timespec="seconds"),
        }])
    except Exception as e:
        logger.error("Auto-hold enrollment failed for %s: %s", ref, e)


def save_hold_tasks(items: List[Dict]) -> None:
    """Upsert each item's hold fields onto whatever the store already knows
    about that ref — creating a bare status="assigned" record if the ref
    isn't tracked anywhere else yet (e.g. picked from a live DLV query this
    bot never itself assigned). Deliberately never touches a ref that's
    currently held but absent from `items` — same "add/refresh only, never
    remove" rule dlv_core.save_dlv_batch follows; both release paths in
    this module call dlv_core.clear_hold_and_remove first for exactly that
    reason. The load-modify-save cycle is serialized by _DLV_STORE_LOCK
    (see its definition in common.py) against every other writer of the
    same consolidated store — e.g. dlv_batch_job's save_dlv_batch, which
    runs on its own concurrent 1-minute job alongside this module's own
    hold_tasks_job.

    `added_by`/`added_by_name` on an item are pulled out and set at the
    TOP LEVEL of the record (same field DLV Batch/Quick Assign/persist_
    assignment use for per-user visibility, not nested inside `hold`), and
    only when the record doesn't already carry one — manually holding a ref
    someone else originally assigned must never reattribute it away from
    its original owner. This is what lets _ht_visible_items scope the Held
    Queue to "refs I added" for a plain user."""
    with _DLV_STORE_LOCK:
        store = _load_consolidated()
        for item in items:
            ref = item.get("ref")
            if not ref:
                continue
            hold_fields = {k: v for k, v in item.items() if k not in ("ref", "added_by", "added_by_name")}
            existing = store.get(ref) or {"ref": ref, "status": "assigned"}
            updated = {**existing, "hold": hold_fields}
            if not existing.get("added_by") and item.get("added_by") is not None:
                updated["added_by"] = item["added_by"]
                if item.get("added_by_name"):
                    updated["added_by_name"] = item["added_by_name"]
            store[ref] = updated
        _save_consolidated(store)


def _ht_sees_all(user_id: int) -> bool:
    """True if user_id sees EVERY held task (admin or ICT admin) — otherwise
    only the ones they themselves added."""
    return is_admin(user_id) or is_ict_admin(user_id)


def _ht_visible_items(items: List[Dict], user_id: int) -> List[Dict]:
    """Held items user_id may see/act on: all of them for admin/ICT admin,
    else only the ones whose `added_by` matches them. A held ref with no
    added_by at all (predates this, or came from an assignment path that
    doesn't track it) is therefore admin/ICT-only — same precedent as
    dlv_core.filter_own_records and ocr_audit._oh_visible_records."""
    if _ht_sees_all(user_id):
        return items
    return [i for i in items if i.get("added_by") == user_id]


# ──────────────────────────────────────────────────────────
# Candidate sources
# ──────────────────────────────────────────────────────────

def _ht_tracked_candidates(held_refs: set) -> List[Dict]:
    """Build the 'tracked assignments' candidate list from saved_assignments.json,
    skipping any ref already in the hold queue. Pure — no network calls."""
    assignments = load_saved_assignments()
    return [
        {"ref": ref, "valuer_name": data.get("valuer_name", ""), "valuer_uid": data.get("valuer_uid", "")}
        for ref, data in assignments.items()
        if ref not in held_refs
    ]


def _ht_headers(tokens: AuthTokens) -> dict:
    # Same DLV-role headers dlv_core.py's own search/detail calls use.
    return {
        "Authorization": f"Bearer {tokens.access_token}",
        "JWTAUTH":       f"Bearer {tokens.jwt}",
        "cparams":       CPARAMS_DLV,
    }


def _ht_current_valuer(actors: List[Dict]) -> Optional[Dict]:
    """Pick the VALUATION OFFICER out of a detail-view actors list. Returns
    {"id", "names"} or None if no such actor is present. Pure."""
    vo = next((a for a in actors if a.get("role") == "VALUATION OFFICER"), None)
    if not vo:
        return None
    user_details = vo.get("user_details") or {}
    return {"id": user_details.get("id", ""), "names": user_details.get("names", "")}


def _ht_fetch_ongoing_list(sess: requests.Session, headers: dict, request_type: str) -> List[Dict]:
    """Fetch every page of the 'Ongoing' DLV list for one request_type, following
    the API's 'next' cursor. Mirrors valuer_tasks._vt_fetch_all_tasks's pagination."""
    results: List[Dict] = []
    page = 1
    while True:
        params = {"filter": "Ongoing", "role": "DLV", "request_type": request_type, "search": "", "page": page}
        if request_type == "COUNTY_STAMP_DUTY":
            params["from_ardhipay"] = "true"
        try:
            resp = sess.get(STAMP_DUTY_APPLICATION_LIST_URL, headers=headers, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            results.extend(data.get("results") or [])
            if not data.get("next"):
                break
            page += 1
        except Exception as e:
            logger.warning("Hold Tasks live-list page %d (%s) failed: %s", page, request_type, e)
            break
    return results


def _ht_live_candidates(tokens: AuthTokens, held_refs: set) -> List[Dict]:
    """
    Build the 'live DLV queue' candidate list: every currently-Ongoing task
    (both STAMP_DUTY and COUNTY_STAMP_DUTY) that's at the valuer-report-pending
    stage, with its current valuer — skipping refs already held. Detail
    lookups run under multi-credential rotation since this can be a lot of
    calls (same resilience pattern Valuer Tasks/Job Distribution use for their
    own bulk live listings).
    """
    sess = build_session()
    headers = _ht_headers(tokens)
    tasks = (
        _ht_fetch_ongoing_list(sess, headers, "STAMP_DUTY")
        + _ht_fetch_ongoing_list(sess, headers, "COUNTY_STAMP_DUTY")
    )
    tasks = [t for t in tasks if t.get("reference_number") not in held_refs]
    if not tasks:
        return []

    token_pairs = [("__primary__", tokens)]
    rotator = _TokenRotator(token_pairs)
    candidates: List[Dict] = []
    exhausted = False

    with ThreadPoolExecutor(max_workers=_HT_WORKERS) as pool:
        fut_map = {
            pool.submit(
                fetch_with_rotation, sess, rotator, STAMP_DUTY_APPLICATION_DETAIL_URL,
                {"request_id": t.get("id")}, _ht_headers,
                context=f"hold candidate {t.get('reference_number')}",
            ): t
            for t in tasks
        }
        for fut in _futures_as_completed(fut_map):
            task = fut_map[fut]
            if exhausted:
                fut.cancel()
                continue
            try:
                detail = fut.result()
            except _AllTokensExhausted:
                exhausted = True
                logger.warning("Hold Tasks: all tokens exhausted while building live candidates")
                continue
            except Exception as e:
                logger.warning("Hold Tasks detail fetch failed for %s: %s", task.get("reference_number"), e)
                continue
            if detail.get("node") != "VALUATION_STAMP_DUTY_VALUER_REPORT":
                continue
            current = _ht_current_valuer(detail.get("actors") or [])
            if not current:
                continue
            candidates.append({
                "ref":         task.get("reference_number", ""),
                "valuer_name": current.get("names", ""),
                "valuer_uid":  current.get("id", ""),
            })

    return candidates


# ──────────────────────────────────────────────────────────
# Guard decision + background job
# ──────────────────────────────────────────────────────────

def _ht_decide(found: bool, info: Optional[Dict], current_valuer: Optional[Dict], held_uid: str) -> str:
    """
    Pure decision — no I/O — for one held ref given its live state:
      - "release": not found anymore, closed (completed/returned), or no
        longer at the valuer-report-pending stage (moved on, or reverted
        back to unassigned) — nothing left to guard.
      - "revert": still at valuer-report-pending, but held by someone other
        than the person we're guarding it for — reassign back to them.
      - "keep": still correctly held — no action needed.
    """
    if not found or not info or info["bucket"] == "closed" or info["node"] != "VALUATION_STAMP_DUTY_VALUER_REPORT":
        return "release"
    if current_valuer and str(current_valuer.get("id", "")) != str(held_uid):
        return "revert"
    return "keep"


def _process_hold_item(tokens: AuthTokens, http_sess: requests.Session, item: Dict) -> Dict:
    """
    Re-check one held ref's live status and act on _ht_decide's outcome:
    revert a takeover, release a resolved/vanished ref, or just record that
    it's still correctly held. Returns {"item", "keep", "line"} — pure w.r.t.
    shared state, so callers can run this across worker threads and merge
    results afterwards, same shape as dlv_batch._process_dlv_batch_item.
    """
    ref              = item.get("ref", "")
    held_valuer_uid  = item.get("held_valuer_uid", "")
    held_valuer_name = item.get("held_valuer_name", "")

    try:
        task = _search_ref_dlv(tokens, ref)
        if not task:
            return {"item": item, "keep": False, "line": f"🔓 `{ref}` — no longer found in DLV, released from hold"}

        detail = _fetch_ref_detail_dlv(tokens, task["id"])
        if not detail:
            item["last_error"] = "Detail fetch returned empty response"
            return {"item": item, "keep": True, "line": None}

        info           = _classify_dlv_detail(detail)
        current_valuer = _ht_current_valuer(detail.get("actors") or [])
        action         = _ht_decide(True, info, current_valuer, held_valuer_uid)

        if action == "release":
            reason = "completed/returned" if info["bucket"] == "closed" else "no longer at valuer-report-pending stage"
            return {"item": item, "keep": False, "line": f"🔓 `{ref}` — released ({reason})"}

        if action == "revert":
            other_name = (current_valuer or {}).get("names") or "someone else"
            resp = http_sess.post(
                STAMP_DUTY_FIX_APPLICATION_URL,
                headers={
                    "Authorization": f"Bearer {tokens.access_token}",
                    "JWTAUTH":       f"Bearer {tokens.jwt}",
                },
                json={
                    "reference_number":  ref,
                    "valuation_officer": held_valuer_uid,
                    "node":              "VALUATION_STAMP_DUTY_VALUER_REPORT",
                },
                timeout=30,
            )
            resp.raise_for_status()
            item["last_checked"] = datetime.now().isoformat(timespec="seconds")
            item["last_error"]   = ""
            return {
                "item": item, "keep": True,
                "line": f"🔁 `{ref}` — taken over by *{md_escape(other_name)}*, "
                        f"reverted back to *{md_escape(held_valuer_name)}*",
            }

        # action == "keep"
        item["last_checked"] = datetime.now().isoformat(timespec="seconds")
        item["last_error"]   = ""
        return {"item": item, "keep": True, "line": None}

    except Exception as e:
        # Keep for retry on error — same as dlv_batch's per-item exception handling.
        item["last_error"] = str(e)[:120]
        logger.warning("Hold Tasks check failed for %s: %s", ref, e)
        return {"item": item, "keep": True, "line": None}


def _process_hold_items(tokens: AuthTokens) -> str:
    """
    Re-check every held ref across worker threads (same parallel-I/O pattern
    dlv_batch._process_dlv_batch_items uses). Returns a report string of only
    the noteworthy lines (reverts + releases) — "" if nothing changed.
    """
    items = load_hold_tasks()
    if not items:
        return ""

    http_sess = build_session()
    lines:     List[str]  = []
    remaining: List[Dict] = []
    released:  List[str]  = []

    with ThreadPoolExecutor(max_workers=_HT_WORKERS) as pool:
        fut_map = {pool.submit(_process_hold_item, tokens, http_sess, item): item for item in items}
        for fut in _futures_as_completed(fut_map):
            result = fut.result()
            if result["line"]:
                lines.append(result["line"])
            if result["keep"]:
                remaining.append(result["item"])
            else:
                released.append(result["item"].get("ref", ""))

    # save_hold_tasks never removes a ref on its own (see its docstring) —
    # an auto-release has no other status call updating these refs, so
    # clear the hold explicitly before the trimmed list is saved.
    if released:
        clear_hold_and_remove(released)
    save_hold_tasks(remaining)
    return "\n".join(lines)


async def _hold_tasks_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """PTB repeating job: re-check every held ref and revert any takeover, releasing
    anything that's moved past the guarded stage. Broadcasts only when something
    actually happened — a silent tick never spams every allowed user."""
    items = load_hold_tasks()
    if not items:
        return

    tokens = _any_valid_tokens()
    if not tokens:
        logger.warning("Hold Tasks job: no valid tokens — skipping cycle.")
        return

    report = await asyncio.to_thread(_process_hold_items, tokens)
    if not report:
        return

    msg = f"✋ *Hold Tasks (auto)*\n{report}"
    if len(msg) > 4000:
        msg = msg[:4000] + "\n…_(truncated)_"
    for chat_id in report_recipients():
        try:
            await context.bot.send_message(chat_id, msg, parse_mode="Markdown")
        except Exception as e:
            logger.warning("Hold Tasks job notify error for %s: %s", chat_id, e)


# ──────────────────────────────────────────────────────────
# Keyboards
# ──────────────────────────────────────────────────────────

def _ht_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Tasks to Hold", callback_data="ht_menu:add")],
        [InlineKeyboardButton("📋 View Held Queue",   callback_data="ht_menu:view")],
        [InlineKeyboardButton("🛑 Cancel",            callback_data="ht_menu:cancel")],
    ])


def _ht_source_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📂 Tracked Assignments", callback_data="ht_src:tracked")],
        [InlineKeyboardButton("🌐 Live DLV Queue",       callback_data="ht_src:live")],
        [InlineKeyboardButton("✏️ Manual Entry",         callback_data="ht_src:manual")],
        [InlineKeyboardButton("🏞 By Parcel Number",     callback_data="ht_src:parcel")],
        [InlineKeyboardButton("🛑 Cancel",               callback_data="ht_src:cancel")],
    ])


def _ht_manual_valuer_keyboard(saved: List[Dict]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"👤 {sv['name']}", callback_data=f"ht_mval:{i}")]
        for i, sv in enumerate(saved)
    ]
    rows.append([InlineKeyboardButton("🛑 Cancel", callback_data="ht_mval:cancel")])
    return InlineKeyboardMarkup(rows)


def _ht_parcel_select_keyboard(matches: List[Dict]) -> InlineKeyboardMarkup:
    # One row per parcel-search match — tapping immediately selects that ref (no multi-select).
    rows = [
        [InlineKeyboardButton(
            f"{m.get('reference_number', '?')} — {(m.get('application_status') or '—').upper()}",
            callback_data=f"ht_pref:{i}",
        )]
        for i, m in enumerate(matches)
    ]
    rows.append([InlineKeyboardButton("🛑 Cancel", callback_data="ht_pref:cancel")])
    return InlineKeyboardMarkup(rows)


def _ht_parcel_valuer_keyboard(saved: List[Dict]) -> InlineKeyboardMarkup:
    # Same saved-valuer picker shape as Manual Entry, under its own callback
    # prefix (ht_pval:) to keep the two sources' handlers independently testable.
    rows = [
        [InlineKeyboardButton(f"👤 {sv['name']}", callback_data=f"ht_pval:{i}")]
        for i, sv in enumerate(saved)
    ]
    rows.append([InlineKeyboardButton("🛑 Cancel", callback_data="ht_pval:cancel")])
    return InlineKeyboardMarkup(rows)


def _ht_parcel_conflict_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📥 Queue in DLV Batch", callback_data="ht_pconf:yes"),
        InlineKeyboardButton("🛑 Cancel",              callback_data="ht_pconf:no"),
    ]])


def _ht_select_keyboard(candidates: List[Dict], selected: set) -> InlineKeyboardMarkup:
    rows = []
    for i, c in enumerate(candidates):
        icon = "✅" if c["ref"] in selected else "⬜"
        rows.append([InlineKeyboardButton(
            f"{icon} {c['ref']} — {c.get('valuer_name') or 'Unassigned'}",
            callback_data=f"ht_toggle:{i}",
        )])
    rows.append([
        InlineKeyboardButton(f"✋ Hold Selected ({len(selected)})", callback_data="ht_confirm"),
        InlineKeyboardButton("🛑 Cancel", callback_data="ht_cancel"),
    ])
    return InlineKeyboardMarkup(rows)


def _ht_queue_keyboard(items: List[Dict], current_interval: int) -> InlineKeyboardMarkup:
    interval_buttons = [
        InlineKeyboardButton(
            f"{'✅ ' if current_interval == secs else ''}{label}",
            callback_data=f"htq:interval:{secs}",
        )
        for label, secs in _HT_INTERVAL_OPTIONS
    ]
    rows = [[InlineKeyboardButton("▶️ Check Now", callback_data="htq:now")]]
    rows.extend(interval_buttons[i:i + 2] for i in range(0, len(interval_buttons), 2))
    if items:
        rows.append([InlineKeyboardButton("🔍 Search Held Ref", callback_data="htq:search")])
        rows.append([InlineKeyboardButton("🗑 Release Task(s)", callback_data="htq:release")])
    rows.append([InlineKeyboardButton("❌ Close", callback_data="htq:close")])
    return InlineKeyboardMarkup(rows)


def _ht_release_keyboard(items: List[Dict], selected: set) -> InlineKeyboardMarkup:
    rows = []
    for i, item in enumerate(items):
        ref  = item.get("ref", "")
        icon = "✅" if ref in selected else "⬜"
        rows.append([InlineKeyboardButton(
            f"{icon} {ref} — {item.get('held_valuer_name') or 'Unassigned'}",
            callback_data=f"ht_reltoggle:{i}",
        )])
    rows.append([
        InlineKeyboardButton(f"🗑 Release Selected ({len(selected)})", callback_data="ht_relconfirm"),
        InlineKeyboardButton("🛑 Cancel", callback_data="ht_relcancel"),
    ])
    return InlineKeyboardMarkup(rows)


def _ht_interval_label(interval: int) -> str:
    # Reverse-lookup for display — falls back to the raw seconds if it's ever off-menu.
    return {secs: label for label, secs in _HT_INTERVAL_OPTIONS}.get(interval, f"{interval}s")


# ──────────────────────────────────────────────────────────
# Hold Tasks — conversation handlers
# ──────────────────────────────────────────────────────────

async def cmd_hold_tasks(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Entry point: reset session state and show the Add/View menu.
    if not allowed(update): return await deny(update)
    sess = _get_ht_sess(ctx)
    sess.cred_type  = ""
    sess.candidates = []
    sess.selected   = set()

    user_id    = update.effective_user.id
    held_count = len(_ht_visible_items(load_hold_tasks(), user_id))
    held_label = "Currently held" if _ht_sees_all(user_id) else "Currently held by you"
    await update.message.reply_text(
        f"✋ *Hold Tasks*\n\n"
        f"{held_label}: *{held_count}* task(s).\n\n"
        "Hold a task to guard its assignment — if someone else takes it over "
        "while it's still at the *valuer report pending* stage, it's "
        "automatically reassigned back to whoever's holding it.",
        parse_mode="Markdown",
        reply_markup=_ht_menu_keyboard(),
    )
    return HT.MENU


async def recv_ht_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Route the Add/View/Cancel choice.
    query  = update.callback_query
    await query.answer()
    action = query.data.split(":")[1]

    if action == "cancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    if action == "view":
        return await _ht_show_queue(query.edit_message_text, query.message.chat_id, ctx)

    await query.edit_message_text(
        "Where should the candidate list come from?",
        reply_markup=_ht_source_keyboard(),
    )
    return HT.CHOOSE_SOURCE


async def recv_ht_source(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Route the tracked/live/manual/by-parcel/Cancel choice on the Add path.
    query  = update.callback_query
    await query.answer()
    source = query.data.split(":")[1]
    sess   = _get_ht_sess(ctx)

    if source == "cancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    held_refs = {i.get("ref") for i in load_hold_tasks()}

    if source == "tracked":
        sess.candidates = _ht_tracked_candidates(held_refs)
        return await _ht_show_candidates(query.edit_message_text, query.message.chat_id, ctx, sess)

    if source == "manual":
        await query.edit_message_text(
            "✏️ Type the reference number(s) to hold — one per line, or comma-separated:",
        )
        return HT.MANUAL_REF

    if source == "parcel":
        await query.edit_message_text(
            "🏞 Type a *parcel number* to search in the Valuation department:",
            parse_mode="Markdown",
        )
        return HT.PARCEL_INPUT

    kbd = _be_cred_keyboard()
    if not kbd:
        await query.edit_message_text(
            "❌ No valid cached tokens. Use *🔑 Refresh Auth* first.",
            parse_mode="Markdown",
        )
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    await query.edit_message_text("Select the account to search with:", reply_markup=kbd)
    return HT.LIVE_CRED


async def recv_ht_live_cred(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Confirm the picked credential still has valid tokens, then run the live search.
    query = update.callback_query
    await query.answer()
    sess           = _get_ht_sess(ctx)
    sess.cred_type = query.data.split(":")[1]

    tokens = get_valid_tokens(sess.cred_type)
    if not tokens:
        await query.edit_message_text("❌ Tokens expired. Use *🔑 Refresh Auth* first.", parse_mode="Markdown")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    await query.edit_message_text("⏳ Searching the live DLV queue, please wait…")
    held_refs       = {i.get("ref") for i in load_hold_tasks()}
    sess.candidates = await asyncio.to_thread(_ht_live_candidates, tokens, held_refs)
    return await _ht_show_candidates(query.edit_message_text, query.message.chat_id, ctx, sess)


async def _ht_show_candidates(edit_fn, chat_id: int, ctx: ContextTypes.DEFAULT_TYPE, sess: HTSession) -> int:
    # Shared by both candidate sources: show the multi-select keyboard, or end if empty.
    if not sess.candidates:
        await edit_fn("ℹ️ No candidate tasks found (or everything found is already held).")
        await ctx.bot.send_message(chat_id, "Use the menu to continue.", reply_markup=_main_menu_for(chat_id))
        return ConversationHandler.END

    sess.selected = set()
    await edit_fn(
        f"Select task(s) to hold ({len(sess.candidates)} found):",
        reply_markup=_ht_select_keyboard(sess.candidates, sess.selected),
    )
    return HT.SELECT_CANDIDATES


async def recv_ht_select_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Flip one candidate's selected state and redraw the keyboard.
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    idx  = int(query.data.split(":")[1])
    if 0 <= idx < len(sess.candidates):
        ref = sess.candidates[idx]["ref"]
        if ref in sess.selected:
            sess.selected.discard(ref)
        else:
            sess.selected.add(ref)
    await query.edit_message_reply_markup(reply_markup=_ht_select_keyboard(sess.candidates, sess.selected))
    return HT.SELECT_CANDIDATES


async def recv_ht_confirm_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Persist the selected candidates as new held items, or cancel/reprompt.
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    data = query.data  # "ht_confirm" | "ht_cancel"

    if data == "ht_cancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    if not sess.selected:
        await query.edit_message_reply_markup(reply_markup=_ht_select_keyboard(sess.candidates, sess.selected))
        return HT.SELECT_CANDIDATES

    by_ref = {c["ref"]: c for c in sess.candidates}
    now    = datetime.now().isoformat(timespec="seconds")
    held   = load_hold_tasks()
    for ref in sess.selected:
        c = by_ref.get(ref)
        if not c:
            continue
        held.append({
            "ref":              ref,
            "held_valuer_name": c.get("valuer_name", ""),
            "held_valuer_uid":  c.get("valuer_uid", ""),
            "held_at":          now,
            "last_checked":     "",
            "last_error":       "",
            "added_by":         query.from_user.id,
        })
    save_hold_tasks(held)

    refs = ", ".join(f"`{r}`" for r in sorted(sess.selected))
    await query.edit_message_text(f"✋ Now holding *{len(sess.selected)}* task(s):\n{refs}", parse_mode="Markdown")
    await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
    return ConversationHandler.END


async def recv_ht_manual_ref(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Parse the typed reference number(s), drop any already held, then
    either prompt for a saved valuer or — if none is saved yet — tell the
    user to assign one via New Assignment first (New Assignment auto-saves
    every valuer it assigns to)."""
    sess      = _get_ht_sess(ctx)
    held_refs = {i.get("ref") for i in load_hold_tasks()}
    refs      = list(dict.fromkeys(_parse_list_input(update.message.text)))
    new_refs  = [r for r in refs if r not in held_refs]

    if not refs:
        await update.message.reply_text("⚠️ No reference number found. Try again.")
        return HT.MANUAL_REF

    if not new_refs:
        await update.message.reply_text("ℹ️ All of those refs are already held.")
        await update.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(update.message.chat_id))
        return ConversationHandler.END

    saved = load_saved_valuers()
    if not saved:
        await update.message.reply_text(
            "⚠️ No saved valuers yet — assign a reference via *📋 New Assignment* first "
            "(it saves the valuer automatically), then try Hold Tasks again.",
            parse_mode="Markdown",
        )
        await update.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(update.message.chat_id))
        return ConversationHandler.END

    sess.manual_refs = new_refs
    skipped = len(refs) - len(new_refs)
    note    = f" ({skipped} already held, skipped)" if skipped else ""
    await update.message.reply_text(
        f"✅ *{len(new_refs)} reference(s)* queued{note}.\n\nSelect the valuer to hold them for:",
        parse_mode="Markdown",
        reply_markup=_ht_manual_valuer_keyboard(saved),
    )
    return HT.MANUAL_VALUER


async def recv_ht_manual_valuer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Persist sess.manual_refs as new held items under the picked saved
    valuer, or cancel."""
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    data = query.data.split(":")[1]  # index into saved valuers, or "cancel"

    if data == "cancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    saved = load_saved_valuers()
    idx   = int(data)
    if idx >= len(saved):
        await query.edit_message_text("⚠️ That saved valuer no longer exists. Please start over.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    sv  = saved[idx]
    now = datetime.now().isoformat(timespec="seconds")
    held = load_hold_tasks()
    for ref in sess.manual_refs:
        held.append({
            "ref":              ref,
            "held_valuer_name": sv.get("name", ""),
            "held_valuer_uid":  sv.get("uid", ""),
            "held_at":          now,
            "last_checked":     "",
            "last_error":       "",
            "added_by":         query.from_user.id,
        })
    save_hold_tasks(held)

    refs = ", ".join(f"`{r}`" for r in sorted(sess.manual_refs))
    await query.edit_message_text(
        f"✋ Now holding *{len(sess.manual_refs)}* task(s) for *{md_escape(sv.get('name', ''))}*:\n{refs}",
        parse_mode="Markdown",
    )
    await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
    return ConversationHandler.END


async def recv_ht_parcel_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Search the typed parcel number across the Valuation department
    (parcel_lookup._pl_search_parcel's DLV+VALUER role combos), drop any
    match already held, then show the remaining matches to pick one from."""
    sess = _get_ht_sess(ctx)
    raw  = (update.message.text or "").strip()
    parcels = _parse_list_input(raw)

    if not parcels:
        await update.message.reply_text("⚠️ Please enter a parcel number.")
        return HT.PARCEL_INPUT
    if len(parcels) > 1:
        await update.message.reply_text("⚠️ Enter only one parcel number for this flow. Try again.")
        return HT.PARCEL_INPUT

    parcel = parcels[0]
    tokens = get_valid_tokens(_LU_CRED_DEFAULT)
    if not tokens:
        await update.message.reply_text(
            f"❌ No valid cached tokens for *{CRED_LABELS.get(_LU_CRED_DEFAULT, _LU_CRED_DEFAULT)}*. "
            "Use *🔑 Refresh Auth* first.",
            parse_mode="Markdown",
            reply_markup=_main_menu_for(update.message.chat_id),
        )
        return ConversationHandler.END

    await update.message.reply_text(f"🔍 Searching for `{md_escape(parcel)}`…", parse_mode="Markdown")
    held_refs = {i.get("ref") for i in load_hold_tasks()}
    matches   = await asyncio.to_thread(_pl_search_parcel, tokens, parcel)
    matches   = [m for m in matches if m.get("reference_number") not in held_refs]

    if not matches:
        await update.message.reply_text(
            f"❌ No unheld application found for parcel `{md_escape(parcel)}` in the Valuation department.",
            parse_mode="Markdown",
            reply_markup=_main_menu_for(update.message.chat_id),
        )
        return ConversationHandler.END

    sess.parcel_matches = matches
    await update.message.reply_text(
        f"✅ Found *{len(matches)}* task(s) for `{md_escape(parcel)}`. Select one to hold:",
        parse_mode="Markdown",
        reply_markup=_ht_parcel_select_keyboard(matches),
    )
    return HT.PARCEL_SELECT


async def recv_ht_parcel_select(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Fetch the picked match's live detail to learn whether it's currently
    held by anyone, bail out if it's already closed, then prompt for a
    saved valuer to hold it for."""
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    data = query.data.split(":")[1]  # index into sess.parcel_matches, or "cancel"

    if data == "cancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    idx = int(data)
    if idx >= len(sess.parcel_matches):
        await query.edit_message_text("⚠️ That match is no longer available. Please start over.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    item   = sess.parcel_matches[idx]
    ref    = item.get("reference_number", "")
    app_id = item.get("id", "")

    tokens = get_valid_tokens(_LU_CRED_DEFAULT)
    if not tokens:
        await query.edit_message_text(
            f"❌ No valid cached tokens for *{CRED_LABELS.get(_LU_CRED_DEFAULT, _LU_CRED_DEFAULT)}*. "
            "Use *🔑 Refresh Auth* first.",
            parse_mode="Markdown",
        )
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    await query.edit_message_text(f"⏳ Checking `{md_escape(ref)}`'s current status…", parse_mode="Markdown")
    detail = await asyncio.to_thread(_fetch_ref_detail_dlv, tokens, app_id)
    if not detail:
        await query.message.reply_text(
            "⚠️ Could not fetch that task's detail. Please try again.",
            reply_markup=_main_menu_for(query.message.chat_id),
        )
        return ConversationHandler.END

    info = _classify_dlv_detail(detail)
    if info["bucket"] == "closed":
        await query.message.reply_text(
            f"❌ `{md_escape(ref)}` is already *{info['closed_reason']}* — nothing to hold.",
            parse_mode="Markdown",
            reply_markup=_main_menu_for(query.message.chat_id),
        )
        return ConversationHandler.END

    saved = load_saved_valuers()
    if not saved:
        await query.message.reply_text(
            "⚠️ No saved valuers yet — assign a reference via *📋 New Assignment* first "
            "(it saves the valuer automatically), then try Hold Tasks again.",
            parse_mode="Markdown",
            reply_markup=_main_menu_for(query.message.chat_id),
        )
        return ConversationHandler.END

    current = _ht_current_valuer(detail.get("actors") or [])
    sess.parcel_ref            = ref
    sess.parcel_app_id         = app_id
    sess.parcel_current_valuer = current
    holder_note = f"\n\nCurrently held by *{md_escape(current['names'])}*." if current else "\n\nNot currently held by anyone."

    await query.message.reply_text(
        f"✅ Selected `{md_escape(ref)}`.{holder_note}\n\nSelect the valuer to hold it for:",
        parse_mode="Markdown",
        reply_markup=_ht_parcel_valuer_keyboard(saved),
    )
    return HT.PARCEL_VALUER


async def recv_ht_parcel_valuer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Pick a saved valuer for the by-parcel-selected ref. If it's unheld or
    already held by this same valuer, hold it immediately (same as Manual
    Entry). If it's held by someone else, defer to a confirm step rather
    than holding or reassigning right away."""
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    data = query.data.split(":")[1]  # index into saved valuers, or "cancel"

    if data == "cancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    saved = load_saved_valuers()
    idx   = int(data)
    if idx >= len(saved):
        await query.edit_message_text("⚠️ That saved valuer no longer exists. Please start over.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    sv      = saved[idx]
    ref     = sess.parcel_ref
    current = sess.parcel_current_valuer

    if not current or str(current.get("id", "")) == str(sv.get("uid", "")):
        now  = datetime.now().isoformat(timespec="seconds")
        held = load_hold_tasks()
        held.append({
            "ref":              ref,
            "held_valuer_name": sv.get("name", ""),
            "held_valuer_uid":  sv.get("uid", ""),
            "held_at":          now,
            "last_checked":     "",
            "last_error":       "",
            "added_by":         query.from_user.id,
        })
        save_hold_tasks(held)
        await query.edit_message_text(
            f"✋ Now holding `{md_escape(ref)}` for *{md_escape(sv.get('name', ''))}*.",
            parse_mode="Markdown",
        )
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    sess.parcel_valuer = sv
    await query.edit_message_text(
        f"⚠️ `{md_escape(ref)}` is currently held by *{md_escape(current.get('names', ''))}*.\n\n"
        f"Send it to the DLV Batch queue for *{md_escape(sv.get('name', ''))}* instead? "
        "It will start being guarded by Hold Tasks once it's actually assigned from there.",
        parse_mode="Markdown",
        reply_markup=_ht_parcel_conflict_keyboard(),
    )
    return HT.PARCEL_CONFLICT_CONFIRM


async def recv_ht_parcel_conflict_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Queue the by-parcel-selected ref into DLV Batch for the picked valuer
    (never a direct reassignment call from this module), or cancel."""
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    data = query.data  # "ht_pconf:yes" | "ht_pconf:no"

    if data == "ht_pconf:no":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    ref = sess.parcel_ref
    sv  = sess.parcel_valuer
    existing = load_dlv_batch()
    if any(i.get("ref") == ref for i in existing):
        await query.edit_message_text(f"ℹ️ `{md_escape(ref)}` is already queued in DLV Batch.", parse_mode="Markdown")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    existing.append({
        "ref":         ref,
        "valuer_name": sv.get("name", ""),
        "valuer_uid":  sv.get("uid", ""),
        "valuer_acct": sv.get("account_number", ""),
        "queued_at":   datetime.now().isoformat(timespec="seconds"),
        "tag":         "",
    })
    save_dlv_batch(existing)

    await query.edit_message_text(
        f"📥 `{md_escape(ref)}` queued in DLV Batch for *{md_escape(sv.get('name', ''))}* "
        f"(was held by *{md_escape((sess.parcel_current_valuer or {}).get('names', ''))}*).\n\n"
        "Once it's been assigned there, add it to Hold Tasks via *Tracked Assignments* to start guarding it.",
        parse_mode="Markdown",
    )
    await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
    return ConversationHandler.END


async def _ht_show_queue(edit_fn, chat_id: int, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    # Render the held-queue report + action keyboard, scoped to what chat_id
    # may see (admin/ICT admin: everything; else only refs they added — see
    # _ht_visible_items) — or end if THEIR scoped view is empty, even if
    # other users do have tasks held.
    items = _ht_visible_items(load_hold_tasks(), chat_id)
    if not items:
        empty_msg = "✅ No tasks are currently held." if _ht_sees_all(chat_id) else "✅ You have no tasks currently held."
        await edit_fn(empty_msg)
        await ctx.bot.send_message(chat_id, "Use the menu to continue.", reply_markup=_main_menu_for(chat_id))
        return ConversationHandler.END

    title = "✋ *Held Tasks*" if _ht_sees_all(chat_id) else "✋ *Your Held Tasks*"
    lines = [f"{title} — {len(items)} task(s)\n"]
    for item in items:
        line = f"• `{item.get('ref', '?')}` → *{md_escape(item.get('held_valuer_name', '?'))}*"
        if item.get("last_error"):
            line += f"\n  ⚠️ _{item['last_error']}_"
        lines.append(line)
    lines.append(f"\n_Current check interval: {_ht_interval_label(_hold_tasks_interval)}_")

    msg = "\n".join(lines)
    if len(msg) > 4000:
        msg = msg[:4000] + "\n…_(truncated)_"

    await edit_fn(msg, parse_mode="Markdown", reply_markup=_ht_queue_keyboard(items, _hold_tasks_interval))
    return HT.VIEW_QUEUE


async def recv_ht_queue_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Handle Check Now / interval change / Release / Close from the Held Queue viewer.
    global _hold_tasks_interval
    query = update.callback_query
    await query.answer()
    data = query.data  # "htq:now" | "htq:interval:N" | "htq:release" | "htq:close"

    if data == "htq:close":
        await query.edit_message_reply_markup(reply_markup=None)
        return ConversationHandler.END

    if data == "htq:now":
        tokens = _any_valid_tokens()
        if not tokens:
            await query.edit_message_text("⚠️ No valid tokens — please authenticate first.")
            return ConversationHandler.END
        items_before = load_hold_tasks()
        if not items_before:
            await query.edit_message_text("✅ Nothing held — nothing to check.")
            return ConversationHandler.END
        await query.edit_message_text(f"⏳ Checking {len(items_before)} held task(s), please wait…")
        report    = await asyncio.to_thread(_process_hold_items, tokens)
        remaining = load_hold_tasks()
        msg = f"✋ *Hold Tasks — Check Result*\n{report}" if report else "ℹ️ Nothing changed."
        if remaining:
            msg += f"\n\n✋ *{len(remaining)} task(s) still held*"
        if len(msg) > 4000:
            msg = msg[:4000] + "\n…_(truncated)_"
        await query.edit_message_text(msg, parse_mode="Markdown")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    if data == "htq:release":
        sess                  = _get_ht_sess(ctx)
        # Scoped to what this user may act on — a non-admin/non-ICT-admin
        # must never be able to select (and thus release) a ref they didn't
        # add, even though the picker only shows what's passed here.
        sess.release_items    = _ht_visible_items(load_hold_tasks(), query.from_user.id)
        sess.release_selected = set()
        await query.edit_message_text(
            "🗑 Tap tasks to select, then confirm removal.",
            reply_markup=_ht_release_keyboard(sess.release_items, sess.release_selected),
        )
        return HT.RELEASE_SELECT

    if data == "htq:search":
        sess = _get_ht_sess(ctx)
        sess.search_items = _ht_visible_items(load_hold_tasks(), query.from_user.id)
        if not sess.search_items:
            await query.edit_message_text("ℹ️ You have no held tasks to search.")
            return HT.VIEW_QUEUE
        await query.edit_message_text("🔍 Type the reference number to look up:")
        return HT.SEARCH_REF

    if data.startswith("htq:interval:"):
        try:
            new_interval = int(data.split(":")[-1])
        except ValueError:
            return HT.VIEW_QUEUE
        _hold_tasks_interval = new_interval

        job_queue = ctx.job_queue
        if job_queue:
            for job in job_queue.get_jobs_by_name("hold_tasks_job"):
                job.schedule_removal()
            job_queue.run_repeating(
                _hold_tasks_job, interval=new_interval, first=new_interval, name="hold_tasks_job",
            )

        items = _ht_visible_items(load_hold_tasks(), query.from_user.id)
        await query.edit_message_reply_markup(reply_markup=_ht_queue_keyboard(items, _hold_tasks_interval))
        await query.message.reply_text(
            f"✅ Hold check interval set to *{_ht_interval_label(new_interval)}*.", parse_mode="Markdown",
        )
        return HT.VIEW_QUEUE

    return HT.VIEW_QUEUE


def _ht_search_decision_keyboard(ref: str) -> InlineKeyboardMarkup:
    # Literal ref in callback_data, same pattern dlv_batch._db_taken_keyboard
    # already uses — short enough to stay well under Telegram's 64-byte limit.
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Release",       callback_data=f"htsearch:release:{ref}"),
        InlineKeyboardButton("✋ Keep Holding",   callback_data=f"htsearch:keep:{ref}"),
    ]])


def _ht_format_search_detail(item: Dict, user_id: int, live: Optional[Dict], current_valuer: Optional[Dict]) -> str:
    """Build the labeled detail block for one searched held ref: who it's
    held for, when, local last-checked/error, live status/node/consideration
    (when the live lookup succeeded), and who's actually holding it live
    right now (may differ from held_valuer_name if a takeover hasn't been
    caught by the guard job yet). "Added By" is shown only to admin/ICT
    admin — for anyone else viewing their own held ref it's always "you",
    so showing it would be redundant."""
    fields = [("✋ Held For", item.get("held_valuer_name") or "—"),
              ("🕒 Held At",  item.get("held_at") or "—")]
    if item.get("last_checked"):
        fields.append(("🔄 Last Checked", item["last_checked"]))
    if item.get("last_error"):
        fields.append(("⚠️ Last Error", item["last_error"]))

    if live is None:
        fields.append(("📡 Live Status", "⚠️ unavailable right now"))
    else:
        fields.append(("📊 Status", live.get("application_status") or "—"))
        fields.append(("🔖 Node", live.get("node") or "—"))
        fields.append(consideration_field(live))
        fields.append(assessor_field(live))
        if current_valuer and current_valuer.get("names"):
            fields.append(("👤 Currently Held By (live)", current_valuer["names"]))

    if _ht_sees_all(user_id) and item.get("added_by"):
        added_by_name = item.get("added_by_name") or load_user_names().get(str(item["added_by"]), str(item["added_by"]))
        fields.append(("➕ Added By", added_by_name))

    return format_labeled_block(1, item.get("ref", "?"), fields)


async def recv_ht_search_ref(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Look up one typed reference number within the viewer's own scoped
    held-queue snapshot (sess.search_items, set by htq:search — never the
    full list, so a non-admin can't probe/act on someone else's held ref by
    guessing its number). Found -> fetch live status/node/consideration/
    current-valuer best-effort (a transient failure shows local info only,
    it never blocks the Release/Keep decision) and show it with the
    Release/Keep keyboard. Not found -> reprompt."""
    sess = _get_ht_sess(ctx)
    ref  = (update.message.text or "").strip()
    item = next((i for i in sess.search_items if i.get("ref") == ref), None)
    if not item:
        await update.message.reply_text(
            "⚠️ No held task found for that reference (or you don't have access to it). Try again, or 🛑 Cancel.",
        )
        return HT.SEARCH_REF

    live, current_valuer = None, None
    tokens = _any_valid_tokens()
    if tokens:
        try:
            task = _search_ref_dlv(tokens, ref)
            if task:
                detail         = _fetch_ref_detail_dlv(tokens, task["id"])
                live           = _classify_dlv_detail(detail)
                current_valuer = _ht_current_valuer(detail.get("actors") or [])
        except Exception as e:
            logger.warning("Hold Tasks search: live lookup failed for %s: %s", ref, e)

    block = _ht_format_search_detail(item, update.effective_user.id, live, current_valuer)
    await update.message.reply_text(
        f"🔍 *Held Task Detail*\n\n{block}\n\nRelease this task, or keep holding it?",
        parse_mode="Markdown",
        reply_markup=_ht_search_decision_keyboard(ref),
    )
    return HT.SEARCH_DECISION


async def recv_ht_search_decision(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Release or Keep Holding the single ref shown by recv_ht_search_ref.
    query = update.callback_query
    await query.answer()
    _, action, ref = query.data.split(":", 2)

    if action == "keep":
        await query.edit_message_text(f"✋ Still holding `{md_escape(ref)}`.", parse_mode="Markdown")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    remaining = [i for i in load_hold_tasks() if i.get("ref") != ref]
    clear_hold_and_remove({ref})
    save_hold_tasks(remaining)
    await query.edit_message_text(f"🔓 Released `{md_escape(ref)}` from hold.", parse_mode="Markdown")
    await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
    return ConversationHandler.END


async def recv_ht_release_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Flip one held item's selected-for-release state and redraw the keyboard.
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    idx  = int(query.data.split(":")[1])
    if 0 <= idx < len(sess.release_items):
        ref = sess.release_items[idx].get("ref")
        if ref in sess.release_selected:
            sess.release_selected.discard(ref)
        else:
            sess.release_selected.add(ref)
    await query.edit_message_reply_markup(
        reply_markup=_ht_release_keyboard(sess.release_items, sess.release_selected),
    )
    return HT.RELEASE_SELECT


async def recv_ht_release_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # Remove the selected refs from the hold queue, or cancel/reprompt.
    query = update.callback_query
    await query.answer()
    sess = _get_ht_sess(ctx)
    data = query.data  # "ht_relconfirm" | "ht_relcancel"

    if data == "ht_relcancel":
        await query.edit_message_text("❌ Cancelled.")
        await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
        return ConversationHandler.END

    if not sess.release_selected:
        await query.edit_message_reply_markup(
            reply_markup=_ht_release_keyboard(sess.release_items, sess.release_selected),
        )
        return HT.RELEASE_SELECT

    remaining = [i for i in load_hold_tasks() if i.get("ref") not in sess.release_selected]
    # save_hold_tasks never removes a ref on its own — a bare manual release
    # has no other status call, so clear the hold explicitly first.
    clear_hold_and_remove(sess.release_selected)
    save_hold_tasks(remaining)

    released_refs = ", ".join(f"`{r}`" for r in sorted(sess.release_selected))
    await query.edit_message_text(
        f"🔓 Released *{len(sess.release_selected)}* task(s) from hold:\n{released_refs}\n\n"
        f"{len(remaining)} task(s) still held.",
        parse_mode="Markdown",
    )
    await query.message.reply_text("Use the menu to continue.", reply_markup=_main_menu_for(query.message.chat_id))
    return ConversationHandler.END


# ──────────────────────────────────────────────────────────
# Registration — called from bot.py's main()
# ──────────────────────────────────────────────────────────

def register(app: Application) -> None:
    """Wire the Hold Tasks conversation and the repeating guard job into the given Application."""
    ht_conv = ConversationHandler(
        entry_points=[
            CommandHandler("holdtasks", cmd_hold_tasks),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_HOLD_TASKS)}$"), cmd_hold_tasks),
        ],
        states={
            HT.MENU:              [CallbackQueryHandler(recv_ht_menu, pattern=r"^ht_menu:")],
            HT.CHOOSE_SOURCE:      [CallbackQueryHandler(recv_ht_source, pattern=r"^ht_src:")],
            HT.LIVE_CRED:          [CallbackQueryHandler(recv_ht_live_cred, pattern=r"^be_cred:")],
            HT.SELECT_CANDIDATES:  [
                CallbackQueryHandler(recv_ht_select_toggle, pattern=r"^ht_toggle:"),
                CallbackQueryHandler(recv_ht_confirm_add,   pattern=r"^ht_confirm$|^ht_cancel$"),
            ],
            HT.MANUAL_REF:         [MessageHandler(not_cancel, recv_ht_manual_ref)],
            HT.MANUAL_VALUER:      [CallbackQueryHandler(recv_ht_manual_valuer, pattern=r"^ht_mval:")],
            HT.PARCEL_INPUT:       [MessageHandler(not_cancel, recv_ht_parcel_input)],
            HT.PARCEL_SELECT:      [CallbackQueryHandler(recv_ht_parcel_select, pattern=r"^ht_pref:")],
            HT.PARCEL_VALUER:      [CallbackQueryHandler(recv_ht_parcel_valuer, pattern=r"^ht_pval:")],
            HT.PARCEL_CONFLICT_CONFIRM: [CallbackQueryHandler(recv_ht_parcel_conflict_confirm, pattern=r"^ht_pconf:")],
            HT.VIEW_QUEUE:         [CallbackQueryHandler(recv_ht_queue_action, pattern=r"^htq:")],
            HT.RELEASE_SELECT:     [
                CallbackQueryHandler(recv_ht_release_toggle,  pattern=r"^ht_reltoggle:"),
                CallbackQueryHandler(recv_ht_release_confirm, pattern=r"^ht_relconfirm$|^ht_relcancel$"),
            ],
            HT.SEARCH_REF:         [MessageHandler(not_cancel, recv_ht_search_ref)],
            HT.SEARCH_DECISION:    [CallbackQueryHandler(recv_ht_search_decision, pattern=r"^htsearch:")],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            MessageHandler(_CANCEL_FILTER, cmd_cancel),
            MessageHandler(filters.TEXT, fallback),
        ],
        allow_reentry=True,
        per_message=False,
    )
    app.add_handler(ht_conv)
    app.job_queue.run_repeating(
        _hold_tasks_job, interval=_hold_tasks_interval, first=_hold_tasks_interval, name="hold_tasks_job",
    )
