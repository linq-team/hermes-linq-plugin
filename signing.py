"""
Pure, dependency-free helpers for the Linq iMessage platform plugin.

This module deliberately imports **nothing** from the host Hermes package
(``gateway.*``) and nothing beyond the Python standard library.  Keeping the
webhook-signature verification, group-mention gating, and small parsing
helpers here means they can be unit-tested in isolation — ``adapter.py``
(which *does* import ``gateway.platforms.base``) only runs inside a real
Hermes runtime, but the security-critical bits below are testable anywhere.

Linq signs webhooks as the Standard Webhooks specification says
(https://github.com/standard-webhooks/standard-webhooks), in the headers
``webhook-id``, ``webhook-timestamp`` and ``webhook-signature``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

# Reject deliveries whose timestamp drifts more than this from now (replay
# protection).  Matches Photon/BlueBubbles' 5-minute window.
TIMESTAMP_DRIFT_SECONDS = 300

# Group-chat mention wake words.  When ``require_mention`` is enabled, group
# messages are ignored unless they match one of these — identical defaults to
# the Photon and BlueBubbles iMessage adapters so all three iMessage channels
# gate group chats the same way.
DEFAULT_MENTION_PATTERNS = [
    r"(?<![\w@])@?hermes\s+agent\b[,:\-]?",
    r"(?<![\w@])@?hermes\b[,:\-]?",
]


def coerce_port(value: Any, default: int) -> int:
    """Best-effort int coercion for port-like env/config values."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def coerce_bool(value: Any, default: bool = False) -> bool:
    """Parse the yes/no strings Hermes accepts in env/config; anything else is the default."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    return False if text in {"false", "0", "no", "off"} else default


def verify_signature(
    *,
    body: bytes,
    headers: Mapping[str, str],
    signing_secret: str,
    now: Optional[float] = None,
    drift: int = TIMESTAMP_DRIFT_SECONDS,
) -> bool:
    """Whether Linq signed this webhook with the secret, at most ``drift`` seconds from *now*."""
    message_id = headers.get("webhook-id")
    timestamp = headers.get("webhook-timestamp")
    key = _signing_key(signing_secret)
    if not message_id or not timestamp or not key:
        return False
    try:
        age = (now if now is not None else time.time()) - int(timestamp)
    except (ValueError, OverflowError):
        return False
    if abs(age) > drift:
        return False
    signed = f"{message_id}.{timestamp}.".encode("utf-8", "replace") + body
    expected = b"v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest())
    # While a secret is being replaced, the header can hold several signatures.
    signatures = headers.get("webhook-signature", "").encode("utf-8", "replace").split()
    return any([hmac.compare_digest(expected, signature) for signature in signatures])


def _signing_key(secret: str) -> bytes:
    """The bytes in a signing secret, or nothing if it isn't one."""
    # Older secrets have no prefix, and use "-" and "_" for "+" and "/".
    encoded = secret.strip().removeprefix("whsec_").replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError:
        return b""


# One of several patterns separated by commas. A comma inside brackets belongs to
# the pattern, as in "hermes[:,]?".
_PATTERN_IN_LIST = re.compile(r"(?:\\.|\[(?:\\.|[^\]\\])*\]|\([^()]*\)|\{[^{}]*\}|[^,])+")

# What people put between the agent's name and their message. Punctuation that
# starts the message stays, as in "-5 plus 3".
_AFTER_NAME = re.compile(r"(?:[,:]|\s*[,:-](?=\s))?\s*")


def compile_mention_patterns(raw: Any) -> "list[re.Pattern]":
    """Compile group-mention wake words from config/env.

    ``raw`` may be a list, a string (a JSON list, or patterns separated by commas
    or newlines) or ``None`` (use Hermes defaults), as in the Photon and
    BlueBubbles channels.
    """
    patterns: list = []
    if raw is None:
        patterns = list(DEFAULT_MENTION_PATTERNS)
    elif isinstance(raw, str):
        loaded = _json_list(raw)
        if loaded is not None:
            patterns = loaded
        else:
            for line in raw.splitlines():
                patterns += _PATTERN_IN_LIST.findall(line)
    else:
        patterns = raw if isinstance(raw, list) else [raw]

    compiled: "list[re.Pattern]" = []
    for pattern in patterns:
        token = str(pattern).strip()
        if not token:
            continue
        usable = _compile_mention_pattern(token)
        if usable is None:
            logger.warning("[linq] ignoring mention pattern %r: it is invalid or matches any text", token)
        else:
            compiled.append(usable)
    return compiled


def _compile_mention_pattern(token: str) -> "Optional[re.Pattern]":
    try:
        pattern = re.compile(token, re.IGNORECASE)
    except re.error:
        return None
    return None if pattern.search("") else pattern


def parse_allowlist(raw: Any) -> "set[str]":
    """Read an allowlist in the shapes Hermes accepts: a list, a JSON list, or comma-separated text."""
    names = (_json_list(raw) if isinstance(raw, str) else None) or raw
    if names is None:
        return set()
    if not isinstance(names, (list, tuple, set)):
        names = str(names).split(",")
    return {str(name).strip() for name in names} - {""}


