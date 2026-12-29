"""A fake Linq API and a fake model, with only what the Gateway test needs.

The API follows https://cdn.linqapp.com/openapi/linq-api-v3.yaml.
"""
import base64
import contextlib
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "test-token"
SECRET = "whsec_dGVzdC1zZWNyZXQ="
LINE = "+12025550100"
OTHER_LINE = "+12025550101"  # a second number of the same Linq account


class Fakes:
    """What the plugin and Hermes sent, and the chats and messages that Linq knows."""

    def __init__(self):
        self.calls = []  # every call to the Linq API: {"method", "path", "status", "body"}
        self.sent = []  # every message that reached a chat: {"chat", "text"}
        self.prompts = []  # the last user message of every model request
        self.system = ""  # the agent's last system prompt
        self.finish = threading.Event()  # a text with "take your time" is answered after this
        self.send_seconds = 0  # how long Linq takes to answer a send
        self.lose_answer_to = None  # the next send with this text gets no answer
        self._chats = {}
        self._threads = {}  # message id -> the messages of its thread
        self._keys = {}
        self._lock = threading.Lock()
        handler = type("Handler", (_Handler,), {"fakes": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def chat(self, *people):
        """Start a chat between LINE and these people. Two or more make a group."""
        chat = {"id": str(uuid.uuid4()), "is_group": len(people) > 1, "people": people}
        self._chats[chat["id"]] = chat
        return chat["id"]

    def deliver(self, webhook_url, chat, sender, text, *, mention=False, reply_to=None, secret=SECRET):
        """Deliver a person's message as Linq does. Returns the HTTP status and the message id."""
        message_id = str(uuid.uuid4())
        part = {"type": "text", "value": text}
        if mention:
            name = text.split()[0]
            part["mentions"] = [{"handle": LINE, "is_me": True, "range": [0, len(name)]}]
        data = {
            "id": message_id,
            "chat": {
                "id": chat,
                "is_group": self._chats[chat]["is_group"],
                "owner_handle": {"handle": LINE, "is_me": True},
            },
            "direction": "inbound",
            "sender_handle": {"handle": sender, "is_me": False},
            "service": "iMessage",
            "parts": [part],
            "sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if reply_to:
            # iMessage points a reply at the first message of its thread.
            thread = self._threads[reply_to]
            data["reply_to"] = {"message_id": thread[0]["id"]}
        else:
            thread = []
        thread.append({"id": message_id, "chat_id": chat, "is_from_me": False, "parts": [{**part, "reactions": []}]})
        self._threads[message_id] = thread
        return self._post(webhook_url, "message.received", data, secret), message_id

    def deliver_reaction(self, webhook_url, message_id, sender, kind, custom_emoji=None):
        """Deliver a person's reaction as Linq does. Returns the HTTP status."""
        data = {
            "chat_id": self.message(message_id)["chat_id"],
            "message_id": message_id,
            "part_index": 0,
            "reaction_id": str(uuid.uuid4()),
            "reaction_type": kind,
            "custom_emoji": custom_emoji,
            "is_from_me": False,
            "from_handle": {"handle": sender, "is_me": False},
            "service": "iMessage",
        }
        return self._post(webhook_url, "reaction.added", data, SECRET)

    def message(self, message_id):
        return next((m for m in self._threads.get(message_id, []) if m["id"] == message_id), None)

    def _post(self, webhook_url, event_type, data, secret):
        payload = {"webhook_version": "2026-02-03", "event_type": event_type, "data": data}
        body = json.dumps(payload).encode()
        timestamp = str(int(time.time()))
        event_id = str(uuid.uuid4())
        key = base64.b64decode(secret.removeprefix("whsec_"))
        digest = hmac.new(key, f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
        headers = {
            "Content-Type": "application/json",
            "webhook-id": event_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": "v1," + base64.b64encode(digest).decode(),
        }
        request = urllib.request.Request(webhook_url, body, headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as error:
            with error:
                return error.code

    def answer(self, method, path, body):
        """The API's answer to one call: a status and a JSON body. None closes the connection."""
        path, _, _query = path.partition("?")
        if (method, path) == ("GET", "/v3/phone_numbers"):
            return 200, {"phone_numbers": [{"id": str(uuid.uuid4()), "phone_number": n} for n in (LINE, OTHER_LINE)]}
        thread = re.fullmatch(r"/v3/messages/([^/]+)/thread", path)
        if method == "GET" and thread:
            messages = self._threads.get(thread[1])
            return (200, {"messages": messages[::-1]}) if messages else (404, {"error": "no such message"})
        single = re.fullmatch(r"/v3/messages/([^/]+)(/reactions)?", path)
        if single:
            message = self.message(single[1])
            if not message:
                return 404, {"error": "no such message"}
            if method == "GET" and not single[2]:
                return 200, message
            if method == "POST" and single[2]:
                return self._react(message["parts"][0]["reactions"], body)
        chat, _, action = path.removeprefix("/v3/chats/").partition("/")
        if chat not in self._chats:
            return 404, {"error": "no such chat"}
        if method == "GET" and not action:
            return 200, {"id": chat, "is_group": self._chats[chat]["is_group"]}
        if (method, action) in {("POST", "typing"), ("DELETE", "typing"), ("POST", "read")}:
            return 204, None
        if (method, action) == ("POST", "messages"):
            return self._send(chat, body["message"])
        return 404, {"error": "no such call"}

    def _react(self, reactions, body):
        kind, emoji = body["type"], body.get("custom_emoji")
        if kind not in {"love", "like", "dislike", "laugh", "emphasize", "question", "custom"}:
            return 400, {"error": "no such reaction"}
        if (kind == "custom") != bool(emoji):
            return 400, {"error": "custom_emoji goes with type custom, and only with that"}
        mine = [r for r in reactions if r["is_me"]]
        if body["operation"] == "remove" and [(r["type"], r["custom_emoji"]) for r in mine] != [(kind, emoji)]:
            return 400, {"error": "no such reaction to remove"}
        for reaction in mine:  # one per person
            reactions.remove(reaction)
        if body["operation"] == "add":
            reactions.append({"is_me": True, "handle": {"handle": LINE}, "type": kind, "custom_emoji": emoji})
        return 202, {"status": "accepted"}

    def _send(self, chat, message):
        for part in message["parts"] or [{}]:
            if not part.get({"text": "value", "media": "url"}.get(part.get("type"))):
                return 400, {"error": "a part must be text with a value or media with a url"}
        replied_to = (message.get("reply_to") or {}).get("message_id")
        if replied_to and replied_to not in self._threads:
            return 404, {"error": "no such message to reply to"}
        text = "".join(part.get("value", "") for part in message["parts"])
        key = (chat, message.get("idempotency_key") or uuid.uuid4())
        with self._lock:
            if key not in self._keys:
                self._keys[key] = str(uuid.uuid4())
                self.sent.append({"chat": chat, "text": text, "id": self._keys[key]})
                thread = self._threads.get(replied_to, [])
                parts = [{**part, "reactions": []} for part in message["parts"]]
                thread.append({"id": self._keys[key], "chat_id": chat, "is_from_me": True, "parts": parts})
                self._threads[self._keys[key]] = thread
            if self.lose_answer_to and self.lose_answer_to in text:
                self.lose_answer_to = None
                return None
        time.sleep(self.send_seconds)
        return 202, {"chat_id": chat, "message": {"id": self._keys[key], "parts": message["parts"]}}


class _Handler(BaseHTTPRequestHandler):
    fakes: Fakes

    def log_message(self, *_args):
        pass

    def _handle(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
        if self.path.startswith("/model/"):
            return self._model(body)
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            answer = 401, {"error": "unauthorized"}
        else:
            answer = self.fakes.answer(self.command, self.path, body)
        status = answer[0] if answer else None
        self.fakes.calls.append({"method": self.command, "path": self.path, "status": status, "body": body})
        if answer is None:
            self.close_connection = True
            return None
        return self._reply(status, answer[1])

    do_GET = do_POST = do_DELETE = _handle

    def _reply(self, status, body, content_type="application/json"):
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        if data:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):  # Hermes hangs up when a newer text comes in
            self.wfile.write(data)

    def _model(self, body):
        """Answers "Reply to #name", with the last #name in the person's message.

        A message with "linq_react {...}" makes it call that tool with these arguments first.
        A 🤐 reaction gets NO_REPLY.
        """
        if not self.path.endswith("/chat/completions"):
            return self._reply(404, {"error": "no such call"})
        prompt = next((m["content"] for m in reversed(body["messages"]) if m["role"] == "user"), "")
        if not isinstance(prompt, str):
            prompt = " ".join(part.get("text", "") for part in prompt)
        self.fakes.prompts.append(prompt)
        if body.get("tools"):  # else Hermes asks for something of its own, such as a title for the chat
            self.fakes.system = str([m["content"] for m in body["messages"] if m["role"] == "system"])
        if "take your time" in prompt:
            self.fakes.finish.wait(60)
        name = (re.findall(r"#[\w-]+", prompt) or ["nothing"])[-1]
        silent = prompt.endswith("reaction:added:🤐")
        message = {"role": "assistant", "content": "NO_REPLY" if silent else f"Reply to {name}"}
        reason = "stop"
        wanted = re.search(r"linq_react (\{.*?\})", prompt)
        if wanted and body["messages"][-1]["role"] != "tool":
            # Hermes doesn't offer a plugin's tool itself, but tool_call, which calls it.
            arguments = {"calls": [{"name": "linq_react", "arguments": json.loads(wanted[1])}]}
            call = {"name": "tool_call", "arguments": json.dumps(arguments)}
            call = {"index": 0, "id": f"call_{uuid.uuid4().hex}", "type": "function", "function": call}
            message, reason = {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
        answer = {"id": "fake", "created": 0, "model": "fake"}
        if not body.get("stream"):
            usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
            choices = [{"index": 0, "message": message, "finish_reason": reason}]
            return self._reply(200, {**answer, "object": "chat.completion", "choices": choices, "usage": usage})
        lines = []
        for delta, finish in ((message, None), ({}, reason)):
            choices = [{"index": 0, "delta": delta, "finish_reason": finish}]
            lines.append("data: " + json.dumps({**answer, "object": "chat.completion.chunk", "choices": choices}))
        return self._reply(200, "\n\n".join([*lines, "data: [DONE]", ""]).encode(), "text/event-stream")
