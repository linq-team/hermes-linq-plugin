"""Unit tests for the gateway-free signing/parsing helpers.

These use only the standard library so they run anywhere — no Hermes runtime,
httpx, or aiohttp required.  Run with:  python -m unittest discover -s tests
"""
import hashlib
import hmac
import json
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

    def test_mention_patterns_with_a_comma(self):
        def matches(raw, text):
            return signing.message_matches_mention(text, signing.compile_mention_patterns(raw))

        for raw in ("hermes[:,]?", r"(?<![\w@])@?hermes\b[,:\-]?"):
            self.assertTrue(matches(raw, "Hermes, hi"), raw)
            self.assertFalse(matches(raw, "lunch at noon?"), raw)
        self.assertTrue(matches("hermes, jarvis", "jarvis hi"))
        self.assertFalse(matches(["x?", "("], "lunch"))
        for raw in ("hermes,jarvis[:,]?", "(,hermes,jarvis", "hermes, jarvis{1,2}", "(hermes|a,b),jarvis", r"a\,b,hermes,jarvis"):
            self.assertTrue(matches(raw, "Hermes hi"), raw)
            self.assertTrue(matches(raw, "Jarvis hi"), raw)
            self.assertFalse(matches(raw, "lunch"), raw)

    def test_only_the_separator_after_a_name_is_dropped(self):
        pats = signing.compile_mention_patterns(None)
        for after, rest in {
            " hi": "hi", ", hi": "hi", ": hi": "hi", " - hi": "hi", ",hi": "hi", " -5 plus 3": "-5 plus 3",
            ", -5 plus 3": "-5 plus 3", " :) hi": ":) hi",
        }.items():
            self.assertEqual(signing.clean_mention_text("hermes" + after, pats), rest)
            mention = {"is_me": True, "range": [0, 6]}
            part = {"type": "text", "value": "hermes" + after, "mentions": [mention]}
            self.assertEqual(signing.extract_text(signing.strip_own_mention([part])), rest)

    def test_a_command_in_the_part_after_the_mention(self):
        mention = {"type": "text", "value": "Agent", "mentions": [{"is_me": True, "range": [0, 5]}]}
        command = {"type": "text", "value": "/status"}
        self.assertEqual(signing.strip_own_mention([mention, command]), [command])
        self.assertEqual(signing.strip_own_mention([mention]), [mention])

    def test_allowlist_shapes(self):
        people = {"+12025550001", "+12025550002"}
        for raw in (sorted(people), json.dumps(sorted(people)), " , ".join(people) + ","):
            self.assertEqual(signing.parse_allowlist(raw), people)
        self.assertEqual(signing.parse_allowlist(12025550001), {"12025550001"})
        self.assertEqual(signing.parse_allowlist(None), set())
        self.assertEqual(signing.parse_allowlist(""), set())

    def test_own_mention(self):
        def part(value, start, end, is_me=True):
            mention = {"handle": "+12025551234", "is_me": is_me, "range": [start, end]}
            return {"type": "text", "value": value, "mentions": [mention]}

        def text(parts):
            return signing.extract_text(signing.strip_own_mention(parts))

        self.assertTrue(signing.mentions_me([part("Agent hi", 0, 5)]))
        self.assertFalse(signing.mentions_me([part("Sam hi", 0, 3, is_me=False)]))
        self.assertFalse(signing.mentions_me([{"type": "text", "value": "Agent hi"}]))
        self.assertEqual(text([part("Agent /status", 0, 5)]), "/status")
        self.assertEqual(text([part("\U0001f916Bot, hi", 0, 5)]), "hi")  # the emoji counts as two
        self.assertEqual(text([part("ask Agent", 4, 9)]), "ask Agent")
        self.assertEqual(text([part("Sam hi", 0, 3, is_me=False)]), "Sam hi")
        self.assertEqual(text([part("Agent", 0, 5)]), "Agent")

    def test_coerce_helpers(self):
        self.assertEqual(signing.coerce_port("8790", 1), 8790)
        self.assertEqual(signing.coerce_port(None, 8790), 8790)
        self.assertEqual(signing.coerce_port("nope", 8790), 8790)
        self.assertTrue(signing.coerce_bool("yes"))
        self.assertTrue(signing.coerce_bool(True))
        self.assertFalse(signing.coerce_bool("off"))
        self.assertTrue(signing.coerce_bool(None, default=True))
        self.assertTrue(signing.coerce_bool("", default=True))
        self.assertFalse(signing.coerce_bool("false", default=True))


# ``message.received`` examples from Linq's v3 webhook reference.
RECEIVED_2025_01_01 = {
    "api_version": "v3",
    "webhook_version": "2025-01-01",
    "event_type": "message.received",
    "event_id": "2915e81c-5068-4796-ace2-21d2c94ad298",
    "created_at": "2026-02-05T19:31:13.736444093Z",
    "data": {
        "chat_id": "8f392755-6865-4b18-880a-227f9d8b458f",
        "from": "+12025559876",
        "from_handle": {
            "handle": "+12025559876",
            "id": "e604375a-5913-483a-8278-c631e8f0ffda",
            "is_me": False,
            "service": "iMessage",
            "status": "active",
        },
        "idempotency_key": None,
        "is_from_me": False,
        "is_group": False,
        "message": {
            "created_at": "2026-02-05T19:31:12.892Z",
            "delivered_at": None,
            "id": "89e3566e-1d13-49e5-a8ee-48490d5bfeb7",
            "is_delivered": False,
            "is_read": False,
            "parts": [{"type": "text", "value": "Hello!"}],
            "read_at": None,
            "sent_at": "2026-02-05T19:31:13.074Z",
            "updated_at": "2026-02-05T19:31:13.712Z",
        },
        "preferred_service": None,
        "received_at": "2026-02-05T19:31:13.074Z",
        "recipient_handle": {
            "handle": "+12025551234",
            "id": "6d6c617f-187a-4dcd-a0d5-988347a8c092",
            "is_me": True,
            "service": "iMessage",
            "status": "active",
        },
        "recipient_phone": None,
        "service": "iMessage",
    },
}

