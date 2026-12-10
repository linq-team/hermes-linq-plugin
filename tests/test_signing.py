"""Unit tests for the gateway-free signing/parsing helpers.

These use only the standard library so they run anywhere — no Hermes runtime,
httpx, or aiohttp required.  Run with:  python -m unittest discover -s tests
"""
import hashlib
import hmac
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import signing  # noqa: E402


def _sign(secret: str, ts: int, body: bytes) -> str:
    msg = f"{ts}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class VerifySignatureTest(unittest.TestCase):
    def setUp(self):
        self.secret = "s3cr3t"
        self.body = b'{"event_type":"message.received"}'
        self.now = 1_700_000_000

    def test_valid_signature(self):
        ts = self.now
        sig = _sign(self.secret, ts, self.body)
        self.assertTrue(
            signing.verify_signature(
                body=self.body, timestamp_header=str(ts), signature_header=sig,
                signing_secret=self.secret, now=self.now,
            )
        )

    def test_sha256_prefix_accepted(self):
        ts = self.now
        sig = "sha256=" + _sign(self.secret, ts, self.body)
        self.assertTrue(
            signing.verify_signature(
                body=self.body, timestamp_header=str(ts), signature_header=sig,
                signing_secret=self.secret, now=self.now,
            )
        )

    def test_wrong_secret_rejected(self):
        ts = self.now
        sig = _sign("other", ts, self.body)
        self.assertFalse(
            signing.verify_signature(
                body=self.body, timestamp_header=str(ts), signature_header=sig,
                signing_secret=self.secret, now=self.now,
            )
        )

    def test_tampered_body_rejected(self):
        ts = self.now
        sig = _sign(self.secret, ts, self.body)
        self.assertFalse(
            signing.verify_signature(
                body=b"tampered", timestamp_header=str(ts), signature_header=sig,
                signing_secret=self.secret, now=self.now,
            )
        )

    def test_stale_timestamp_rejected(self):
        ts = self.now - 10_000
        sig = _sign(self.secret, ts, self.body)
        self.assertFalse(
            signing.verify_signature(
                body=self.body, timestamp_header=str(ts), signature_header=sig,
                signing_secret=self.secret, now=self.now,
            )
        )

    def test_missing_fields_rejected(self):
        self.assertFalse(
            signing.verify_signature(
                body=self.body, timestamp_header="", signature_header="x",
                signing_secret=self.secret, now=self.now,
            )
        )
        self.assertFalse(
            signing.verify_signature(
                body=self.body, timestamp_header=str(self.now), signature_header="x",
                signing_secret="", now=self.now,
            )
        )

    def test_non_numeric_timestamp_rejected(self):
        self.assertFalse(
            signing.verify_signature(
                body=self.body, timestamp_header="not-a-number",
                signature_header="x", signing_secret=self.secret, now=self.now,
            )
        )

    def test_default_now_uses_wall_clock(self):
        ts = int(time.time())
        sig = _sign(self.secret, ts, self.body)
        self.assertTrue(
            signing.verify_signature(
                body=self.body, timestamp_header=str(ts), signature_header=sig,
                signing_secret=self.secret,
            )
        )


class MentionGatingTest(unittest.TestCase):
    def test_defaults_match_hermes_wake_words(self):
        pats = signing.compile_mention_patterns(None)
        self.assertTrue(signing.message_matches_mention("hey hermes, what's up", pats))
        self.assertTrue(signing.message_matches_mention("@hermes agent ping", pats))
        self.assertFalse(signing.message_matches_mention("just chatting", pats))

    def test_clean_strips_leading_wake_word_only(self):
        pats = signing.compile_mention_patterns(None)
        self.assertEqual(signing.clean_mention_text("hermes do the thing", pats), "do the thing")
        # A later occurrence is left intact.
        self.assertEqual(
            signing.clean_mention_text("tell hermes hello", pats), "tell hermes hello"
        )

    def test_custom_patterns_from_json_string(self):
        pats = signing.compile_mention_patterns('["@?amos\\\\b"]')
        self.assertTrue(signing.message_matches_mention("amos ping", pats))
        self.assertFalse(signing.message_matches_mention("hermes ping", pats))

    def test_custom_patterns_from_csv_string(self):
        pats = signing.compile_mention_patterns("bot, assistant")
        self.assertTrue(signing.message_matches_mention("assistant help", pats))

    def test_invalid_regex_skipped(self):
        pats = signing.compile_mention_patterns(["(", "valid"])
        # The bad pattern is skipped; the good one still compiles.
        self.assertEqual(len(pats), 1)


