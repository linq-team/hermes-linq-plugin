"""
Linq iMessage platform adapter for Hermes Agent.

Linq (https://linqapp.com) delivers real iMessage "blue bubbles" over a hosted
partner API — no Mac and no BlueBubbles server required.  This adapter plugs
Linq into the Hermes gateway as a first-class messaging platform, alongside
the bundled BlueBubbles and Photon iMessage channels.

Inbound:
    Linq Blue v3 POSTs signed JSON webhooks to a URL you register in the Linq
    dashboard.  The adapter runs an aiohttp server on ``LINQ_WEBHOOK_PORT``,
    verifies the ``webhook-signature`` header, rejects deliveries with a
    timestamp drift > 5 minutes, dedupes on ``message.id``, and dispatches a
    normalized ``MessageEvent`` to the gateway runner via
    ``BasePlatformAdapter.handle_message``.

Outbound:
    Linq exposes a public REST API, so — unlike Photon — there is no Node
    sidecar.  Every ``send`` / ``send_image`` / ``send_typing`` call is a
    direct ``httpx`` request to ``https://api.linqapp.com/api/partner/v3``.

The README lists the settings and which of the environment, ``config.yaml``
(``platforms.linq.extra``) and ``~/.hermes/auth.json`` wins.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import weakref
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Optional

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:  # pragma: no cover - httpx ships with Hermes
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except ImportError:  # pragma: no cover - optional in Hermes core (hermes-agent[messaging])
    AIOHTTP_AVAILABLE = False
    web = None  # type: ignore[assignment]

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from gateway.platforms._shared import platform_gate_env
from gateway.platforms.helpers import MessageDeduplicator, authorization_ready

from . import auth as linq_auth
from . import signing
from .linq_api import DEFAULT_API_BASE, LinqClient, is_emoji, reaction_emoji

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants

_DEFAULT_WEBHOOK_PORT = 8790
_DEFAULT_WEBHOOK_PATH = "/linq/webhook"
_DEFAULT_WEBHOOK_BIND = "0.0.0.0"

# iMessage practical message size is ~16 KB; keep a conservative cap that
# matches the BlueBubbles and Photon iMessage channels.
_MAX_MESSAGE_LENGTH = 8000

# Dedup parameters — Linq retries deliveries, so we WILL see a message.id more
# than once.
_DEDUP_MAX_SIZE = 4000
_DEDUP_WINDOW_SECONDS = 48 * 3600

# Inbound media MIME prefixes we download to a local path for vision tooling.
_IMAGE_PREFIXES = ("image/",)

# Linq shows a typing indicator for about 85 seconds.  Hermes asks for one every
# two seconds, so most of those calls are skipped.
_TYPING_REFRESH_SECONDS = 60
_TYPING_RETRY_SECONDS = 10

# Linq waits 10 seconds for a webhook's answer, so a lookup must take less.
_GROUP_LOOKUP_SECONDS = 8

# The agent waits for its reaction, so a lost connection must not hold it up for long.
_REACTION_SECONDS = 30

# How long a person's reaction waits for the agent to finish its work.
_REACTION_WAIT_SECONDS = 600

# How many sessions to remember the newest message of.
_LATEST_MAX_SIZE = 1000

# How long to trust the list of the account's own numbers.
_OWN_NUMBERS_SECONDS = 3600


# ---------------------------------------------------------------------------
# Module-level helpers (also used by check_fn / validate_config / standalone)

def check_requirements() -> bool:
    """Return True when the adapter's Python deps are importable."""
    return HTTPX_AVAILABLE and AIOHTTP_AVAILABLE


def validate_config(cfg: PlatformConfig) -> bool:
    extra = cfg.extra or {}
    token = (
        os.getenv(linq_auth.ENV_TOKEN)
        or extra.get("api_token")
        or linq_auth.load_token()
    )
    return bool(token)


