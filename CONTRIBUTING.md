# Contributing

You don't need a Linq account, a phone or any keys to work on this plugin. The tests use a fake Linq API and a fake model.

## Set up

You need Python 3.11 or newer, and Docker for the tests that need Hermes. The plugin has no packages to install.

## Test your change

| Command | What it does | Time |
| --- | --- | --- |
| `python3 -m unittest discover -s tests` | The unit tests that don't need Hermes. The others are skipped | seconds |
| `tests/run.sh` | Everything, in Hermes' own Docker image: all unit tests, and the plugin in a running Hermes gateway | about a minute, after the first download of 1.4 GB |
| `pipx run ruff==0.17.8 check .` | Lint. It needs [pipx](https://pipx.pypa.io) | seconds |

`tests/run.sh minimum` uses the oldest Hermes the plugin supports, `tests/run.sh latest` the newest release, and `tests/run.sh 1.1.0` that version. While you work on one behavior, run only the gateway tests whose name contains some text:

```bash
tests/run.sh pinned group
```

The gateway's log and every call to the fake Linq API are in `logs` afterwards.

Where to add a test:

- **One function or decision:** `tests/test_*.py`.
- **Something a person would notice**, such as a reply that is missing, sent twice or sent to the wrong chat: `tests/gateway/test_gateway.py`. Give each test its own people and chat. To show that nothing happened, use `assert_ignored`, which waits for the reply to a newer message, and not a fixed time.
- **Another Linq API call:** add it to `tests/gateway/fakes.py`, as the [API reference](https://docs.linqapp.com/channel/imessage/) describes it.

A bug fix should come with a test that fails without the fix.

## Open a pull request

Name it like `fix(gateway): keep messages in order`. Say what changed, why and how.

GitHub then runs every test on two versions of Hermes: the oldest one the plugin supports and the one in `tests/run.sh`. If this is your first contribution, a maintainer has to approve the run. When a gateway test fails, its logs are attached to the run as `gateway-…`.

This repository is public. Don't put real phone numbers, messages, tokens or webhook secrets in code, tests, logs or issues. Use numbers like `+12025550100`.

## For maintainers

- The checks also run every night on the newest Hermes release. When only that job fails, Hermes changed and not the plugin. GitHub turns this run off when the repository is quiet for 60 days. Turn it on again in the Actions tab.
- When you move to a newer Hermes, change `pinned` in `tests/run.sh`. The oldest supported version is `requires_hermes` in `plugin.yaml`. The checks read it there, and an older Hermes refuses to load the plugin. Change the README too.
- The tests can't prove real delivery. Before a release, install the plugin in Hermes with a real Linq number, and check on an iPhone:
  1. Send a text. One reply arrives in the same chat, after a read receipt and a typing indicator.
  2. Send a photo and ask what is in it. Ask the agent to send you a picture.
  3. Send `/status`.
  4. Text from a number that is not in `LINQ_ALLOWED_USERS`. Nothing comes back, and the message doesn't show as read.
  5. Add the number to a group. Send a plain message, which gets no reply. Then mention the agent, and reply to its answer. Each gets one reply.
  6. Ask the agent to react to your text, and then to remove the reaction. React to one of its messages, and ask what you reacted with.
  7. Restart the gateway, and send another text.
