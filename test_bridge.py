"""Offline tests: python -m unittest test_bridge (no network, no real tokens)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge


def make_bridge(tmp: str):
    env = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHANNEL": "@src", "BALE_BOT_TOKEN": "b",
           "BALE_CHANNEL": "@dst", "STATE_FILE": str(Path(tmp) / "state.json"), "BALE_FOOTER": ""}
    with mock.patch.dict(os.environ, env):
        return bridge.Bridge(bridge.Config())


class FakeApi:
    def __init__(self):
        self.bale_calls = []

    def __call__(self, base, token, method, fields=None, files=None, timeout=120):
        if base.endswith("telegram.org"):
            if method == "getFile":
                return {"file_path": "x/" + fields["file_id"]}
            raise AssertionError(method)
        self.bale_calls.append((method, fields, sorted((files or {}).keys())))
        return {"message_id": len(self.bale_calls)}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b = make_bridge(self.tmp.name)
        self.api = FakeApi()
        p1 = mock.patch.object(bridge, "call", self.api)
        p2 = mock.patch.object(bridge, "download", lambda url, timeout=300: b"DATA")
        p1.start(); p2.start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def test_text_post(self):
        self.b.handle({"message_id": 1, "text": "سلام دنیا"})
        self.assertEqual(self.api.bale_calls, [("sendMessage", {"chat_id": "@dst", "text": "سلام دنیا"}, [])])

    def test_photo_uses_largest_size_with_caption(self):
        self.b.handle({"message_id": 2, "caption": "عکس", "photo": [
            {"file_id": "small", "file_size": 10}, {"file_id": "big", "file_size": 99}]})
        method, fields, files = self.api.bale_calls[0]
        self.assertEqual((method, fields["caption"], files), ("sendPhoto", "عکس", ["photo"]))

    def test_album_is_grouped(self):
        for i in range(3):
            self.b.handle({"message_id": 10 + i, "media_group_id": "g", "caption": "c" if i == 0 else None,
                           "photo": [{"file_id": f"p{i}", "file_size": 1}]})
        self.assertEqual(self.api.bale_calls, [])
        self.b.flush_album()
        method, fields, files = self.api.bale_calls[0]
        self.assertEqual(method, "sendMediaGroup")
        self.assertEqual(len(fields["media"]), 3)
        self.assertEqual(fields["media"][0]["caption"], "c")
        self.assertEqual(files, ["file0", "file1", "file2"])

    def test_large_file_falls_back_to_text(self):
        self.b.handle({"message_id": 3, "caption": "big", "document": {"file_id": "v", "file_size": 30 * 2**20,
                                                                        "mime_type": "application/zip"}})
        self.assertEqual(self.api.bale_calls[0][0], "sendMessage")

    def test_run_once_groups_album_and_confirms(self):
        chat = {"id": -100}
        batches = [[
            {"update_id": 5, "channel_post": {"message_id": 1, "chat": chat, "text": "hi"}},
            {"update_id": 6, "channel_post": {"message_id": 2, "chat": chat, "media_group_id": "g",
                                              "photo": [{"file_id": "a", "file_size": 1}]}},
            {"update_id": 7, "channel_post": {"message_id": 3, "chat": chat, "media_group_id": "g",
                                              "photo": [{"file_id": "b", "file_size": 1}]}},
            {"update_id": 8, "channel_post": {"message_id": 9, "chat": {"id": -5}, "text": "other"}},
        ]]
        offsets = []

        def fake(base, token, method, fields=None, files=None, timeout=120):
            if base.endswith("telegram.org"):
                if method == "getChat":
                    return {"id": -100, "title": "src"}
                if method == "getUpdates":
                    offsets.append(fields["offset"])
                    return batches.pop(0) if batches else []
            return self.api(base, token, method, fields, files, timeout)

        with mock.patch.object(bridge, "call", fake):
            self.b.run_once()
        self.assertEqual([c[0] for c in self.api.bale_calls], ["sendMessage", "sendMediaGroup"])
        # fetch, confirm after text, after album, after foreign post, final empty fetch
        self.assertEqual(offsets, [0, 6, 8, 9, 9])

    def test_run_once_stops_without_confirming_on_bale_error(self):
        chat = {"id": -100}
        offsets = []

        def fake(base, token, method, fields=None, files=None, timeout=120):
            if method == "getChat":
                return {"id": -100}
            if method == "getUpdates":
                offsets.append(fields["offset"])
                return [{"update_id": 5, "channel_post": {"message_id": 1, "chat": chat, "text": "hi"}}]
            raise bridge.ApiError("sendMessage: 401 Unauthorized")

        with mock.patch.object(bridge, "call", fake), mock.patch.object(bridge.time, "sleep", lambda s: None):
            with self.assertRaises(bridge.ApiError):
                self.b.run_once()
        self.assertEqual(offsets, [0])

    def test_backfill_sends_last_posts_oldest_first(self):
        existing = {10: "a", 11: "b", 13: "c", 14: "d"}  # 12 is a deleted/service message
        deleted = []

        def fake(base, token, method, fields=None, files=None, timeout=120):
            if method == "getChat":
                return {"id": -100}
            if method == "forwardMessage":
                if fields["message_id"] not in existing:
                    raise bridge.ApiError("message not found")
                return {"message_id": 900 + fields["message_id"], "text": existing[fields["message_id"]]}
            if method == "deleteMessage":
                deleted.append(fields["message_id"])
                return True
            return self.api(base, token, method, fields, files, timeout)

        with mock.patch.object(bridge, "call", fake), mock.patch.object(bridge.time, "sleep", lambda s: None):
            self.b.backfill(3, "777", 10, skip={13})
        self.assertEqual([c[1]["text"] for c in self.api.bale_calls], ["b", "d"])
        self.assertTrue(deleted and all(d > 900 for d in deleted))

    def test_video_over_10mb_is_skipped(self):
        self.b.handle({"message_id": 20, "caption": "big", "video": {"file_id": "v", "file_size": 11 * 2**20}})
        self.b.handle({"message_id": 21, "caption": "ok", "video": {"file_id": "w", "file_size": 9 * 2**20}})
        self.assertEqual([c[0] for c in self.api.bale_calls], ["sendVideo"])
        self.assertEqual(self.api.bale_calls[0][1]["caption"], "ok")

    def test_album_drops_big_video_but_keeps_caption(self):
        self.b.send_album([
            {"message_id": 30, "media_group_id": "g", "caption": "cap", "video": {"file_id": "v", "file_size": 50 * 2**20}},
            {"message_id": 31, "media_group_id": "g", "photo": [{"file_id": "p", "file_size": 1}]},
        ])
        method, fields, files = self.api.bale_calls[0]
        self.assertEqual(method, "sendMediaGroup")
        self.assertEqual(len(fields["media"]), 1)
        self.assertEqual(fields["media"][0]["caption"], "cap")

    def test_channel_and_admin_ids_become_site_url(self):
        def fake(base, token, method, fields=None, files=None, timeout=120):
            if method == "getChat":
                return {"id": -100, "username": "IRANAI_plus"}
            if method == "getChatAdministrators":
                return [{"user": {"username": "IRAN_AI_gpt", "is_bot": False}},
                        {"user": {"username": "SomeBot", "is_bot": True}}]
            return self.api(base, token, method, fields, files, timeout)

        with mock.patch.object(bridge, "call", fake):
            self.b.resolve_channel()
            self.b.handle({"message_id": 40, "text":
                "خرید: @iran_ai_gpt\nکانال: https://t.me/IRANAI_plus و t.me/IRANAI_plus/123\n"
                "ایمیل a@IRAN_AI_gpt.com و @IRAN_AI_gpt_x و @SomeBot"})
        self.assertEqual(self.api.bale_calls[0][1]["text"],
            "خرید: https://iranaipro.com\nکانال: https://iranaipro.com و https://iranaipro.com\n"
            "ایمیل a@IRAN_AI_gpt.com و @IRAN_AI_gpt_x و @SomeBot")

    def test_hidden_link_kept(self):
        text = "ببین 😀 اینجا"
        self.assertEqual(bridge.render_text(text, [{"type": "text_link", "offset": 8, "length": 5,
                                                     "url": "https://x.ir"}]),
                         "ببین 😀 اینجا (https://x.ir)")


if __name__ == "__main__":
    unittest.main()
