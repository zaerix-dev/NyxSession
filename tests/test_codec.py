import io
import zipfile
import os
import secrets
import tempfile
import unittest

from core import session_codec as codec
from core.workspace import WorkspaceManager
from utils.security import RateLimiter, is_user_authorized, parse_allowed_users
from utils.fonts import card_header, format_uptime, progress_bar, kv_tree, sc, sc_html


class TestNyxSession(unittest.TestCase):
    def test_small_caps_and_uptime(self):
        self.assertEqual(sc("Devices"), "ᴅᴇᴠɪᴄᴇꜱ")
        self.assertIn("1h", format_uptime(3665))
        styled = sc_html("Phone: <code>+919876543210</code> by @kaelix")
        self.assertIn("<code>+919876543210</code>", styled)
        self.assertIn("@kaelix", styled)
        self.assertIn("ᴘʜᴏɴᴇ:", styled)
        self.assertIn("┣", kv_tree([("A", "1"), ("B", "2")]))
        self.assertIn("┗", kv_tree([("A", "1"), ("B", "2")]))
        self.assertIn("<b>", card_header("Test"))
        self.assertIn("1/2", progress_bar(1, 2, 0.5))

    def test_codec_round_trip(self):
        key = secrets.token_bytes(256)
        entry = codec.SessionEntry(
            dc_id=5,
            auth_key=key,
            source_format="telethon",
            user_id=7123456789,
            phone="919876543210",
        )
        t_str = codec.to_telethon_string(entry)
        p_str = codec.to_pyrogram_string(entry)
        t_sql = codec.to_telethon_sqlite_bytes(entry)
        p_sql = codec.to_pyrogram_sqlite_bytes(entry)
        h_str = codec.to_hex_dc(entry)

        for parsed in (
            codec.parse_telethon_string(t_str),
            codec.parse_pyrogram_string(p_str),
            codec.parse_sqlite_session_bytes(t_sql, "t.session"),
            codec.parse_sqlite_session_bytes(p_sql, "p.session"),
            codec.parse_hex_line(h_str),
        ):
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.dc_id, 5)
            self.assertEqual(parsed.auth_key, key)

        z_bytes = codec.build_export_zip([entry], fmt="pyrogram")
        z_entries = codec.parse_file_bytes("bundle.zip", z_bytes)
        self.assertGreaterEqual(len(z_entries), 2)
        self.assertTrue(all(e.auth_key == key for e in z_entries))

    def test_sqlite_persistence_and_single_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "nyx_test.db")
            wm1 = WorkspaceManager(db_path=db_path)
            ws1 = wm1.get(1001)

            key1 = secrets.token_bytes(256)
            key2 = secrets.token_bytes(256)
            e1 = codec.SessionEntry(
                dc_id=2,
                auth_key=key1,
                source_format="pyrogram",
                user_id=123456,
                phone="911111111111",
                status="active",
                status_detail="Active",
            )
            e2 = codec.SessionEntry(
                dc_id=5,
                auth_key=key2,
                source_format="telethon",
                user_id=654321,
                phone="912222222222",
                status="active",
                status_detail="Active",
            )
            self.assertTrue(ws1.add_entry(e1))
            self.assertFalse(ws1.add_entry(e1))  # deduplicated
            self.assertTrue(ws1.add_entry(e2))
            wm1.record_op()

            # Resolve by short ID and delete only e1
            found = ws1.get_by_short_id(e1.fingerprint[:12])
            self.assertIsNotNone(found)
            self.assertEqual(found.auth_key, key1)
            removed = ws1.remove_entry(e1.fingerprint)
            self.assertIsNotNone(removed)
            self.assertEqual(len(ws1.active_entries()), 1)

            # Verify persistence across fresh WorkspaceManager (restart)
            wm2 = WorkspaceManager(db_path=db_path)
            ws2 = wm2.get(1001)
            self.assertEqual(len(ws2.active_entries()), 1)
            self.assertEqual(ws2.active_entries()[0].auth_key, key2)
            self.assertEqual(wm2.admin_stats()["total_ops"], 1)


    def test_pyrogram_string_inside_session_file_and_both_zip(self):
        key = secrets.token_bytes(256)
        entry = codec.SessionEntry(
            dc_id=5,
            auth_key=key,
            source_format="pyrogram",
            user_id=7862103928,
            phone="6282163551391",
        )
        p_str = codec.to_pyrogram_string(entry)
        parsed = codec.parse_file_bytes("6282163551391_pyrogram.session", p_str.encode("utf-8"))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].auth_key, key)
        self.assertEqual(parsed[0].source_format, "pyrogram")

        both_zip = codec.build_export_zip([entry], fmt="both")
        with zipfile.ZipFile(io.BytesIO(both_zip)) as zf:
            names = set(zf.namelist())
            self.assertIn("pyrogram_strings.txt", names)
            self.assertIn("telethon_strings.txt", names)
            self.assertTrue(any(n.endswith("_pyrogram.session") for n in names))
            self.assertTrue(any(n.endswith("_telethon.session") for n in names))


    def test_user_isolation_and_security(self):
        # Cross-user DB isolation: User B can never read or delete User A's session
        with tempfile.TemporaryDirectory() as tmp:
            wm = WorkspaceManager(db_path=os.path.join(tmp, "sec.db"))
            ws_a = wm.get(1111)
            ws_b = wm.get(2222)
            e_a = codec.SessionEntry(dc_id=5, auth_key=secrets.token_bytes(256), source_format="pyrogram", user_id=555, phone="919999999999", status="active")
            ws_a.add_entry(e_a)
            self.assertEqual(len(ws_a.all_entries()), 1)
            self.assertEqual(len(ws_b.all_entries()), 0)
            self.assertIsNone(ws_b.get_by_short_id(e_a.fingerprint[:12]))
            self.assertIsNone(ws_b.remove_entry(e_a.fingerprint))
            self.assertEqual(len(ws_a.all_entries()), 1)

        # Whitelist + RateLimiter
        allowed = parse_allowed_users("100, 200")
        self.assertTrue(is_user_authorized(100, allowed, owner_id=999))
        self.assertTrue(is_user_authorized(999, allowed, owner_id=999))
        self.assertFalse(is_user_authorized(300, allowed, owner_id=999))
        rl = RateLimiter(max_calls=2, window_sec=60.0)
        self.assertTrue(rl.allow(1))
        self.assertTrue(rl.allow(1))
        self.assertFalse(rl.allow(1))


if __name__ == "__main__":
    unittest.main()
