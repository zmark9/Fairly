"""Tests for notify.py helpers (no network)."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import notify  # noqa: E402


class ManualRunTests(unittest.TestCase):
    def test_scheduled_hour_is_not_manual(self):
        self.assertFalse(notify.is_manual_run(datetime(2026, 11, 12, 6, 5), 6))
        self.assertFalse(notify.is_manual_run(datetime(2026, 11, 12, 6, 59), 6))

    def test_other_hours_are_manual(self):
        self.assertTrue(notify.is_manual_run(datetime(2026, 11, 12, 7, 0), 6))
        self.assertTrue(notify.is_manual_run(datetime(2026, 11, 12, 14, 30), 6))

    def test_no_scheduled_hour_means_never_manual(self):
        self.assertFalse(notify.is_manual_run(datetime(2026, 11, 12, 14, 30), None))


class AttachmentTests(unittest.TestCase):
    def test_patterns_and_no_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ["upcoming_reservations.csv", "remotelock_big_sky.csv", "summary.json"]:
                (Path(tmp) / name).write_text("x", encoding="utf-8")
            cfg = {"attachments": ["upcoming_reservations.csv", "remotelock_*.csv", "*.csv"]}
            names = [p.name for p in notify.find_attachments(tmp, cfg)]
            self.assertEqual(names, ["upcoming_reservations.csv", "remotelock_big_sky.csv"])


class CleaningEmailTests(unittest.TestCase):
    REPORT = {"slug": "cabin", "property": "Mountain Cabin", "changes": [
        {"kind": "New", "guest": "Testa Z.", "check_in": "2027-01-02", "check_out": "2027-01-05", "guests": "2 adults"},
        {"kind": "Cancelled", "guest": "Old <b>", "check_in": "2027-02-02", "check_out": "2027-02-05", "guests": ""}],
        "upcoming": [{"guest": "Testa Z.", "check_in": "2027-01-02", "check_out": "2027-01-05", "guests": "2 adults"}]}

    def test_cleaning_target(self):
        cleaner = {"to_email": "cleaner@example.test", "to_name": "Cleaner"}
        owner = {"to_email": "owner@example.test"}
        # Scheduled: the cleaner, only when something changed (or --force).
        self.assertEqual(notify.cleaning_target(cleaner, owner, False, True), (cleaner, ""))
        self.assertIsNone(notify.cleaning_target(cleaner, owner, False, False))
        self.assertEqual(notify.cleaning_target(cleaner, owner, False, False, force=True), (cleaner, ""))
        # Manual: always the owner, marked, never the cleaner.
        for changed in (True, False):
            to, prefix = notify.cleaning_target(cleaner, owner, True, changed)
            self.assertEqual(to, owner)
            self.assertEqual(prefix, "[Test copy, not sent to Cleaner] ")
        self.assertIsNone(notify.cleaning_target({}, owner, False, True))
        # Switched off: never the cleaner; manual runs still preview to the owner.
        off = {**cleaner, "active": False}
        self.assertIsNone(notify.cleaning_target(off, owner, False, True, force=True))
        self.assertEqual(notify.cleaning_target(off, owner, True, False),
                         (owner, "[Test copy, cleaning email is off] "))
        placeholder = {"active": False, "to_email": "", "to_name": ""}
        self.assertIsNone(notify.cleaning_target(placeholder, owner, False, True))
        self.assertEqual(notify.cleaning_target(placeholder, owner, True, True)[0], owner)

    def test_subject_and_body(self):
        self.assertEqual(notify.build_cleaning_subject(self.REPORT, "2026-11-21"),
                         "Mountain Cabin reservations 11/21/26: 1 new, 1 cancelled")
        body = notify.build_cleaning_body(self.REPORT, "2026-11-21")
        self.assertIn("What changed", body)
        self.assertIn("Old &lt;b&gt;", body)   # escaped
        self.assertIn("All upcoming stays", body)
        self.assertIn("<td>1/2/27</td>", body)
        self.assertNotIn("2027-", body)

    def test_cleaning_bcc(self):
        owner = {"to_email": "owner@example.test"}
        cleaner = {"to_email": "cleaner@example.test"}
        self.assertEqual(notify.cleaning_bcc(cleaner, owner), "owner@example.test")
        self.assertEqual(notify.cleaning_bcc(owner, owner), "")                       # test copy to the owner
        self.assertEqual(notify.cleaning_bcc({"to_email": "OWNER@example.test"}, owner), "")
        self.assertEqual(notify.cleaning_bcc(cleaner, {**owner, "bcc_cleaning": False}), "")
        self.assertEqual(notify.email_fields(cleaner, "s", "b", "owner@example.test")["Bcc"], "owner@example.test")
        self.assertNotIn("Bcc", notify.email_fields(cleaner, "s", "b"))

    def test_us_date(self):
        self.assertEqual(notify.us_date("2027-03-07"), "3/7/27")
        self.assertEqual(notify.us_date("dates were 2026-12-28 to 2027-01-02"), "dates were 12/28/26 to 1/2/27")
        self.assertEqual(notify.us_date("2 adults"), "2 adults")


class FailureAlertTests(unittest.TestCase):
    """main() against a fake email API; `replies` maps a ToEmail to a response body or an exception."""
    CONFIG = {"timezone": "America/Phoenix",
              "homes": [{"slug": "cabin", "cleaning_notify": {"to_email": "cleaner@example.test"}}],
              "email": {"api_url": "https://mail.example.test/send", "to_email": "owner@example.test"}}
    SUMMARY = {"run_date": "2026-11-21", "total": 1, "per_home": {"Mountain Cabin": 1}, "added": ["Testa Z."],
               "changed": [], "cancelled": [], "warnings": [], "has_changes": True,
               "cleaning": [CleaningEmailTests.REPORT]}

    def run_main(self, *extra, replies=None, summary=True):
        sent = []

        def fake_urlopen(request, timeout, context):
            text = request.data.decode("utf-8")
            to = text.split('name="ToEmail"\r\n\r\n')[1].split("\r\n")[0]
            sent.append((to, text))
            reply = (replies or {}).get(to, b"true")
            if isinstance(reply, Exception):
                raise reply
            response = mock.MagicMock(status=200)
            response.read.return_value = reply
            response.__enter__.return_value = response
            return response

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.json").write_text(json.dumps(self.CONFIG), encoding="utf-8")
            if summary:
                (Path(tmp) / "summary.json").write_text(json.dumps(self.SUMMARY), encoding="utf-8")
            with mock.patch("urllib.request.urlopen", fake_urlopen), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = notify.main(["--out", tmp, "--config", str(Path(tmp) / "config.json"), *extra])
        return code, sent

    def test_no_alert_when_everything_is_sent(self):
        code, sent = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual([to for to, _ in sent], ["owner@example.test", "cleaner@example.test"])

    def test_unsent_cleaning_email_alerts_owner(self):
        # 200 with `false` (mail server refused), and a timeout: both count as not sent.
        for reply in (b"false", TimeoutError("timed out")):
            code, sent = self.run_main(replies={"cleaner@example.test": reply})
            self.assertEqual(code, 1)
            to, text = sent[-1]
            self.assertEqual(to, "owner@example.test")
            self.assertIn("FAILED: Fairly sync 2026-11-21: 1 email(s) not sent", text)
            self.assertIn("To: cleaner@example.test", text)
            self.assertIn("What changed", text)   # the unsent email itself, ready to forward

    def test_api_down_exits_non_zero(self):
        down = ConnectionResetError("reset")
        code, _ = self.run_main(replies={"owner@example.test": down, "cleaner@example.test": down})
        self.assertEqual(code, 1)

    def test_failure_option_needs_no_summary_and_skips_cleaners(self):
        code, sent = self.run_main("--failure", "Fairly sign-in <expired>", summary=False)
        self.assertEqual(code, 0)
        self.assertEqual([to for to, _ in sent], ["owner@example.test"])
        self.assertIn("Fairly sign-in &lt;expired&gt;", sent[0][1])


if __name__ == "__main__":
    unittest.main()
