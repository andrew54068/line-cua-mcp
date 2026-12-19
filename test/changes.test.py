"""Portable unit tests for incremental rowid changes, health, and unread metadata.

Uses only Python stdlib unittest + sqlite3 with synthetic fixtures. Does not
require apsw-sqlite3mc, macOS LaunchServices, or any real LINE data.
"""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

LINEDB_PATH = Path(__file__).resolve().parents[1] / "src" / "linedb.py"
spec = importlib.util.spec_from_file_location("linedb", LINEDB_PATH)
linedb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(linedb)

ME_MID = "u" + "0" * 32
FRIEND_MID = "u" + "a" * 32
GROUP_MID = "c" + "b" * 32
ROOM_MID = "r" + "c" * 32
SQUARE_MID = "m" + "d" * 32
OTHER_MID = "x" + "e" * 32


def make_full_db():
    con = sqlite3.connect(":memory:")
    con.executescript(
        """
        CREATE TABLE _profile(_mid TEXT, _displayName TEXT);
        CREATE TABLE _chat(
            _id TEXT,
            _lastUpdatedTime INTEGER,
            _lastMessage TEXT,
            _unreadCount INTEGER,
            _firstUnreadId TEXT
        );
        CREATE TABLE _groupChat(_chatMid TEXT, _chatName TEXT);
        CREATE TABLE _square(_mid TEXT, _name TEXT);
        CREATE TABLE _contact(
            _mid TEXT,
            _displayNameOverridden TEXT,
            _displayName TEXT,
            _targetProfileDetail TEXT
        );
        CREATE TABLE _message(
            _id TEXT,
            _chatId TEXT,
            _from TEXT,
            _createdTime INTEGER,
            _text TEXT,
            _contentType INTEGER,
            _contentMetadata TEXT,
            _contentInfo TEXT,
            _relatedMessageId TEXT,
            _messageRelationType INTEGER
        );
        """
    )
    con.execute("INSERT INTO _profile VALUES(?, ?)", (ME_MID, "Synthetic Self"))
    con.execute(
        "INSERT INTO _contact VALUES(?, NULL, ?, NULL)",
        (FRIEND_MID, "Test Friend"),
    )
    con.execute(
        "INSERT INTO _groupChat VALUES(?, ?)",
        (GROUP_MID, "Test Group"),
    )
    con.execute(
        "INSERT INTO _square VALUES(?, ?)",
        (SQUARE_MID, "Test Square"),
    )
    return con