def is_connected(cfg: PlatformConfig) -> bool:
    return validate_config(cfg)


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env so env-only setups appear in status."""
    token = linq_auth.load_token()
    if not token:
        return None
    seeded: Dict[str, Any] = {
        "api_token": token,
        "webhook_port": signing.coerce_port(os.getenv("LINQ_WEBHOOK_PORT"), _DEFAULT_WEBHOOK_PORT),
        "webhook_path": os.getenv("LINQ_WEBHOOK_PATH") or _DEFAULT_WEBHOOK_PATH,
    }
    phone = linq_auth.load_from_phone()
    if phone:
        seeded["from_phone"] = phone
    return seeded


# ---------------------------------------------------------------------------
# Adapter

class LinqAdapter(BasePlatformAdapter):
    """Inbound: signed webhook on aiohttp. Outbound: direct Linq REST API."""

    MAX_MESSAGE_LENGTH = _MAX_MESSAGE_LENGTH
    SUPPORTS_MESSAGE_EDITING = False
    splits_long_messages = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("linq"))
        extra = config.extra or {}

        # Credentials (env wins, then config.extra, then auth.json).
        self._token: str = (
            os.getenv(linq_auth.ENV_TOKEN)
            or extra.get("api_token")
            or linq_auth.load_token()
            or ""
        )
        self._api_base: str = (
            os.getenv("LINQ_API_BASE")
            or extra.get("api_base")
            or DEFAULT_API_BASE
        )
        # Optional: only handle inbound addressed to this Linq number (lets a
        # multi-number account run one adapter per number).
        self._from_phone: Optional[str] = (
            os.getenv(linq_auth.ENV_FROM_PHONE)
            or extra.get("from_phone")
            or linq_auth.load_from_phone()
            or None
        )

        # Webhook receiver.
        self._webhook_port = signing.coerce_port(
            extra.get("webhook_port") or os.getenv("LINQ_WEBHOOK_PORT"),
            _DEFAULT_WEBHOOK_PORT,
        )
        self._webhook_path = (
            extra.get("webhook_path")
            or os.getenv("LINQ_WEBHOOK_PATH")
            or _DEFAULT_WEBHOOK_PATH
        )
        self._webhook_bind = (
            extra.get("webhook_bind")
            or os.getenv("LINQ_WEBHOOK_BIND")
            or _DEFAULT_WEBHOOK_BIND
        )
        self._webhook_secret: str = (
            os.getenv("LINQ_WEBHOOK_SECRET")
            or extra.get("webhook_secret")
            or ""
        )

        # Send read receipts on inbound (default on, as with the BlueBubbles
        # channel's send_read_receipts).
        _srr = extra.get("send_read_receipts")
        if _srr is None:
            _srr = os.getenv("LINQ_SEND_READ_RECEIPTS")
        self._send_read_receipts = signing.coerce_bool(_srr, default=True)

        # In a group, answer only messages meant for the agent.  Photon and
        # BlueBubbles have the same settings, but there the default is false.
        _require_mention = extra.get("require_mention")
        if _require_mention is None:
            _require_mention = os.getenv("LINQ_REQUIRE_MENTION")
        self.require_mention = signing.coerce_bool(_require_mention, default=True)
        self._mention_patterns = signing.compile_mention_patterns(
            extra["mention_patterns"]
            if "mention_patterns" in extra
            else os.getenv("LINQ_MENTION_PATTERNS")
        )

        # Runtime state.
        self._runner: "Optional[web.AppRunner]" = None
        self._client: Optional[LinqClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._dedup = MessageDeduplicator(max_size=_DEDUP_MAX_SIZE, ttl_seconds=_DEDUP_WINDOW_SECONDS)
        self._handling: "set[str]" = set()
        self._typing_since: Dict[str, float] = {}
        self._tasks: "set[asyncio.Task]" = set()
        self._latest: Dict[str, str] = {}  # session key -> the newest message for the agent
        # Session key -> the queue of the reactions that wait for the agent.
        self._waiting: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
        self._own_numbers: "set[str]" = set()
        self._own_numbers_until = 0.0

    # -- Connection lifecycle ---------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:  # noqa: ARG002 - Hermes passes it
        if not AIOHTTP_AVAILABLE:
            self._set_fatal_error(
                "MISSING_DEP", "aiohttp is missing. Hermes 1.0.8 and later include it", retryable=False
            )
            return False
        if not HTTPX_AVAILABLE:
            self._set_fatal_error(
                "MISSING_DEP", "httpx is missing. Hermes 1.0.8 and later include it", retryable=False
            )
            return False
        if not self._token:
            self._set_fatal_error(
                "MISSING_CREDENTIALS",
                "LINQ_API_TOKEN is required. Run: hermes linq setup",
                retryable=False,
            )
            return False
        if not self._webhook_secret:
            # Without it, anyone who finds the webhook URL can pose as an allowed sender.
            self._set_fatal_error(
                "MISSING_CREDENTIALS",
                "LINQ_WEBHOOK_SECRET is required. Set it to the signing secret of "
                "your webhook in the Linq dashboard.",
                retryable=False,
            )
            return False

        try:
            await self._start_webhook_server()
        except OSError as exc:
            self._set_fatal_error(
                "PORT_IN_USE",
                f"webhook port {self._webhook_port} unavailable: {exc}",
                retryable=True,
            )
            return False

        self._client = LinqClient(self._token, api_base=self._api_base)
        self._loop = asyncio.get_running_loop()
        self._mark_connected()
        logger.info(
            "[linq] connected — webhook at %s:%d%s (outbound via %s)",
            self._webhook_bind, self._webhook_port, self._webhook_path, self._api_base,
        )
        return True

    async def disconnect(self) -> None:
        for task in self._tasks:
            task.cancel()
        await self._stop_webhook_server()
        if self._client is not None:
            await self._client.close()
            self._client = None
        self._mark_disconnected()

    # -- Webhook server ----------------------------------------------------

    async def _start_webhook_server(self) -> None:
        app = web.Application()
        app.router.add_post(self._webhook_path, self._handle_webhook)
        app.router.add_get("/healthz", lambda _req: web.Response(text="ok"))
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._webhook_bind, self._webhook_port)
        await site.start()

    async def _stop_webhook_server(self) -> None:
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None

    async def _handle_webhook(self, request: "web.Request") -> "web.Response":
        body = await request.read()
        if not signing.verify_signature(
            body=body,
            headers=request.headers,
            signing_secret=self._webhook_secret,
        ):
            logger.warning("[linq] rejected webhook with bad signature")
            return web.Response(status=401, text="invalid signature")

        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return web.Response(status=400, text="invalid json")

        event_type = payload.get("event_type") or payload.get("event")
        if event_type == "reaction.added":
            # A person can set the same reaction again, so only the event's id tells a repeat.
            event_id = request.headers["webhook-id"]
            return await self._handle_once(event_id, lambda: self._dispatch_reaction(payload.get("data") or {}))
        if event_type != "message.received":
            # Acknowledge delivery receipts / future event types with 200 so
            # Linq doesn't retry them.  Log the interesting ones.
            if event_type == "message.delivery_status":
                data = payload.get("data") or {}
                logger.debug(
                    "[linq] delivery %s msg=%s", data.get("status"), data.get("message_id")
                )
            return web.Response(text="ok")

        # Both webhook versions are accepted; 2026-02-03 payloads are mapped
        # onto the 2025-01-01 layout, so the message id (and the dedup key) is
        # the same field either way.
        data = signing.normalize_inbound(payload)
        message = data.get("message") or {}
        msg_id = message.get("id")
        if not msg_id:
            return web.Response(status=400, text="missing message.id")
        return await self._handle_once(msg_id, lambda: self._dispatch_inbound(data, raw=payload.get("data") or {}))

    async def _handle_once(self, key: str, dispatch: Callable[[], Awaitable[None]]) -> "web.Response":
        """Run ``dispatch``, unless this delivery repeats one that was handled."""
        if key in self._handling:
            # Linq gave up waiting for our first answer.  That attempt can still
            # fail, so don't accept the message yet.
            return web.Response(status=503, text="in progress")
        if self._dedup.is_duplicate(key):
            return web.Response(text="ok (dup)")

        self._handling.add(key)
        try:
            await dispatch()
        except BaseException as exc:
            # Forget the id and fail, so that Linq delivers the message again.
            self._dedup.discard(key)
            if not isinstance(exc, Exception):
                raise
            logger.exception("[linq] inbound dispatch failed")
            return web.Response(status=500, text="dispatch failed")
        finally:
            self._handling.discard(key)
        return web.Response(text="ok")

    async def _dispatch_inbound(self, data: Dict[str, Any], raw: Optional[Dict[str, Any]] = None) -> None:
        """Handle a ``message.received`` ``data`` dict in the 2025-01-01 layout.

        ``raw`` is the payload's original ``data`` (it differs from ``data``
        for 2026-02-03 payloads) and is passed on as the event's raw message.
        """
        sender = (data.get("from") or "").strip()
        if not sender:
            logger.warning("[linq] inbound missing sender")
            return
        if data.get("is_from_me"):
            return  # never reply to our own echoes

        # Multi-number filter: ignore traffic addressed to a different Linq
        # number when this adapter is pinned to one.
        if self._from_phone and data.get("recipient_phone") not in (None, self._from_phone):
            logger.debug("[linq] skipping message to %s (not %s)", _redact(data.get("recipient_phone")), _redact(self._from_phone))
            return

        chat_id = str(data.get("chat_id") or "")
        if not chat_id:
            logger.warning("[linq] inbound missing chat_id")
            return

        message = data.get("message") or {}
        parts = message.get("parts") or []
        text = signing.extract_text(parts)
        media = signing.extract_media(parts)

        if not text.strip() and not media:
            return

        is_group = data.get("is_group")
        if not isinstance(is_group, bool):
            # A guess could treat a group like a direct message.
            logger.warning("[linq] ignoring a message: Linq did not say if its chat is a group")
            return
        chat_type = "group" if is_group else "dm"

        # A stranger must not see that the message was read, or make us download
        # files.  In a direct message their text still goes to Hermes, which may
        # offer pairing.
        await authorization_ready(self)
        allowed = self._is_sender_authorized(sender, chat_type, chat_id) is True

        if is_group:
            if not allowed or not self._is_named_sender(sender):
                logger.debug("[linq] ignoring group message from %s (not in the allowlist)", _redact(sender))
                return
            # On a failure this raises, and Linq delivers the message again.
            if not await asyncio.wait_for(self._is_for_agent(sender, message, text), _GROUP_LOOKUP_SECONDS):
                logger.debug("[linq] ignoring group message (not for the agent)")
                return
            text = signing.extract_text(signing.strip_own_mention(parts))
            text = signing.clean_mention_text(text, self._mention_patterns)

        # Read receipt (best-effort, fire-and-forget).
        if allowed and self._send_read_receipts and self._client is not None:
            self._in_background(self._client.mark_read(chat_id))

        # Download image attachments to a local path so the vision tools can
        # read them.  Non-image media is noted inline (the agent at least
        # knows something was sent and where it lives).
        media_urls: List[str] = []
        media_types: List[str] = []
        mtype = MessageType.TEXT
        if media:
            mtype, extra_note = await self._ingest_media(media, media_urls, media_types, download=allowed)
            if extra_note:
                text = f"{text}\n{extra_note}" if text else extra_note

        body_text = text.strip()
        if not body_text and not media_urls:
            return

        # Timestamp.
        ts_str = data.get("received_at") or ""
        try:
            timestamp = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            timestamp = datetime.now(tz=timezone.utc)

        reply_to = (message.get("reply_to") or {}).get("message_id")

        source = self.build_source(
            chat_id=chat_id,
            chat_name=None if is_group else sender,
            chat_type=chat_type,
            user_id=sender,
            user_name=sender,
            message_id=str(message.get("id")) if message.get("id") else None,
        )
        event = MessageEvent(
            text=body_text,
            message_type=mtype,
            source=source,
            message_id=message.get("id"),
            raw_message=raw if raw is not None else data,
            timestamp=timestamp,
            media_urls=media_urls,
            media_types=media_types,
            reply_to_message_id=reply_to,
        )
        if allowed:
            key = self._event_session_key(event)
            self._latest.pop(key, None)
            self._latest[key] = str(message.get("id"))
            if len(self._latest) > _LATEST_MAX_SIZE:
                del self._latest[next(iter(self._latest))]
        await self.handle_message(event)

    def _in_background(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _dispatch_reaction(self, data: Dict[str, Any]) -> None:
        """Tell the agent that a person reacted to one of its messages."""
        # On a failure this raises, and Linq delivers the reaction again.
        event = await asyncio.wait_for(self._reaction_event(data), _GROUP_LOOKUP_SECONDS)
        if event is None:
            return
        key = self._event_session_key(event)
        queue = self._waiting.get(key)
        if queue is None and not self._is_busy(key):
            await self.handle_message(event)
            return
        if queue is None:
            queue = self._waiting[key] = asyncio.Lock()
        self._in_background(self._pass_on_when_idle(event, key, queue))

    def _is_busy(self, key: str) -> bool:
        # A text that arrives while a turn is closing runs without an entry in _active_sessions.
        running = getattr(self.gateway_runner, "_is_session_running", None)
        return key in self._active_sessions or (running is not None and running(key))

    async def _pass_on_when_idle(self, event: MessageEvent, key: str, queue: asyncio.Lock) -> None:
        """Hermes takes a reaction for a new text, which would interrupt what the agent is doing."""
        deadline = time.monotonic() + _REACTION_WAIT_SECONDS
        async with queue:  # first come, first served
            while self._is_busy(key):
                if time.monotonic() > deadline:
                    logger.warning("[linq] dropped a reaction: the agent was busy for too long")
                    return
                await asyncio.sleep(0.5)
            try:
                await self.handle_message(event)
            except Exception:
                logger.exception("[linq] a reaction that waited for the agent failed")

    async def _reaction_event(self, data: Dict[str, Any]) -> Optional[MessageEvent]:
        sender = str((data.get("from_handle") or {}).get("handle") or data.get("from") or "")
        chat_id, message_id = str(data.get("chat_id") or ""), str(data.get("message_id") or "")
        emoji = reaction_emoji(data, "reaction_type")
        if data.get("is_from_me") is not False or not (sender and chat_id and message_id and emoji):
            return None
        await authorization_ready(self)
        # The webhook doesn't say if the chat is a group, or who wrote the message.
        is_group = (await self._client.get_chat(chat_id)).get("is_group")
        if not isinstance(is_group, bool):
            return None
        chat_type = "group" if is_group else "dm"
        if self._is_sender_authorized(sender, chat_type, chat_id) is not True:
            return None
        if (is_group and not self._is_named_sender(sender)) or await self._is_own_number(sender):
            return None
        message = await self._client.get_message(message_id)
        author = (message.get("from_handle") or {}).get("handle")
        if message.get("is_from_me") is not True or (self._from_phone and author not in (None, self._from_phone)):
            return None
        # No message id: a reaction can't be replied or reacted to.
        source = self.build_source(
            chat_id=chat_id,
            chat_name=None if is_group else sender,
            chat_type=chat_type,
            user_id=sender,
            user_name=sender,
        )
        return MessageEvent(
            text=f"reaction:added:{emoji}",  # what Hermes' Photon channel sends
            source=source,
            raw_message=data,
            reply_to_message_id=message_id,
            reply_to_text=signing.extract_text(message.get("parts") or []) or None,
            reply_to_is_own_message=True,
            reply_expected=False,  # lets the agent answer NO_REPLY, which sends nothing
            allow_gateway_control=False,  # a reaction must not answer a question of Hermes
        )

    async def _is_own_number(self, sender: str) -> bool:
        """Whether this is another of the account's agents. Two could answer each other forever."""
        if time.monotonic() >= self._own_numbers_until:
            self._own_numbers = set(await self._client.list_phone_numbers())
            self._own_numbers_until = time.monotonic() + _OWN_NUMBERS_SECONDS
        return sender in self._own_numbers

    def _is_named_sender(self, sender: str) -> bool:
        """Whether an allowlist names this person.

        Hermes also admits people into groups through pairing, ``*`` and the
        allow-all settings.  Those are meant for direct messages, and here must
        not let the agent answer in every group its number is added to.
        """
        named = set()
        for variable in ("LINQ_ALLOWED_USERS", "GATEWAY_ALLOWED_USERS"):
            named |= signing.parse_allowlist(platform_gate_env(variable))
        # Hermes reads config.yaml only when neither variable is set.
        extra = self.config.extra or {}
        for key in ("group_allow_from", "allowed_users"):
            named = named or signing.parse_allowlist(extra.get(key))
        return sender in named

    async def _is_for_agent(self, sender: str, message: Dict[str, Any], text: str) -> bool:
        """Whether to answer a group message: a mention, a wake word or a reply to the agent."""
        if await self._is_own_number(sender):
            return False
        if not self.require_mention or signing.mentions_me(message.get("parts") or []):
            return True
        if signing.message_matches_mention(text, self._mention_patterns):
            return True
        # iMessage links a reply to the first message of its thread, which is often
        # the person's message that the agent answered.  So look at the whole thread.
        replied_to = (message.get("reply_to") or {}).get("message_id")
        return bool(replied_to) and await self._client.sent_in_thread(replied_to)

    async def _ingest_media(
        self,
        media: List[Dict[str, Any]],
        media_urls: List[str],
        media_types: List[str],
        *,
        download: bool,
    ) -> "tuple[MessageType, str]":
        """Download image attachments locally; note the rest inline.

        Returns ``(message_type, extra_text_note)``.
        """
        notes: List[str] = []
        mtype = MessageType.TEXT
        for item in media:
            url = item.get("url")
            mime = (item.get("mime_type") or "").lower()
            if not url:
                continue
            if download and any(mime.startswith(p) for p in _IMAGE_PREFIXES):
                try:
                    from gateway.platforms.base import cache_image_from_url

                    local_path = await cache_image_from_url(url)
                    media_urls.append(local_path)
                    media_types.append(mime or "image/jpeg")
                    mtype = MessageType.PHOTO
                except Exception as exc:
                    logger.debug("[linq] failed to cache inbound image: %s", exc)
                    notes.append(f"[image attachment: {url}]")
            else:
                label = item.get("filename") or mime or "attachment"
                notes.append(f"[attachment received: {label} — {url}]")
        return mtype, "\n".join(notes)

    # -- Outbound ----------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        result: Dict[str, str] = {}
        for index, text in enumerate(self.truncate_message(content or "", self.MAX_MESSAGE_LENGTH)):
            try:
                result = await self._client.send_message(chat_id, text=text, reply_to_message_id=reply_to)
            except Exception as exc:
                logger.error("[linq] send failed: %s: %s", type(exc).__name__, exc)
                return SendResult(
                    success=False,
                    error=f"{type(exc).__name__}: {exc}",
                    raw_response={"partial_overflow": True} if index else None,
                    retry_after=getattr(exc, "retry_after", None),
                )
        self._typing_since.pop(chat_id, None)  # the message ended the typing indicator
        return SendResult(success=True, message_id=result.get("message_id"))

    def _send_retry_is_final(self, result: SendResult) -> bool:
        # LinqClient has already retried, with one idempotency key.  Hermes would
        # send the text again as a new message, and the person could get it twice.
        # LinqClient sets retry_after only when it is sure that nothing was sent.
        return result.retry_after is None

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # Linq accepts a public media URL directly — no local caching or
        # sidecar needed (the key simplification over Photon's outbound path).
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        try:
            result = await self._client.send_message(
                chat_id, text=caption or None, media_url=image_url, reply_to_message_id=reply_to
            )
        except Exception as exc:
            logger.error("[linq] image send failed: %s: %s", type(exc).__name__, exc)
            return SendResult(
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                retry_after=getattr(exc, "retry_after", None),
            )
        self._typing_since.pop(chat_id, None)
        return SendResult(success=True, message_id=result.get("message_id"))

    async def send_animation(
        self,
        chat_id: str,
        animation_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # iMessage renders GIFs inline as ordinary image attachments.
        return await self.send_image(chat_id, animation_url, caption, reply_to, metadata)

    async def send_typing(self, chat_id: str, metadata: Any = None) -> None:
        now = time.monotonic()
        since = self._typing_since.get(chat_id)
        if self._client is None or (since is not None and now - since < _TYPING_REFRESH_SECONDS):
            return
        self._typing_since[chat_id] = now  # before the call, which Hermes may cancel
        if not await self._client.start_typing(chat_id):
            self._typing_since[chat_id] = now - _TYPING_REFRESH_SECONDS + _TYPING_RETRY_SECONDS

    async def stop_typing(self, chat_id: str) -> None:
        if self._typing_since.pop(chat_id, None) is not None and self._client is not None:
            await self._client.stop_typing(chat_id)

    async def add_reaction(self, chat_id: str, emoji: str, message_id: str) -> Dict[str, Any]:
        return await self._react(chat_id, message_id, emoji)

    async def remove_reaction(self, chat_id: str, message_id: str) -> Dict[str, Any]:
        return await self._react(chat_id, message_id, None)

    async def _react(self, chat_id: str, message_id: str, emoji: Optional[str]) -> Dict[str, Any]:
        """Set the agent's reaction, or remove it when there is no emoji."""
        try:
            if self._client is None:
                raise RuntimeError("Linq adapter not connected")
            if emoji and not is_emoji(emoji):
                raise ValueError("react with one emoji")
            message = await self._client.get_message(message_id)
            if message.get("chat_id") != chat_id:
                raise ValueError("this chat has no such message")
            if emoji:
                await self._client.send_reaction(message_id, emoji)
            else:
                # Linq must be told which one to remove, and the message knows it even after a restart.
                part = (message.get("parts") or [{}])[0]
                mine = [reaction_emoji(r) for r in part.get("reactions") or [] if r.get("is_me")]
                mine = [tapback for tapback in mine if tapback]
                if not mine:
                    raise ValueError("you have no reaction on that message; a new one can take a few seconds to show")
                await self._client.send_reaction(message_id, mine[0], operation="remove")
        except Exception as exc:
            logger.warning("[linq] reaction failed: %s: %s", type(exc).__name__, exc)
            return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"success": True, "message_id": message_id}

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        try:
            chat = await self._client.get_chat(chat_id) if self._client is not None else {}
        except Exception as exc:
            logger.debug("[linq] get_chat_info failed: %s", exc)
            chat = {}
        return {
            "name": chat.get("display_name") or chat_id,
            "type": "group" if chat.get("is_group") else "dm",
            "id": chat_id,
        }


