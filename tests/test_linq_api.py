"""Unit tests for the reaction request body built by ``linq_api``.

``linq_api`` imports httpx lazily, so these run with the standard library
alone.  Run with:  python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import linq_api  # noqa: E402
from linq_api import REACTION_TYPES, _reaction_body  # noqa: E402

ATTACHMENT_ID = "550e8400-e29b-41d4-a716-446655440000"
URL = "https://cdn.linqapp.com/attachments/example/sticker.png"


class ReactionTypesTest(unittest.TestCase):
    def test_all_api_types_listed(self):
        self.assertEqual(
            set(REACTION_TYPES),
            {"love", "like", "dislike", "laugh", "emphasize", "question", "custom", "sticker"},
        )


class ReactionBodyTest(unittest.TestCase):
    def test_standard_tapback(self):
        self.assertEqual(_reaction_body("love"), {"operation": "add", "type": "love"})
        self.assertEqual(
            _reaction_body("like", operation="remove"),
            {"operation": "remove", "type": "like"},
        )

    def test_unknown_type(self):
        with self.assertRaises(ValueError):
            _reaction_body("wow")

    def test_custom_emoji(self):
        self.assertEqual(
            _reaction_body("custom", custom_emoji="😍"),
            {"operation": "add", "type": "custom", "custom_emoji": "😍"},
        )

    def test_custom_image(self):
        self.assertEqual(
            _reaction_body("custom", attachment_id=ATTACHMENT_ID),
            {"operation": "add", "type": "custom", "attachment_id": ATTACHMENT_ID},
        )
        self.assertEqual(
            _reaction_body("custom", url=URL),
            {"operation": "add", "type": "custom", "url": URL},
        )

    def test_custom_add_needs_exactly_one(self):
        with self.assertRaises(ValueError):
            _reaction_body("custom")
        with self.assertRaises(ValueError):
            _reaction_body("custom", custom_emoji="😍", url=URL)

    def test_custom_remove_needs_nothing(self):
        self.assertEqual(
            _reaction_body("custom", operation="remove"),
            {"operation": "remove", "type": "custom"},
        )

    def test_sticker(self):
        self.assertEqual(
            _reaction_body("sticker", emoji="🎉", placement={"x": 0.9, "y": -0.3}),
            {"operation": "add", "type": "sticker", "emoji": "🎉", "placement": {"x": 0.9, "y": -0.3}},
        )
        self.assertEqual(
            _reaction_body("sticker", url=URL),
            {"operation": "add", "type": "sticker", "url": URL},
        )

    def test_sticker_needs_exactly_one(self):
        with self.assertRaises(ValueError):
            _reaction_body("sticker")
        with self.assertRaises(ValueError):
            _reaction_body("sticker", emoji="🎉", attachment_id=ATTACHMENT_ID)

    def test_sticker_cannot_be_removed(self):
        with self.assertRaises(ValueError):
            _reaction_body("sticker", operation="remove", emoji="🎉")

    def test_fields_rejected_on_wrong_type(self):
        with self.assertRaises(ValueError):
            _reaction_body("love", custom_emoji="😍")
        with self.assertRaises(ValueError):
            _reaction_body("custom", emoji="🎉")
        with self.assertRaises(ValueError):
            _reaction_body("sticker", custom_emoji="😍")
        with self.assertRaises(ValueError):
            _reaction_body("custom", custom_emoji="😍", placement={"x": 0})
        with self.assertRaises(ValueError):
            _reaction_body("love", url=URL)


class SendReactionTest(unittest.IsolatedAsyncioTestCase):
    async def test_posts_body(self):
        calls = []

        async def fake_fire_and_forget(method, path, *, json_body=None):
            calls.append((method, path, json_body))
            return True

        # Skip __init__ so the test doesn't need httpx installed.
        client = object.__new__(linq_api.LinqClient)
        client._fire_and_forget = fake_fire_and_forget
        ok = await client.send_reaction("msg-1", "sticker", emoji="🎉")
        self.assertTrue(ok)
        self.assertEqual(
            calls,
            [("POST", "/messages/msg-1/reactions", {"operation": "add", "type": "sticker", "emoji": "🎉"})],
        )


if __name__ == "__main__":
    unittest.main()