def _json_list(text: str) -> Optional[list]:
    try:
        loaded = json.loads(text)
    except ValueError:
        return None
    return loaded if isinstance(loaded, list) else None


def message_matches_mention(text: str, patterns: "list[re.Pattern]") -> bool:
    if not text or not patterns:
        return False
    return any(p.search(text) for p in patterns)


def clean_mention_text(text: str, patterns: "list[re.Pattern]") -> str:
    """Strip a single leading wake word before dispatch.

    Custom mention patterns are regexes, so we only strip a *leading* match
    to avoid deleting ordinary words later in the prompt.
    """
    if not text:
        return text
    stripped = text.lstrip()
    for pattern in patterns:
        match = pattern.match(stripped)
        if match:
            cleaned = stripped[_AFTER_NAME.match(stripped, match.end()).end():]
            return cleaned or text
    return text


def extract_text(parts: list) -> str:
    """Join the ``value`` of every ``{"type": "text"}`` part."""
    out = []
    for part in parts or []:
        if isinstance(part, dict) and part.get("type") == "text":
            value = part.get("value")
            if value:
                out.append(str(value))
    return "\n".join(out)


def extract_media(parts: list) -> "list[dict]":
    """Return ``[{"url": ..., "mime_type": ...}]`` for every media part with a URL."""
    out = []
    for part in parts or []:
        if (
            isinstance(part, dict)
            and part.get("type") == "media"
            and part.get("url")
        ):
            out.append(
                {
                    "url": str(part["url"]),
                    "mime_type": str(part.get("mime_type") or ""),
                    "filename": part.get("filename"),
                }
            )
    return out


def mentions_me(parts: list) -> bool:
    """Whether a text part mentions the Linq number that received the message."""
    return any(m.get("is_me") is True for part in parts or [] for m in _mentions(part))


def strip_own_mention(parts: list) -> list:
    """Drop the agent's own mention from the start, so that "@Agent /status" is a command.

    A mention elsewhere stays, because the sentence needs it.
    """
    for index, part in enumerate(parts or []):
        for mention in _mentions(part):
            span = mention.get("range")
            if mention.get("is_me") is True and isinstance(span, list) and len(span) == 2 and span[0] == 0:
                # Linq counts in UTF-16 code units.
                rest = str(part.get("value") or "").encode("utf-16-le")[span[1] * 2 :]
                text = rest.decode("utf-16-le", "ignore")
                text = text[_AFTER_NAME.match(text).end() :]
                if text:
                    return parts[:index] + [dict(part, value=text)] + parts[index + 1 :]
                if extract_text(parts[index + 1 :]).strip():
                    return parts[:index] + parts[index + 1 :]
        if isinstance(part, dict) and part.get("type") == "text":
            break
    return parts


def _mentions(part: Any) -> "list[dict]":
    if not isinstance(part, dict) or part.get("type") != "text":
        return []
    return [m for m in part.get("mentions") or [] if isinstance(m, dict)]


# Webhook payload versions.  Linq picks the version per subscription (the
# ``?version=`` query on the registered URL, else the latest at creation time)
# and stamps it on every payload as ``webhook_version``.
WEBHOOK_VERSION_2025_01_01 = "2025-01-01"
WEBHOOK_VERSION_2026_02_03 = "2026-02-03"


def normalize_inbound(payload: dict) -> dict:
    """Return a ``message.received`` payload's ``data`` in the 2025-01-01 shape.

    The adapter reads the 2025-01-01 layout: ``chat_id``, ``is_group``,
    ``from``, ``is_from_me``, ``recipient_phone``, ``received_at`` and a
    nested ``message`` (``id``, ``parts``, ``reply_to``).  2026-02-03 payloads
    flatten the message and move chat and sender details into objects, so
    they are mapped onto that layout here:

    ===================  ==================================
    2025-01-01           2026-02-03
    ===================  ==================================
    ``message.id``       ``id``
    ``message.parts``    ``parts``
    ``message.reply_to`` ``reply_to``
    ``chat_id``          ``chat.id``
    ``is_group``         ``chat.is_group``
    ``from``             ``sender_handle.handle``
    ``is_from_me``       ``direction == "outbound"``
    ``recipient_phone``  ``chat.owner_handle.handle``
    ``received_at``      ``sent_at``
    ``service``          ``service``
    ===================  ==================================

    Payloads without ``webhook_version``, or with any other version, are
    returned unchanged.
    """
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        return {}
    if payload.get("webhook_version") != WEBHOOK_VERSION_2026_02_03:
        return data

    chat = data.get("chat") if isinstance(data.get("chat"), dict) else {}
    sender = data.get("sender_handle") if isinstance(data.get("sender_handle"), dict) else {}
    owner = chat.get("owner_handle") if isinstance(chat.get("owner_handle"), dict) else {}
    message = {"id": data.get("id"), "parts": data.get("parts") or []}
    if data.get("reply_to"):
        message["reply_to"] = data.get("reply_to")
    return {
        "chat_id": chat.get("id"),
        "is_group": chat.get("is_group"),
        "from": sender.get("handle"),
        "is_from_me": data.get("direction") == "outbound",
        "recipient_phone": owner.get("handle"),
        "received_at": data.get("sent_at"),
        "service": data.get("service"),
        "message": message,
    }