RECEIVED_2026_02_03 = {
    "api_version": "v3",
    "webhook_version": "2026-02-03",
    "event_type": "message.received",
    "event_id": "2915e81c-5068-4796-ace2-21d2c94ad298",
    "created_at": "2026-02-05T19:31:13.736444093Z",
    "data": {
        "chat": {
            "id": "8f392755-6865-4b18-880a-227f9d8b458f",
            "is_group": False,
            "owner_handle": {
                "handle": "+12025551234",
                "id": "6d6c617f-187a-4dcd-a0d5-988347a8c092",
                "is_me": True,
                "line_type": "iMessage",
                "service": "iMessage",
                "status": "active",
            },
        },
        "id": "89e3566e-1d13-49e5-a8ee-48490d5bfeb7",
        "direction": "inbound",
        "sender_handle": {
            "handle": "+12025559876",
            "id": "e604375a-5913-483a-8278-c631e8f0ffda",
            "is_me": False,
            "service": "iMessage",
            "status": "active",
        },
        "parts": [{"type": "text", "value": "Hello!"}],
        "effect": None,
        "subject": None,
        "reply_to": None,
        "sent_at": "2026-02-05T19:31:13.074Z",
        "delivered_at": None,
        "read_at": None,
        "service": "iMessage",
    },
}


class NormalizeInboundTest(unittest.TestCase):
    def test_2025_01_01_unchanged(self):
        self.assertIs(
            signing.normalize_inbound(RECEIVED_2025_01_01),
            RECEIVED_2025_01_01["data"],
        )

    def test_missing_version_treated_as_2025_01_01(self):
        payload = {k: v for k, v in RECEIVED_2025_01_01.items() if k != "webhook_version"}
        self.assertIs(signing.normalize_inbound(payload), payload["data"])

    def test_2026_02_03_mapped(self):
        self.assertEqual(
            signing.normalize_inbound(RECEIVED_2026_02_03),
            {
                "chat_id": "8f392755-6865-4b18-880a-227f9d8b458f",
                "is_group": False,
                "from": "+12025559876",
                "is_from_me": False,
                "recipient_phone": "+12025551234",
                "received_at": "2026-02-05T19:31:13.074Z",
                "service": "iMessage",
                "message": {
                    "id": "89e3566e-1d13-49e5-a8ee-48490d5bfeb7",
                    "parts": [{"type": "text", "value": "Hello!"}],
                },
            },
        )

    def test_both_versions_agree(self):
        """Every field the adapter reads comes out the same for both versions."""
        old = signing.normalize_inbound(RECEIVED_2025_01_01)
        new = signing.normalize_inbound(RECEIVED_2026_02_03)
        self.assertEqual(new["message"]["id"], old["message"]["id"])  # dedup key
        self.assertEqual(new["message"]["parts"], old["message"]["parts"])
        self.assertEqual(signing.extract_text(new["message"]["parts"]), "Hello!")
        for key in ("chat_id", "is_group", "from", "is_from_me", "received_at", "service"):
            self.assertEqual(new[key], old[key], key)

    def test_2026_02_03_reply_and_outbound(self):
        data = dict(
            RECEIVED_2026_02_03["data"],
            direction="outbound",
            reply_to={"message_id": "11111111-1111-1111-1111-111111111111", "part_index": 0},
        )
        chat = dict(data["chat"], is_group=True)
        data["chat"] = chat
        normalized = signing.normalize_inbound(dict(RECEIVED_2026_02_03, data=data))
        self.assertTrue(normalized["is_from_me"])
        self.assertTrue(normalized["is_group"])
        self.assertEqual(
            normalized["message"]["reply_to"]["message_id"],
            "11111111-1111-1111-1111-111111111111",
        )

    def test_2026_02_03_media_parts(self):
        part = {
            "type": "media",
            "id": "f13dda7d-ecac-49eb-b3fe-16fe286abf19",
            "filename": "photo.gif",
            "mime_type": "image/gif",
            "size_bytes": 2776819,
            "url": "https://cdn.linqapp.com/attachments/f13dda7d/photo.gif?signature=...",
        }
        data = dict(RECEIVED_2026_02_03["data"], parts=[part])
        normalized = signing.normalize_inbound(dict(RECEIVED_2026_02_03, data=data))
        self.assertEqual(
            signing.extract_media(normalized["message"]["parts"]),
            [{"url": part["url"], "mime_type": "image/gif", "filename": "photo.gif"}],
        )

    def test_missing_data(self):
        self.assertEqual(signing.normalize_inbound({"webhook_version": "2026-02-03"})["message"]["id"], None)
        self.assertEqual(signing.normalize_inbound({}), {})


if __name__ == "__main__":
    unittest.main()