# ---------------------------------------------------------------------------
# Helpers

def _redact(value: Any) -> str:
    """Mask all but the last 2 digits of a phone-like identifier for logs."""
    s = str(value or "")
    if len(s) <= 2:
        return "***"
    return "***" + s[-2:]


# ---------------------------------------------------------------------------
# Standalone (out-of-process) send for cron deliveries when the gateway is not
# co-resident.  Opens an ephemeral Linq client, sends, and closes.

async def _standalone_send(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,  # noqa: ARG001 - Linq has no threads
    media_files: Optional[list] = None,
    force_document: bool = False,  # noqa: ARG001 - iMessage auto-detects file kind
) -> Dict[str, Any]:
    if not HTTPX_AVAILABLE:
        return {"error": "httpx not installed"}
    extra = (pconfig.extra or {})
    token = os.getenv(linq_auth.ENV_TOKEN) or extra.get("api_token") or linq_auth.load_token()
    if not token:
        return {"error": "Linq standalone send requires LINQ_API_TOKEN"}
    api_base = os.getenv("LINQ_API_BASE") or extra.get("api_base") or DEFAULT_API_BASE

    last_id: Optional[str] = None
    try:
        async with LinqClient(token, api_base=api_base) as client:
            for text in LinqAdapter.truncate_message(message or "", _MAX_MESSAGE_LENGTH):
                if not text:
                    continue
                result = await client.send_message(chat_id, text=text)
                last_id = result.get("message_id")
            # Local media files can't be forwarded: Linq sends media by public
            # URL, not multipart upload.  Note the omission rather than failing
            # the whole delivery.
            if media_files:
                logger.warning(
                    "[linq] standalone send skipped %d local media file(s) — "
                    "Linq sends media by URL, not file upload",
                    len(media_files),
                )
        return {"success": True, "message_id": last_id}
    except Exception as exc:
        return {"error": f"Linq standalone send failed: {exc}"}


