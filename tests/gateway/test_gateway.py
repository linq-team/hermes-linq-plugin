"""The plugin in a real Hermes gateway, with a fake Linq API and a fake model.

Run it with tests/run.sh, which starts it inside Hermes' own Docker image.
"""
import itertools
import json
import os
import shutil
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from fakes import LINE, OTHER_LINE, SECRET, TOKEN, Fakes

PLUGIN = Path(__file__).resolve().parents[2]
LOGS = Path(os.environ.get("LOGS", "/tmp"))
HERMES_HOME = Path(os.environ["HERMES_HOME"])
STRANGER = "+12025550199"
PEOPLE = [f"+120255501{n}" for n in range(10, 60)]
people = iter(PEOPLE)
numbers = itertools.count(1)


def run(*command, cwd=None):
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=240, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise AssertionError(f"{' '.join(command)} failed\n{result.stdout}{result.stderr}")
    return result.stdout


def wait_for(what, check, timeout=60):  # the first answer is slow on a busy machine
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found := check():
            return found
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fakes = Fakes()
        cls.addClassCleanup(cls.fakes.close)
        cls.addClassCleanup(cls.save_calls)
        cls.install()
        log = (LOGS / "gateway.log").open("w")
        cls.addClassCleanup(log.close)
        cls.gateway = subprocess.Popen(["hermes", "gateway", "run"], stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        cls.addClassCleanup(cls.stop_gateway)
        wait_for("the gateway to start", cls.is_ready, timeout=90)

    @classmethod
    def install(cls):
        """The steps of the README, with this checkout in place of the GitHub repository."""
        source = Path("/tmp/hermes-linq-plugin")
        shutil.copytree(PLUGIN, source, ignore=shutil.ignore_patterns(".git", "__pycache__", "logs"))
        run("git", "init", "-q", cwd=source)
        run("git", "add", "-A", cwd=source)
        run("git", "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "test", cwd=source)
        run("hermes", "plugins", "install", source.as_uri(), "--enable")
        model = {"default": "fake", "provider": "custom", "base_url": cls.fakes.url + "/model", "api_key": "fake"}
        for key, value in model.items():
            run("hermes", "config", "set", f"model.{key}", value)
        run("hermes", "linq", "setup", "--token", TOKEN, "--phone", LINE)
        shown = run("hermes", "linq", "webhook", "show", "--public-url", "http://127.0.0.1:8790")
        cls.webhook_url = next(word for word in shown.split() if word.startswith("http://127.0.0.1:8790"))
        settings = {
            "LINQ_API_BASE": cls.fakes.url + "/v3",
            "LINQ_WEBHOOK_SECRET": SECRET,
            # OTHER_LINE is here to check that the agent ignores its own account even then.
            "LINQ_ALLOWED_USERS": ",".join([*PEOPLE, OTHER_LINE]),
            # Without a home channel, Hermes texts every new person a note about it.
            "LINQ_HOME_CHANNEL": "00000000-0000-0000-0000-000000000000",
        }
        with (HERMES_HOME / ".env").open("a") as env:
            env.write("\n" + "".join(f"{name}={value}\n" for name, value in settings.items()))

    @classmethod
    def is_ready(cls):
        if cls.gateway.poll() is not None:
            raise AssertionError(f"the gateway stopped; see {LOGS / 'gateway.log'}")
        try:
            with urllib.request.urlopen("http://127.0.0.1:8790/healthz", timeout=2) as response:
                return response.status == 200
        except (urllib.error.URLError, OSError):
            return False

    @classmethod
    def stop_gateway(cls):
        cls.gateway.terminate()
        try:
            cls.gateway.wait(20)
        except subprocess.TimeoutExpired:
            cls.gateway.kill()
            cls.gateway.wait()

    @classmethod
    def save_calls(cls):
        record = {"calls": cls.fakes.calls, "sent": cls.fakes.sent, "prompts": cls.fakes.prompts}
        (LOGS / "calls.json").write_text(json.dumps(record, indent=2))

    # -- what people do, and what they see

    def text(self, chat, sender, words="", *, status=200, **options):
        """Send a text that ends in its own #name. Returns the name and the message id."""
        name = f"#text{next(numbers)}-"
        got, message_id = self.fakes.deliver(self.webhook_url, chat, sender, f"{words} {name}".strip(), **options)
        self.assertEqual(got, status, f"the plugin's answer to the webhook of {name}")
        return name, message_id

    def sent_to(self, chat):
        return [message["text"] for message in list(self.fakes.sent) if message["chat"] == chat]

    def wait_for_reply(self, chat, name):
        wait_for(f"the reply to {name}", lambda: f"Reply to {name}" in self.sent_to(chat))

    def settle(self):
        """Wait until the gateway has handled a newer message, in a chat of its own."""
        person = next(people)
        chat = self.fakes.chat(person)
        name, _ = self.text(chat, person)
        self.wait_for_reply(chat, name)

    def assert_ignored(self, chat, name):
        before = self.sent_to(chat)
        self.settle()
        self.assertEqual(self.sent_to(chat), before)
        self.assertFalse([prompt for prompt in self.fakes.prompts if name in prompt], "the agent got the message")

    def calls_about(self, chat):
        return [(call["method"], call["path"]) for call in self.fakes.calls if chat in call["path"]]

    # -- direct messages

    def test_a_text_gets_one_reply(self):
        person = next(people)
        chat = self.fakes.chat(person)
        name, _ = self.text(chat, person, "Hello")
        self.wait_for_reply(chat, name)
        self.settle()
        self.assertEqual(self.sent_to(chat), [f"Reply to {name}"])
        self.assertIn(("POST", f"/v3/chats/{chat}/typing"), self.calls_about(chat))
        self.assertIn(("POST", f"/v3/chats/{chat}/read"), self.calls_about(chat))
        failed = [call for call in self.fakes.calls if chat in call["path"] and call["status"] >= 300]
        self.assertEqual(failed, [])

    def test_a_bad_signature_is_refused(self):
        person = next(people)
        chat = self.fakes.chat(person)
        name, _ = self.text(chat, person, status=401, secret="whsec_d3Jvbmc=")
        self.assert_ignored(chat, name)
        self.assertEqual(self.calls_about(chat), [])

    def test_a_stranger_gets_nothing(self):
        chat = self.fakes.chat(STRANGER)
        name, _ = self.text(chat, STRANGER, "Hello")
        self.assert_ignored(chat, name)
        self.assertEqual(self.calls_about(chat), [], "a stranger must not see a read receipt or typing indicator")

    def test_a_send_whose_answer_is_lost_arrives_once(self):
        person = next(people)
        chat = self.fakes.chat(person)
        self.fakes.lose_answer_to = "Reply to"
        name, _ = self.text(chat, person)
        sends = ("POST", f"/v3/chats/{chat}/messages")
        wait_for("a second attempt", lambda: self.calls_about(chat).count(sends) > 1)
        self.settle()
        self.assertEqual(self.sent_to(chat), [f"Reply to {name}"])

    # -- reactions

    def react_to_reply(self, chat, sender, name, kind="like", custom_emoji=None):
        """React to the agent's reply to a text."""
        reply = next(m for m in self.fakes.sent if m["chat"] == chat and m["text"] == f"Reply to {name}")
        status = self.fakes.deliver_reaction(self.webhook_url, reply["id"], sender, kind, custom_emoji)
        self.assertEqual(status, 200, "the plugin's answer to the webhook of a reaction")

    def reaction_prompts(self, name):
        return [prompt for prompt in list(self.fakes.prompts) if "reaction:added:" in prompt and name in prompt]

    def reactions_to(self, message_id):
        reactions = self.fakes.message(message_id)["parts"][0]["reactions"]
        return [(reaction["type"], reaction["custom_emoji"]) for reaction in reactions]

    def test_the_agent_sets_changes_and_removes_a_reaction(self):
        person = next(people)
        chat = self.fakes.chat(person)
        name, message_id = self.text(chat, person, 'linq_react {"emoji": "❤️"}')
        self.wait_for_reply(chat, name)
        self.assertEqual(self.reactions_to(message_id), [("love", None)])
        self.assertIn("call the linq_react tool", self.fakes.system, "Hermes must tell the agent about the tool")
        for emoji, expected in (("🎉", [("custom", "🎉")]), ("", [])):
            arguments = json.dumps({"emoji": emoji, "message_id": message_id}, ensure_ascii=False)
            name, _ = self.text(chat, person, f"linq_react {arguments}")
            self.wait_for_reply(chat, name)
            self.assertEqual(self.reactions_to(message_id), expected)

    def test_the_agent_may_leave_a_reaction_unanswered(self):
        person = next(people)
        chat = self.fakes.chat(person)
        name, _ = self.text(chat, person)
        self.wait_for_reply(chat, name)
        for times in (1, 2):  # set, removed and set again
            self.react_to_reply(chat, person, name, "custom", "🤐")
            wait_for("the reaction", lambda: len(self.reaction_prompts(name)) == times)
        self.settle()
        self.assertEqual(self.sent_to(chat), [f"Reply to {name}"])

    def start_long_work(self, chat, person):
        self.fakes.finish.clear()
        self.addCleanup(self.fakes.finish.set)
        name, message_id = self.text(chat, person, "take your time")
        wait_for("the work to start", lambda: any(name in prompt for prompt in list(self.fakes.prompts)))
        return name, message_id

    def test_a_reaction_does_not_interrupt_the_agent(self):
        person = next(people)
        chat = self.fakes.chat(person)
        first, _ = self.text(chat, person)
        self.wait_for_reply(chat, first)
        work, _ = self.start_long_work(chat, person)
        self.react_to_reply(chat, person, first, "custom", "🤐")
        self.settle()
        self.assertEqual(self.reaction_prompts(first), [])
        self.fakes.finish.set()
        self.wait_for_reply(chat, work)
        wait_for("the reaction", lambda: self.reaction_prompts(first))
        self.settle()
        self.assertEqual(self.sent_to(chat), [f"Reply to {first}", f"Reply to {work}"])

    def test_a_reaction_does_not_interrupt_a_text_sent_while_a_turn_closes(self):
        person = next(people)
        chat = self.fakes.chat(person)
        self.fakes.send_seconds = 1
        self.addCleanup(setattr, self.fakes, "send_seconds", 0)
        first, _ = self.text(chat, person)
        self.wait_for_reply(chat, first)
        work, _ = self.start_long_work(chat, person)
        time.sleep(1.5)  # by now the first turn is closed
        self.react_to_reply(chat, person, first)
        time.sleep(1)
        self.assertEqual(self.reaction_prompts(first), [])
        self.fakes.finish.set()
        self.wait_for_reply(chat, work)
        wait_for("the reaction", lambda: self.reaction_prompts(first))

    def test_reactions_that_wait_arrive_in_order(self):
        person = next(people)
        chat = self.fakes.chat(person)
        first, _ = self.text(chat, person)
        self.wait_for_reply(chat, first)
        work, _ = self.start_long_work(chat, person)
        for kind in ("like", "love", "laugh"):
            self.react_to_reply(chat, person, first, kind)
            time.sleep(0.4)
        self.fakes.finish.set()
        wait_for("the reactions", lambda: len(self.reaction_prompts(first)) == 3)
        self.settle()
        self.assertEqual([prompt[-1] for prompt in self.reaction_prompts(first)], ["👍", "\ufe0f", "😂"])
        self.assertEqual(self.sent_to(chat), [f"Reply to {name}" for name in (first, work, first, first, first)])

    def test_the_agent_reacts_to_the_newest_message(self):
        person = next(people)
        chat = self.fakes.chat(person)
        _, old_id = self.start_long_work(chat, person)
        name, new_id = self.text(chat, person, 'linq_react {"emoji": "👍"}')
        time.sleep(1)
        self.fakes.finish.set()
        self.wait_for_reply(chat, name)
        self.assertEqual((self.reactions_to(old_id), self.reactions_to(new_id)), ([], [("like", None)]))

    def test_the_agent_cannot_react_in_another_chat(self):
        ann, ben = next(people), next(people)
        anns, bens = self.fakes.chat(ann), self.fakes.chat(ben)
        first, message_id = self.text(anns, ann)
        self.wait_for_reply(anns, first)
        name, _ = self.text(bens, ben, "linq_react " + json.dumps({"emoji": "👍", "message_id": message_id}))
        self.wait_for_reply(bens, name)
        self.assertEqual(self.reactions_to(message_id), [])

    def test_the_agent_gets_reactions_to_its_own_messages(self):
        ann, ben = next(people), next(people)
        for chat, mention in ((self.fakes.chat(ann), False), (self.fakes.chat(ann, ben), True)):
            with self.subTest(group=mention):
                name, message_id = self.text(chat, ann, "Agent hi", mention=mention)
                self.wait_for_reply(chat, name)
                # To Ann's message, then to the agent's.
                self.assertEqual(self.fakes.deliver_reaction(self.webhook_url, message_id, ann, "laugh"), 200)
                self.react_to_reply(chat, ann, name, "custom", "🎉")
                wait_for("the reaction", lambda: self.reaction_prompts(name))
                self.settle()
                [prompt] = self.reaction_prompts(name)
                self.assertTrue(prompt.rstrip().endswith("reaction:added:🎉"), prompt)
                failed = [call for call in self.fakes.calls if chat in call["path"] and call["status"] >= 300]
                self.assertEqual(failed, [])

    def test_a_reaction_from_a_stranger_is_ignored(self):
        group = self.fakes.chat(ann := next(people), STRANGER)
        name, _ = self.text(group, ann, "Agent hi", mention=True)
        self.wait_for_reply(group, name)
        self.react_to_reply(group, STRANGER, name)
        self.settle()
        self.assertEqual(self.reaction_prompts(name), [])
        self.assertEqual(self.sent_to(group), [f"Reply to {name}"])

    # -- groups

    def test_a_group_gets_an_answer_only_when_the_agent_is_addressed(self):
        ann, ben = next(people), next(people)
        group = self.fakes.chat(ann, ben)
        plain, plain_id = self.text(group, ann, "Lunch?")
        self.assert_ignored(group, plain)
        to_ann, _ = self.text(group, ben, "Yes", reply_to=plain_id)
        self.assert_ignored(group, to_ann)

        mention, _ = self.text(group, ann, "Agent hi", mention=True)
        self.wait_for_reply(group, mention)
        wake_word, _ = self.text(group, ben, "Hermes, hi")
        self.wait_for_reply(group, wake_word)
        self.settle()
        self.assertEqual(self.sent_to(group), [f"Reply to {mention}", f"Reply to {wake_word}"])

    def test_a_group_reply_in_a_thread_with_the_agent_is_answered(self):
        ann, ben = next(people), next(people)
        group = self.fakes.chat(ann, ben)
        first, first_id = self.text(group, ann, "Agent hi", mention=True)
        self.wait_for_reply(group, first)
        # The thread starts with Ann's message, so Ben's reply points at that one.
        second, _ = self.text(group, ben, "And me?", reply_to=first_id)
        self.wait_for_reply(group, second)
        self.settle()
        self.assertEqual(self.sent_to(group), [f"Reply to {first}", f"Reply to {second}"])

    def test_a_group_ignores_a_stranger_and_the_accounts_own_numbers(self):
        for sender in (STRANGER, OTHER_LINE):
            with self.subTest(sender=sender):
                group = self.fakes.chat(next(people), sender)
                name, _ = self.text(group, sender, "Agent hi", mention=True)
                self.assert_ignored(group, name)
                self.assertEqual(self.calls_about(group), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
