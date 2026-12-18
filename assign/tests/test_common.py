#!/usr/bin/env python3
"""
Unit tests for common.py additions made during the Sectional Properties
extraction: _safe_err (promoted from bot.py, shared by New Assignment/
Receive Tasks/Sectional Properties) and load_sectional_config/
save_sectional_config (shared by Sectional Properties and Auto Fetch).

Run with: python3 -m unittest discover -s assign/tests -v
"""

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

import common
import dlv_core


class TestSafeErr(unittest.TestCase):
    def test_http_error_reduced_to_status_code(self):
        response = MagicMock(status_code=404)
        err = requests.HTTPError("not found")
        err.response = response
        self.assertEqual(common._safe_err(err), "server returned HTTP 404")

    def test_http_error_without_response_falls_back(self):
        err = requests.HTTPError("boom")
        err.response = None
        self.assertEqual(common._safe_err(err), "unexpected error — check logs")

    def test_non_http_exception_is_generic(self):
        self.assertEqual(common._safe_err(RuntimeError("secret detail")), "unexpected error — check logs")
        # the original message must never leak through
        self.assertNotIn("secret detail", common._safe_err(RuntimeError("secret detail")))


class TestAtomicJsonWrite(unittest.TestCase):
    """_atomic_json_write — writes via a per-call-unique .tmp file (not a
    fixed f"{path}.tmp") so two concurrent writers to the same path never
    collide on the same tmp filename, which used to crash one of them with
    FileNotFoundError on os.replace (see common.py's docstring for the real
    production incident this caused in dlv_batch_job)."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = os.path.join(self.tmpdir.name, "data.json")

    def test_writes_valid_json_readable_back(self):
        common._atomic_json_write(self.path, {"a": 1}, indent=2)
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"a": 1})

    def test_no_tmp_file_left_behind_on_success(self):
        common._atomic_json_write(self.path, {"a": 1})
        leftovers = [f for f in os.listdir(self.tmpdir.name) if f != "data.json"]
        self.assertEqual(leftovers, [])

    def test_concurrent_writers_use_distinct_tmp_paths(self):
        """Two threads writing the same path "simultaneously" (one paused
        mid-write via a monkeypatched json.dump) must not collide on the
        same tmp filename — the real bug: both opened f"{path}.tmp", so
        whichever thread's os.replace ran first renamed the file out from
        under the other, which then raised FileNotFoundError on its own
        os.replace."""
        seen_tmp_paths = []
        real_dump = json.dump

        def _tracking_dump(data, f, **kwargs):
            seen_tmp_paths.append(f.name)
            real_dump(data, f, **kwargs)

        results = []

        def _writer(n):
            try:
                common._atomic_json_write(self.path, {"n": n})
                results.append(True)
            except Exception:
                results.append(False)

        with patch.object(json, "dump", side_effect=_tracking_dump):
            threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(seen_tmp_paths), 8)
        self.assertEqual(len(set(seen_tmp_paths)), 8)   # every tmp path was unique
        self.assertTrue(all(results))                    # no writer raised

    def test_failure_cleans_up_its_own_tmp_file(self):
        with patch.object(json, "dump", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                common._atomic_json_write(self.path, {"a": 1})
        self.assertEqual(os.listdir(self.tmpdir.name), [])


class TestMdEscape(unittest.TestCase):
    """md_escape — escapes legacy Telegram Markdown's special characters
    (_, *, `, [) so untrusted text can't break parse_mode="Markdown"."""

    def test_escapes_underscore(self):
        self.assertEqual(common.md_escape("Jane_Doe"), "Jane\\_Doe")

    def test_escapes_asterisk(self):
        self.assertEqual(common.md_escape("Jane*Doe"), "Jane\\*Doe")

    def test_escapes_backtick_and_bracket(self):
        self.assertEqual(common.md_escape("a`b[c"), "a\\`b\\[c")

    def test_plain_text_unchanged(self):
        self.assertEqual(common.md_escape("Jane Doe"), "Jane Doe")

    def test_empty_or_none_returns_empty_string(self):
        self.assertEqual(common.md_escape(""), "")
        self.assertEqual(common.md_escape(None), "")


class TestSectionalConfigPersistence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_file = os.path.join(self.tmpdir.name, "saved_sectional_config.json")
        self._patch = patch.object(common, "SAVED_SECTIONAL_CONFIG_FILE", self.cfg_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def test_load_missing_file_returns_none(self):
        self.assertIsNone(common.load_sectional_config())

    def test_save_then_load_roundtrip(self):
        common.save_sectional_config({"auto_route": True, "cred_type": "staff2"})
        cfg = common.load_sectional_config()
        self.assertEqual(cfg["auto_route"], True)
        self.assertEqual(cfg["cred_type"], "staff2")


class TestCustomExclusionsPersistence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_custom_exclusions.json")
        self._patch = patch.object(common, "SAVED_CUSTOM_EXCLUSIONS_FILE", self.data_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def test_load_missing_file_returns_empty_list(self):
        self.assertEqual(common.load_custom_exclusions(), [])

    def test_save_then_load_roundtrip(self):
        common.save_custom_exclusions(["MAISONETTE", "TOWNHOUSE"])
        self.assertEqual(common.load_custom_exclusions(), ["MAISONETTE", "TOWNHOUSE"])


class TestCategoryAccessPersistence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_category_access.json")
        self._patch = patch.object(common, "SAVED_CATEGORY_ACCESS_FILE", self.data_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def test_load_missing_file_returns_empty_dict(self):
        self.assertEqual(common.load_category_access(), {})

    def test_save_then_load_roundtrip(self):
        common.save_category_access({"111": [common.BTN_CAT_LOOKUPS]})
        self.assertEqual(common.load_category_access(), {"111": [common.BTN_CAT_LOOKUPS]})


class TestReauth(unittest.TestCase):
    """common.reauth / request_with_reauth — immediate OTP-free re-auth when a
    live API call hits a 403 (retired token), without waiting for the daemon."""

    def test_reauth_system_logins_and_persists(self):
        from ardhisasa_auth import AuthTokens
        with patch.object(common, "get_valid_tokens", return_value=None), \
             patch.object(common, "system_login", return_value=(AuthTokens("AT", "JWT"), "RT")) as mock_sl, \
             patch.object(common, "persist_tokens") as mock_persist, \
             patch.object(common, "build_session"):
            tokens = common.reauth("staff_valuer")
        self.assertEqual(tokens.access_token, "AT")
        mock_sl.assert_called_once()
        mock_persist.assert_called_once_with("staff_valuer", "AT", "JWT", "RT")

    def test_reauth_returns_fresh_cached_token_without_relogin(self):
        from ardhisasa_auth import AuthTokens
        # Another thread already re-authed while we waited for the lock.
        with patch.object(common, "get_valid_tokens", return_value=AuthTokens("CACHED", "J")), \
             patch.object(common, "system_login") as mock_sl:
            tokens = common.reauth("staff2")
        self.assertEqual(tokens.access_token, "CACHED")
        mock_sl.assert_not_called()

    def test_reauth_unknown_cred_returns_none(self):
        self.assertIsNone(common.reauth("no_such_cred"))

    def test_reauth_non_scoped_cred_does_not_system_login(self):
        # reauth is scoped to SYSTEM_LOGIN_CREDS (staff_valuer + staff2) — a
        # credential on the legacy path (e.g. publicuser) returns None without
        # ever calling system_login.
        with patch.object(common, "system_login") as mock_sl:
            self.assertIsNone(common.reauth("publicuser"))
            self.assertIsNone(common.reauth("staff"))
        mock_sl.assert_not_called()

    def test_reauth_failure_returns_none(self):
        with patch.object(common, "get_valid_tokens", return_value=None), \
             patch.object(common, "system_login", side_effect=RuntimeError("403")), \
             patch.object(common, "build_session"):
            self.assertIsNone(common.reauth("staff_valuer"))

    def test_request_with_reauth_retries_once_on_403(self):
        from ardhisasa_auth import AuthTokens
        sess = MagicMock()
        sess.request.side_effect = [MagicMock(status_code=403),
                                    MagicMock(status_code=200)]
        with patch.object(common, "get_valid_tokens", return_value=AuthTokens("OLD", "J")), \
             patch.object(common, "reauth", return_value=AuthTokens("NEW", "J2")) as mock_reauth:
            resp = common.request_with_reauth("staff_valuer", "POST", "http://x", session=sess, json={"a": 1})
        self.assertEqual(resp.status_code, 200)
        mock_reauth.assert_called_once_with("staff_valuer")
        self.assertEqual(sess.request.call_count, 2)

    def test_request_with_reauth_no_retry_when_not_403(self):
        from ardhisasa_auth import AuthTokens
        sess = MagicMock()
        sess.request.return_value = MagicMock(status_code=200)
        with patch.object(common, "get_valid_tokens", return_value=AuthTokens("OLD", "J")), \
             patch.object(common, "reauth") as mock_reauth:
            resp = common.request_with_reauth("staff_valuer", "GET", "http://x", session=sess)
        self.assertEqual(resp.status_code, 200)
        mock_reauth.assert_not_called()
        self.assertEqual(sess.request.call_count, 1)

    def test_request_with_reauth_raises_if_no_token(self):
        with patch.object(common, "get_valid_tokens", return_value=None), \
             patch.object(common, "reauth", return_value=None):
            with self.assertRaises(RuntimeError):
                common.request_with_reauth("staff_valuer", "GET", "http://x", session=MagicMock())


class TestAdminRecipients(unittest.TestCase):
    def test_returns_configured_admins(self):
        with patch.object(common, "ADMIN_IDS", {111, 222}), \
             patch.object(common, "ALLOWED_IDS", {111, 222, 333, 444}):
            self.assertEqual(set(common.admin_recipients()), {111, 222})

    def test_falls_back_to_all_allowed_when_no_admin_configured(self):
        with patch.object(common, "ADMIN_IDS", set()), \
             patch.object(common, "ALLOWED_IDS", {333, 444}):
            self.assertEqual(set(common.admin_recipients()), {333, 444})


class TestOpsRecipients(unittest.TestCase):
    def test_admins_plus_ict_admins(self):
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "ALLOWED_IDS", {5, 7, 9}), \
             patch.object(common, "is_ict_admin", side_effect=lambda uid: uid == 9):
            self.assertEqual(common.ops_recipients(), [5, 9])

    def test_falls_back_to_all_allowed_when_none(self):
        with patch.object(common, "ADMIN_IDS", set()), \
             patch.object(common, "ALLOWED_IDS", {7, 9}), \
             patch.object(common, "is_ict_admin", return_value=False):
            self.assertEqual(set(common.ops_recipients()), {7, 9})


class TestReportRecipients(unittest.TestCase):
    def test_excludes_no_report_ids(self):
        with patch.object(common, "ALLOWED_IDS", {111, 222, 333}), \
             patch.object(common, "NO_REPORT_IDS", {222}):
            self.assertEqual(set(common.report_recipients()), {111, 333})

    def test_all_allowed_when_none_excluded(self):
        with patch.object(common, "ALLOWED_IDS", {111, 222}), \
             patch.object(common, "NO_REPORT_IDS", set()):
            self.assertEqual(set(common.report_recipients()), {111, 222})


class TestHiddenPostBoard(unittest.TestCase):
    def test_post_board_not_shown_in_main_menu(self):
        with patch.object(common, "ADMIN_IDS", {5}):   # admin → all categories granted
            kb = common._main_menu_for(5)
        texts = {b.text for row in kb.keyboard for b in row}
        self.assertNotIn(common.BTN_CAT_POST_BOARD, texts)   # hidden
        self.assertIn(common.BTN_CAT_ASSIGNMENTS, texts)     # others still shown

    def test_post_board_kept_in_permission_model(self):
        # Still a real category so category_allowed / Post Board's push work.
        self.assertIn(common.BTN_CAT_POST_BOARD, common._MENU_CATEGORIES)
        self.assertIn(common.BTN_CAT_POST_BOARD, common._MENU_HIDDEN_CATEGORIES)


class TestSearchAndLookupCategory(unittest.TestCase):
    def test_search_lookup_holds_all_three_lookups(self):
        # The old 🧭 Inquiry category was folded into 🔎 Search & Lookup,
        # which now holds all three on-demand lookups.
        lookups = common._MENU_CATEGORIES[common.BTN_CAT_LOOKUPS]["buttons"]
        self.assertEqual(
            lookups,
            [common.BTN_LOOKUP, common.BTN_PARCEL_LOOKUP, common.BTN_PARCEL_WATCH],
        )

    def test_inquiry_category_removed(self):
        # The Inquiry label is no longer a live category.
        self.assertNotIn("🧭 Inquiry", common._MENU_CATEGORIES)

    def test_dlv_ref_check_moved_to_reports(self):
        reports = common._MENU_CATEGORIES[common.BTN_CAT_ANALYTICS]["buttons"]
        self.assertIn(common.BTN_DLV_REF_CHECK, reports)
        self.assertNotIn(
            common.BTN_DLV_REF_CHECK,
            common._MENU_CATEGORIES[common.BTN_CAT_LOOKUPS]["buttons"],
        )


class TestSystemGrantable(unittest.TestCase):
    """🛠 System is no longer admin-only: admins always see it, and an admin can
    grant it (and its buttons) to any user via Manage Access."""

    def test_nothing_is_admin_only(self):
        self.assertEqual(common._ADMIN_ONLY_CATEGORIES, set())

    def test_admin_sees_system(self):
        with patch.object(common, "ADMIN_IDS", {5}):
            self.assertIn(common.BTN_CAT_SETTINGS, common.get_user_categories(5))

    def test_ungranted_user_does_not_see_system(self):
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", lambda: {"7": [common.BTN_CAT_GENERAL]}), \
             patch.object(common, "load_button_access", lambda: {}), \
             patch.object(common, "load_roles", lambda: {}):
            cats = common.get_user_categories(7)
        self.assertNotIn(common.BTN_CAT_SETTINGS, cats)

    def test_granted_user_sees_system_and_its_buttons(self):
        access = {"7": [common.BTN_CAT_SETTINGS, common.BTN_CAT_GENERAL]}
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", lambda: access), \
             patch.object(common, "load_button_access", lambda: {}), \
             patch.object(common, "load_roles", lambda: {}):
            cats = common.get_user_categories(7)
            can_restart = common.button_allowed(7, common.BTN_CAT_SETTINGS, common.BTN_RESTART)
        self.assertIn(common.BTN_CAT_SETTINGS, cats)
        self.assertTrue(can_restart)   # granted System → sees its buttons

    def test_granted_user_can_be_restricted_to_some_system_buttons(self):
        access = {"7": [common.BTN_CAT_SETTINGS]}
        btn = {"7": {common.BTN_CAT_SETTINGS: [common.BTN_TOKEN_STATUS]}}
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", lambda: access), \
             patch.object(common, "load_button_access", lambda: btn), \
             patch.object(common, "load_roles", lambda: {}):
            self.assertTrue(common.button_allowed(7, common.BTN_CAT_SETTINGS, common.BTN_TOKEN_STATUS))
            self.assertFalse(common.button_allowed(7, common.BTN_CAT_SETTINGS, common.BTN_RESTART))


class TestCategoryLabelMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_category_access.json")
        self._patch = patch.object(common, "SAVED_CATEGORY_ACCESS_FILE", self.data_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def test_old_labels_are_migrated_on_load(self):
        with open(self.data_file, "w") as f:
            json.dump({"7": ["📋 Assignments", "🧭 Inquiry", "🔎 Look Ups", "⚙️ Bot Settings"]}, f)
        migrated = common.load_category_access()
        # Assignments → Tasks & Assignment; Inquiry + Look Ups both → Search &
        # Lookup (de-duplicated to one); Bot Settings → General.
        self.assertEqual(
            migrated["7"],
            [common.BTN_CAT_ASSIGNMENTS, common.BTN_CAT_LOOKUPS, common.BTN_CAT_GENERAL],
        )

    def test_migration_is_persisted(self):
        with open(self.data_file, "w") as f:
            json.dump({"7": ["📈 Analytics"]}, f)
        common.load_category_access()
        with open(self.data_file) as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["7"], [common.BTN_CAT_ANALYTICS])

    def test_already_new_labels_untouched(self):
        with open(self.data_file, "w") as f:
            json.dump({"7": [common.BTN_CAT_AUTOMATION, common.BTN_CAT_LOOKUPS]}, f)
        self.assertEqual(
            common.load_category_access()["7"],
            [common.BTN_CAT_AUTOMATION, common.BTN_CAT_LOOKUPS],
        )


class TestButtonAccess(unittest.TestCase):
    """get_user_category_buttons / button_allowed — per-button visibility
    within a category. Default (no entry) = all buttons; an explicit entry is
    an allow-list."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_button_access.json")
        self._patch = patch.object(common, "SAVED_BUTTON_ACCESS_FILE", self.data_file)
        self._patch.start()
        self.cat = common.BTN_CAT_ASSIGNMENTS
        self.all_buttons = common._MENU_CATEGORIES[self.cat]["buttons"]
        # Per-button visibility only applies within a category the user has;
        # grant user 7 both categories these tests probe (individual tests
        # override load_category_access where they test the no-category case).
        self._patch_cat = patch.object(common, "load_category_access",
                                       return_value={"7": [self.cat, common.BTN_CAT_LOOKUPS]})
        self._patch_cat.start()
        self.addCleanup(self._patch_cat.stop)
        self._patch_roles = patch.object(common, "load_roles", return_value={})
        self._patch_roles.start()
        self.addCleanup(self._patch_roles.stop)

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def _write(self, data):
        with open(self.data_file, "w") as f:
            json.dump(data, f)

    def test_admin_always_sees_all_buttons(self):
        self._write({"7": {self.cat: [self.all_buttons[0]]}})
        with patch.object(common, "ADMIN_IDS", {7}):
            self.assertEqual(common.get_user_category_buttons(7, self.cat), list(self.all_buttons))

    def test_no_entry_defaults_to_all_buttons(self):
        with patch.object(common, "ADMIN_IDS", {5}):
            self.assertEqual(common.get_user_category_buttons(7, self.cat), list(self.all_buttons))

    def test_allow_list_restricts_to_those_buttons_in_order(self):
        keep = [self.all_buttons[2], self.all_buttons[0]]   # out of order in the file
        self._write({"7": {self.cat: keep}})
        with patch.object(common, "ADMIN_IDS", {5}):
            out = common.get_user_category_buttons(7, self.cat)
        # Preserves the category's display order, not the file's order.
        self.assertEqual(out, [self.all_buttons[0], self.all_buttons[2]])

    def test_empty_allow_list_hides_everything(self):
        self._write({"7": {self.cat: []}})
        with patch.object(common, "ADMIN_IDS", {5}):
            self.assertEqual(common.get_user_category_buttons(7, self.cat), [])

    def test_button_allowed_reflects_the_allow_list(self):
        self._write({"7": {self.cat: [self.all_buttons[0]]}})
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", return_value={"7": [self.cat]}):
            self.assertTrue(common.button_allowed(7, self.cat, self.all_buttons[0]))
            self.assertFalse(common.button_allowed(7, self.cat, self.all_buttons[1]))

    def test_button_allowed_false_without_the_category(self):
        # Regression: an unrestricted (no button-access entry) category the
        # user wasn't granted must NOT read as "all its buttons allowed".
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", return_value={"7": [common.BTN_CAT_LOOKUPS]}):
            # 7 has Lookups, not Assignments → no Assignments button is allowed.
            self.assertFalse(common.button_allowed(7, self.cat, self.all_buttons[0]))
            # But a button in a category they DO have is allowed.
            self.assertTrue(common.button_allowed(7, common.BTN_CAT_LOOKUPS,
                                                  common._MENU_CATEGORIES[common.BTN_CAT_LOOKUPS]["buttons"][0]))

    def test_other_category_unaffected_by_a_restriction(self):
        self._write({"7": {self.cat: []}})
        other = common.BTN_CAT_LOOKUPS
        with patch.object(common, "ADMIN_IDS", {5}):
            self.assertEqual(
                common.get_user_category_buttons(7, other),
                list(common._MENU_CATEGORIES[other]["buttons"]),
            )

    def test_roundtrip_persistence(self):
        common.save_button_access({"7": {self.cat: [self.all_buttons[0]]}})
        self.assertEqual(common.load_button_access(), {"7": {self.cat: [self.all_buttons[0]]}})


class TestUserNamesPersistence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_user_names.json")
        self._patch = patch.object(common, "SAVED_USER_NAMES_FILE", self.data_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def test_load_missing_file_returns_empty_dict(self):
        self.assertEqual(common.load_user_names(), {})

    def test_save_then_load_roundtrip(self):
        common.save_user_names({"111": "Jane Doe"})
        self.assertEqual(common.load_user_names(), {"111": "Jane Doe"})


class TestChatMessagesPersistence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_chat_messages.json")
        self._patch = patch.object(common, "SAVED_CHAT_MESSAGES_FILE", self.data_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmpdir.cleanup()

    def test_load_missing_file_returns_empty_dict(self):
        self.assertEqual(common.load_chat_messages(), {})

    def test_save_then_load_roundtrip(self):
        common.save_chat_messages({"111": [{"message_id": 1, "sent_at": "2026-09-23T00:00:00"}]})
        self.assertEqual(
            common.load_chat_messages(),
            {"111": [{"message_id": 1, "sent_at": "2026-09-23T00:00:00"}]},
        )


class TestPruneChatMessages(unittest.TestCase):
    """_prune_chat_messages — drops entries past Telegram's 48h delete
    window (they can never be deleted anyway) and caps the remainder."""

    def test_recent_entry_kept(self):
        recent = (common.datetime.now() - common.timedelta(hours=1)).isoformat()
        items = [{"message_id": 1, "sent_at": recent}]
        self.assertEqual(common._prune_chat_messages(items), items)

    def test_stale_entry_over_48h_dropped(self):
        stale = (common.datetime.now() - common.timedelta(hours=49)).isoformat()
        items = [{"message_id": 1, "sent_at": stale}]
        self.assertEqual(common._prune_chat_messages(items), [])

    def test_malformed_entry_dropped_not_raised(self):
        items = [{"message_id": 1, "sent_at": "not-a-date"}, {"message_id": 2}]
        self.assertEqual(common._prune_chat_messages(items), [])

    def test_capped_to_max_per_chat_keeping_most_recent(self):
        now = common.datetime.now()
        items = [
            {"message_id": i, "sent_at": (now - common.timedelta(minutes=i)).isoformat()}
            for i in range(common._CHAT_MSG_MAX_PER_CHAT + 5)
        ]
        pruned = common._prune_chat_messages(items)
        self.assertEqual(len(pruned), common._CHAT_MSG_MAX_PER_CHAT)
        # the oldest-appended (highest minute offset) entries were dropped first
        self.assertEqual(pruned[-1]["message_id"], common._CHAT_MSG_MAX_PER_CHAT + 4)


class TestRecordSentMessage(unittest.TestCase):
    """_record_sent_message — appends to the chat's tracked list and
    persists via save_chat_messages, pruning on the same write."""

    def test_appends_new_entry_and_saves(self):
        with patch.object(common, "load_chat_messages", return_value={}), \
             patch.object(common, "save_chat_messages") as mock_save:
            common._record_sent_message(111, 42)
        saved = mock_save.call_args[0][0]
        self.assertEqual(len(saved["111"]), 1)
        self.assertEqual(saved["111"][0]["message_id"], 42)

    def test_appends_to_existing_chat_entry(self):
        existing = {"111": [{"message_id": 1, "sent_at": common.datetime.now().isoformat()}]}
        with patch.object(common, "load_chat_messages", return_value=existing), \
             patch.object(common, "save_chat_messages") as mock_save:
            common._record_sent_message(111, 2)
        saved = mock_save.call_args[0][0]
        ids = [m["message_id"] for m in saved["111"]]
        self.assertEqual(ids, [1, 2])


class TestTryRecordSentMessage(unittest.TestCase):
    """_try_record_sent_message — records chat_id/message_id from a sent
    Message, and never lets a recording failure raise (it piggybacks on
    a real send that already succeeded)."""

    def test_records_chat_id_and_message_id(self):
        msg = MagicMock(chat_id=111, message_id=42)
        with patch.object(common, "_record_sent_message") as mock_record:
            common._try_record_sent_message(msg)
        mock_record.assert_called_once_with(111, 42)

    def test_recording_failure_does_not_raise(self):
        msg = MagicMock(chat_id=111, message_id=42)
        with patch.object(common, "_record_sent_message", side_effect=RuntimeError("boom")):
            common._try_record_sent_message(msg)  # must not raise


class TestInstallMessageTracking(unittest.TestCase):
    """install_message_tracking — retargets the app's already-built
    ExtBot instance onto _MessageTrackingExtBot so send_message/
    send_photo/send_document all record every outgoing message, with
    zero per-call-site wiring. Regression coverage for a real bug: a
    naive setattr(bot, "send_message", wrapper) raises AttributeError,
    since PTB's TelegramObject.__setattr__ rejects new instance
    attributes — these tests exercise the actual __class__ swap against
    a real ExtBot instance instead of a bare MagicMock, so they'd have
    caught that."""

    def _make_app(self):
        bot = common.ExtBot(token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
        app = MagicMock(bot=bot)
        return app

    def test_swaps_bot_class_to_tracking_subclass(self):
        app = self._make_app()
        common.install_message_tracking(app)
        self.assertIsInstance(app.bot, common._MessageTrackingExtBot)

    def test_send_message_records_and_returns_original_result(self):
        app = self._make_app()
        common.install_message_tracking(app)
        fake_msg = MagicMock(chat_id=111, message_id=42)
        with patch.object(common.ExtBot, "send_message", new=AsyncMock(return_value=fake_msg)), \
             patch.object(common, "_record_sent_message") as mock_record:
            result = asyncio.run(app.bot.send_message(chat_id=111, text="hi"))
        mock_record.assert_called_once_with(111, 42)
        self.assertIs(result, fake_msg)

    def test_send_photo_and_send_document_also_wrapped(self):
        app = self._make_app()
        common.install_message_tracking(app)
        fake_msg = MagicMock(chat_id=111, message_id=42)
        with patch.object(common.ExtBot, "send_photo", new=AsyncMock(return_value=fake_msg)), \
             patch.object(common.ExtBot, "send_document", new=AsyncMock(return_value=fake_msg)), \
             patch.object(common, "_record_sent_message") as mock_record:
            asyncio.run(app.bot.send_photo(chat_id=111, photo="x"))
            asyncio.run(app.bot.send_document(chat_id=111, document="x"))
        self.assertEqual(mock_record.call_count, 2)

    def test_recording_failure_does_not_propagate(self):
        app = self._make_app()
        common.install_message_tracking(app)
        fake_msg = MagicMock(chat_id=111, message_id=42)
        with patch.object(common.ExtBot, "send_message", new=AsyncMock(return_value=fake_msg)), \
             patch.object(common, "_record_sent_message", side_effect=RuntimeError("boom")):
            result = asyncio.run(app.bot.send_message(chat_id=111, text="hi"))
        self.assertIs(result, fake_msg)


class TestRecordUserName(unittest.TestCase):
    """_record_user_name — first+last name, falling back to @username,
    caching only on change so the common case (name already up to date)
    is a cheap dict lookup with no disk write."""

    def _make_user(self, first="", last="", username=""):
        user = MagicMock()
        user.id = 111
        user.first_name = first
        user.last_name = last
        user.username = username
        update = MagicMock()
        update.effective_user = user
        return update

    def test_no_effective_user_is_a_noop(self):
        update = MagicMock()
        update.effective_user = None
        with patch.object(common, "load_user_names") as mock_load:
            common._record_user_name(update)
        mock_load.assert_not_called()

    def test_first_and_last_name_combined(self):
        update = self._make_user(first="Jane", last="Doe")
        with patch.object(common, "load_user_names", return_value={}), \
             patch.object(common, "save_user_names") as mock_save:
            common._record_user_name(update)
        mock_save.assert_called_once_with({"111": "Jane Doe"})

    def test_falls_back_to_username_when_no_name_set(self):
        update = self._make_user(username="janedoe")
        with patch.object(common, "load_user_names", return_value={}), \
             patch.object(common, "save_user_names") as mock_save:
            common._record_user_name(update)
        mock_save.assert_called_once_with({"111": "@janedoe"})

    def test_no_name_and_no_username_is_a_noop(self):
        update = self._make_user()
        with patch.object(common, "load_user_names") as mock_load, \
             patch.object(common, "save_user_names") as mock_save:
            common._record_user_name(update)
        mock_load.assert_not_called()
        mock_save.assert_not_called()

    def test_unchanged_name_does_not_write(self):
        update = self._make_user(first="Jane", last="Doe")
        with patch.object(common, "load_user_names", return_value={"111": "Jane Doe"}), \
             patch.object(common, "save_user_names") as mock_save:
            common._record_user_name(update)
        mock_save.assert_not_called()

    def test_changed_name_overwrites(self):
        update = self._make_user(first="Jane", last="Smith")
        with patch.object(common, "load_user_names", return_value={"111": "Jane Doe"}), \
             patch.object(common, "save_user_names") as mock_save:
            common._record_user_name(update)
        mock_save.assert_called_once_with({"111": "Jane Smith"})


class TestAllowedRecordsName(unittest.TestCase):
    """allowed() calls _record_user_name for every user it actually lets
    through — but not for a user it's about to deny."""

    def test_open_bot_records_name(self):
        update = MagicMock()
        update.effective_user.id = 111
        with patch.object(common, "ALLOWED_IDS", set()), \
             patch.object(common, "_record_user_name") as mock_record:
            result = common.allowed(update)
        self.assertTrue(result)
        mock_record.assert_called_once_with(update)

    def test_allowed_user_records_name(self):
        update = MagicMock()
        update.effective_user.id = 111
        with patch.object(common, "ALLOWED_IDS", {111}), \
             patch.object(common, "_record_user_name") as mock_record:
            result = common.allowed(update)
        self.assertTrue(result)
        mock_record.assert_called_once_with(update)

    def test_disallowed_user_does_not_record_name(self):
        update = MagicMock()
        update.effective_user.id = 999
        with patch.object(common, "ALLOWED_IDS", {111}), \
             patch.object(common, "_record_user_name") as mock_record:
            result = common.allowed(update)
        self.assertFalse(result)
        mock_record.assert_not_called()


class TestIsAdmin(unittest.TestCase):
    def test_id_in_admin_ids_is_admin(self):
        with patch.object(common, "ADMIN_IDS", {111}):
            self.assertTrue(common.is_admin(111))

    def test_id_not_in_admin_ids_is_not_admin(self):
        with patch.object(common, "ADMIN_IDS", {111}):
            self.assertFalse(common.is_admin(222))


class TestGetUserCategories(unittest.TestCase):
    """get_user_categories — admins always get every category; a non-admin
    gets whatever's been granted PLUS the ROLE_USER baseline (📈 Reports &
    Analytics, for 📑 View References); and the no-admin-configured safety
    fallback opens everything to everyone so a restriction can never be
    permanently un-liftable."""

    def test_admin_gets_every_category_regardless_of_grants(self):
        with patch.object(common, "ADMIN_IDS", {111}), \
             patch.object(common, "load_category_access", return_value={"111": []}):
            self.assertEqual(common.get_user_categories(111), list(common._MENU_CATEGORIES))

    def test_non_admin_with_no_grant_gets_only_the_user_baseline(self):
        # Reports & Analytics is the ROLE_USER baseline (just View References);
        # a non-admin with no grant gets exactly that, nothing more.
        with patch.object(common, "ADMIN_IDS", {999}), \
             patch.object(common, "load_roles", return_value={}), \
             patch.object(common, "load_category_access", return_value={}):
            self.assertEqual(common.get_user_categories(111), [common.BTN_CAT_ANALYTICS])

    def test_non_admin_gets_what_was_granted_plus_the_baseline(self):
        granted = [common.BTN_CAT_LOOKUPS, common.BTN_CAT_VALUERS]
        with patch.object(common, "ADMIN_IDS", {999}), \
             patch.object(common, "load_roles", return_value={}), \
             patch.object(common, "load_category_access", return_value={"111": granted}):
            self.assertEqual(set(common.get_user_categories(111)),
                             set(granted) | {common.BTN_CAT_ANALYTICS})

    def test_no_admin_configured_opens_everything_to_everyone(self):
        """Safety fallback: if ADMIN_TELEGRAM_IDS is empty, nobody could
        ever grant access to a restricted user, so the restriction must
        not apply at all in that case."""
        with patch.object(common, "ADMIN_IDS", set()), \
             patch.object(common, "load_category_access", return_value={}):
            self.assertEqual(common.get_user_categories(111), list(common._MENU_CATEGORIES))


class TestRoles(unittest.TestCase):
    """Roles: admin (env), ict_admin (granted), user (implicit); a person can
    hold several, and ict_admin's access = the monitoring bundle."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_file = os.path.join(self.tmpdir.name, "saved_roles.json")
        self._p = patch.object(common, "SAVED_ROLES_FILE", self.data_file)
        self._p.start()
        self.addCleanup(self._p.stop)
        self.addCleanup(self.tmpdir.cleanup)

    def _write(self, data):
        with open(self.data_file, "w") as f:
            json.dump(data, f)

    def test_roundtrip(self):
        common.save_roles({"9": [common.ROLE_ICT_ADMIN]})
        self.assertEqual(common.load_roles(), {"9": [common.ROLE_ICT_ADMIN]})

    def test_admin_env_user_always_has_admin_and_user(self):
        with patch.object(common, "ADMIN_IDS", {5}):
            roles = common.get_user_roles(5)
        self.assertIn(common.ROLE_ADMIN, roles)
        self.assertIn(common.ROLE_USER, roles)

    def test_granted_ict_plus_implicit_user(self):
        self._write({"9": [common.ROLE_ICT_ADMIN]})
        with patch.object(common, "ADMIN_IDS", {5}):
            roles = common.get_user_roles(9)
        self.assertEqual(set(roles), {common.ROLE_ICT_ADMIN, common.ROLE_USER})
        self.assertTrue(common.is_ict_admin(9))
        self.assertFalse(common.is_ict_admin(7))

    def test_ict_admin_gets_monitoring_bundle_only(self):
        self._write({"9": [common.ROLE_ICT_ADMIN]})
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", return_value={}), \
             patch.object(common, "load_button_access", return_value={}):
            cats = common.get_user_categories(9)
            sys_btns = common.get_user_category_buttons(9, common.BTN_CAT_SETTINGS)
            ana_btns = common.get_user_category_buttons(9, common.BTN_CAT_ANALYTICS)
            # Keep the membership check INSIDE the with-block, so ADMIN_IDS is
            # the patched {5} (not the real/empty env value, which would wrongly
            # trigger the no-admin-configured admin bypass).
            restart_allowed = common.button_allowed(9, common.BTN_CAT_SETTINGS, common.BTN_RESTART)
        self.assertEqual(set(cats), {common.BTN_CAT_ANALYTICS, common.BTN_CAT_SETTINGS})
        self.assertEqual(set(sys_btns), {common.BTN_TOKEN_STATUS, common.BTN_OCR_STATS})
        # Analytics = the ICT monitoring bundle PLUS View References, which
        # every user (including an ICT admin) now gets via the ROLE_USER
        # baseline.
        self.assertEqual(set(ana_btns),
                         {common.BTN_OCR_HISTORY, common.BTN_ERROR_REPORT, common.BTN_VIEW_REFS})
        # ICT admin cannot reach Restart (a real System button not in the bundle)
        self.assertFalse(restart_allowed)

    def test_plain_user_gets_view_references_baseline(self):
        # A user with no stored role and no personal grants still gets the
        # ROLE_USER baseline: 📑 View References under Reports & Analytics, so
        # they can pull the saved/queued references they added (own-data only;
        # cmd_view_references does the filter_own_records scoping).
        self._write({})
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", return_value={}), \
             patch.object(common, "load_button_access", return_value={}):
            cats = common.get_user_categories(9)
            ana_btns = common.get_user_category_buttons(9, common.BTN_CAT_ANALYTICS)
            view_allowed = common.button_allowed(9, common.BTN_CAT_ANALYTICS, common.BTN_VIEW_REFS)
            # No baseline leak: a plain user does NOT get the ICT-only bundle.
            ocr_allowed = common.button_allowed(9, common.BTN_CAT_ANALYTICS, common.BTN_OCR_HISTORY)
        self.assertEqual(set(cats), {common.BTN_CAT_ANALYTICS})
        self.assertEqual(set(ana_btns), {common.BTN_VIEW_REFS})
        self.assertTrue(view_allowed)
        self.assertFalse(ocr_allowed)

    def test_multiple_roles_union(self):
        # ict_admin (monitoring) + a personal grant of Tasks & Assignment.
        self._write({"9": [common.ROLE_ICT_ADMIN]})
        with patch.object(common, "ADMIN_IDS", {5}), \
             patch.object(common, "load_category_access", return_value={"9": [common.BTN_CAT_ASSIGNMENTS]}), \
             patch.object(common, "load_button_access", return_value={}):
            cats = set(common.get_user_categories(9))
        self.assertIn(common.BTN_CAT_ASSIGNMENTS, cats)   # personal grant
        self.assertIn(common.BTN_CAT_ANALYTICS, cats)     # role
        self.assertIn(common.BTN_CAT_SETTINGS, cats)      # role


class TestCategoryAllowed(unittest.TestCase):
    def test_true_when_category_in_effective_access(self):
        with patch.object(common, "_effective_access",
                          return_value={common.BTN_CAT_LOOKUPS: {"x"}}):
            self.assertTrue(common.category_allowed(111, common.BTN_CAT_LOOKUPS))

    def test_false_when_category_not_in_effective_access(self):
        with patch.object(common, "_effective_access",
                          return_value={common.BTN_CAT_LOOKUPS: {"x"}}):
            self.assertFalse(common.category_allowed(111, common.BTN_CAT_VALUERS))


class TestMainMenuFor(unittest.TestCase):
    def test_shows_only_granted_categories_plus_cancel(self):
        with patch.object(common, "get_user_categories", return_value=[common.BTN_CAT_LOOKUPS]):
            kb = common._main_menu_for(111)
        texts = [b.text for row in kb.keyboard for b in row]
        self.assertEqual(set(texts), {common.BTN_CAT_LOOKUPS, common.BTN_CANCEL})

    def test_zero_categories_still_returns_a_valid_keyboard_with_cancel(self):
        with patch.object(common, "get_user_categories", return_value=[]):
            kb = common._main_menu_for(111)
        texts = [b.text for row in kb.keyboard for b in row]
        self.assertEqual(texts, [common.BTN_CANCEL])


class TestPersistAssignment(unittest.TestCase):
    """persist_assignment — ref -> valuer_name/valuer_uid/assigned_at, plus
    whatever extra context a caller passes (e.g. DLV Batch's queue item).
    Backed by dlv_core's consolidated ref-keyed store (Group A JSON
    consolidation) — the file constants to isolate live on dlv_core, not
    common, since common.SAVED_ASSIGNMENTS_FILE is only read by dlv_core's
    legacy-migration path now, not by load/persist themselves."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.assign_file  = os.path.join(self.tmpdir.name, "saved_assignments.json")
        self.batch_file   = os.path.join(self.tmpdir.name, "saved_dlv_batch.json")
        self.closed_file  = os.path.join(self.tmpdir.name, "saved_dlv_closed.json")
        self.records_file = os.path.join(self.tmpdir.name, "saved_dlv_records.json")
        self._patches = [
            patch.object(dlv_core, "SAVED_ASSIGNMENTS_FILE", self.assign_file),
            patch.object(dlv_core, "SAVED_DLV_BATCH_FILE", self.batch_file),
            patch.object(dlv_core, "SAVED_DLV_CLOSED_FILE", self.closed_file),
            patch.object(dlv_core, "SAVED_DLV_RECORDS_FILE", self.records_file),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.tmpdir.cleanup()

    def test_basic_fields_saved_without_extra(self):
        common.persist_assignment("REF1", "Jane Doe", "uid-1")
        record = common.load_saved_assignments()["REF1"]
        self.assertEqual(record["valuer_name"], "Jane Doe")
        self.assertEqual(record["valuer_uid"], "uid-1")
        self.assertIn("assigned_at", record)

    def test_extra_fields_merged_in(self):
        common.persist_assignment("REF1", "Jane Doe", "uid-1", extra={
            "tag": "Queue", "parcel": "P1", "consideration": "1000000", "currency_code": "KES",
        })
        record = common.load_saved_assignments()["REF1"]
        self.assertEqual(record["tag"], "Queue")
        self.assertEqual(record["parcel"], "P1")
        self.assertEqual(record["consideration"], "1000000")
        self.assertEqual(record["currency_code"], "KES")
        # core fields still present alongside extra
        self.assertEqual(record["valuer_name"], "Jane Doe")

    def test_second_call_without_extra_does_not_drop_first_calls_enrichment(self):
        """Regression: persist_assignment used to overwrite the record
        wholesale, so a caller with no `extra` (e.g. receive_tasks.py)
        silently erased enrichment a prior richer call had added."""
        common.persist_assignment("REF1", "Jane Doe", "uid-1", extra={"parcel": "P1", "tag": "Queue"})
        common.persist_assignment("REF1", "Jane Doe", "uid-1")
        record = common.load_saved_assignments()["REF1"]
        self.assertEqual(record["parcel"], "P1")
        self.assertEqual(record["tag"], "Queue")

    def test_no_cap_on_number_of_tracked_assignments(self):
        """The old 500-entry rotation is intentionally gone — a count-based
        cap risked evicting a still-active record for being chronologically
        old, not for being irrelevant."""
        for i in range(510):
            common.persist_assignment(f"REF{i}", "Jane Doe", "uid-1")
        self.assertEqual(len(common.load_saved_assignments()), 510)

    def test_merely_queued_ref_does_not_leak_into_assignments(self):
        """Regression: a DLV Batch queue item always carries a valuer_uid
        (the valuer it's queued FOR) even before it's actually assigned —
        load_saved_assignments must not pick it up just because a
        valuer_uid is present, or it would double-appear in both
        "Currently Queued" and "At Valuer's Desk" in DLV Tasks reports."""
        dlv_core.save_dlv_batch([{"ref": "Q1", "valuer_name": "Jane", "valuer_uid": "u1"}])
        self.assertNotIn("Q1", common.load_saved_assignments())

    def test_reassigned_then_requeued_ref_does_not_double_appear(self):
        """Regression: a ref that was assigned and then re-queued into DLV
        Batch keeps its assigned_at (merge, not replace) but must not show
        up in load_saved_assignments() anymore — its CURRENT status is
        "queued", so it belongs only in "Currently Queued," not also in
        "At Valuer's Desk". Real production data surfaced this: a ref
        assigned then re-queued a minute later appeared in both sections
        of the same By Valuer report."""
        common.persist_assignment("REF1", "Jane Doe", "uid-1")
        dlv_core.save_dlv_batch([{"ref": "REF1", "valuer_name": "Jane Doe", "valuer_uid": "uid-1"}])
        self.assertNotIn("REF1", common.load_saved_assignments())
        self.assertEqual([i["ref"] for i in dlv_core.load_dlv_batch()], ["REF1"])

    def test_removed_ref_with_a_valuer_still_appears_in_assignments(self):
        """A ref dropped from the DLV queue (status="removed") but that
        still carries a valuer_uid must keep showing up here — being
        removed from the queue doesn't mean the underlying assignment
        itself was undone."""
        common.persist_assignment("REF1", "Jane Doe", "uid-1")
        dlv_core.mark_removed(["REF1"])
        record = common.load_saved_assignments()["REF1"]
        self.assertEqual(record["valuer_name"], "Jane Doe")



class TestFtAmountKeyboard(unittest.TestCase):
    """_ft_amount_keyboard — the shared amount-range picker used by Fetch
    Tasks/Auto Fetch/Receive Tasks."""

    def test_includes_10m_50m_range(self):
        kbd = common._ft_amount_keyboard()
        buttons = [b for row in kbd.inline_keyboard for b in row]
        texts = [b.text for b in buttons]
        callback_data = [b.callback_data for b in buttons]
        self.assertIn("10M – 50M", texts)
        self.assertIn("ft_amount:10m_50m", callback_data)

    def test_includes_custom_and_no_filter_options(self):
        kbd = common._ft_amount_keyboard()
        callback_data = [b.callback_data for row in kbd.inline_keyboard for b in row]
        self.assertIn("ft_amount:custom", callback_data)
        self.assertIn("ft_amount:all", callback_data)


class TestBeCredKeyboard(unittest.TestCase):
    def test_no_valid_tokens_returns_none(self):
        with patch.object(common, "get_valid_tokens", return_value=None):
            self.assertIsNone(common._be_cred_keyboard())

    def test_only_lists_creds_with_valid_tokens(self):
        with patch.object(common, "get_valid_tokens", side_effect=lambda k: "tok" if k == "staff2" else None):
            kbd = common._be_cred_keyboard()
        self.assertIsNotNone(kbd)
        self.assertEqual(len(kbd.inline_keyboard), 1)
        self.assertEqual(kbd.inline_keyboard[0][0].callback_data, "be_cred:staff2")


class TestNodeLabels(unittest.TestCase):
    def test_known_node_codes_have_labels(self):
        self.assertIn("VALUATION_STAMP_DUTY_CREATED", common._NODE_LABELS)
        self.assertIn("VALUATION_STAMP_DUTY_VALUER_REPORT", common._NODE_LABELS)
        self.assertIn("STAMP_DUTY_PAYMENT_DEFINITION", common._NODE_LABELS)


class TestMainMenu(unittest.TestCase):
    """_main_menu_for — the top-level menu shows only the category buttons
    (plus Cancel), filtered to whichever categories the user is granted;
    workflow buttons live one level down in each category's own submenu
    (see TestCategoryMenu/TestMenuCategories). An admin (every category
    granted) exercises the "everything visible" case."""

    def _rows(self):
        with patch.object(common, "get_user_categories", return_value=list(common._MENU_CATEGORIES)):
            return common._main_menu_for(111).keyboard

    def _all_texts(self):
        return [b.text for row in self._rows() for b in row]

    def test_shows_exactly_every_visible_category_plus_cancel(self):
        # Hidden categories (e.g. Post Board) are in the model but off the menu.
        texts = self._all_texts()
        visible = set(common._MENU_CATEGORIES) - common._MENU_HIDDEN_CATEGORIES
        self.assertEqual(set(texts), visible | {common.BTN_CANCEL})

    def test_workflow_buttons_are_not_on_the_top_level_menu(self):
        texts = self._all_texts()
        for btn in (common.BTN_ASSIGN, common.BTN_FETCH_TASKS, common.BTN_LOOKUP,
                    common.BTN_VALUERS, common.BTN_AUTH, common.BTN_TASK_ANALYTICS):
            self.assertNotIn(btn, texts)


class TestMenuCategories(unittest.TestCase):
    """_MENU_CATEGORIES — every workflow button ends up in exactly one
    category, and the categories partition every visible button with
    nothing dropped or duplicated. Apartments/Sectional/AF Results/Valuer
    Tasks/Assignments stay hidden from every category, same as they were
    hidden from the old flat grid."""

    def _all_category_buttons(self):
        return [b for cat in common._MENU_CATEGORIES.values() for b in cat["buttons"]]

    def test_every_category_has_a_description_and_at_least_one_button(self):
        for label, cat in common._MENU_CATEGORIES.items():
            self.assertTrue(cat["description"])
            self.assertTrue(cat["buttons"])

    def test_no_button_appears_in_more_than_one_category(self):
        buttons = self._all_category_buttons()
        self.assertEqual(len(buttons), len(set(buttons)))

    def test_hidden_buttons_are_in_no_category(self):
        buttons = self._all_category_buttons()
        # BTN_ASSIGN (New Assignment) and BTN_DLV_BATCH were deliberately
        # trimmed from the menu — assignment goes through Quick Assign now —
        # but still work via /assign and their exact button text.
        for btn in (common.BTN_APARTMENTS, common.BTN_SECTIONAL, common.BTN_AF_RESULTS,
                    common.BTN_VALUER_TASKS, common.BTN_ASSIGNMENTS, common.BTN_DLV_QUEUE,
                    common.BTN_FETCH_TASKS, common.BTN_ASSIGN, common.BTN_DLV_BATCH):
            self.assertNotIn(btn, buttons)

    def test_every_other_button_is_in_exactly_one_category(self):
        buttons = self._all_category_buttons()
        for btn in (common.BTN_AUTO_FETCH,
                    common.BTN_BULK_EXPORT, common.BTN_EXPORT_STATUS,
                    common.BTN_JOB_DIST, common.BTN_DLV_TASKS, common.BTN_BRIEFING,
                    common.BTN_HOLD_TASKS, common.BTN_INCREMENTAL, common.BTN_DLV_REPORT_SCHEDULE,
                    common.BTN_CUSTOM_EXCLUSIONS, common.BTN_LOOKUP, common.BTN_PARCEL_LOOKUP,
                    common.BTN_PARCEL_WATCH, common.BTN_DLV_REF_CHECK, common.BTN_AUTH,
                    common.BTN_TOKEN_STATUS, common.BTN_ERROR_REPORT, common.BTN_VALUERS,
                    common.BTN_DELETE, common.BTN_ADD_VALUER, common.BTN_DAEMON,
                    common.BTN_RESTART, common.BTN_HELP,
                    common.BTN_TASK_ANALYTICS, common.BTN_PB_POST, common.BTN_PB_VIEW):
            self.assertEqual(buttons.count(btn), 1, f"{btn} should appear in exactly one category")


class TestCategoryRowKeyboard(unittest.TestCase):
    """_category_row_keyboard — the row-builder behind _main_menu_for; two
    categories per row, an odd one out gets its own final row before
    Cancel, regardless of how many categories are passed in."""

    def test_even_count_pairs_cleanly(self):
        kb = common._category_row_keyboard(["A", "B", "C", "D"])
        rows = [[b.text for b in row] for row in kb.keyboard]
        self.assertEqual(rows, [["A", "B"], ["C", "D"], [common.BTN_CANCEL]])

    def test_odd_count_gets_a_final_single_row(self):
        kb = common._category_row_keyboard(["A", "B", "C"])
        rows = [[b.text for b in row] for row in kb.keyboard]
        self.assertEqual(rows, [["A", "B"], ["C"], [common.BTN_CANCEL]])

    def test_empty_list_still_returns_cancel_only(self):
        kb = common._category_row_keyboard([])
        rows = [[b.text for b in row] for row in kb.keyboard]
        self.assertEqual(rows, [[common.BTN_CANCEL]])


class TestCategoryMenu(unittest.TestCase):
    """_category_menu — lays out a category's buttons two per row, then a
    final row of Back + Cancel."""

    def test_back_and_cancel_are_the_last_row(self):
        kb = common._category_menu([common.BTN_ASSIGN, common.BTN_DLV_BATCH])
        last_row = kb.keyboard[-1]
        self.assertEqual([b.text for b in last_row], [common.BTN_BACK, common.BTN_CANCEL])

    def test_buttons_paired_two_per_row(self):
        kb = common._category_menu([common.BTN_ASSIGN, common.BTN_DLV_BATCH, common.BTN_DLV_TASKS])
        rows = kb.keyboard[:-1]   # exclude the Back/Cancel row
        self.assertEqual([b.text for b in rows[0]], [common.BTN_ASSIGN, common.BTN_DLV_BATCH])
        self.assertEqual([b.text for b in rows[1]], [common.BTN_DLV_TASKS])

    def test_all_buttons_present(self):
        buttons = [common.BTN_LOOKUP, common.BTN_PARCEL_LOOKUP, common.BTN_PARCEL_WATCH, common.BTN_DLV_REF_CHECK]
        kb = common._category_menu(buttons)
        texts = [b.text for row in kb.keyboard for b in row]
        for btn in buttons:
            self.assertIn(btn, texts)


class TestRecvMenuCategory(unittest.TestCase):
    def _make_update(self, text, user_id=111):
        update = MagicMock()
        update.message.text = text
        update.message.reply_text = AsyncMock()
        update.effective_user.id = user_id
        return update

    def test_known_category_shows_description_and_submenu(self):
        update = self._make_update(common.BTN_CAT_LOOKUPS)
        buttons = common._MENU_CATEGORIES[common.BTN_CAT_LOOKUPS]["buttons"]
        with patch.object(common, "allowed", return_value=True), \
             patch.object(common, "category_allowed", return_value=True), \
             patch.object(common, "get_user_category_buttons", return_value=list(buttons)):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        update.message.reply_text.assert_awaited_once()
        args, kwargs = update.message.reply_text.call_args
        self.assertIn("Search & Lookup", args[0])
        self.assertIn("reply_markup", kwargs)

    def test_unknown_text_does_nothing(self):
        update = self._make_update("not a category")
        with patch.object(common, "allowed", return_value=True):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        update.message.reply_text.assert_not_awaited()

    def test_disallowed_category_is_denied_not_opened(self):
        update = self._make_update(common.BTN_CAT_LOOKUPS)
        with patch.object(common, "allowed", return_value=True), \
             patch.object(common, "category_allowed", return_value=False):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        sent_text = update.message.reply_text.call_args[0][0]
        self.assertIn("don't have access", sent_text)

    def test_admin_gets_manage_access_appended_to_valuers(self):
        update = self._make_update(common.BTN_CAT_VALUERS)
        with patch.object(common, "allowed", return_value=True), \
             patch.object(common, "category_allowed", return_value=True), \
             patch.object(common, "is_admin", return_value=True):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        _, kwargs = update.message.reply_text.call_args
        texts = [b.text for row in kwargs["reply_markup"].keyboard for b in row]
        self.assertIn(common.BTN_MANAGE_ACCESS, texts)

    def test_submenu_filtered_to_user_visible_buttons(self):
        update = self._make_update(common.BTN_CAT_ASSIGNMENTS)
        only = common._MENU_CATEGORIES[common.BTN_CAT_ASSIGNMENTS]["buttons"][:1]
        with patch.object(common, "allowed", return_value=True), \
             patch.object(common, "category_allowed", return_value=True), \
             patch.object(common, "get_user_category_buttons", return_value=list(only)):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        _, kwargs = update.message.reply_text.call_args
        texts = [b.text for row in kwargs["reply_markup"].keyboard for b in row]
        self.assertIn(only[0], texts)
        # A sibling button the user wasn't granted is absent.
        hidden = common._MENU_CATEGORIES[common.BTN_CAT_ASSIGNMENTS]["buttons"][-1]
        self.assertNotIn(hidden, texts)

    def test_no_visible_buttons_shows_info_message(self):
        update = self._make_update(common.BTN_CAT_ASSIGNMENTS)
        with patch.object(common, "allowed", return_value=True), \
             patch.object(common, "category_allowed", return_value=True), \
             patch.object(common, "get_user_category_buttons", return_value=[]):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        sent_text = update.message.reply_text.call_args[0][0]
        self.assertIn("don't have access to any items", sent_text)

    def test_non_admin_does_not_get_manage_access(self):
        update = self._make_update(common.BTN_CAT_VALUERS)
        with patch.object(common, "allowed", return_value=True), \
             patch.object(common, "category_allowed", return_value=True), \
             patch.object(common, "is_admin", return_value=False):
            asyncio.run(common.recv_menu_category(update, MagicMock()))
        _, kwargs = update.message.reply_text.call_args
        texts = [b.text for row in kwargs["reply_markup"].keyboard for b in row]
        self.assertNotIn(common.BTN_MANAGE_ACCESS, texts)


class TestRecvMenuBack(unittest.TestCase):
    def test_returns_to_main_menu(self):
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        with patch.object(common, "allowed", return_value=True):
            asyncio.run(common.recv_menu_back(update, MagicMock()))
        update.message.reply_text.assert_awaited_once()
        _, kwargs = update.message.reply_text.call_args
        self.assertIn("reply_markup", kwargs)


class TestParseListInput(unittest.TestCase):
    """_parse_list_input — the shared multi-item paste parser used by
    Lookup Reference, Parcel Lookup, Parcel Watch, and DLV Ref Check to
    accept a list of refs/parcels in one conversation turn."""

    def test_single_plain_value_returns_one_item_list(self):
        self.assertEqual(common._parse_list_input("R1"), ["R1"])

    def test_newline_separated(self):
        self.assertEqual(common._parse_list_input("R1\nR2\nR3"), ["R1", "R2", "R3"])

    def test_comma_separated(self):
        self.assertEqual(common._parse_list_input("R1, R2, R3"), ["R1", "R2", "R3"])

    def test_mixed_newline_and_comma(self):
        self.assertEqual(common._parse_list_input("R1, R2\nR3"), ["R1", "R2", "R3"])

    def test_blank_lines_and_extra_commas_are_dropped(self):
        self.assertEqual(common._parse_list_input(" R1 ,, \n\n R2 "), ["R1", "R2"])

    def test_empty_string_returns_empty_list(self):
        self.assertEqual(common._parse_list_input(""), [])

    def test_does_not_dedupe(self):
        self.assertEqual(common._parse_list_input("R1\nR1"), ["R1", "R1"])


if __name__ == "__main__":
    unittest.main()
