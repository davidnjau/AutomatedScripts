#!/usr/bin/env python3
"""
Unit tests for hold_tasks.py — the persisted hold queue, the two candidate
sources (tracked assignments / live DLV query), the pure guard decision
(_ht_decide), the per-ref background check (_process_hold_item), the
repeating job's broadcast condition, and the conversation handlers.

Run with: python3 -m unittest discover -s assign/tests -v
"""

import asyncio
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dlv_core
import hold_tasks as ht
from ardhisasa_auth import AuthTokens

TOKENS = AuthTokens(access_token="acc", jwt="jwt")


def _run(coro):
    return asyncio.run(coro)


def _make_update_with_message(text=""):
    update = MagicMock()
    update.message.text = text
    update.message.reply_text = AsyncMock()
    update.effective_user.id = 123   # chat_id == user_id, this bot is 1:1 DM-only
    return update


def _make_update_with_callback(data):
    update = MagicMock()
    query = update.callback_query
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    query.message.reply_text = AsyncMock()
    query.message.chat_id = 123
    query.from_user.id = 123   # chat_id == user_id, this bot is 1:1 DM-only
    return update


# ── Persistence ──────────────────────────────────────────

class TestHoldTasksPersistence(unittest.TestCase):
    """load_hold_tasks/save_hold_tasks — adapters over dlv_core's
    consolidated ref-keyed store (Group A JSON consolidation), so the
    file constants to isolate live on dlv_core, not hold_tasks."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(dlv_core, "SAVED_HOLD_TASKS_FILE", os.path.join(self.tmpdir.name, "saved_hold_tasks.json")),
            patch.object(dlv_core, "SAVED_DLV_BATCH_FILE", os.path.join(self.tmpdir.name, "saved_dlv_batch.json")),
            patch.object(dlv_core, "SAVED_DLV_CLOSED_FILE", os.path.join(self.tmpdir.name, "saved_dlv_closed.json")),
            patch.object(dlv_core, "SAVED_ASSIGNMENTS_FILE", os.path.join(self.tmpdir.name, "saved_assignments.json")),
            patch.object(dlv_core, "SAVED_DLV_RECORDS_FILE", os.path.join(self.tmpdir.name, "saved_dlv_records.json")),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.tmpdir.cleanup()

    def test_load_missing_file_returns_empty(self):
        self.assertEqual(ht.load_hold_tasks(), [])

    def test_save_then_load_roundtrip(self):
        items = [{"ref": "REG/TSFR/ABC123", "held_valuer_name": "Jane"}]
        ht.save_hold_tasks(items)
        self.assertEqual(ht.load_hold_tasks(), items)

    def test_release_via_clear_hold_and_remove_excludes_from_load(self):
        ht.save_hold_tasks([{"ref": "REG/TSFR/ABC123", "held_valuer_name": "Jane"}])
        dlv_core.clear_hold_and_remove(["REG/TSFR/ABC123"])
        self.assertEqual(ht.load_hold_tasks(), [])

    def test_save_hold_tasks_never_touches_a_ref_already_released_this_cycle(self):
        """Regression: save_hold_tasks(remaining) must not resurrect a ref
        clear_hold_and_remove already released this same cycle, even though
        the ref is (correctly) absent from `remaining`."""
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane"}, {"ref": "B", "held_valuer_name": "Jane"}])
        dlv_core.clear_hold_and_remove(["B"])
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane"}])
        self.assertEqual([i["ref"] for i in ht.load_hold_tasks()], ["A"])

    def test_save_hold_tasks_creates_a_bare_record_for_an_untracked_ref(self):
        """A ref picked from a live DLV query this bot never itself
        assigned still needs a store record to attach its hold onto."""
        ht.save_hold_tasks([{"ref": "NEW_REF", "held_valuer_name": "Jane"}])
        store = dlv_core._load_consolidated()
        self.assertEqual(store["NEW_REF"]["status"], "assigned")
        self.assertEqual(store["NEW_REF"]["hold"]["held_valuer_name"], "Jane")

    def test_added_by_is_stored_at_top_level_not_inside_hold(self):
        # So filter_own_records-style access (and _ht_visible_items) can read
        # it the same way every other feature's added_by does, and so it
        # doesn't pollute the hold sub-object itself.
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane", "added_by": 111, "added_by_name": "Marcel"}])
        store = dlv_core._load_consolidated()
        self.assertEqual(store["A"]["added_by"], 111)
        self.assertEqual(store["A"]["added_by_name"], "Marcel")
        self.assertNotIn("added_by", store["A"]["hold"])

    def test_added_by_round_trips_through_load_hold_tasks(self):
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane", "added_by": 111}])
        item = ht.load_hold_tasks()[0]
        self.assertEqual(item["added_by"], 111)

    def test_load_hold_tasks_omits_added_by_key_when_never_set(self):
        # Preserves the exact-equality roundtrip test above (items with no
        # added_by must come back with no added_by key at all, not None).
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane"}])
        item = ht.load_hold_tasks()[0]
        self.assertNotIn("added_by", item)

    def test_save_hold_tasks_never_clobbers_an_existing_added_by(self):
        """Regression: manually holding a ref via Hold Tasks must never
        reattribute a ref someone else already owns (e.g. assigned it via
        Quick Assign) to whoever happens to add it to the hold queue."""
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane", "added_by": 111}])
        ht.save_hold_tasks([{"ref": "A", "held_valuer_name": "Jane", "added_by": 222}])
        self.assertEqual(ht.load_hold_tasks()[0]["added_by"], 111)


class TestHtSeesAllAndVisibleItems(unittest.TestCase):
    """_ht_sees_all / _ht_visible_items — admin or ICT admin see every held
    task; anyone else sees only the ones they themselves added. Mirrors
    ocr_audit._oh_sees_all/_oh_visible_records exactly."""

    def test_admin_sees_all(self):
        with patch.object(ht, "is_admin", return_value=True), patch.object(ht, "is_ict_admin", return_value=False):
            self.assertTrue(ht._ht_sees_all(9))

    def test_ict_admin_sees_all(self):
        with patch.object(ht, "is_admin", return_value=False), patch.object(ht, "is_ict_admin", return_value=True):
            self.assertTrue(ht._ht_sees_all(9))

    def test_plain_user_does_not_see_all(self):
        with patch.object(ht, "is_admin", return_value=False), patch.object(ht, "is_ict_admin", return_value=False):
            self.assertFalse(ht._ht_sees_all(9))

    def test_admin_gets_every_item_regardless_of_added_by(self):
        items = [{"ref": "A", "added_by": 1}, {"ref": "B", "added_by": 2}, {"ref": "C"}]
        with patch.object(ht, "is_admin", return_value=True), patch.object(ht, "is_ict_admin", return_value=False):
            self.assertEqual(ht._ht_visible_items(items, 9), items)

    def test_plain_user_sees_only_their_own(self):
        items = [{"ref": "A", "added_by": 9}, {"ref": "B", "added_by": 2}, {"ref": "C"}]
        with patch.object(ht, "is_admin", return_value=False), patch.object(ht, "is_ict_admin", return_value=False):
            visible = ht._ht_visible_items(items, 9)
        self.assertEqual([i["ref"] for i in visible], ["A"])

    def test_item_with_no_added_by_is_invisible_to_a_plain_user(self):
        items = [{"ref": "C"}]   # predates this feature, or an untracked path
        with patch.object(ht, "is_admin", return_value=False), patch.object(ht, "is_ict_admin", return_value=False):
            self.assertEqual(ht._ht_visible_items(items, 9), [])


class TestAutoHoldRef(unittest.TestCase):
    """auto_hold_ref — the hook new_assignment.py/quick_assign.py/dlv_batch.py
    all call the instant ANY assignment succeeds, so every assignment is
    guarded against takeover from the start, not just explicitly-held ones."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(dlv_core, "SAVED_HOLD_TASKS_FILE", os.path.join(self.tmpdir.name, "saved_hold_tasks.json")),
            patch.object(dlv_core, "SAVED_DLV_BATCH_FILE", os.path.join(self.tmpdir.name, "saved_dlv_batch.json")),
            patch.object(dlv_core, "SAVED_DLV_CLOSED_FILE", os.path.join(self.tmpdir.name, "saved_dlv_closed.json")),
            patch.object(dlv_core, "SAVED_ASSIGNMENTS_FILE", os.path.join(self.tmpdir.name, "saved_assignments.json")),
            patch.object(dlv_core, "SAVED_DLV_RECORDS_FILE", os.path.join(self.tmpdir.name, "saved_dlv_records.json")),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.tmpdir.cleanup()

    def test_enrolls_the_ref(self):
        ht.auto_hold_ref("REG/TSFR/ABC123", "Jane Doe", "uid-1")
        held = ht.load_hold_tasks()
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["ref"], "REG/TSFR/ABC123")
        self.assertEqual(held[0]["held_valuer_name"], "Jane Doe")
        self.assertEqual(held[0]["held_valuer_uid"], "uid-1")
        self.assertIn("held_at", held[0])

    def test_save_failure_is_logged_not_raised(self):
        with patch.object(ht, "save_hold_tasks", side_effect=RuntimeError("boom")):
            ht.auto_hold_ref("REG/TSFR/ABC123", "Jane Doe", "uid-1")   # must not raise

    def test_concurrent_save_hold_tasks_and_save_dlv_batch_never_lose_a_write(self):
        """Regression: hold_tasks_job and dlv_batch_job both run on their own
        1-minute repeating job, each independently load-modify-saving the
        same consolidated store with no coordination between the two
        modules — a real production incident traced to exactly this race.
        Both save_hold_tasks (here) and dlv_core.save_dlv_batch now go
        through the same _DLV_STORE_LOCK, so concurrent calls from both
        must not clobber each other's refs."""
        errors = []

        def _save_hold(n):
            try:
                ht.save_hold_tasks([{"ref": f"HELD{n}", "held_valuer_name": "Jane"}])
            except Exception as e:
                errors.append(e)

        def _save_batch(n):
            try:
                dlv_core.save_dlv_batch([{"ref": f"QUEUED{n}", "valuer_name": "Bob"}])
            except Exception as e:
                errors.append(e)

        threads = (
            [threading.Thread(target=_save_hold, args=(i,)) for i in range(10)]
            + [threading.Thread(target=_save_batch, args=(i,)) for i in range(10)]
        )
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        held_refs  = {r["ref"] for r in ht.load_hold_tasks()}
        batch_refs = {i["ref"] for i in dlv_core.load_dlv_batch()}
        self.assertEqual(held_refs, {f"HELD{i}" for i in range(10)})
        self.assertEqual(batch_refs, {f"QUEUED{i}" for i in range(10)})


