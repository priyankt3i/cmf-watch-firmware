"""The Python side against the shared vectors, the text cleaner, the reply splitter and the key file."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from claude_watch import config, crypto, proto
from claude_watch.reply import Reply
from claude_watch.text import MORE, Cleaner, clean, label

VECTORS = json.loads((Path(__file__).resolve().parents[2] / "vectors" / "proto.json").read_text())


class VectorTest(unittest.TestCase):
    def test_hchacha20_and_kid(self):
        for v in VECTORS["hchacha20"]:
            self.assertEqual(crypto.hchacha20(bytes.fromhex(v["key"]), bytes.fromhex(v["input"])).hex(), v["output"])
        self.assertEqual(crypto.kid(bytes.fromhex(VECTORS["key"])).hex(), VECTORS["kid"])

    def test_the_mac_answers_the_vector_hello_with_the_vector_accept(self):
        key, nh = bytes.fromhex(VECTORS["key"]), bytes.fromhex(VECTORS["nh"])
        host = proto.HostSession(key, random=lambda n: nh)
        r = host.receive(bytes.fromhex(VECTORS["hello"]))
        self.assertEqual(r.send, [bytes.fromhex(VECTORS["accept"])])
        self.assertEqual(host.ks.hex(), VECTORS["ks"])
        for f in VECTORS["watch_frames"]:
            r = host.receive(bytes.fromhex(f["frame"]))
            self.assertEqual(r.messages, [bytes.fromhex(f["plain"])])
        for f in VECTORS["mac_frames"]:
            self.assertEqual(host.seal(bytes.fromhex(f["plain"])).hex(), f["frame"])

    def test_text_parts_fit_a_frame_and_cut_at_characters(self):
        text = "\u041f\u0440\u0438\u0432\u0435\u0442 " * 30
        parts = proto.text_parts(9, text)
        self.assertTrue(all(len(p) <= proto.PLAIN_MAX for p in parts))
        self.assertEqual(b"".join(p[5:] for p in parts).decode(), text)
        self.assertEqual([p[4] for p in parts][-1], 1)


class TextTest(unittest.TestCase):
    def test_markdown_and_unsupported_characters(self):
        self.assertEqual(clean("## Title\n**bold** and `code` \u2014 caf\u00e9 \U0001F600!\n\n\n\nEnd"),
                         "Title\nbold and code - cafe !\n\nEnd")

    def test_the_cap_ends_at_a_word_and_says_where_the_rest_is(self):
        c = Cleaner(limit=100)
        c.feed("word " * 100)
        self.assertTrue(c.text.endswith(MORE))
        self.assertLessEqual(len(c.text.encode()), 100)
        self.assertNotIn("wor ", c.text)

    def test_labels(self):
        self.assertEqual(label("Tell me **more** about it", 32), "Tell me more about it")
        self.assertLessEqual(len(label("a very long suggestion that cannot fit at all", 20).encode()), 20)


class ReplyTest(unittest.TestCase):
    def test_streaming_holds_back_the_follow_up_line(self):
        r = Reply()
        raw = "First line.\nSecond line.\n>> One | Two | Three"
        for i in range(1, len(raw) + 1):
            r.update(raw[:i])
            self.assertNotIn(">", r.text)
        self.assertEqual(r.close(), "First line.\nSecond line.")
        self.assertEqual(r.suggestions, ["One", "Two", "Three"])
        self.assertEqual(r.shown(), "First line.\nSecond line.")

    def test_a_line_starting_with_one_angle_bracket_is_text(self):
        r = Reply()
        r.update("> quoted\nok")
        self.assertEqual(r.close(), "quoted\nok".replace("quoted", "> quoted"))

    def test_a_rewrite_starts_over(self):
        r = Reply()
        r.update("Hello world")
        r.update("Goodbye")
        self.assertTrue(r.restarted)
        self.assertEqual(r.close(), "Goodbye")


class KeyTest(unittest.TestCase):
    def test_keygen_is_private_and_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "key"
            k = config.new_key(p)
            self.assertEqual(config.load_key(p), k)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            with self.assertRaises(FileExistsError):
                config.new_key(p)
            self.assertNotEqual(config.new_key(p, force=True), k)

    def test_config_round_trip_and_limits(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            cfg = config.Config.load(p)
            self.assertEqual(cfg.presets, config.PRESETS)
            p.write_text(json.dumps({"presets": [f"p{i}" for i in range(12)], "unknown": 1}))
            self.assertEqual(len(config.Config.load(p).presets), 8)
            p.write_text(json.dumps({"network": "open"}))
            with self.assertRaises(ValueError):
                config.Config.load(p)


if __name__ == "__main__":
    unittest.main()