class ChangesAndHealthTests(unittest.TestCase):
    def test_incremental_rowid_catches_late_arriving_older_timestamp(self):
        con = make_full_db()
        t_base = 1700000100000
        # Initial two messages with normal ascending timestamps.
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES(?,?,?,?,?,?)",
            ("msg-1", FRIEND_MID, FRIEND_MID, t_base, "first message", 0),
        )
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES(?,?,?,?,?,?)",
            ("msg-2", FRIEND_MID, ME_MID, t_base + 10_000, "second message", 0),
        )

        first = linedb.query_changes(con, since_rowid=0)
        self.assertEqual([r["id"] for r in first["rows"]], ["msg-1", "msg-2"])
        self.assertEqual(first["cursor"], 2)
        self.assertEqual(first["maxRowid"], 2)
        self.assertFalse(first["hasMore"])
        self.assertEqual(first["myMid"], ME_MID)

        # Late-synced message arrives AFTER cursor=2 with an OLDER _createdTime.
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES(?,?,?,?,?,?)",
            ("msg-late", GROUP_MID, FRIEND_MID, t_base - 60_000, "late sync message", 0),
        )

        second = linedb.query_changes(con, since_rowid=first["cursor"])
        self.assertEqual([r["id"] for r in second["rows"]], ["msg-late"])
        self.assertEqual(second["rows"][0]["rowid"], 3)
        self.assertEqual(second["rows"][0]["ts"], t_base - 60_000)
        self.assertEqual(second["cursor"], 3)
        self.assertEqual(second["maxRowid"], 3)
        self.assertFalse(second["hasMore"])

        # Subsequent poll with no new rows preserves cursor.
        idle = linedb.query_changes(con, since_rowid=second["cursor"])
        self.assertEqual(idle["rows"], [])
        self.assertEqual(idle["cursor"], 3)
        self.assertEqual(idle["maxRowid"], 3)
        self.assertFalse(idle["hasMore"])

    def test_overlap_idempotent_reread_and_has_more_pagination(self):
        con = make_full_db()
        for i in range(1, 6):
            con.execute(
                "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
                "VALUES(?,?,?,?,?,?)",
                (f"msg-{i}", FRIEND_MID, FRIEND_MID, 1700000000000 + i * 1000, f"body {i}", 0),
            )

        # Paginate with limit=2 from cursor=0.
        p1 = linedb.query_changes(con, since_rowid=0, limit=2)
        self.assertTrue(p1["hasMore"])
        self.assertEqual([r["rowid"] for r in p1["rows"]], [1, 2])
        self.assertEqual(p1["cursor"], 2)
        self.assertEqual(p1["maxRowid"], 5)

        p2 = linedb.query_changes(con, since_rowid=p1["cursor"], limit=2)
        self.assertTrue(p2["hasMore"])
        self.assertEqual([r["rowid"] for r in p2["rows"]], [3, 4])
        self.assertEqual(p2["cursor"], 4)

        p3 = linedb.query_changes(con, since_rowid=p2["cursor"], limit=2)
        self.assertFalse(p3["hasMore"])
        self.assertEqual([r["rowid"] for r in p3["rows"]], [5])
        self.assertEqual(p3["cursor"], 5)

        # Overlap re-reads trailing rows idempotently without regressing cursor.
        over = linedb.query_changes(con, since_rowid=5, overlap=2, limit=10)
        self.assertEqual([r["rowid"] for r in over["rows"]], [4, 5])
        self.assertEqual([r["id"] for r in over["rows"]], ["msg-4", "msg-5"])
        self.assertEqual(over["cursor"], 5)
        self.assertEqual(over["sinceRowid"], 5)
        self.assertEqual(over["overlap"], 2)
        self.assertFalse(over["hasMore"])

        # Validation errors.
        with self.assertRaises(ValueError):
            linedb.query_changes(con, since_rowid=-1)
        with self.assertRaises(ValueError):
            linedb.query_changes(con, overlap=-1)
        with self.assertRaises(ValueError):
            linedb.query_changes(con, limit=0)

    def test_overlap_ge_limit_pagination_advances_without_stalling(self):
        con = make_full_db()
        for i in range(1, 21):
            con.execute(
                "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
                "VALUES(?,?,?,?,?,?)",
                (f"msg-{i}", FRIEND_MID, FRIEND_MID, 1700000000000 + i * 1000, f"body {i}", 0),
            )

        # Case 1: since_rowid=10, overlap=5, limit=5 on a 20-row table must advance 10 -> 15 -> 20.
        p1 = linedb.query_changes(con, since_rowid=10, overlap=5, limit=5)
        self.assertEqual(p1["cursor"], 15)
        self.assertTrue(p1["hasMore"])
        self.assertFalse(p1["cursorReset"])
        self.assertEqual([r["rowid"] for r in p1["rows"]], list(range(6, 16)))

        p2 = linedb.query_changes(con, since_rowid=p1["cursor"], overlap=5, limit=5)
        self.assertEqual(p2["cursor"], 20)
        self.assertFalse(p2["hasMore"])
        self.assertFalse(p2["cursorReset"])
        self.assertEqual([r["rowid"] for r in p2["rows"]], list(range(11, 21)))

        collected_new = [r["rowid"] for r in p1["rows"] if r["rowid"] > 10] + [
            r["rowid"] for r in p2["rows"] if r["rowid"] > p1["cursor"]
        ]
        self.assertEqual(collected_new, list(range(11, 21)))

        # Case 2: overlap=1, limit=1 from cursor=0 advances monotonically 0 -> 1 -> ... -> 20.
        cursor = 0
        seen_ids = []
        seen_ids_set = set()
        steps = 0
        while True:
            steps += 1
            self.assertLessEqual(steps, 25, "pagination stalled in infinite loop")
            prev = cursor
            page = linedb.query_changes(con, since_rowid=cursor, overlap=1, limit=1)
            self.assertFalse(page["cursorReset"])
            self.assertEqual(page["cursor"], prev + 1)
            if prev == 0:
                self.assertEqual([r["rowid"] for r in page["rows"]], [1])
            else:
                self.assertEqual([r["rowid"] for r in page["rows"]], [prev, prev + 1])
            for r in page["rows"]:
                if r["id"] not in seen_ids_set:
                    seen_ids_set.add(r["id"])
                    seen_ids.append(r["id"])
            cursor = page["cursor"]
            if not page["hasMore"]:
                break
            self.assertLess(cursor, 20)

        self.assertEqual(steps, 20)
        self.assertEqual(cursor, 20)
        self.assertEqual(seen_ids, [f"msg-{i}" for i in range(1, 21)])

    def test_rowid_reuse_after_deleting_newest_row_returned_with_overlap(self):
        con = make_full_db()
        for i in range(1, 6):
            con.execute(
                "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
                "VALUES(?,?,?,?,?,?)",
                (f"msg-{i}", FRIEND_MID, FRIEND_MID, 1700000000000 + i * 1000, f"body {i}", 0),
            )

        initial = linedb.query_changes(con, since_rowid=0)
        self.assertEqual(initial["cursor"], 5)
        self.assertFalse(initial["cursorReset"])

        # Delete the newest row (rowid == since_rowid == 5) and insert a new message;
        # SQLite reuses rowid 5 for the newly inserted message.
        con.execute("DELETE FROM _message WHERE rowid = ?", (initial["cursor"],))
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES(?,?,?,?,?,?)",
            ("msg-5-reused", GROUP_MID, FRIEND_MID, 1700000099000, "replacement at reused rowid", 0),
        )

        res = linedb.query_changes(con, since_rowid=initial["cursor"], overlap=1, limit=1)
        self.assertFalse(res["cursorReset"])
        self.assertFalse(res["hasMore"])
        self.assertEqual(res["cursor"], 5)
        self.assertEqual(res["maxRowid"], 5)
        self.assertEqual(len(res["rows"]), 1)
        self.assertEqual(res["rows"][0]["rowid"], 5)
        self.assertEqual(res["rows"][0]["id"], "msg-5-reused")

    def test_vacuum_shrinking_max_rowid_sets_cursor_reset_and_reanchors(self):
        con = make_full_db()
        for i in range(1, 11):
            con.execute(
                "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
                "VALUES(?,?,?,?,?,?)",
                (f"msg-{i}", FRIEND_MID, FRIEND_MID, 1700000000000 + i * 1000, f"body {i}", 0),
            )

        initial = linedb.query_changes(con, since_rowid=0)
        self.assertEqual(initial["cursor"], 10)
        self.assertEqual(initial["maxRowid"], 10)
        self.assertFalse(initial["cursorReset"])

        # Delete older rows 1..6 and VACUUM so remaining 4 rows repack to rowids 1..4 (< 10).
        con.execute("DELETE FROM _message WHERE rowid <= 6")
        con.commit()
        con.execute("VACUUM")

        reset_no_overlap = linedb.query_changes(con, since_rowid=initial["cursor"], overlap=0, limit=5)
        self.assertTrue(reset_no_overlap["cursorReset"])
        self.assertEqual(reset_no_overlap["maxRowid"], 4)
        self.assertEqual(reset_no_overlap["cursor"], 4)
        self.assertFalse(reset_no_overlap["hasMore"])
        self.assertEqual(reset_no_overlap["rows"], [])

        reset_with_overlap = linedb.query_changes(con, since_rowid=initial["cursor"], overlap=2, limit=1)
        self.assertTrue(reset_with_overlap["cursorReset"])
        self.assertEqual(reset_with_overlap["maxRowid"], 4)
        self.assertEqual(reset_with_overlap["cursor"], 4)
        self.assertFalse(reset_with_overlap["hasMore"])
        self.assertEqual([r["rowid"] for r in reset_with_overlap["rows"]], [3, 4])
        self.assertEqual([r["id"] for r in reset_with_overlap["rows"]], ["msg-9", "msg-10"])

        # Subsequent inserts get rowid=5 (< old cursor 10) and are now captured immediately.
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES(?,?,?,?,?,?)",
            ("msg-after-vacuum", FRIEND_MID, FRIEND_MID, 1700000020000, "post-vacuum", 0),
        )
        nxt = linedb.query_changes(con, since_rowid=reset_no_overlap["cursor"], overlap=0, limit=5)
        self.assertFalse(nxt["cursorReset"])
        self.assertEqual(nxt["cursor"], 5)
        self.assertEqual([r["id"] for r in nxt["rows"]], ["msg-after-vacuum"])

        # Full DB reset / empty table with stale non-zero cursor re-anchors to 0.
        con.execute("DELETE FROM _message")
        con.commit()
        con.execute("VACUUM")
        wiped = linedb.query_changes(con, since_rowid=nxt["cursor"], overlap=2, limit=5)
        self.assertTrue(wiped["cursorReset"])
        self.assertEqual(wiped["maxRowid"], 0)
        self.assertEqual(wiped["cursor"], 0)
        self.assertFalse(wiped["hasMore"])
        self.assertEqual(wiped["rows"], [])

    def test_direction_reply_content_types_flex_text_and_caching(self):
        # Verify expanded CT entries while keeping existing ones intact.
        self.assertIsNone(linedb.CT[0])
        self.assertEqual(linedb.CT[1], "[image]")
        self.assertEqual(linedb.CT[14], "[file]")
        self.assertEqual(linedb.CT[15], "[location]")
        self.assertEqual(linedb.CT[17], "[rich]")
        self.assertEqual(linedb.CT[18], "[event]")
        self.assertEqual(linedb.CT[20], "[payment]")
        self.assertEqual(linedb.CT[22], "[flex]")

        con = make_full_db()
        img_md = json.dumps({"MEDIA_CONTENT_INFO": json.dumps({"width": 800, "height": 600})})
        rows_to_insert = [
            # Outgoing text in 1:1 chat
            ("m-out", FRIEND_MID, ME_MID, 1700000001000, "hello out", 0, None, None, None, None),
            # Incoming reply (_messageRelationType == 3) in group chat
            ("m-reply", GROUP_MID, FRIEND_MID, 1700000002000, "reply text", 0, None, None, "m-out", 3),
            # Non-reply relation (_messageRelationType != 3) should have replyTo=None
            ("m-fwd", ROOM_MID, FRIEND_MID, 1700000003000, "forwarded", 0, None, None, "m-out", 2),
            # Image attachment (ct=1)
            ("m-img", FRIEND_MID, FRIEND_MID, 1700000004000, None, 1, img_md, "{}", None, None),
            # Event placeholder (ct=18, empty text)
            ("m-evt", GROUP_MID, FRIEND_MID, 1700000005000, None, 18, None, None, None, None),
            # Flex placeholder when text is empty (ct=22)
            ("m-flex-empty", SQUARE_MID, FRIEND_MID, 1700000006000, "", 22, None, None, None, None),
            # Flex message WITH text preserved alongside contentType=22
            ("m-flex-text", OTHER_MID, FRIEND_MID, 1700000007000, "Transfer NT$ 100", 22, None, None, None, None),
        ]
        con.executemany(
            "INSERT INTO _message VALUES(?,?,?,?,?,?,?,?,?,?)",
            rows_to_insert,
        )

        # Count chat_name calls to ensure per-MID caching works within query_changes.
        calls = []
        orig_chat_name = linedb.chat_name

        def counting_chat_name(c, mid):
            calls.append(mid)
            return orig_chat_name(c, mid)

        linedb.chat_name = counting_chat_name
        try:
            res = linedb.query_changes(con, since_rowid=0)
        finally:
            linedb.chat_name = orig_chat_name

        by_id = {r["id"]: r for r in res["rows"]}

        self.assertEqual(by_id["m-out"]["direction"], "out")
        self.assertEqual(by_id["m-out"]["senderMid"], ME_MID)
        self.assertEqual(by_id["m-out"]["sender"], "me")
        self.assertEqual(by_id["m-out"]["chat"], "Test Friend")
        self.assertEqual(by_id["m-out"]["chatKind"], "1:1")
        self.assertFalse(by_id["m-out"]["isGroup"])
        self.assertIsNone(by_id["m-out"]["replyTo"])
        self.assertNotIn("attachment", by_id["m-out"])

        self.assertEqual(by_id["m-reply"]["direction"], "in")
        self.assertEqual(by_id["m-reply"]["senderMid"], FRIEND_MID)
        self.assertEqual(by_id["m-reply"]["sender"], "Test Friend")
        self.assertEqual(by_id["m-reply"]["chat"], "Test Group")
        self.assertEqual(by_id["m-reply"]["chatKind"], "group")
        self.assertTrue(by_id["m-reply"]["isGroup"])
        self.assertEqual(by_id["m-reply"]["replyTo"], "m-out")

        self.assertEqual(by_id["m-fwd"]["chatKind"], "room")
        self.assertTrue(by_id["m-fwd"]["isGroup"])
        self.assertIsNone(by_id["m-fwd"]["replyTo"])

        self.assertEqual(by_id["m-img"]["contentType"], 1)
        self.assertEqual(by_id["m-img"]["text"], "[image 800×600]")
        self.assertEqual(by_id["m-img"]["attachment"]["kind"], "image")
        self.assertEqual(by_id["m-img"]["attachment"]["width"], 800)

        self.assertEqual(by_id["m-evt"]["contentType"], 18)
        self.assertEqual(by_id["m-evt"]["text"], "[event]")
        self.assertNotIn("attachment", by_id["m-evt"])

        self.assertEqual(by_id["m-flex-empty"]["chatKind"], "square")
        self.assertEqual(by_id["m-flex-empty"]["chat"], "Test Square")
        self.assertEqual(by_id["m-flex-empty"]["contentType"], 22)
        self.assertEqual(by_id["m-flex-empty"]["text"], "[flex]")

        self.assertEqual(by_id["m-flex-text"]["chatKind"], "other")
        self.assertEqual(by_id["m-flex-text"]["contentType"], 22)
        self.assertEqual(by_id["m-flex-text"]["text"], "Transfer NT$ 100")

        # FRIEND_MID appeared as chatId or sender across 7 rows, but resolved once.
        self.assertEqual(calls.count(FRIEND_MID), 1)
        self.assertEqual(calls.count(GROUP_MID), 1)

    def test_minimal_schema_without_unread_or_optional_message_columns(self):
        # Mirrors the minimal synthetic schema in test/linedb.test.mjs (no _square,
        # no _unreadCount/_firstUnreadId on _chat, no metadata/relation cols on _message).
        con = sqlite3.connect(":memory:")
        con.executescript(
            """
            CREATE TABLE _profile(_mid TEXT, _displayName TEXT);
            CREATE TABLE _chat(_id TEXT, _lastUpdatedTime INTEGER, _lastMessage TEXT);
            CREATE TABLE _groupChat(_chatMid TEXT, _chatName TEXT);
            CREATE TABLE _contact(_mid TEXT, _displayNameOverridden TEXT, _displayName TEXT, _targetProfileDetail TEXT);
            CREATE TABLE _message(_id TEXT, _chatId TEXT, _from TEXT, _createdTime INTEGER, _text TEXT, _contentType INTEGER);
            """
        )
        con.execute("INSERT INTO _profile VALUES(?, 'Me')", (ME_MID,))
        con.execute("INSERT INTO _chat VALUES(?, 1700000000000, 'hi')", (FRIEND_MID,))
        con.execute("INSERT INTO _contact VALUES(?, NULL, 'Test Friend', NULL)", (FRIEND_MID,))
        con.execute("INSERT INTO _message VALUES('1', ?, ?, 1700000000000, 'hi', 0)", (FRIEND_MID, ME_MID))

        chats = linedb.list_chats(con)
        self.assertEqual(len(chats), 1)
        self.assertEqual(chats[0]["chatId"], FRIEND_MID)
        self.assertEqual(chats[0]["name"], "Test Friend")
        self.assertFalse(chats[0]["isGroup"])
        self.assertEqual(chats[0]["unreadCount"], 0)
        self.assertIsNone(chats[0]["firstUnreadId"])

        changes = linedb.query_changes(con, since_rowid=0)
        self.assertEqual(len(changes["rows"]), 1)
        self.assertEqual(changes["rows"][0]["text"], "hi")
        self.assertIsNone(changes["rows"][0]["replyTo"])

    def test_list_chats_with_unread_columns(self):
        con = make_full_db()
        con.execute(
            "INSERT INTO _chat VALUES(?, 1700000020000, 'new', 3, 'msg-101')",
            (FRIEND_MID,),
        )
        con.execute(
            "INSERT INTO _chat VALUES(?, 1700000010000, 'old', NULL, '')",
            (GROUP_MID,),
        )

        chats = linedb.list_chats(con)
        self.assertEqual(len(chats), 2)
        self.assertEqual(chats[0]["chatId"], FRIEND_MID)
        self.assertEqual(chats[0]["unreadCount"], 3)
        self.assertEqual(chats[0]["firstUnreadId"], "msg-101")
        self.assertFalse(chats[0]["isGroup"])

        self.assertEqual(chats[1]["chatId"], GROUP_MID)
        self.assertEqual(chats[1]["unreadCount"], 0)
        self.assertIsNone(chats[1]["firstUnreadId"])
        self.assertTrue(chats[1]["isGroup"])

    def test_query_health_counts_freshness_and_empty_db(self):
        con = make_full_db()
        empty = linedb.query_health(con, now_ms=1700000100000)
        self.assertEqual(empty["messageCount"], 0)
        self.assertEqual(empty["maxRowid"], 0)
        self.assertEqual(empty["chatCount"], 0)
        self.assertIsNone(empty["newestMessage"])
        self.assertIsNone(empty["newestAgeSeconds"])

        con.execute("INSERT INTO _chat VALUES(?, 1700000000000, 'hi', 0, NULL)", (FRIEND_MID,))
        con.execute("INSERT INTO _chat VALUES(?, 1700000005000, 'yo', 1, 'm2')", (GROUP_MID,))
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES('m1', ?, ?, 1700000000000, 'older', 0)",
            (FRIEND_MID, FRIEND_MID),
        )
        con.execute(
            "INSERT INTO _message(_id,_chatId,_from,_createdTime,_text,_contentType) "
            "VALUES('m2', ?, ?, 1700000040000, 'newer', 0)",
            (GROUP_MID, FRIEND_MID),
        )

        with tempfile.TemporaryDirectory() as tmp:
            wal = os.path.join(tmp, "m.edb-wal")
            with open(wal, "wb") as f:
                f.write(b"x" * 4096)
            h = linedb.query_health(
                con,
                line_running=True,
                source_db="/Users/example/m.edb",
                snapshot_folder=tmp,
                now_ms=1700000100000,
            )

        self.assertEqual(h["messageCount"], 2)
        self.assertEqual(h["maxRowid"], 2)
        self.assertEqual(h["chatCount"], 2)
        self.assertEqual(h["newestMessage"], linedb.iso(1700000040000))
        self.assertEqual(h["newestAgeSeconds"], 60)
        self.assertEqual(h["walBytes"], 4096)
        self.assertEqual(h["db"], "/Users/example/m.edb")
        self.assertTrue(h["lineRunning"])

    def test_cli_fails_closed_with_exit_2_when_apsw_missing(self):
        if linedb.apsw is not None:
            self.skipTest("apsw is installed in this environment")
        proc = subprocess.run(
            [sys.executable, str(LINEDB_PATH), "list-chats"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertIn("apsw-sqlite3mc not installed", payload["error"])


if __name__ == "__main__":
    unittest.main()