class ParsingTest(unittest.TestCase):
    def test_extract_text_joins_text_parts(self):
        parts = [
            {"type": "text", "value": "hello"},
            {"type": "media", "url": "https://x/y.jpg"},
            {"type": "text", "value": "world"},
        ]
        self.assertEqual(signing.extract_text(parts), "hello\nworld")

    def test_extract_media_returns_urls_and_mime(self):
        parts = [
            {"type": "media", "url": "https://x/y.jpg", "mime_type": "image/jpeg"},
            {"type": "media", "filename": "no-url.pdf"},  # dropped: no url
            {"type": "text", "value": "hi"},
        ]
        media = signing.extract_media(parts)
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["url"], "https://x/y.jpg")
        self.assertEqual(media[0]["mime_type"], "image/jpeg")

    def test_is_group_chat_heuristics(self):
        self.assertTrue(signing.is_group_chat({"is_group": True}))
        self.assertTrue(signing.is_group_chat({"group_id": "g1"}))
        self.assertTrue(signing.is_group_chat({"participants": ["a", "b", "c"]}))
        self.assertTrue(signing.is_group_chat({"chat_type": "group"}))
        self.assertFalse(signing.is_group_chat({"from": "+15551112222"}))
        self.assertFalse(signing.is_group_chat({"participants": ["a", "b"]}))

    def test_coerce_helpers(self):
        self.assertEqual(signing.coerce_port("8790", 1), 8790)
        self.assertEqual(signing.coerce_port(None, 8790), 8790)
        self.assertEqual(signing.coerce_port("nope", 8790), 8790)
        self.assertTrue(signing.coerce_bool("yes"))
        self.assertTrue(signing.coerce_bool(True))
        self.assertFalse(signing.coerce_bool("off"))
        self.assertTrue(signing.coerce_bool(None, default=True))


# Trimmed from the v3 webhook payload examples.
REACTION_DATA = {
    "chat_id": "550e8400-e29b-41d4-a716-446655440000",
    "message_id": "550e8400-e29b-41d4-a716-446655440001",
    "part_index": 0,
    "reaction_id": "9f8b1c2d-3e4f-5061-7283-94a5b6c7d8e9",
    "reaction_type": "love",
    "custom_emoji": None,
    "is_from_me": False,
    "from": "+14155559876",
    "service": "iMessage",
    "sticker": None,
}


class ParseReactionEventTest(unittest.TestCase):
    def test_reaction_added(self):
        self.assertEqual(
            signing.parse_reaction_event("reaction.added", REACTION_DATA),
            {
                "operation": "add",
                "type": "love",
                "custom_emoji": None,
                "message_id": "550e8400-e29b-41d4-a716-446655440001",
                "from": "+14155559876",
                "is_from_me": False,
            },
        )

    def test_reaction_removed_custom(self):
        data = dict(REACTION_DATA, reaction_type="custom", custom_emoji="😍", is_from_me=True)
        parsed = signing.parse_reaction_event("reaction.removed", data)
        self.assertEqual(parsed["operation"], "remove")
        self.assertEqual(parsed["type"], "custom")
        self.assertEqual(parsed["custom_emoji"], "😍")
        self.assertTrue(parsed["is_from_me"])

    def test_other_events_ignored(self):
        for event_type in ("reaction.received", "message.received", "message.delivered", None):
            self.assertIsNone(signing.parse_reaction_event(event_type, REACTION_DATA))


class ParseDeliveryEventTest(unittest.TestCase):
    def test_delivered_2026_02_03_flat_id(self):
        data = {"chat": {"id": "c1"}, "id": "m1", "direction": "outbound"}
        self.assertEqual(
            signing.parse_delivery_event("message.delivered", data),
            {"status": "delivered", "message_id": "m1", "reason": None},
        )

    def test_read_2025_01_01_message_id(self):
        data = {"chat_id": "c1", "message": {"id": "m1"}, "message_id": "m1"}
        self.assertEqual(
            signing.parse_delivery_event("message.read", data),
            {"status": "read", "message_id": "m1", "reason": None},
        )

    def test_failed(self):
        data = {"chat_id": "c1", "message_id": "m1", "code": 4002, "reason": "Phone not available"}
        self.assertEqual(
            signing.parse_delivery_event("message.failed", data),
            {"status": "failed", "message_id": "m1", "reason": "Phone not available"},
        )

    def test_other_events_ignored(self):
        for event_type in ("message.delivery_status", "message.sent", "reaction.added", None):
            self.assertIsNone(signing.parse_delivery_event(event_type, {"message_id": "m1"}))


if __name__ == "__main__":
    unittest.main()
