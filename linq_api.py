"""
Thin async client for the Linq Blue partner API (v3).

Unlike Photon — which has no public HTTP send endpoint and therefore needs a
Node ``spectrum-ts`` sidecar — Linq exposes a first-class REST API, so all
outbound traffic (text, media-by-URL, typing, read receipts, reactions) is a
direct ``httpx`` call from this process.  No sidecar, no Node dependency.

Endpoints (base: ``https://api.linqapp.com/api/partner/v3``)::

    POST /chats/{chat_id}/messages      send a message (text and/or media parts)
    POST /chats/{chat_id}/typing        start a typing indicator
    POST /chats/{chat_id}/read          mark the chat read
    POST /messages/{message_id}/reactions   add/remove a tapback
    GET  /messages/{message_id}         read a message and its reactions
    GET  /messages/{message_id}/thread  read a thread of replies
    GET  /chats/{chat_id}               read a chat's name and type
    GET  /phone_numbers                 list the account's Linq numbers

Auth is a bearer token (``LINQ_API_TOKEN``).
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any, Dict, List, Optional

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:  # pragma: no cover - httpx ships with Hermes
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.linqapp.com/api/partner/v3"
USER_AGENT = "Hermes-Linq/0.1"
_MAX_RETRIES = 3
_RETRY_DELAY_MS = 500
_MAX_RETRY_WAIT_SECONDS = 10.0
_SIDE_EFFECT_TIMEOUT_SECONDS = 5.0

# iMessage's six standard tapbacks. Every other emoji is a "custom" one.
TAPBACKS = {"love": "❤️", "like": "👍", "dislike": "👎", "laugh": "😂", "emphasize": "‼️", "question": "❓"}


# One emoji and nothing else: a symbol with its variants, some joined into one; a flag; or a keycap.
_SYMBOL = (
    r"(?:ℹ|[^\w\s\x00-\xa8\u200b-\u200f\ufe00-\ufe0f\u20e3\U0001f1e6-\U0001f1ff\U000e0000-\U000e007f])"
    r"\ufe0f?[\U0001f3fb-\U0001f3ff]?[\U000e0020-\U000e007f]{0,7}"
)
_EMOJI = re.compile(
    rf"{_SYMBOL}(?:\u200d{_SYMBOL}){{0,9}}|[\U0001f1e6-\U0001f1ff]{{2}}|[0-9#*]\ufe0f?\u20e3"
)


class LinqApiError(RuntimeError):
    """Raised for non-2xx responses from the Linq API."""

    def __init__(self, status: int, body: str, *, retry_after: Optional[float] = None):
        self.status = status
        self.body = body
        self.retry_after = retry_after  # set when Linq asks for a longer wait than the client's own
        super().__init__(f"Linq API error {status}: {body[:200]}")


class LinqClient:
    """Async Linq partner API client.

    Holds its own ``httpx.AsyncClient`` so a single client can be shared
    across an adapter's lifetime; callers must ``await close()`` (or use it
    as an async context manager) when done.
    """

    def __init__(
        self,
        token: str,
        *,
        api_base: str = DEFAULT_API_BASE,
        timeout: float = 30.0,
        client: "Optional[httpx.AsyncClient]" = None,
    ) -> None:
        if not HTTPX_AVAILABLE:
            raise RuntimeError("httpx is missing. Hermes 1.0.8 and later include it")
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None

    async def __aenter__(self) -> "LinqClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            try:
                await self._client.aclose()
            except Exception:
                pass

    # -- internals --------------------------------------------------------

    def _headers(self, *, json_body: bool = True) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> "httpx.Response":
        """Make a request, and repeat it after a 429, a 5xx or a lost connection.

        A lost connection doesn't say if Linq handled the request, so the request
        must be safe to repeat.
        """
        url = f"{self._api_base}{path}"
        maybe_handled = False
        for attempt in range(_MAX_RETRIES + 1):
            last = attempt == _MAX_RETRIES
            retry_after = 0.0
            try:
                resp = await self._client.request(
                    method,
                    url,
                    headers=self._headers(json_body=json_body is not None),
                    json=json_body,
                )
            except httpx.TransportError:
                if last:
                    raise
                maybe_handled = True
            else:
                if resp.is_success:
                    return resp
                retry_after = _retry_after(resp)
                limited = resp.status_code == 429
                maybe_handled = maybe_handled or resp.status_code >= 500
                too_long = retry_after > _MAX_RETRY_WAIT_SECONDS
                if last or too_long or not (limited or resp.status_code >= 500):
                    # The caller may wait and send again only if nothing was sent yet.
                    wait = retry_after if limited and not maybe_handled else 0
                    raise LinqApiError(resp.status_code, _safe_text(resp), retry_after=wait or None)
            await asyncio.sleep(retry_after or (_RETRY_DELAY_MS / 1000) * (2 ** attempt))
        raise AssertionError("unreachable")  # pragma: no cover

    # -- outbound ---------------------------------------------------------

    async def send_message(
        self,
        chat_id: str,
        *,
        text: Optional[str] = None,
        media_url: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
    ) -> Dict[str, str]:
        """Send a message to a Linq chat. Returns ``{"message_id", "chat_id"}``."""
        parts: List[Dict[str, Any]] = []
        if text:
            parts.append({"type": "text", "value": text})
        if media_url:
            parts.append({"type": "media", "url": media_url})
        if not parts:
            raise ValueError("send_message requires text or media_url")

        # Linq sends a message once per key, so _request can repeat this safely.
        message: Dict[str, Any] = {"parts": parts, "idempotency_key": str(uuid.uuid4())}
        if reply_to_message_id:
            message["reply_to"] = {"message_id": reply_to_message_id}

        resp = await self._request(
            "POST",
            f"/chats/{_quote(chat_id)}/messages",
            json_body={"message": message},
        )
        data = _safe_json(resp)
        msg = data.get("message") if isinstance(data, dict) else None
        return {
            "message_id": (msg or {}).get("id", "unknown") if isinstance(msg, dict) else "unknown",
            "chat_id": data.get("chat_id", chat_id) if isinstance(data, dict) else chat_id,
        }

    async def start_typing(self, chat_id: str) -> bool:
        return await self._fire_and_forget("POST", f"/chats/{_quote(chat_id)}/typing")

    async def stop_typing(self, chat_id: str) -> bool:
        return await self._fire_and_forget("DELETE", f"/chats/{_quote(chat_id)}/typing")

    async def mark_read(self, chat_id: str) -> bool:
        return await self._fire_and_forget("POST", f"/chats/{_quote(chat_id)}/read")

    async def send_reaction(self, message_id: str, emoji: str, *, operation: str = "add") -> None:
        """Add or remove a tapback. Linq keeps one per person, so a new one replaces the last."""
        plain = emoji.replace("\ufe0f", "")  # ❤ and ❤️ are the same tapback
        kind = next((name for name, tapback in TAPBACKS.items() if tapback.replace("\ufe0f", "") == plain), "custom")
        body = {"operation": operation, "type": kind}
        if kind == "custom":
            body["custom_emoji"] = emoji
        await self._request("POST", f"/messages/{_quote(message_id)}/reactions", json_body=body)

    async def get_message(self, message_id: str) -> Dict[str, Any]:
        """Return a message, or ``{}`` if Linq doesn't know it."""
        try:
            return await self._get(f"/messages/{_quote(message_id)}")
        except LinqApiError as exc:
            if exc.status == 404:
                return {}
            raise

    async def list_phone_numbers(self, *, timeout: Optional[float] = None) -> List[str]:
        """Return the account's Linq phone numbers."""
        numbers = await self._get_list("/phone_numbers", "phone_numbers", timeout=timeout)
        return [str(n.get("phone_number")) for n in numbers if isinstance(n, dict) and n.get("phone_number")]

    async def get_chat(self, chat_id: str) -> Dict[str, Any]:
        return await self._get(f"/chats/{_quote(chat_id)}")

    async def sent_in_thread(self, message_id: str) -> bool:
        """Whether this number sent any of the last 100 messages in the thread of ``message_id``."""
        try:
            messages = await self._get_list(
                f"/messages/{_quote(message_id)}/thread", "messages", params={"limit": 100, "order": "desc"}
            )
        except LinqApiError as exc:
            if exc.status == 404:
                return False
            raise
        return any(m.get("is_from_me") is True for m in messages if isinstance(m, dict))

    async def _get_list(self, path: str, key: str, **options: Any) -> list:
        """GET a list. An answer without one is an error, because an empty list would look like a real answer."""
        items = (await self._get(path, **options)).get(key)
        if not isinstance(items, list):
            raise RuntimeError(f"Linq API sent no {key}")
        return items

    async def _get(
        self, path: str, *, params: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None
    ) -> Dict[str, Any]:
        resp = await self._client.request(
            "GET",
            f"{self._api_base}{path}",
            headers=self._headers(json_body=False),
            params=params,
            timeout=timeout or self._timeout,
        )
        if not resp.is_success:
            raise LinqApiError(resp.status_code, _safe_text(resp))
        return _safe_json(resp)

    # -- side-effect helper ----------------------------------------------

    async def _fire_and_forget(self, method: str, path: str) -> bool:
        """POST/DELETE a side-effect call (typing/read); never raises.

        One short attempt: Hermes waits for some of these before it goes on.
        """
        try:
            resp = await self._client.request(
                method,
                f"{self._api_base}{path}",
                headers=self._headers(json_body=False),
                timeout=_SIDE_EFFECT_TIMEOUT_SECONDS,
            )
            return resp.is_success
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("[linq] %s %s failed: %s", method, path, exc)
            return False


def is_emoji(value: Any) -> bool:
    return isinstance(value, str) and _EMOJI.fullmatch(value) is not None


def reaction_emoji(reaction: Dict[str, Any], type_key: str = "type") -> Optional[str]:
    """The emoji of a tapback. None for a sticker, an image, or a text that is no emoji."""
    kind = reaction.get(type_key)
    if kind != "custom":
        return TAPBACKS.get(kind)
    emoji = reaction.get("custom_emoji")
    return emoji if is_emoji(emoji) else None


def _retry_after(resp: "httpx.Response") -> float:
    try:
        return max(0.0, float(resp.headers.get("retry-after") or 0))
    except ValueError:
        return 0.0


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")


def _safe_text(resp: "httpx.Response") -> str:
    try:
        return resp.text
    except Exception:
        return ""


def _safe_json(resp: "httpx.Response") -> Dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