# ── Candidate sources ────────────────────────────────────

class TestHtTrackedCandidates(unittest.TestCase):
    def test_builds_candidates_from_saved_assignments(self):
        assignments = {
            "REG/TSFR/A": {"valuer_name": "Jane Doe", "valuer_uid": "uid-1", "assigned_at": "2026-07-10"},
            "REG/TSFR/B": {"valuer_name": "John Roe", "valuer_uid": "uid-2", "assigned_at": "2026-07-11"},
        }
        with patch.object(ht, "load_saved_assignments", return_value=assignments):
            candidates = ht._ht_tracked_candidates(held_refs=set())
        self.assertEqual(len(candidates), 2)
        self.assertIn({"ref": "REG/TSFR/A", "valuer_name": "Jane Doe", "valuer_uid": "uid-1"}, candidates)

    def test_skips_already_held_refs(self):
        assignments = {"REG/TSFR/A": {"valuer_name": "Jane Doe", "valuer_uid": "uid-1"}}
        with patch.object(ht, "load_saved_assignments", return_value=assignments):
            candidates = ht._ht_tracked_candidates(held_refs={"REG/TSFR/A"})
        self.assertEqual(candidates, [])


class TestHtCurrentValuer(unittest.TestCase):
    def test_finds_valuation_officer(self):
        actors = [
            {"role": "ASSESSOR_OF_STAMP_DUTY", "user_details": {"id": "9", "names": "Some Assessor"}},
            {"role": "VALUATION OFFICER", "user_details": {"id": "42", "names": "Jane Doe"}},
        ]
        self.assertEqual(ht._ht_current_valuer(actors), {"id": "42", "names": "Jane Doe"})

    def test_no_valuation_officer_returns_none(self):
        actors = [{"role": "ASSESSOR_OF_STAMP_DUTY", "user_details": {"id": "9", "names": "Some Assessor"}}]
        self.assertIsNone(ht._ht_current_valuer(actors))

    def test_empty_actors_returns_none(self):
        self.assertIsNone(ht._ht_current_valuer([]))


# ── Guard decision (pure) ────────────────────────────────

