"""Tests for the adapter. They need Hermes, and are skipped where it isn't installed."""
import asyncio
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import time
import unittest
from unittest import mock

try:
    from gateway.config import PlatformConfig
    from gateway.platform_registry import PlatformEntry, platform_registry
except ImportError:
    if os.environ.get("HERMES_REQUIRED"):
        raise
    PlatformConfig = None

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAT = "8f392755-6865-4b18-880a-227f9d8b458f"
PERSON = "+12025559876"
LINE = "+12025551234"
OTHER_LINE = "+12025551235"
SECRET = "whsec_c2VjcmV0"  # base64 of "secret"


def load_adapter():
    spec = importlib.util.spec_from_file_location(
        "linq_plugin", os.path.join(_HERE, "__init__.py"), submodule_search_locations=[_HERE]
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    return sys.modules["linq_plugin.adapter"]


def received(parts=None, sender=PERSON, reply_to=None, **chat):
    return {
        "webhook_version": "2026-02-03",
        "event_type": "message.received",
        "data": {
            "id": "89e3566e-1d13-49e5-a8ee-48490d5bfeb7",
            "chat": {"id": CHAT, "is_group": False, "owner_handle": {"handle": LINE}, **chat},
            "direction": "inbound",
            "sender_handle": {"handle": sender},
            "parts": parts or [{"type": "text", "value": "Hello!"}],
            "reply_to": reply_to and {"message_id": reply_to, "part_index": 0},
            "sent_at": "2026-02-05T19:31:13.074Z",
        },
    }


@unittest.skipIf(PlatformConfig is None, "Hermes is not installed")
class AdapterTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_adapter()
        platform_registry.register(
            PlatformEntry(name="linq", label="Linq", adapter_factory=cls.module.LinqAdapter, check_fn=lambda: True)
        )

    def setUp(self):
        # Keep the settings of the computer that runs the tests out of them.
        environ = {k: v for k, v in os.environ.items() if not k.startswith(("LINQ_", "GATEWAY_"))}
        patch = mock.patch.dict(os.environ, environ, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def adapter(self, allowed=True, **extra):
        settings = {"api_token": "token", "webhook_secret": SECRET, "from_phone": LINE, **extra}
        adapter = self.module.LinqAdapter(PlatformConfig(enabled=True, extra=settings))
        adapter._client = mock.AsyncMock()
        adapter._client.send_message.return_value = {"message_id": "m"}
        adapter._client.start_typing.return_value = True
        adapter._client.list_phone_numbers.return_value = [LINE, OTHER_LINE]
        adapter._client.sent_in_thread.return_value = False
        adapter._is_sender_authorized = lambda *_args, **_kwargs: allowed
        adapter.handle_message = mock.AsyncMock()
        return adapter

    async def deliver(self, adapter, payload):
        body = json.dumps(payload).encode()
        timestamp = str(int(time.time()))
        digest = hmac.new(b"secret", f"event.{timestamp}.".encode() + body, hashlib.sha256).digest()
        signature = "v1," + base64.b64encode(digest).decode()
        headers = {"webhook-id": "event", "webhook-timestamp": timestamp, "webhook-signature": signature}
        request = mock.Mock(headers=headers)
        request.read = mock.AsyncMock(return_value=body)
        return (await adapter._handle_webhook(request)).status

    async def test_does_not_start_without_a_webhook_secret(self):
        adapter = self.adapter(webhook_secret="")
        self.assertFalse(await adapter.connect(is_reconnect=False))
        self.assertIn("LINQ_WEBHOOK_SECRET", adapter.fatal_error_message)

    async def test_a_failed_message_is_taken_when_linq_sends_it_again(self):
        adapter = self.adapter()
        adapter.handle_message.side_effect = [RuntimeError("boom"), None]
        self.assertEqual(await self.deliver(adapter, received()), 500)
        self.assertEqual(await self.deliver(adapter, received()), 200)
        self.assertEqual(await self.deliver(adapter, received()), 200)
        self.assertEqual(adapter.handle_message.await_count, 2)

    async def test_a_repeat_is_not_accepted_while_the_first_can_still_fail(self):
        adapter = self.adapter()
        finish = asyncio.Event()

        async def fail(_event):
            await finish.wait()
            raise RuntimeError("boom")

        adapter.handle_message = fail
        first = asyncio.create_task(self.deliver(adapter, received()))
        await asyncio.sleep(0.01)
        self.assertEqual(await self.deliver(adapter, received()), 503)
        finish.set()
        self.assertEqual(await first, 500)
        adapter.handle_message = mock.AsyncMock()
        self.assertEqual(await self.deliver(adapter, received()), 200)
        adapter.handle_message.assert_awaited_once()

    async def test_downloads_images_only_from_allowed_senders(self):
        image = [{"type": "media", "url": "https://cdn.linqapp.com/a.jpg", "mime_type": "image/jpeg"}]
        for allowed in (True, False, None):
            with mock.patch("gateway.platforms.base.cache_image_from_url", mock.AsyncMock(return_value="/a")) as get:
                adapter = self.adapter(allowed=allowed)
                await self.deliver(adapter, received(parts=image))
            self.assertEqual(get.await_count, 1 if allowed else 0)
            self.assertEqual(adapter._client.mark_read.call_count, 1 if allowed else 0)

    async def test_splits_a_long_reply(self):
        adapter = self.adapter()
        words = " ".join(str(n) for n in range(5000))
        self.assertTrue((await adapter.send(CHAT, words)).success)
        sent = [call.kwargs["text"] for call in adapter._client.send_message.await_args_list]
        self.assertGreater(len(sent), 1)
        self.assertLessEqual(max(map(len, sent)), 8000)
        self.assertTrue(set(words.split()) <= set(" ".join(sent).split()))

    async def test_a_failed_send_is_not_sent_again_as_a_new_message(self):
        adapter = self.adapter()
        adapter._client.send_message.side_effect = RuntimeError("Linq API error 400")
        self.assertFalse((await adapter._send_with_retry(CHAT, "hi")).success)
        self.assertEqual(adapter._client.send_message.await_count, 1)

    async def test_hermes_waits_out_a_long_rate_limit(self):
        adapter = self.adapter()
        limited = sys.modules["linq_plugin.linq_api"].LinqApiError(429, "", retry_after=0.01)
        adapter._client.send_message.side_effect = [limited, {"message_id": "m"}]
        self.assertTrue((await adapter._send_with_retry(CHAT, "hi")).success)

    async def test_typing_is_refreshed_once_a_minute(self):
        adapter = self.adapter()
        for _ in range(3):
            await adapter.send_typing(CHAT)
        self.assertEqual(adapter._client.start_typing.await_count, 1)
        await adapter.send(CHAT, "one moment")  # ends the indicator
        await adapter.send_typing(CHAT)
        self.assertEqual(adapter._client.start_typing.await_count, 2)
        await adapter.stop_typing(CHAT)
        await adapter.stop_typing(CHAT)
        self.assertEqual(adapter._client.stop_typing.await_count, 1)

    async def test_typing_is_tried_again_soon_after_a_failure(self):
        adapter = self.adapter()
        adapter._client.start_typing.return_value = False
        with mock.patch.object(self.module.time, "monotonic") as clock:
            for clock.return_value in (100, 102, 111):
                await adapter.send_typing(CHAT)
        self.assertEqual(adapter._client.start_typing.await_count, 2)

    async def answers(self, adapter, text="Agent hi", mention=True, **message):
        """Whether the agent gets a group message; returns the text it gets."""
        part = {"type": "text", "value": text}
        if mention:
            part["mentions"] = [{"handle": LINE, "is_me": True, "range": [0, 5]}]
        message.setdefault("is_group", True)
        self.assertEqual(await self.deliver(adapter, received(parts=[part], **message)), 200)
        call = adapter.handle_message.await_args
        return call.args[0].text if call else None

    async def test_group_answers_a_mention_a_wake_word_or_a_reply(self):
        def group():
            return self.adapter(allowed_users=[PERSON])

        self.assertEqual(await self.answers(group()), "hi")
        self.assertEqual(await self.answers(group(), "Hermes, hi", mention=False), "hi")
        self.assertIsNone(await self.answers(group(), "hi", mention=False))
        self.assertIsNone(await self.answers(group(), "hi", mention=False, reply_to="theirs"))
        adapter = group()
        adapter._client.sent_in_thread.return_value = True
        self.assertEqual(await self.answers(adapter, "hi", mention=False, reply_to="mine"), "hi")
        self.assertEqual(await self.answers(self.adapter(allowed_users=[PERSON], require_mention=False), "hi", False), "hi")

    async def test_group_needs_a_sender_the_allowlist_names(self):
        # Hermes authorizes the sender in all of these, as with a pairing or an allow-all setting.
        self.assertIsNone(await self.answers(self.adapter()))
        self.assertIsNone(await self.answers(self.adapter(allowed_users=["*"])))
        self.assertIsNone(await self.answers(self.adapter(allowed_users=["+12025550000"])))
        self.assertEqual(await self.answers(self.adapter(group_allow_from=PERSON)), "hi")
        both = {"group_allow_from": ["+12025550000"], "allowed_users": [PERSON]}
        self.assertIsNone(await self.answers(self.adapter(**both)))
        with mock.patch.dict(os.environ, {"LINQ_ALLOWED_USERS": "+12025550000"}):
            self.assertIsNone(await self.answers(self.adapter(allowed_users=[PERSON])))
        self.assertIsNone(await self.answers(self.adapter(allowed=False, allowed_users=[PERSON])))
        self.assertIsNotNone(await self.answers(self.adapter(), is_group=False))

    async def test_group_ignores_the_accounts_own_numbers(self):
        adapter = self.adapter(allowed_users=[OTHER_LINE])
        self.assertIsNone(await self.answers(adapter, sender=OTHER_LINE))

    async def test_ignores_a_chat_of_unknown_type(self):
        for is_group in (None, "true"):
            self.assertIsNone(await self.answers(self.adapter(allowed_users=[PERSON]), is_group=is_group))

    async def test_a_failed_group_lookup_is_retried_by_linq(self):
        adapter = self.adapter(allowed_users=[PERSON])
        adapter._client.sent_in_thread.side_effect = [RuntimeError("Linq API error 500"), True]
        payload = received(is_group=True, reply_to="mine")
        self.assertEqual(await self.deliver(adapter, payload), 500)
        self.assertEqual(await self.deliver(adapter, payload), 200)
        self.assertEqual(adapter.handle_message.await_count, 1)


if __name__ == "__main__":
    unittest.main()