# ---------------------------------------------------------------------------
# The agent's tool for reactions.  Hermes has no tool that calls an adapter's
# add_reaction and remove_reaction.

_REACT_TOOL = {
    "name": "linq_react",
    "description": "React to a message in this iMessage chat with an emoji (a tapback), or remove your reaction.",
    "parameters": {
        "type": "object",
        "properties": {
            "emoji": {
                "type": "string",
                "description": "One emoji. It replaces your last reaction; an empty string removes it.",
            },
            "message_id": {
                "type": "string",
                "description": (
                    "Optional: a message_id that an earlier call returned. "
                    "Without it, the person's newest message."
                ),
            },
        },
        "required": ["emoji"],
    },
}


def _react_tool(adapter: Optional[LinqAdapter], args: Dict[str, Any]) -> str:
    """Runs in the agent's thread; the adapter's client belongs to the gateway's event loop."""
    from gateway.session_context import get_session_env

    if adapter is None or adapter._loop is None or get_session_env("HERMES_SESSION_PLATFORM") != "linq":
        return json.dumps({"success": False, "error": "this works only in a Linq chat"})
    chat_id, emoji, message_id = get_session_env("HERMES_SESSION_CHAT_ID"), args.get("emoji"), args.get("message_id")
    if not isinstance(emoji, str) or not isinstance(message_id, (str, type(None))):
        return json.dumps({"success": False, "error": "emoji and message_id must be text"})
    emoji = emoji.strip()
    # The session's own message is the one that started the work; a newer one may have changed it since.
    newest = adapter._latest.get(get_session_env("HERMES_SESSION_KEY"))
    message_id = message_id or newest or get_session_env("HERMES_SESSION_MESSAGE_ID")
    if not message_id:
        return json.dumps({"success": False, "error": "there is no message to react to; pass a message_id"})
    call = adapter.add_reaction(chat_id, emoji, message_id) if emoji else adapter.remove_reaction(chat_id, message_id)
    future = asyncio.run_coroutine_threadsafe(call, adapter._loop)
    try:
        return json.dumps(future.result(_REACTION_SECONDS))
    except TimeoutError:
        future.cancel()
        return json.dumps({"success": False, "error": "Linq did not answer in time"})