class TestHtDecide(unittest.TestCase):
    OPEN_PENDING = {"bucket": "open", "node": "VALUATION_STAMP_DUTY_VALUER_REPORT"}
    OPEN_OTHER   = {"bucket": "open", "node": "VALUATION_STAMP_DUTY_CREATED"}
    CLOSED       = {"bucket": "closed", "node": "VALUATION_STAMP_DUTY_COMPLETED"}

    def test_not_found_releases(self):
        self.assertEqual(ht._ht_decide(False, None, None, "uid-1"), "release")

    def test_closed_releases(self):
        self.assertEqual(ht._ht_decide(True, self.CLOSED, {"id": "uid-1"}, "uid-1"), "release")

    def test_wrong_node_releases(self):
        self.assertEqual(ht._ht_decide(True, self.OPEN_OTHER, {"id": "uid-1"}, "uid-1"), "release")

    def test_same_valuer_keeps(self):
        self.assertEqual(ht._ht_decide(True, self.OPEN_PENDING, {"id": "uid-1"}, "uid-1"), "keep")

    def test_different_valuer_reverts(self):
        self.assertEqual(ht._ht_decide(True, self.OPEN_PENDING, {"id": "uid-2"}, "uid-1"), "revert")

    def test_id_type_mismatch_still_matches(self):
        # API ids can come back as int or str — comparison must not be type-sensitive.
        self.assertEqual(ht._ht_decide(True, self.OPEN_PENDING, {"id": 1}, "1"), "keep")

    def test_no_current_valuer_keeps(self):
        # Pending stage but no actor listed at all — nothing to revert against, so keep guarding.
        self.assertEqual(ht._ht_decide(True, self.OPEN_PENDING, None, "uid-1"), "keep")


# ── Per-ref background check ─────────────────────────────

class TestProcessHoldItem(unittest.TestCase):
    def setUp(self):
        self.item = {
            "ref": "REG/TSFR/ABC123", "held_valuer_name": "Jane Doe", "held_valuer_uid": "uid-1",
        }
        self.http_sess = MagicMock()

    def _run_item(self):
        return ht._process_hold_item(TOKENS, self.http_sess, dict(self.item))

    def test_not_found_is_released(self):
        with patch.object(ht, "_search_ref_dlv", return_value=None):
            result = self._run_item()
        self.assertFalse(result["keep"])
        self.assertIn("no longer found", result["line"])
        self.http_sess.post.assert_not_called()

    def test_empty_detail_is_kept_for_retry(self):
        with patch.object(ht, "_search_ref_dlv", return_value={"id": "1"}), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value=None):
            result = self._run_item()
        self.assertTrue(result["keep"])
        self.assertIsNone(result["line"])

    def test_closed_is_released(self):
        with patch.object(ht, "_search_ref_dlv", return_value={"id": "1"}), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value={"actors": []}), \
             patch.object(ht, "_classify_dlv_detail", return_value={
                 "bucket": "closed", "node": "VALUATION_STAMP_DUTY_COMPLETED",
             }):
            result = self._run_item()
        self.assertFalse(result["keep"])
        self.assertIn("released", result["line"])
        self.http_sess.post.assert_not_called()

    def test_same_valuer_is_kept_with_no_line(self):
        detail = {"actors": [{"role": "VALUATION OFFICER", "user_details": {"id": "uid-1", "names": "Jane Doe"}}]}
        with patch.object(ht, "_search_ref_dlv", return_value={"id": "1"}), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value=detail), \
             patch.object(ht, "_classify_dlv_detail", return_value={
                 "bucket": "open", "node": "VALUATION_STAMP_DUTY_VALUER_REPORT",
             }):
            result = self._run_item()
        self.assertTrue(result["keep"])
        self.assertIsNone(result["line"])
        self.http_sess.post.assert_not_called()

    def test_takeover_reverts_and_posts_correct_body(self):
        detail = {"actors": [{"role": "VALUATION OFFICER", "user_details": {"id": "uid-2", "names": "John Roe"}}]}
        self.http_sess.post.return_value = MagicMock(raise_for_status=lambda: None)
        with patch.object(ht, "_search_ref_dlv", return_value={"id": "1"}), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value=detail), \
             patch.object(ht, "_classify_dlv_detail", return_value={
                 "bucket": "open", "node": "VALUATION_STAMP_DUTY_VALUER_REPORT",
             }):
            result = self._run_item()
        self.assertTrue(result["keep"])
        self.assertIn("taken over by *John Roe*", result["line"])
        self.assertIn("reverted back to *Jane Doe*", result["line"])
        self.http_sess.post.assert_called_once()
        _, kwargs = self.http_sess.post.call_args
        self.assertEqual(kwargs["json"], {
            "reference_number":  "REG/TSFR/ABC123",
            "valuation_officer": "uid-1",
            "node":              "VALUATION_STAMP_DUTY_VALUER_REPORT",
        })

    def test_search_exception_is_kept_for_retry(self):
        with patch.object(ht, "_search_ref_dlv", side_effect=RuntimeError("boom")):
            result = self._run_item()
        self.assertTrue(result["keep"])
        self.assertIn("boom", result["item"]["last_error"])

    def test_transient_search_failure_does_not_release(self):
        # Regression: a DlvSearchError (every DLV filter errored transiently)
        # must KEEP the held ref for retry, not release it. Previously
        # _search_ref_dlv swallowed the errors and returned None, which read
        # as "no longer found" and falsely released still-valid holds on a
        # network blip (seen live: RemoteDisconnected bursts releasing refs).
        from dlv_core import DlvSearchError
        with patch.object(ht, "_search_ref_dlv", side_effect=DlvSearchError("reset")):
            result = self._run_item()
        self.assertTrue(result["keep"])
        self.assertIsNone(result["line"])
        self.http_sess.post.assert_not_called()

    def test_takeover_names_with_markdown_special_chars_are_escaped(self):
        """Regression: an unescaped '_' in a valuer name raised
        telegram.error.BadRequest ("can't find end of the entity") and
        crashed the whole send. See common.md_escape."""
        self.item["held_valuer_name"] = "Jane_Doe"
        detail = {"actors": [{"role": "VALUATION OFFICER", "user_details": {"id": "uid-2", "names": "John_Roe"}}]}
        self.http_sess.post.return_value = MagicMock(raise_for_status=lambda: None)
        with patch.object(ht, "_search_ref_dlv", return_value={"id": "1"}), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value=detail), \
             patch.object(ht, "_classify_dlv_detail", return_value={
                 "bucket": "open", "node": "VALUATION_STAMP_DUTY_VALUER_REPORT",
             }):
            result = self._run_item()
        self.assertIn("taken over by *John\\_Roe*", result["line"])
        self.assertIn("reverted back to *Jane\\_Doe*", result["line"])


