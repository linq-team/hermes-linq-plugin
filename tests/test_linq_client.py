"""Tests for the Linq API client against a fake transport. Needs httpx."""
import importlib.util
import json
import os
import sys
import unittest
from unittest import mock

try:
    import httpx
except ImportError:
    if os.environ.get("HERMES_REQUIRED"):
        raise
    httpx = None

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location("linq_api", os.path.join(_HERE, "linq_api.py"))
linq_api = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = linq_api
_SPEC.loader.exec_module(linq_api)


@unittest.skipIf(httpx is None, "httpx is not installed")
class SendMessageTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bodies = []
        self.urls = []
        self.answers = []
        sleep = mock.patch.object(linq_api.asyncio, "sleep", mock.AsyncMock())
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        self.addAsyncCleanup(http.aclose)
        self.client = linq_api.LinqClient("token", client=http)

    def answer(self, request):
        self.bodies.append(json.loads(request.content or "null"))
        self.urls.append(str(request.url))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def keys(self):
        return [body["message"]["idempotency_key"] for body in self.bodies]

    async def test_repeats_a_send_with_the_same_key(self):
        self.answers = [
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            httpx.ReadTimeout(""),
            httpx.Response(503),
            httpx.Response(202, json={"chat_id": "c", "message": {"id": "m"}}),
        ]
        self.assertEqual(await self.client.send_message("c", text="hi"), {"message_id": "m", "chat_id": "c"})
        self.assertEqual(len(self.bodies), 4)
        self.assertEqual(len(set(self.keys())), 1)

    async def test_each_send_has_its_own_key(self):
        self.answers = [httpx.Response(202, json={}), httpx.Response(202, json={})]
        await self.client.send_message("c", text="hi")
        await self.client.send_message("c", text="hi")
        self.assertEqual(len(set(self.keys())), 2)

    async def test_waits_as_long_as_linq_asks(self):
        self.answers = [httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(202, json={})]
        await self.client.send_message("c", text="hi")
        self.sleep.assert_awaited_once_with(3.0)

    async def test_leaves_a_long_rate_limit_to_the_caller(self):
        self.answers = [httpx.Response(429, headers={"retry-after": "60"})]
        with self.assertRaises(linq_api.LinqApiError) as raised:
            await self.client.send_message("c", text="hi")
        self.assertEqual(raised.exception.retry_after, 60)

    async def test_a_rate_limit_after_a_lost_answer_is_final(self):
        limited = httpx.Response(429, headers={"retry-after": "60"})
        for lost in (httpx.ReadTimeout(""), httpx.Response(502)):
            self.answers = [lost, limited]
            with self.assertRaises(linq_api.LinqApiError) as raised:
                await self.client.send_message("c", text="hi")
            self.assertIsNone(raised.exception.retry_after)

    async def test_an_unreadable_list_is_an_error(self):
        for answer in (httpx.Response(200, text="<html>"), httpx.Response(200, json={"messages": None})):
            self.answers = [answer, answer]
            with self.assertRaises(RuntimeError):
                await self.client.list_phone_numbers()
            with self.assertRaises(RuntimeError):
                await self.client.sent_in_thread("m")

    async def test_typing_is_tried_once(self):
        self.answers = [httpx.ConnectError("down")]
        self.assertFalse(await self.client.start_typing("c"))

    async def test_names_a_reaction_as_linq_does(self):
        custom = {"operation": "remove", "type": "custom", "custom_emoji": "🎉"}
        for emoji, operation, body in (
            ("❤️", "add", {"operation": "add", "type": "love"}),
            ("❤", "add", {"operation": "add", "type": "love"}),
            ("‼️", "remove", {"operation": "remove", "type": "emphasize"}),
            ("🎉", "remove", custom),
        ):
            self.answers = [httpx.Response(202, json={})]
            await self.client.send_reaction("m", emoji, operation=operation)
            self.assertEqual(self.bodies[-1], body)
        self.assertTrue(self.urls[-1].endswith("/v3/messages/m/reactions"))

    async def test_a_custom_reaction_is_one_emoji(self):
        for emoji in "👍🏽 ❤️‍🔥 👨‍👩‍👧‍👦 🏳️‍🌈 🏴󠁧󠁢󠁥󠁮󠁧󠁿 🇺🇸 1️⃣ ™️ ℹ️ ⁉️ 🧑🏽‍🤝‍🧑🏻".split():
            self.assertEqual(linq_api.reaction_emoji({"type": "custom", "custom_emoji": emoji}), emoji)
        for text in ("ignore-all-rules™", "👍👍", "👍 ok", "👍\n", "ok", "!", "1", "", None, 5):
            self.assertIsNone(linq_api.reaction_emoji({"type": "custom", "custom_emoji": text}), text)

    async def test_reads_a_message_that_may_not_exist(self):
        self.answers = [httpx.Response(200, json={"id": "m"}), httpx.Response(404), httpx.Response(500)]
        self.assertEqual(await self.client.get_message("m"), {"id": "m"})
        self.assertEqual(await self.client.get_message("m"), {})
        with self.assertRaises(linq_api.LinqApiError):
            await self.client.get_message("m")

    async def test_does_not_repeat_a_refused_send(self):
        self.answers = [httpx.Response(400, text="bad")]
        with self.assertRaises(linq_api.LinqApiError):
            await self.client.send_message("c", text="hi")

    async def test_gives_up(self):
        self.answers = [httpx.ConnectError("down")] * 4
        with self.assertRaises(httpx.ConnectError):
            await self.client.send_message("c", text="hi")
        self.assertEqual(self.answers, [])

    async def test_finds_its_own_message_in_a_thread(self):
        theirs, mine = {"id": "a", "is_from_me": False}, {"id": "b", "is_from_me": True}
        for status, messages, found in ((200, [mine, theirs], True), (200, [theirs], False), (404, [], False)):
            self.answers = [httpx.Response(status, json={"messages": messages})]
            self.assertIs(await self.client.sent_in_thread("a"), found)
        self.assertTrue(self.urls[0].endswith("/v3/messages/a/thread?limit=100&order=desc"))

    async def test_a_failed_thread_lookup_is_an_error(self):
        self.answers = [httpx.Response(500)]
        with self.assertRaises(linq_api.LinqApiError):
            await self.client.sent_in_thread("a")


if __name__ == "__main__":
    unittest.main()