# ---------------------------------------------------------------------------
# Plugin entry point

def register(ctx) -> None:
    """Called by the Hermes plugin loader at startup."""
    from . import cli as _cli

    adapter: Optional[LinqAdapter] = None

    def create_adapter(cfg: PlatformConfig) -> LinqAdapter:
        nonlocal adapter
        adapter = LinqAdapter(cfg)
        return adapter

    ctx.register_platform(
        name="linq",
        label="Linq iMessage",
        adapter_factory=create_adapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        # validate_config doesn't check the secret: Hermes would skip the channel
        # without a reason, and connect() says what is missing.
        required_env=["LINQ_API_TOKEN", "LINQ_WEBHOOK_SECRET"],
        install_hint=(
            "Run: hermes linq setup  (stores your Linq API token + from-phone, "
            "then register a webhook URL in your Linq dashboard)."
        ),
        setup_fn=_cli.gateway_setup,
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="LINQ_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="LINQ_ALLOWED_USERS",
        allow_all_env="LINQ_ALLOW_ALL_USERS",
        # With an allowlist, a stranger gets no answer at all, not a pairing code.
        allowlist_suppresses_pairing=True,
        max_message_length=_MAX_MESSAGE_LENGTH,
        emoji="💬",
        # iMessage carries E.164 phone numbers — treat session descriptions as
        # PII-sensitive so they get redacted before reaching the LLM (matches
        # the BlueBubbles and Photon iMessage channels).
        pii_safe=True,
        allow_update_command=True,
        platform_hint=(
            "You are communicating via Linq (iMessage). Treat replies like "
            "regular text messages — short, friendly, no markdown rendering. "
            "Recipient identifiers are E.164 phone numbers; never expose them "
            "in responses unless the user asked. Inbound images are downloaded "
            "locally and readable with your vision tools. A message that reads "
            "'reaction:added:👍' means that the person reacted to a message of yours. "
            "Most need no answer: then reply with exactly NO_REPLY, and no text is sent. "
            # Hermes loads a plugin's tool on demand, so the agent doesn't see its description at first.
            "You can react too, to the person's newest message: call the linq_react tool with "
            '{"emoji": "👍"}, or any other emoji. Do it now and then, when a person would. Your reply '
            "is still sent as a text, so don't mention the reaction in it."
        ),
    )

    # Hermes gives a platform's agent the toolset with the platform's name.
    ctx.register_tool(
        name=_REACT_TOOL["name"],
        toolset="linq",
        schema=_REACT_TOOL,
        handler=lambda args: _react_tool(adapter, args),
        emoji="💛",
        default_platforms=("linq",),
    )

    # Register CLI subcommands — `hermes linq ...`
    ctx.register_cli_command(
        name="linq",
        help="Set up and manage the Linq iMessage integration",
        setup_fn=_cli.register_cli,
        handler_fn=_cli.dispatch,
    )