class TestProcessHoldItems(unittest.TestCase):
    """_process_hold_items (plural) — the per-cycle driver; specifically
    that released refs go through clear_hold_and_remove before the trimmed
    list is saved, since save_hold_tasks never removes a ref on its own."""

    def test_released_refs_are_cleared_before_saving_the_trimmed_queue(self):
        items = [{"ref": "A", "held_valuer_name": "Jane"}, {"ref": "B", "held_valuer_name": "Jane"}]
        results = {
            "A": {"item": items[0], "keep": True, "line": None},
            "B": {"item": items[1], "keep": False, "line": "🔓 `B` — released"},
        }
        calls = []
        with patch.object(ht, "load_hold_tasks", return_value=items), \
             patch.object(ht, "build_session"), \
             patch.object(ht, "_process_hold_item", side_effect=lambda tokens, sess, item: results[item["ref"]]), \
             patch.object(ht, "clear_hold_and_remove", side_effect=lambda refs: calls.append(("clear_hold_and_remove", list(refs)))), \
             patch.object(ht, "save_hold_tasks", side_effect=lambda remaining: calls.append(("save_hold_tasks", remaining))):
            report = ht._process_hold_items(TOKENS)
        self.assertIn("released", report)
        self.assertEqual([c[0] for c in calls], ["clear_hold_and_remove", "save_hold_tasks"])
        self.assertEqual(calls[0][1], ["B"])
        self.assertEqual([i["ref"] for i in calls[1][1]], ["A"])

    def test_nothing_released_does_not_call_clear_hold_and_remove(self):
        items = [{"ref": "A", "held_valuer_name": "Jane"}]
        with patch.object(ht, "load_hold_tasks", return_value=items), \
             patch.object(ht, "build_session"), \
             patch.object(ht, "_process_hold_item", return_value={"item": items[0], "keep": True, "line": None}), \
             patch.object(ht, "clear_hold_and_remove") as mock_clear, \
             patch.object(ht, "save_hold_tasks"):
            ht._process_hold_items(TOKENS)
        mock_clear.assert_not_called()


class TestHtShowQueue(unittest.TestCase):
    """_ht_show_queue — the Held Tasks list; held_valuer_name must be
    escaped since it's free text, same crash class as _process_hold_item's
    takeover line."""

    def test_held_valuer_name_with_special_chars_is_escaped(self):
        edit_fn = AsyncMock()
        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        items = [{"ref": "REF1", "held_valuer_name": "Jane_Doe", "added_by": 123}]
        with patch.object(ht, "load_hold_tasks", return_value=items), \
             patch.object(ht, "is_admin", return_value=False), \
             patch.object(ht, "is_ict_admin", return_value=False):
            _run(ht._ht_show_queue(edit_fn, 123, ctx))
        text = edit_fn.call_args[0][0]
        self.assertIn("Jane\\_Doe", text)


# ── Background job ───────────────────────────────────────

class TestHoldTasksJob(unittest.TestCase):
    def setUp(self):
        self.ctx = MagicMock()
        self.ctx.bot.send_message = AsyncMock()

    def test_empty_queue_skips_entirely(self):
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "_any_valid_tokens") as mock_tokens:
            _run(ht._hold_tasks_job(self.ctx))
        mock_tokens.assert_not_called()
        self.ctx.bot.send_message.assert_not_called()

    def test_no_tokens_skips_without_crashing(self):
        with patch.object(ht, "load_hold_tasks", return_value=[{"ref": "X"}]), \
             patch.object(ht, "_any_valid_tokens", return_value=None):
            _run(ht._hold_tasks_job(self.ctx))
        self.ctx.bot.send_message.assert_not_called()

    def test_nothing_changed_does_not_broadcast(self):
        with patch.object(ht, "load_hold_tasks", return_value=[{"ref": "X"}]), \
             patch.object(ht, "_any_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_process_hold_items", return_value=""):
            _run(ht._hold_tasks_job(self.ctx))
        self.ctx.bot.send_message.assert_not_called()

    def test_revert_broadcasts_to_every_allowed_id(self):
        with patch.object(ht, "load_hold_tasks", return_value=[{"ref": "X"}]), \
             patch.object(ht, "_any_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_process_hold_items", return_value="🔁 `X` reverted"), \
             patch.object(ht, "report_recipients", return_value=list({111, 222})):
            _run(ht._hold_tasks_job(self.ctx))
        self.assertEqual(self.ctx.bot.send_message.call_count, 2)


# ── Conversation handlers ────────────────────────────────

class TestCmdHoldTasks(unittest.TestCase):
    def test_shows_menu_with_held_count(self):
        update = _make_update_with_message()
        ctx = MagicMock()
        ctx.user_data = {}
        with patch.object(ht, "allowed", return_value=True), \
             patch.object(ht, "is_admin", return_value=False), \
             patch.object(ht, "is_ict_admin", return_value=False), \
             patch.object(ht, "load_hold_tasks", return_value=[{"ref": "X", "added_by": 123}]):
            result = _run(ht.cmd_hold_tasks(update, ctx))
        self.assertEqual(result, ht.HT.MENU)
        update.message.reply_text.assert_called_once()
        self.assertIn("1", update.message.reply_text.call_args[0][0])


