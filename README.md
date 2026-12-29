# hermes-linq-plugin

A **Linq iMessage** gateway adapter for [Hermes Agent](https://github.com/NousResearch/hermes-agent).
Send and receive real iMessage "blue bubbles" through the hosted
[Linq](https://linqapp.com) partner API — **no Mac and no BlueBubbles server
required**.

This is the Hermes counterpart to the
[OpenClaw Linq channel plugin](https://github.com/linq-team/openclaw-linq-plugin):
same Linq Blue v3 API, ported to Hermes' Python gateway/platform plugin system.
It sits alongside Hermes' bundled **BlueBubbles** and **Photon** iMessage
channels as a third independent way to reach iMessage.

## How it compares to the other iMessage channels

| | BlueBubbles | Photon | **Linq (this plugin)** |
|---|---|---|---|
| Requires a Mac | ✅ yes | ❌ no | ❌ no |
| Outbound transport | BlueBubbles REST | Node `spectrum-ts` **sidecar** | **direct Linq REST** |
| Inbound transport | webhook | signed webhook | **signed webhook** |
| Extra runtime deps | BlueBubbles server | Node 18+ | none beyond Hermes |

Because Linq exposes a public send endpoint, this adapter needs **no Node
sidecar** — every outbound message, typing indicator, and read receipt is a
direct `httpx` call.

## Installation

```bash
hermes plugins install linq-team/hermes-linq-plugin --enable
```

It needs Hermes 1.0.8 or newer, which already includes the packages the plugin
uses. Every change is tested on 1.0.8 and on 1.1.1.

## Setup

Run the one-time setup (stores your token + from-phone in `~/.hermes/auth.json`):

```bash
hermes linq setup
```

You'll be asked for:

1. **Linq API token** — from your [linqapp.com](https://linqapp.com) dashboard
   (or set `LINQ_API_TOKEN` in your environment instead).
2. **From-phone** (optional) — the Linq number this agent sends from, in E.164
   (`+15551234567`). Only needed to pin a multi-number account to one line.

Linq also surfaces in the unified wizard:

```bash
hermes gateway setup        # pick "Linq iMessage"
```

### Register the inbound webhook

Linq delivers inbound iMessages as webhooks. Point your Linq dashboard at the
gateway's public URL:

```bash
hermes linq webhook show --public-url https://your-public-host
# → register  https://your-public-host/linq/webhook?version=2026-02-03  in the Linq dashboard
```

Choose the events `message.received` and `reaction.added`. A webhook from before
the plugin handled reactions lacks the second one: without it everything else
works, but the agent doesn't see reactions. Add it in the dashboard, or through the
[API](https://docs.linqapp.com/channel/imessage/guides/webhooks) by sending the
whole new list as `subscribed_events` to `PUT /v3/webhook-subscriptions/{id}`.

The adapter accepts both Linq webhook payload versions, `2025-01-01` and
`2026-02-03`, and tells them apart by the `webhook_version` field on each
payload. We recommend keeping `?version=2026-02-03` on the URL: without it,
Linq uses the latest version at the time the subscription is created, so
recreating a subscription later could switch its payload format.

Then add the signing secret the dashboard gives you, and the people who may
text the agent, to `~/.hermes/.env`:

```bash
LINQ_WEBHOOK_SECRET=<secret-from-linq-dashboard>
LINQ_ALLOWED_USERS=+15551234567,+15557654321
```

The adapter doesn't start without the secret, because anyone who finds the
webhook URL could then pose as an allowed sender.

### Start the gateway

```bash
hermes gateway run
```

Until there is a home channel, the place for cron results and notices, Hermes
texts each new person a note about it. Text `/sethome` to the agent to set one,
or set `LINQ_HOME_CHANNEL`.

Verify any time with:

```bash
hermes linq status     # credential state + live connectivity probe
```

## Configuration

Everything is configurable by environment variable, by `~/.hermes/config.yaml`,
or in `~/.hermes/auth.json`. For the token, the from-phone, the webhook secret and
the API base, the order is **env → config.yaml → auth.json**. For the webhook
port, path and bind address, read receipts and the mention settings,
`config.yaml` wins over the environment.

### `config.yaml`

```yaml
platforms:
  linq:
    enabled: true
    extra:
      from_phone: "+15551234567"
      webhook_port: 8790
      webhook_path: /linq/webhook
      send_read_receipts: true
      require_mention: true
      mention_patterns:
        - '(?<![\w@])@?hermes\b[,:\-]?'
```

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `LINQ_API_TOKEN` | — | **Required.** Linq partner API bearer token |
| `LINQ_FROM_PHONE` | — | Pin a multi-number account to one Linq line (E.164) |
| `LINQ_WEBHOOK_SECRET` | — | **Required.** Signing secret of your webhook in the Linq dashboard |
| `LINQ_WEBHOOK_PORT` | `8790` | Local webhook listener port |
| `LINQ_WEBHOOK_PATH` | `/linq/webhook` | Local webhook listener path |
| `LINQ_WEBHOOK_BIND` | `0.0.0.0` | Webhook listener bind address |
| `LINQ_API_BASE` | `https://api.linqapp.com/api/partner/v3` | Linq API base URL |
| `LINQ_SEND_READ_RECEIPTS` | `true` | Send read receipts to allowed senders |
| `LINQ_ALLOWED_USERS` | — | Comma-separated allowlist of E.164 senders |
| `LINQ_ALLOW_ALL_USERS` | `false` | Allow any sender (dev only) |
| `LINQ_REQUIRE_MENTION` | `true` | In a group, answer only messages meant for the agent |
| `LINQ_MENTION_PATTERNS` | Hermes wake words | Regexes that count as a mention in a group |
| `LINQ_HOME_CHANNEL` | — | Default chat id for cron / notification delivery |

## Authorization

The gateway denies unknown senders by default. Authorize them one of two ways:

1. **Allowlist** — set `LINQ_ALLOWED_USERS=+15551234567,+15557654321`. Anyone
   else gets no reply, read receipt or typing indicator.
2. **DM pairing** — with no allowlist, a new sender gets a code. Approve it:
   ```bash
   hermes pairing approve linq <CODE>
   ```

Set `LINQ_ALLOW_ALL_USERS=true` only for local development.

## Group chats

Add the agent's number to a group in iMessage. It answers a message when both
are true:

- **The allowlist names the sender**, in `LINQ_ALLOWED_USERS` or
  `GATEWAY_ALLOWED_USERS`. Without those two, it is `group_allow_from`, or else
  `allowed_users`, under `platforms.linq.extra` in `config.yaml`. `*`,
  `LINQ_ALLOW_ALL_USERS` and an approved pairing open direct messages only. One
  exception: when `LINQ_ALLOWED_USERS` is set, Hermes adds each person whose
  pairing you approve to it, which also lets them use the agent in groups.
- **The message is for the agent**: an iMessage mention of its number, a wake
  word ("hermes", or your `mention_patterns`), or a reply in a thread where the
  agent wrote one of the last 100 messages. Set `require_mention: false` to answer everything these people
  write.

It never answers another number of the same Linq account.

## Reactions

- **The agent reacts.** Its `linq_react` tool puts any emoji on the person's
  newest message, or on one it reacted to before, and can change or remove it.
  ❤️ 👍 👎 😂 ‼️ ❓ are iMessage's own tapbacks. It still answers with a text too:
  Hermes expects one.
- **People react to the agent.** When someone reacts to one of its messages, the
  agent gets `reaction:added:👍` with the text of that message, and may answer.
  In a group this needs no mention, but the allowlist must name the person. A
  reaction doesn't interrupt the agent: it waits until the agent is done.

It never reacts by itself, for example to show that it is working. The agent
doesn't see reactions to other people's messages, removed reactions, stickers or
image tapbacks, and can't send stickers or image tapbacks.

## Features

- Real iMessage blue bubbles via the Linq API — no Mac
- Inbound via HMAC-SHA256 signed webhooks (replay-protected, 5-min drift window)
- Repeated webhooks are answered once, and a retried send arrives once
- Outbound text + media-by-URL, typing indicators, read receipts
- Reactions (tapbacks), both ways
- Inbound image attachments downloaded locally for the vision tools
- Group chats, for people on the allowlist who mention the agent or reply to it
- E.164 phone numbers treated as PII and redacted before reaching the LLM
- Cron / `send_message` delivery, including out-of-process (`standalone_sender`)
- Unified `hermes gateway setup` onboarding + a dedicated `hermes linq` CLI

## Architecture

```
Inbound:   iMessage → Linq → signed webhook → aiohttp listener → MessageEvent → agent
Outbound:  agent → LinqClient (httpx) → Linq REST API → iMessage
```

- `adapter.py` — `LinqAdapter(BasePlatformAdapter)`, the webhook server, and the
  `register(ctx)` plugin entry point.
- `linq_api.py` — async Linq REST client (send / typing / read / reaction / probe).
- `signing.py` — dependency-free webhook-signature verification, mention gating,
  and payload parsing (unit-tested in isolation).
- `auth.py` — credential storage in `~/.hermes/auth.json`.
- `cli.py` — `hermes linq {setup,status,probe,webhook show}`.

## Development

[CONTRIBUTING.md](CONTRIBUTING.md) explains how to test and send a change. No
Linq account is needed.

## Notes / assumptions to confirm against a live account

- **Outbound media.** Linq sends media by **public URL**, not multipart upload,
  so `send_image` forwards a URL and the standalone/cron path skips local files
  with a logged note. If your Linq plan offers an upload endpoint, wire it into
  `LinqClient.send_message`.

## License

MIT — see [LICENSE](./LICENSE).