class TestRecvHtMenu(unittest.TestCase):
    def test_add_asks_for_source(self):
        update = _make_update_with_callback("ht_menu:add")
        ctx = MagicMock()
        result = _run(ht.recv_ht_menu(update, ctx))
        self.assertEqual(result, ht.HT.CHOOSE_SOURCE)

    def test_cancel_ends_conversation(self):
        update = _make_update_with_callback("ht_menu:cancel")
        ctx = MagicMock()
        result = _run(ht.recv_ht_menu(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_view_with_empty_queue_ends_conversation(self):
        update = _make_update_with_callback("ht_menu:view")
        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        with patch.object(ht, "load_hold_tasks", return_value=[]):
            result = _run(ht.recv_ht_menu(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)


class TestRecvHtSource(unittest.TestCase):
    def test_tracked_source_lists_candidates(self):
        update = _make_update_with_callback("ht_src:tracked")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        assignments = {"REG/TSFR/A": {"valuer_name": "Jane Doe", "valuer_uid": "uid-1"}}
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "load_saved_assignments", return_value=assignments):
            result = _run(ht.recv_ht_source(update, ctx))
        self.assertEqual(result, ht.HT.SELECT_CANDIDATES)
        sess = ctx.user_data["ht_session"]
        self.assertEqual(len(sess.candidates), 1)

    def test_live_source_with_no_cached_tokens_ends_conversation(self):
        update = _make_update_with_callback("ht_src:live")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "_be_cred_keyboard", return_value=None):
            result = _run(ht.recv_ht_source(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_cancel_ends_conversation(self):
        update = _make_update_with_callback("ht_src:cancel")
        ctx = MagicMock()
        result = _run(ht.recv_ht_source(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)


class TestRecvHtSourceManual(unittest.TestCase):
    def test_manual_source_prompts_for_ref(self):
        update = _make_update_with_callback("ht_src:manual")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "load_hold_tasks", return_value=[]):
            result = _run(ht.recv_ht_source(update, ctx))
        self.assertEqual(result, ht.HT.MANUAL_REF)


class TestRecvHtManualRef(unittest.TestCase):
    def test_parses_refs_and_shows_saved_valuers(self):
        update = _make_update_with_message("REG/TSFR/A, REG/TSFR/B")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        saved = [{"name": "Jane Doe", "uid": "uid-1"}]
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "load_saved_valuers", return_value=saved):
            result = _run(ht.recv_ht_manual_ref(update, ctx))
        self.assertEqual(result, ht.HT.MANUAL_VALUER)
        sess = ctx.user_data["ht_session"]
        self.assertEqual(sess.manual_refs, ["REG/TSFR/A", "REG/TSFR/B"])

    def test_no_refs_found_reprompts(self):
        update = _make_update_with_message("   ")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        result = _run(ht.recv_ht_manual_ref(update, ctx))
        self.assertEqual(result, ht.HT.MANUAL_REF)

    def test_all_refs_already_held_ends_conversation(self):
        update = _make_update_with_message("REG/TSFR/A")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "load_hold_tasks", return_value=[{"ref": "REG/TSFR/A"}]):
            result = _run(ht.recv_ht_manual_ref(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_no_saved_valuers_tells_user_to_assign_first(self):
        update = _make_update_with_message("REG/TSFR/A")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "load_saved_valuers", return_value=[]):
            result = _run(ht.recv_ht_manual_ref(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        text = update.message.reply_text.call_args_list[0][0][0]
        self.assertIn("New Assignment", text)


class TestRecvHtManualValuer(unittest.TestCase):
    def test_confirm_persists_all_manual_refs_under_picked_valuer(self):
        update = _make_update_with_callback("ht_mval:0")
        ctx = MagicMock()
        sess = ht.HTSession(manual_refs=["REG/TSFR/A", "REG/TSFR/B"])
        ctx.user_data = {"ht_session": sess}
        saved = [{"name": "Jane Doe", "uid": "uid-1"}]
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "load_saved_valuers", return_value=saved), \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_manual_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_called_once()
        saved_items = mock_save.call_args[0][0]
        self.assertEqual(len(saved_items), 2)
        self.assertTrue(all(i["held_valuer_uid"] == "uid-1" for i in saved_items))
        self.assertTrue(all(i["added_by"] == 123 for i in saved_items))

    def test_cancel_ends_without_saving(self):
        update = _make_update_with_callback("ht_mval:cancel")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_manual_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_not_called()

    def test_stale_index_ends_conversation(self):
        update = _make_update_with_callback("ht_mval:5")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession(manual_refs=["REG/TSFR/A"])}
        with patch.object(ht, "load_saved_valuers", return_value=[]), \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_manual_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_not_called()


class TestRecvHtSourceParcel(unittest.TestCase):
    def test_parcel_source_prompts_for_parcel_number(self):
        update = _make_update_with_callback("ht_src:parcel")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "load_hold_tasks", return_value=[]):
            result = _run(ht.recv_ht_source(update, ctx))
        self.assertEqual(result, ht.HT.PARCEL_INPUT)


class TestRecvHtParcelInput(unittest.TestCase):
    def test_empty_input_reprompts(self):
        update = _make_update_with_message("   ")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        result = _run(ht.recv_ht_parcel_input(update, ctx))
        self.assertEqual(result, ht.HT.PARCEL_INPUT)

    def test_multiple_parcels_reprompts(self):
        update = _make_update_with_message("PARCEL/A, PARCEL/B")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        result = _run(ht.recv_ht_parcel_input(update, ctx))
        self.assertEqual(result, ht.HT.PARCEL_INPUT)

    def test_no_cached_tokens_ends_conversation(self):
        update = _make_update_with_message("PARCEL/A")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "get_valid_tokens", return_value=None):
            result = _run(ht.recv_ht_parcel_input(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_no_matches_ends_conversation(self):
        update = _make_update_with_message("PARCEL/A")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "_pl_search_parcel", return_value=[]):
            result = _run(ht.recv_ht_parcel_input(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_matches_already_held_are_filtered_out(self):
        update = _make_update_with_message("PARCEL/A")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        matches = [{"reference_number": "REG/TSFR/A", "id": "1"}]
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "load_hold_tasks", return_value=[{"ref": "REG/TSFR/A"}]), \
             patch.object(ht, "_pl_search_parcel", return_value=matches):
            result = _run(ht.recv_ht_parcel_input(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_success_stores_matches_and_shows_select_keyboard(self):
        update = _make_update_with_message("PARCEL/A")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        matches = [{"reference_number": "REG/TSFR/A", "id": "1", "application_status": "ongoing"}]
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "_pl_search_parcel", return_value=matches):
            result = _run(ht.recv_ht_parcel_input(update, ctx))
        self.assertEqual(result, ht.HT.PARCEL_SELECT)
        self.assertEqual(ctx.user_data["ht_session"].parcel_matches, matches)


class TestRecvHtParcelSelect(unittest.TestCase):
    def _sess_with_match(self):
        return ht.HTSession(parcel_matches=[{"reference_number": "REG/TSFR/A", "id": "1"}])

    def test_cancel_ends_conversation(self):
        update = _make_update_with_callback("ht_pref:cancel")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": self._sess_with_match()}
        result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_stale_index_ends_conversation(self):
        update = _make_update_with_callback("ht_pref:9")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": self._sess_with_match()}
        result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_no_cached_tokens_ends_conversation(self):
        update = _make_update_with_callback("ht_pref:0")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": self._sess_with_match()}
        with patch.object(ht, "get_valid_tokens", return_value=None):
            result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_empty_detail_ends_conversation(self):
        update = _make_update_with_callback("ht_pref:0")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": self._sess_with_match()}
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value=None):
            result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_closed_bucket_ends_conversation(self):
        update = _make_update_with_callback("ht_pref:0")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": self._sess_with_match()}
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value={"actors": []}), \
             patch.object(ht, "_classify_dlv_detail", return_value={"bucket": "closed", "closed_reason": "completed"}):
            result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_no_saved_valuers_ends_conversation(self):
        update = _make_update_with_callback("ht_pref:0")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": self._sess_with_match()}
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value={"actors": []}), \
             patch.object(ht, "_classify_dlv_detail", return_value={"bucket": "open"}), \
             patch.object(ht, "load_saved_valuers", return_value=[]):
            result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_success_stores_ref_and_current_valuer_then_shows_valuer_keyboard(self):
        update = _make_update_with_callback("ht_pref:0")
        ctx = MagicMock()
        sess = self._sess_with_match()
        ctx.user_data = {"ht_session": sess}
        detail = {"actors": [{"role": "VALUATION OFFICER", "user_details": {"id": "uid-2", "names": "John Roe"}}]}
        with patch.object(ht, "get_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value=detail), \
             patch.object(ht, "_classify_dlv_detail", return_value={"bucket": "open"}), \
             patch.object(ht, "load_saved_valuers", return_value=[{"name": "Jane Doe", "uid": "uid-1"}]):
            result = _run(ht.recv_ht_parcel_select(update, ctx))
        self.assertEqual(result, ht.HT.PARCEL_VALUER)
        self.assertEqual(sess.parcel_ref, "REG/TSFR/A")
        self.assertEqual(sess.parcel_current_valuer, {"id": "uid-2", "names": "John Roe"})


class TestRecvHtParcelValuer(unittest.TestCase):
    def test_cancel_ends_conversation(self):
        update = _make_update_with_callback("ht_pval:cancel")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        result = _run(ht.recv_ht_parcel_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_stale_index_ends_conversation(self):
        update = _make_update_with_callback("ht_pval:9")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "load_saved_valuers", return_value=[]):
            result = _run(ht.recv_ht_parcel_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)

    def test_unheld_ref_is_held_directly(self):
        update = _make_update_with_callback("ht_pval:0")
        ctx = MagicMock()
        sess = ht.HTSession(parcel_ref="REG/TSFR/A", parcel_current_valuer=None)
        ctx.user_data = {"ht_session": sess}
        with patch.object(ht, "load_saved_valuers", return_value=[{"name": "Jane Doe", "uid": "uid-1"}]), \
             patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_parcel_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_called_once()
        saved = mock_save.call_args[0][0]
        self.assertEqual(saved[0]["ref"], "REG/TSFR/A")
        self.assertEqual(saved[0]["held_valuer_uid"], "uid-1")
        self.assertEqual(saved[0]["added_by"], 123)

    def test_already_held_by_same_valuer_is_held_directly(self):
        update = _make_update_with_callback("ht_pval:0")
        ctx = MagicMock()
        sess = ht.HTSession(parcel_ref="REG/TSFR/A", parcel_current_valuer={"id": "uid-1", "names": "Jane Doe"})
        ctx.user_data = {"ht_session": sess}
        with patch.object(ht, "load_saved_valuers", return_value=[{"name": "Jane Doe", "uid": "uid-1"}]), \
             patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_parcel_valuer(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_called_once()

    def test_held_by_someone_else_goes_to_conflict_confirm(self):
        update = _make_update_with_callback("ht_pval:0")
        ctx = MagicMock()
        sess = ht.HTSession(parcel_ref="REG/TSFR/A", parcel_current_valuer={"id": "uid-2", "names": "John Roe"})
        ctx.user_data = {"ht_session": sess}
        with patch.object(ht, "load_saved_valuers", return_value=[{"name": "Jane Doe", "uid": "uid-1"}]), \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_parcel_valuer(update, ctx))
        self.assertEqual(result, ht.HT.PARCEL_CONFLICT_CONFIRM)
        mock_save.assert_not_called()
        self.assertEqual(sess.parcel_valuer["uid"], "uid-1")


class TestRecvHtParcelConflictConfirm(unittest.TestCase):
    def test_no_cancels_without_queuing(self):
        update = _make_update_with_callback("ht_pconf:no")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "save_dlv_batch") as mock_save:
            result = _run(ht.recv_ht_parcel_conflict_confirm(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_not_called()

    def test_yes_appends_item_to_dlv_batch_queue(self):
        update = _make_update_with_callback("ht_pconf:yes")
        ctx = MagicMock()
        sess = ht.HTSession(
            parcel_ref="REG/TSFR/A",
            parcel_valuer={"name": "Jane Doe", "uid": "uid-1", "account_number": "acct-1"},
            parcel_current_valuer={"id": "uid-2", "names": "John Roe"},
        )
        ctx.user_data = {"ht_session": sess}
        with patch.object(ht, "load_dlv_batch", return_value=[]), \
             patch.object(ht, "save_dlv_batch") as mock_save:
            result = _run(ht.recv_ht_parcel_conflict_confirm(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_called_once()
        queued = mock_save.call_args[0][0]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["ref"], "REG/TSFR/A")
        self.assertEqual(queued[0]["valuer_uid"], "uid-1")
        self.assertEqual(queued[0]["valuer_acct"], "acct-1")

    def test_yes_skips_if_already_queued(self):
        update = _make_update_with_callback("ht_pconf:yes")
        ctx = MagicMock()
        sess = ht.HTSession(
            parcel_ref="REG/TSFR/A",
            parcel_valuer={"name": "Jane Doe", "uid": "uid-1", "account_number": "acct-1"},
            parcel_current_valuer={"id": "uid-2", "names": "John Roe"},
        )
        ctx.user_data = {"ht_session": sess}
        with patch.object(ht, "load_dlv_batch", return_value=[{"ref": "REG/TSFR/A"}]), \
             patch.object(ht, "save_dlv_batch") as mock_save:
            result = _run(ht.recv_ht_parcel_conflict_confirm(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_not_called()


class TestRecvHtSelectToggle(unittest.TestCase):
    def test_toggle_adds_and_removes_ref(self):
        update = _make_update_with_callback("ht_toggle:0")
        ctx = MagicMock()
        sess = ht.HTSession(candidates=[{"ref": "REG/TSFR/A", "valuer_name": "Jane", "valuer_uid": "uid-1"}])
        ctx.user_data = {"ht_session": sess}

        _run(ht.recv_ht_select_toggle(update, ctx))
        self.assertIn("REG/TSFR/A", sess.selected)

        _run(ht.recv_ht_select_toggle(update, ctx))
        self.assertNotIn("REG/TSFR/A", sess.selected)


class TestRecvHtConfirmAdd(unittest.TestCase):
    def test_confirm_persists_selected_and_skips_unselected(self):
        update = _make_update_with_callback("ht_confirm")
        ctx = MagicMock()
        sess = ht.HTSession(
            candidates=[
                {"ref": "REG/TSFR/A", "valuer_name": "Jane Doe", "valuer_uid": "uid-1"},
                {"ref": "REG/TSFR/B", "valuer_name": "John Roe", "valuer_uid": "uid-2"},
            ],
            selected={"REG/TSFR/A"},
        )
        ctx.user_data = {"ht_session": sess}
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_confirm_add(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_called_once()
        saved = mock_save.call_args[0][0]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["ref"], "REG/TSFR/A")
        self.assertEqual(saved[0]["held_valuer_uid"], "uid-1")
        # Attributed to whoever confirmed the add, so it's visible under
        # their own Hold Tasks view (_ht_visible_items).
        self.assertEqual(saved[0]["added_by"], 123)

    def test_cancel_ends_without_saving(self):
        update = _make_update_with_callback("ht_cancel")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_confirm_add(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_not_called()

    def test_confirm_with_nothing_selected_reprompts(self):
        update = _make_update_with_callback("ht_confirm")
        ctx = MagicMock()
        sess = ht.HTSession(candidates=[{"ref": "REG/TSFR/A", "valuer_name": "Jane", "valuer_uid": "uid-1"}])
        ctx.user_data = {"ht_session": sess}
        result = _run(ht.recv_ht_confirm_add(update, ctx))
        self.assertEqual(result, ht.HT.SELECT_CANDIDATES)


class TestRecvHtQueueAction(unittest.TestCase):
    def test_interval_change_reschedules_job_by_name(self):
        update = _make_update_with_callback("htq:interval:120")
        ctx = MagicMock()
        job = MagicMock()
        ctx.job_queue.get_jobs_by_name.return_value = [job]
        # patch.object on the module global restores the original value on exit,
        # so this mutation (via recv_ht_queue_action's `global _hold_tasks_interval`)
        # doesn't leak into other tests.
        with patch.object(ht, "load_hold_tasks", return_value=[]), \
             patch.object(ht, "_hold_tasks_interval", 300):
            result = _run(ht.recv_ht_queue_action(update, ctx))
            self.assertEqual(ht._hold_tasks_interval, 120)
        self.assertEqual(result, ht.HT.VIEW_QUEUE)
        job.schedule_removal.assert_called_once()
        ctx.job_queue.run_repeating.assert_called_once()
        _, kwargs = ctx.job_queue.run_repeating.call_args
        self.assertEqual(kwargs["interval"], 120)
        self.assertEqual(kwargs["name"], "hold_tasks_job")

    def test_release_with_empty_queue_shows_message(self):
        update = _make_update_with_callback("htq:release")
        ctx = MagicMock()
        ctx.user_data = {}
        with patch.object(ht, "load_hold_tasks", return_value=[]):
            result = _run(ht.recv_ht_queue_action(update, ctx))
        self.assertEqual(result, ht.HT.RELEASE_SELECT)
        sess = ctx.user_data["ht_session"]
        self.assertEqual(sess.release_items, [])

    def test_release_items_scoped_to_own_refs_for_a_plain_user(self):
        # query.from_user.id == 123 (see _make_update_with_callback). A plain
        # user must not even be OFFERED someone else's held ref to release.
        update = _make_update_with_callback("htq:release")
        ctx = MagicMock()
        ctx.user_data = {}
        items = [{"ref": "MINE", "added_by": 123}, {"ref": "THEIRS", "added_by": 999}]
        with patch.object(ht, "load_hold_tasks", return_value=items), \
             patch.object(ht, "is_admin", return_value=False), \
             patch.object(ht, "is_ict_admin", return_value=False):
            result = _run(ht.recv_ht_queue_action(update, ctx))
        self.assertEqual(result, ht.HT.RELEASE_SELECT)
        self.assertEqual([i["ref"] for i in ctx.user_data["ht_session"].release_items], ["MINE"])

    def test_search_with_no_visible_items_shows_message(self):
        update = _make_update_with_callback("htq:search")
        ctx = MagicMock()
        ctx.user_data = {}
        with patch.object(ht, "load_hold_tasks", return_value=[]):
            result = _run(ht.recv_ht_queue_action(update, ctx))
        self.assertEqual(result, ht.HT.VIEW_QUEUE)
        update.callback_query.edit_message_text.assert_called_once()
        self.assertIn("no held tasks", update.callback_query.edit_message_text.call_args[0][0].lower())

    def test_search_prompts_for_ref_and_scopes_search_items(self):
        update = _make_update_with_callback("htq:search")
        ctx = MagicMock()
        ctx.user_data = {}
        items = [{"ref": "MINE", "added_by": 123}, {"ref": "THEIRS", "added_by": 999}]
        with patch.object(ht, "load_hold_tasks", return_value=items), \
             patch.object(ht, "is_admin", return_value=False), \
             patch.object(ht, "is_ict_admin", return_value=False):
            result = _run(ht.recv_ht_queue_action(update, ctx))
        self.assertEqual(result, ht.HT.SEARCH_REF)
        self.assertEqual([i["ref"] for i in ctx.user_data["ht_session"].search_items], ["MINE"])

    def test_close_ends_conversation(self):
        update = _make_update_with_callback("htq:close")
        ctx = MagicMock()
        result = _run(ht.recv_ht_queue_action(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)


class TestRecvHtSearchRef(unittest.TestCase):
    """recv_ht_search_ref — look up a typed ref within the viewer's own
    scoped snapshot (sess.search_items), then try a best-effort live lookup
    before showing the Release/Keep decision."""

    def _update(self, text):
        update = MagicMock()
        update.message.text = text
        update.message.reply_text = AsyncMock()
        update.effective_user.id = 123
        return update

    def test_ref_not_in_scoped_snapshot_reprompts(self):
        update = self._update("GHOST/REF")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession(search_items=[{"ref": "REAL/REF", "held_valuer_name": "Jane"}])}
        result = _run(ht.recv_ht_search_ref(update, ctx))
        self.assertEqual(result, ht.HT.SEARCH_REF)
        self.assertIn("No held task found", update.message.reply_text.call_args[0][0])

    def test_found_ref_shows_detail_and_decision_keyboard(self):
        update = self._update("REAL/REF")
        ctx = MagicMock()
        item = {"ref": "REAL/REF", "held_valuer_name": "Jane Doe", "held_at": "2026-12-01T00:00:00"}
        ctx.user_data = {"ht_session": ht.HTSession(search_items=[item])}
        with patch.object(ht, "_any_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_search_ref_dlv", return_value={"id": "1"}), \
             patch.object(ht, "_fetch_ref_detail_dlv", return_value={"actors": []}), \
             patch.object(ht, "_classify_dlv_detail", return_value={
                 "application_status": "ONGOING", "node": "VALUATION_STAMP_DUTY_VALUER_REPORT",
                 "consideration_amount": "", "currency_code": "", "assessor": "",
             }):
            result = _run(ht.recv_ht_search_ref(update, ctx))
        self.assertEqual(result, ht.HT.SEARCH_DECISION)
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("Jane Doe", text)
        markup = update.message.reply_text.call_args[1]["reply_markup"]
        datas = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("htsearch:release:REAL/REF", datas)
        self.assertIn("htsearch:keep:REAL/REF", datas)

    def test_live_lookup_failure_still_shows_local_detail(self):
        # A transient live-lookup failure must never block the decision —
        # the user can still release/keep based on local info.
        update = self._update("REAL/REF")
        ctx = MagicMock()
        item = {"ref": "REAL/REF", "held_valuer_name": "Jane Doe"}
        ctx.user_data = {"ht_session": ht.HTSession(search_items=[item])}
        with patch.object(ht, "_any_valid_tokens", return_value=TOKENS), \
             patch.object(ht, "_search_ref_dlv", side_effect=RuntimeError("boom")):
            result = _run(ht.recv_ht_search_ref(update, ctx))
        self.assertEqual(result, ht.HT.SEARCH_DECISION)
        self.assertIn("unavailable", update.message.reply_text.call_args[0][0].lower())

    def test_no_tokens_still_shows_local_detail(self):
        update = self._update("REAL/REF")
        ctx = MagicMock()
        item = {"ref": "REAL/REF", "held_valuer_name": "Jane Doe"}
        ctx.user_data = {"ht_session": ht.HTSession(search_items=[item])}
        with patch.object(ht, "_any_valid_tokens", return_value=None):
            result = _run(ht.recv_ht_search_ref(update, ctx))
        self.assertEqual(result, ht.HT.SEARCH_DECISION)

    def test_added_by_shown_only_to_a_sees_all_viewer(self):
        update = self._update("REAL/REF")
        ctx = MagicMock()
        item = {"ref": "REAL/REF", "held_valuer_name": "Jane", "added_by": 999, "added_by_name": "Marcel"}
        ctx.user_data = {"ht_session": ht.HTSession(search_items=[item])}
        with patch.object(ht, "_any_valid_tokens", return_value=None), \
             patch.object(ht, "is_admin", return_value=True), patch.object(ht, "is_ict_admin", return_value=False):
            _run(ht.recv_ht_search_ref(update, ctx))
        self.assertIn("Marcel", update.message.reply_text.call_args[0][0])

    def test_added_by_hidden_from_a_plain_user(self):
        update = self._update("REAL/REF")
        ctx = MagicMock()
        item = {"ref": "REAL/REF", "held_valuer_name": "Jane", "added_by": 123, "added_by_name": "Marcel"}
        ctx.user_data = {"ht_session": ht.HTSession(search_items=[item])}
        with patch.object(ht, "_any_valid_tokens", return_value=None), \
             patch.object(ht, "is_admin", return_value=False), patch.object(ht, "is_ict_admin", return_value=False):
            _run(ht.recv_ht_search_ref(update, ctx))
        self.assertNotIn("Marcel", update.message.reply_text.call_args[0][0])


class TestRecvHtSearchDecision(unittest.TestCase):
    def test_keep_does_not_release(self):
        update = _make_update_with_callback("htsearch:keep:REAL/REF")
        ctx = MagicMock()
        with patch.object(ht, "clear_hold_and_remove") as mock_clear, \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_search_decision(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_clear.assert_not_called()
        mock_save.assert_not_called()
        self.assertIn("Still holding", update.callback_query.edit_message_text.call_args[0][0])

    def test_release_clears_hold_and_saves_remaining(self):
        update = _make_update_with_callback("htsearch:release:REAL/REF")
        ctx = MagicMock()
        with patch.object(ht, "load_hold_tasks", return_value=[{"ref": "REAL/REF"}, {"ref": "OTHER"}]), \
             patch.object(ht, "clear_hold_and_remove") as mock_clear, \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_search_decision(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_clear.assert_called_once_with({"REAL/REF"})
        mock_save.assert_called_once_with([{"ref": "OTHER"}])
        self.assertIn("Released", update.callback_query.edit_message_text.call_args[0][0])


class TestRecvHtReleaseConfirm(unittest.TestCase):
    def test_confirm_removes_only_selected_refs(self):
        update = _make_update_with_callback("ht_relconfirm")
        ctx = MagicMock()
        sess = ht.HTSession(release_selected={"REG/TSFR/A"})
        ctx.user_data = {"ht_session": sess}
        held = [{"ref": "REG/TSFR/A"}, {"ref": "REG/TSFR/B"}]
        with patch.object(ht, "load_hold_tasks", return_value=held), \
             patch.object(ht, "clear_hold_and_remove") as mock_clear, \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_release_confirm(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_called_once_with([{"ref": "REG/TSFR/B"}])
        mock_clear.assert_called_once_with({"REG/TSFR/A"})

    def test_clears_hold_before_saving_the_trimmed_queue(self):
        """Regression: save_hold_tasks never removes a ref on its own — a
        bare manual release has no other status call, so clear_hold_and_remove
        must run, and specifically before save_hold_tasks."""
        update = _make_update_with_callback("ht_relconfirm")
        ctx = MagicMock()
        sess = ht.HTSession(release_selected={"REG/TSFR/A"})
        ctx.user_data = {"ht_session": sess}
        held = [{"ref": "REG/TSFR/A"}, {"ref": "REG/TSFR/B"}]
        calls = []
        with patch.object(ht, "load_hold_tasks", return_value=held), \
             patch.object(ht, "clear_hold_and_remove", side_effect=lambda refs: calls.append(("clear_hold_and_remove", set(refs)))), \
             patch.object(ht, "save_hold_tasks", side_effect=lambda items: calls.append(("save_hold_tasks", items))):
            _run(ht.recv_ht_release_confirm(update, ctx))
        self.assertEqual([c[0] for c in calls], ["clear_hold_and_remove", "save_hold_tasks"])

    def test_cancel_ends_without_saving(self):
        update = _make_update_with_callback("ht_relcancel")
        ctx = MagicMock()
        ctx.user_data = {"ht_session": ht.HTSession()}
        with patch.object(ht, "clear_hold_and_remove") as mock_clear, \
             patch.object(ht, "save_hold_tasks") as mock_save:
            result = _run(ht.recv_ht_release_confirm(update, ctx))
        self.assertEqual(result, ht.ConversationHandler.END)
        mock_save.assert_not_called()
        mock_clear.assert_not_called()


if __name__ == "__main__":
    unittest.main()
