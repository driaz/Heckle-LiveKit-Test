"""Offline regression tests. Run with python3 -B -m unittest."""

import asyncio
import json
import sys
import unittest
from collections import defaultdict
from contextlib import asynccontextmanager
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


class FakeAgent:
    default = SimpleNamespace()

    def __init__(self, instructions):
        self.instructions = instructions


class FakeChatContext(SimpleNamespace):
    def __init__(self):
        super().__init__(items=[])

    def add_message(self, *, role, content):
        if isinstance(content, str):
            content = [content]
        self.items.append(SimpleNamespace(type="message", role=role, content=content))


def fake_livekit():
    modules = {
        name: ModuleType(name)
        for name in ("livekit", "livekit.agents", "livekit.agents.voice", "livekit.plugins")
    }
    modules["livekit"].rtc = SimpleNamespace()
    for name in ("Agent", "AgentSession", "JobContext", "WorkerOptions", "cli"):
        setattr(modules["livekit.agents"], name, object)
    modules["livekit.agents"].Agent = FakeAgent
    modules["livekit.agents"].llm = SimpleNamespace(ChatContext=FakeChatContext)
    modules["livekit.agents.voice"].room_io = SimpleNamespace()
    for name in ("anthropic", "elevenlabs", "runway"):
        setattr(modules["livekit.plugins"], name, SimpleNamespace())
    return modules


with patch.dict(sys.modules, fake_livekit()), \
        patch.dict("os.environ", {"HECKLE_LLM_MODEL": "", "HECKLE_LLM_MODEL_BIG": ""}):
    import agent


def packet(kind, **fields):
    return json.dumps({"t": kind, **fields}).encode()


SHORT = " Use 8 words or fewer."
FRESH = " Never reuse wording from your earlier star or loss lines."
OUTCOME = " Use 15 words or fewer."
FALL = dict(run=2, at="<area>", lost=1, hearts=3, n=2, here=2)
KNOCKOFF = dict(run=2, at="<area>", lost=0, hearts=3, n=3, here=1, by="puffball")
KNOCKOFF_LINE = "The player was knocked off by puffball at <area>."
HIT = dict(run=2, by="puffball", hearts=2)
STOMP = dict(run=2, on="grumpy cube", beaten=True)
TAIL = dict(run=2, on="angry dumpling", beaten=True)
LOSS = dict(run=2, cause="hit", by="puffball", secs=41, coins=12, beaten=3)
STAR = dict(run=2, secs=62, hearts=2, coins=18, beaten=4)


class Descriptions(unittest.TestCase):
    def line(self, kind, **fields):
        ev = agent.parse_event(packet(kind, **fields))
        self.assertIsNotNone(ev)
        return agent.describe(ev)

    def test_game_packets(self):
        self.assertIsNone(self.line("run", run=2))
        self.assertEqual(self.line("fall", **FALL),
                         "The player fell at <area> (2 falls at this spot).")
        self.assertEqual(self.line("hit", **HIT),
                         "The player was hit by puffball (2 hearts left).")
        self.assertEqual(self.line("stomp", **STOMP),
                         "The player stomped on grumpy cube and beat it.")
        self.assertEqual(self.line("tail", **TAIL),
                         "The player hit angry dumpling with their tail and beat it.")
        self.assertEqual(self.line("out_of_hearts", **LOSS),
                         "The player ran out of hearts and lost the run (12 coins). Gloat." + FRESH)
        self.assertEqual(self.line("star", **STAR),
                         "The player got the star and won the run (2 hearts left). "
                         "Total meltdown. You can ignore the number." + FRESH)

    def test_outcomes_rotate_one_present_stat_by_run(self):
        for kind, example, cycle in (
            ("star", STAR, ["62 seconds", "2 hearts left", "18 coins", "4 enemies beaten"]),
            ("out_of_hearts", LOSS, ["41 seconds", "12 coins", "3 enemies beaten"]),
        ):
            for run, stat in enumerate(cycle * 2, 1):
                with self.subTest(kind=kind, run=run):
                    line = self.line(kind, **{**example, "run": run})
                    self.assertIn("(" + stat + ")", line)
                    self.assertEqual(sum(fact in line for fact in cycle), 1)
                    self.assertNotIn("puffball", line)
                    self.assertTrue(line.endswith(FRESH))
                    if kind == "star":
                        self.assertIn("You can ignore the number.", line)
        self.assertNotIn("number", self.line("star"))
        self.assertIn("(1 enemy beaten)", self.line("star", run=2, secs=2, hearts=None,
                                                     coins=True, beaten=1))
        self.assertNotIn("(", self.line("out_of_hearts", cause="fall", at="Hill"))

    def test_fall_only_adds_last_heart_or_repeat_at_this_spot(self):
        fields = dict(at="Bridge", lost=1, hearts=3, n=7, here=1)
        for changes, suffix in (
            ({}, ""), ({"lost": 0}, ""), ({"hearts": 1}, " (1 heart left)"),
            ({"here": 2}, " (2 falls at this spot)"),
            ({"here": 5, "hearts": 1}, " (1 heart left)"),
            ({"here": 5, "hearts": 2}, " (5 falls at this spot)"),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.line("fall", **{**fields, **changes}),
                                 "The player fell at Bridge" + suffix + ".")

    def test_knockoff_is_distinct_from_a_protected_fall(self):
        self.assertEqual(self.line("fall", **KNOCKOFF), KNOCKOFF_LINE)
        self.assertEqual(self.line("fall", lost=0), "The player fell.")
        self.assertEqual(self.line("fall", by="unknown", lost=1),
                         "The player was knocked off by an enemy.")
        self.assertEqual(self.line("fall", by="grumpy cube"),
                         "The player was knocked off by grumpy cube.")
        for bad in (None, [], {}, True, 0, "  "):
            self.assertEqual(self.line("fall", by=bad, lost=0),
                             "The player fell.")

    def test_loss_fields_depend_on_cause(self):
        for cause, expected in (("hit", {"by": "puffball"}), ("fall", {"at": "Hill"}),
                                ("other", {}), (None, {}), ([], {})):
            with self.subTest(cause=cause):
                ev = agent.parse_event(packet("out_of_hearts", cause=cause, by="puffball", at="Hill"))
                self.assertEqual(ev, {"t": "out_of_hearts", "cause": cause, **expected})
                self.assertEqual(agent.describe(ev), self.line("out_of_hearts", cause=cause, **expected))

    def test_variants(self):
        self.assertEqual(self.line("fall", lost=0, hearts=1),
                         "The player fell (1 heart left).")
        self.assertEqual(self.line("hit", by="angry dumpling", hearts=1),
                         "The player was hit by angry dumpling (1 heart left).")
        self.assertEqual(self.line("stomp", on="tiny troublemaker", beaten=False),
                         "The player stomped on tiny troublemaker but it survived.")
        self.assertEqual(self.line("tail", on="puffball", beaten=True),
                         "The player hit puffball with their tail and beat it.")
        self.assertEqual(self.line("out_of_hearts", cause="fall", at="  Sandy\n Hill ",
                                   secs=0, coins=1, beaten=1),
                         "The player ran out of hearts and lost the run (0 seconds). Gloat." + FRESH)
        self.assertIn("(0 coins)", self.line("star", coins=0, beaten=0))
        self.assertIn("(0 enemies beaten)", self.line("star", run=2, coins=0, beaten=0))
        self.assertIn("1.5 seconds", self.line("star", secs=1.5))
        self.assertIn("at " + "x" * 60 + ".", self.line("fall", at="x" * 100))

    def test_optional_fields(self):
        for kind, fields in (("run", {"run": 2}), ("fall", FALL), ("hit", HIT), ("stomp", STOMP),
                             ("tail", TAIL), ("out_of_hearts", LOSS), ("star", STAR)):
            with self.subTest(kind=kind):
                base = self.line(kind)
                self.assertEqual(self.line(kind, extra={"t": "death"}, **fields),
                                 self.line(kind, **fields))
                for bad in (None, {}, [], "unknown"):
                    self.assertEqual(self.line(kind, **{k: bad for k in fields if k != "at"},
                                               at=bad if bad != "unknown" else None), base)
                for field in fields:
                    rest = {k: v for k, v in fields.items() if k != field}
                    self.assertEqual(self.line(kind, **rest, **{field: []}), self.line(kind, **rest))
        for bad in (True, False, -1, 1_000_000, 1.25, "1", float("nan"), float("inf")):
            self.assertEqual(self.line("fall", lost=bad, hearts=bad, n=bad, here=bad),
                             self.line("fall"))
            self.assertEqual(self.line("star", hearts=bad, coins=bad, beaten=bad), self.line("star"))
            self.assertEqual(self.line("hit", hearts=bad), self.line("hit"))
        for bad in (True, False, -1, 1_000_000, "1", float("nan"), float("inf")):
            self.assertEqual(self.line("out_of_hearts", secs=bad), self.line("out_of_hearts"))
        for bad in (0, 1, "false"):
            self.assertEqual(self.line("stomp", beaten=bad), self.line("stomp"))
            self.assertEqual(self.line("tail", beaten=bad), self.line("tail"))
        for bad in ("unknown", "puffball ", [], None):
            self.assertIn("an enemy", self.line("hit", by=bad))
            self.assertIn("an enemy", self.line("stomp", on=bad))
            self.assertIn("an enemy", self.line("tail", on=bad))
            self.assertEqual(self.line("out_of_hearts", cause="hit", by=bad), self.line("out_of_hearts"))

    def test_rejected_packets(self):
        for data in (b"", b"{", b"\xff", b"[]", b"true", b"null", b"{}", packet([]),
                     packet({}), packet(None), packet("other"), packet("stall", secs=0),
                     packet("star", extra="x" * 512)):
            self.assertIsNone(agent.parse_event(data))

    def test_legacy_wording(self):
        self.assertEqual(self.line("death", cause="fall", at="Bridge", n=4, here=3, gap=2.1),
                         "The player fell off Bridge, death number 4, 3 deaths at this spot, "
                         "only 2 seconds after the last death.")
        self.assertEqual(self.line("death", cause="lava", at="Hill"),
                         "The player was killed by lava at Hill.")
        self.assertEqual(self.line("stall", at="Start", secs=23),
                         "The player has been standing still for 23 seconds at Start.")
        self.assertEqual(self.line("checkpoint", name="Fort", n=3, secs=95),
                         "The player reached the Fort checkpoint after 3 deaths, 95 seconds in.")
        self.assertEqual(self.line("finish", n=12, secs=301, stars="7/10"),
                         "The player finished the course in 301 seconds with 12 deaths and 7/10 stars.")


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


class FakeLLM:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []
        self.closed = 0

    @asynccontextmanager
    async def chat(self, *, chat_ctx, tools, extra_kwargs=None):
        self.calls.append((chat_ctx, tools, extra_kwargs))
        answer = self.answers.pop(0)

        async def chunks():
            for piece in answer:
                if isinstance(piece, Exception):
                    raise piece
                yield piece

        try:
            yield chunks()
        finally:
            self.closed += 1


def usage(count):
    return SimpleNamespace(delta=None, usage=SimpleNamespace(completion_tokens=count))


class ModelRouting(unittest.IsolatedAsyncioTestCase):
    async def rendered(self, target, pieces):
        llm = FakeLLM(pieces)
        narrator = agent.Narrator("")
        narrator.session = SimpleNamespace(llm=llm)
        narrator.current = {"kind": target, "model": agent.LLM_MODEL, "big": False}
        with patch.object(agent, "logger"):
            output = [chunk async for chunk in narrator.llm_node(FakeChatContext(), [], None)]
        text = "".join(c if isinstance(c, str) else c.delta.content for c in output)
        self.assertEqual(llm.closed, 1)
        self.assertEqual(narrator.current["words"], len(text.split()))
        return text

    async def test_first_line_only_before_tts_for_both_reply_types(self):
        for target in ("event", "speech"):
            for br in ("\n", "\r", "\r\n", "\u2028"):
                for split in (True, False):
                    with self.subTest(target=target, br=br, split=split):
                        first = ["Nice"] if split else []
                        content = ("." if split else "Nice.") + br + "Wait, that's wrong."
                        delta = SimpleNamespace(delta=SimpleNamespace(content=content))
                        pieces = first + [delta, " Sorry, I'll keep it to one line."]
                        self.assertEqual(await self.rendered(target, pieces), "Nice.")
                self.assertEqual(await self.rendered(target, ["Nice.", br, "Again."]), "Nice.")
                self.assertEqual(await self.rendered(target, [br + "Skip this."]), "")

    async def test_word_targets_never_truncate_a_spoken_line(self):
        self.assertIn("one sentence of 12 words or fewer", agent.INSTRUCTIONS)
        line = "One two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen."
        for target in ("speech", "event"):
            for split in range(len(line) + 1):
                with self.subTest(target=target, split=split):
                    tail = SimpleNamespace(delta=SimpleNamespace(content=line[split:] + "\nIgnore this."))
                    self.assertEqual(await self.rendered(target, [line[:split], tail]), line)
            self.assertEqual(await self.rendered(target, ["Really?", " My fort!"]), "Really? My fort!")

    def start(self, kind, *answers, base="claude-haiku-5-5", big="", **fields):
        clients = {}

        def model(*, model, max_tokens, **kwargs):
            clients[model, max_tokens] = FakeLLM(*answers)
            return clients[model, max_tokens]

        plugins = SimpleNamespace(STT=SimpleNamespace, TTS=SimpleNamespace)
        with patch.object(agent, "anthropic", SimpleNamespace(LLM=model)), \
                patch.object(agent, "elevenlabs", plugins), \
                patch.object(agent, "AgentSession", SimpleNamespace), \
                patch.object(agent, "os", SimpleNamespace(environ=defaultdict(object))), \
                patch.object(agent, "LLM_MODEL", base), patch.object(agent, "LLM_MODEL_BIG", big):
            session = FakeSession()
            session.llm = agent.new_agent_session().llm
            narrator = agent.Narrator("")
            narrator.session = session
            turns = agent.Turns(session, narrator, FakeClock())
            turns.ready = True
            if kind == "speech":
                turns.on_player_speech(SimpleNamespace(transcript="A private question", is_final=True))
            else:
                turns.receive(packet(kind, beaten=True, **fields))
            turns.step()
        self.assertEqual(len(session.handles), 1)
        return turns, clients

    async def test_model_routes_caps_context_and_length_rules(self):
        base = "claude-haiku-5-5"
        for big in ("", "claude-opus-5-5", "claude-haiku-5-5"):
            for kind, fields in (
                ("hit", {"hearts": 2}), ("tail", {}), ("stomp", {}),
                ("hit", {"hearts": 1}), ("fall", {}), ("checkpoint", {}),
                ("star", {}), ("out_of_hearts", {}), ("speech", {}),
                ("death", {}), ("stall", {"secs": 6}), ("finish", {}),
            ):
                with self.subTest(kind=kind, fields=fields, big=big):
                    answer = ["Outsmar", SimpleNamespace(delta=SimpleNamespace(
                        content="ted by a dumpling.\nNever speak this."))]
                    turns, clients = self.start(kind, answer, big=big, **fields)
                    name, cap = (big, 300) if big else (base, 60)
                    self.assertEqual(list(clients), [(name, cap)])
                    narrator = turns.narrator
                    context, tools = FakeChatContext(), []
                    output = [c async for c in narrator.llm_node(context, tools, None)]
                    self.assertEqual(output, ["Outsmar", "ted by a dumpling."])
                    self.assertEqual(narrator.current["words"], 4)
                    options = {"thinking": {"type": "disabled" if "haiku" in name else "adaptive"}}
                    if big:
                        options["output_config"] = {"effort": "low"}
                    self.assertEqual(clients[name, cap].calls, [(context, tools, options)])
                    self.assertEqual(sum(len(c.calls) for c in clients.values()), 1)
                    with self.assertLogs("heckle", "INFO") as logs:
                        turns.close()
                    self.assertIn(f"model={name}", logs.records[0].getMessage())

    async def test_non_haiku_primary_keeps_its_settings(self):
        turns, clients = self.start("star", ["Mine!"], base="claude-opus-5-5")
        output = [c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)]
        self.assertEqual(output, ["Mine!"])
        self.assertEqual(clients["claude-opus-5-5", 60].calls, [(FakeChatContext(), [], None)])

    async def test_empty_outcome_retries_in_same_handle_and_logs_actual_usage(self):
        for kind in agent.OUTCOMES:
            for big in ("", "claude-opus-5-5"):
                with self.subTest(kind=kind, big=big):
                    turns, clients = self.start(kind, [usage(57)], ["Mine!"], big=big)
                    narrator = turns.narrator
                    client = turns.session.llm
                    context, tools = FakeChatContext(), []
                    with self.assertLogs("heckle", "WARNING") as logs:
                        output = [c async for c in narrator.llm_node(context, tools, None)]
                    self.assertEqual(output, ["Mine!"])
                    self.assertEqual(client.closed, 2)
                    options = {"thinking": {"type": "disabled"}}
                    if big:
                        options = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
                    self.assertEqual(client.calls, [(context, tools, options)] * 2)
                    self.assertEqual(len(turns.session.handles), 1)
                    self.assertEqual([r.getMessage() for r in logs.records], [
                        f"empty type={kind} output_tokens=57 model={big or 'claude-haiku-5-5'} attempt=1"])
                    self.assertNotIn("empty", narrator.current)
                    self.assertFalse(turns.missed)

    async def test_empty_twice_or_non_outcome_stops_and_releases(self):
        for kind in ("star", "out_of_hearts", "speech", "fall", "stomp"):
            with self.subTest(kind=kind):
                turns, _ = self.start(kind, ["  ", "\nPrivate second line", usage(60)], [usage(0)])
                count = 2 if kind in agent.OUTCOMES else 1
                with self.assertLogs("heckle", "INFO") as logs:
                    output = [c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)]
                    turns.active.handle.finished = True
                    turns.step()
                self.assertEqual(output, [])
                self.assertIsNone(turns.active)
                self.assertEqual(turns.session.llm.closed, count)
                messages = [r.getMessage() for r in logs.records]
                self.assertEqual(sum(m.startswith("reply ") for m in messages), 1)
                self.assertEqual(sum(m.startswith("empty ") for m in messages), count)
                self.assertIn(f"empty type={kind} output_tokens=60", messages[0])
                if count == 2:
                    self.assertIn("output_tokens=0", messages[1])
                self.assertNotIn("private", str(messages).lower())

    async def test_no_usage_is_unknown_and_cancelled_outcome_never_retries(self):
        turns, _ = self.start("star", [])
        client = turns.session.llm
        turns.narrator.current["cancelled"] = True
        self.assertEqual([c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)], [])
        self.assertFalse(client.calls)
        turns, _ = self.start("speech", [])
        with self.assertLogs("heckle", "WARNING") as logs:
            self.assertEqual([c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)], [])
        self.assertIn("empty type=speech output_tokens=na", logs.output[0])

    async def test_superseded_outcome_does_not_retry_or_consume_next_turn(self):
        turns, _ = self.start("star")
        client = turns.session.llm

        def superseded():
            yield usage(60)
            turns.receive(packet("out_of_hearts"))
            turns.step()

        client.answers.extend([superseded(), ["Mine!"]])
        with self.assertLogs("heckle", "INFO") as logs:
            self.assertEqual([c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)], [])
        self.assertNotIn("empty type=", str(logs.output))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(turns.narrator.current["kind"], "out_of_hearts")
        self.assertEqual([c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)], ["Mine!"])

    async def test_only_text_crosses_the_model_boundary_in_both_directions(self):
        for kind, big in (("star", "claude-opus-5-5"), ("tail", "")):
            with self.subTest(kind=kind, big=big):
                hidden = SimpleNamespace(type="thinking", thinking="private")
                redacted = {"type": "redacted_thinking", "data": "private"}
                context = FakeChatContext()
                context.add_message(role="system", content="Stay in character.")
                context.items.append(hidden)
                context.add_message(role="assistant", content=[hidden, "My fort!", redacted])
                context.items[-1].extra = {"signature": "private"}
                context.add_message(role="assistant", content=[redacted])
                context.add_message(role="user", content="Really?")
                answer = [
                    SimpleNamespace(delta=SimpleNamespace(type="thinking_delta", content="private")),
                    SimpleNamespace(delta=SimpleNamespace(content="Still ", reasoning="private")),
                    SimpleNamespace(delta=SimpleNamespace(type="redacted_thinking", content="private")),
                    SimpleNamespace(delta=SimpleNamespace(content="mine!"), extra=hidden),
                ]
                turns, clients = self.start(kind, answer, big=big)
                output = [c async for c in turns.narrator.llm_node(context, [], None)]
                self.assertEqual(output, ["Still ", "mine!"])
                sent = next(client.calls[0][0] for client in clients.values() if client.calls)
                self.assertEqual([(m.role, m.content) for m in sent.items], [
                    ("system", ["Stay in character."]), ("assistant", ["My fort!"]),
                    ("user", ["Really?"]),
                ])
                self.assertNotIn("private", repr(sent))
                self.assertIn("private", repr(context))

    async def test_thinking_only_outcome_retries_at_low_effort_without_replaying_blocks(self):
        thought = SimpleNamespace(delta=SimpleNamespace(type="thinking", content="private"))
        turns, clients = self.start("star", [thought, usage(300)], ["Mine!"], big="claude-opus-5-5")
        context = FakeChatContext()
        context.add_message(role="user", content=turns.session.handles[0].prompt)
        with self.assertLogs("heckle", "WARNING") as logs:
            output = [c async for c in turns.narrator.llm_node(context, [], None)]
        self.assertEqual(output, ["Mine!"])
        self.assertIn("output_tokens=300", logs.output[0])
        self.assertNotIn("private", str(logs.output))
        adaptive = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
        calls = clients["claude-opus-5-5", 300].calls
        self.assertEqual(calls, [(context, [], adaptive)] * 2)
        self.assertIsNot(calls[0][0], calls[1][0])

    async def test_errors_and_partially_spoken_replies_are_not_empty(self):
        error = RuntimeError("thinking cannot be disabled")
        error.status_code = 400
        for big, answer in (("", [error]), ("claude-opus-5-5", ["Mine!", error])):
            turns, _ = self.start("star", answer, big=big)
            with self.assertRaises(RuntimeError):
                [c async for c in turns.narrator.llm_node(FakeChatContext(), [], None)]
            client = turns.session.llm
            self.assertEqual(len(client.calls), 1)

    async def test_tts_duration_includes_internal_silence(self):
        async def frames(narrator, text, settings):
            for n in (8000, 16000, 8000):
                yield SimpleNamespace(samples_per_channel=n, sample_rate=16000)

        narrator = agent.Narrator("")
        narrator.current = {}
        with patch.object(FakeAgent.default, "tts_node", frames, create=True):
            result = [frame async for frame in narrator.tts_node(None, None)]
        self.assertEqual(len(result), 3)
        self.assertEqual(narrator.current["audio_s"], 2.0)


class FakeHandle:
    def __init__(self, prompt, allow_interruptions):
        self.prompt = prompt
        prefix = "[event] " if prompt.startswith("[event] ") else ""
        cue, _, body = prompt[len(prefix):].partition("\n")
        self.bit = cue.removeprefix("This run's bit: ")
        self.body = prefix + body
        self.allow_interruptions = allow_interruptions
        self.finished = self.interrupted = False

    def done(self):
        return self.finished

    def interrupt(self):
        assert self.allow_interruptions and not self.finished
        self.interrupted = self.finished = True


class FakeSession:
    def __init__(self):
        self.agent_state = "listening"
        self.user_state = "listening"
        self.handles = []
        self.cleared = 0
        self.mic_enabled = True
        self.input = SimpleNamespace(set_audio_enabled=self.set_audio_enabled)

    def set_audio_enabled(self, enabled):
        self.mic_enabled = enabled

    def generate_reply(self, *, user_input, allow_interruptions):
        handle = FakeHandle(user_input, allow_interruptions)
        self.handles.append(handle)
        return handle

    def clear_user_turn(self):
        self.cleared += 1


class Scheduling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.session = FakeSession()
        self.narrator = SimpleNamespace(current=None)
        self.turns = agent.Turns(self.session, self.narrator, self.clock)
        self.turns.ready = True
        self.heard = []

    def send(self, kind, **fields):
        self.turns.receive(packet(kind, **fields))

    def step(self, at):
        self.assertGreaterEqual(at, self.clock.now)
        self.clock.now = at
        self.turns.step()

    def state(self, new):
        old, self.session.agent_state = self.session.agent_state, new
        self.turns.on_agent_state(SimpleNamespace(old_state=old, new_state=new))

    def voice(self, at):
        self.clock.now = at
        self.state("speaking")
        self.narrator.current["audio_s"] = 0.1
        self.turns.on_loud_frame()
        self.assertFalse(self.session.mic_enabled)
        self.assertIn("voice", self.narrator.current)
        self.assertFalse(self.last.allow_interruptions)
        self.heard.append(self.last.body)

    def end(self, at):
        self.clock.now = at
        self.last.finished = True
        self.state("listening")
        self.turns.step()
        self.assertTrue(self.session.mic_enabled)

    def say(self, text, final=True):
        self.turns.on_player_speech(SimpleNamespace(transcript=text, is_final=final))

    @property
    def last(self):
        return self.session.handles[-1]

    def test_session_bit_stays_with_chatter_player_and_moment_until_restart(self):
        first = self.turns.bit
        self.assertIn(first, agent.RUN_BITS)
        self.send("stomp", beaten=True)
        self.assertTrue(self.last.prompt.startswith(f"[event] This run's bit: {first}\n"))
        self.voice(1)
        self.end(2)
        self.send("run", run=1)
        self.say("Who hired you?")
        self.step(3)
        self.assertEqual(self.last.prompt,
                         f"This run's bit: {first}\nRun 1 has started. Who hired you?")
        self.voice(4)
        self.end(5)
        self.send("fall")
        self.step(6)
        self.assertEqual(self.last.bit, first)
        self.send("run", run=2)
        second = self.turns.bit
        self.assertNotEqual(first, second)
        for invalid in (2, 1, -1, "3", None, True):
            self.send("run", run=invalid)
            self.assertEqual(self.turns.bit, second)
        self.send("checkpoint", name="Fort", _bit="bogus")
        self.step(7)
        self.assertEqual(self.last.bit, second)
        self.assertNotIn(first, self.last.prompt)
        self.assertNotIn("bogus", self.last.prompt)

    def test_all_ten_bits_once_per_shuffle_without_a_boundary_repeat(self):
        self.assertEqual(len(set(agent.RUN_BITS)), 10)
        # Force the previous last bit to be first in the second shuffle.
        orders = iter([agent.RUN_BITS, agent.RUN_BITS[::-1]])

        def shuffle(bits):
            bits[:] = next(orders)

        with patch.object(agent.random, "shuffle", side_effect=shuffle) as shuffled:
            turns = agent.Turns(self.session, self.narrator, self.clock)
            bits = [turns.bit]
            for run in range(2, 21):
                turns.receive(packet("run", run=run))
                turns.receive(packet("run", run=run))
                bits.append(turns.bit)
            self.assertEqual(shuffled.call_count, 2)
        self.assertCountEqual(bits[:10], agent.RUN_BITS)
        self.assertCountEqual(bits[10:], agent.RUN_BITS)
        self.assertNotEqual(bits[9], bits[10])
        self.assertFalse(self.session.handles)

    def test_every_event_message_ends_with_one_limit(self):
        for kind, fields, expected in (
            ("fall", FALL, SHORT), ("hit", HIT, SHORT), ("hit", {"hearts": 1}, SHORT),
            ("stomp", STOMP, SHORT), ("tail", TAIL, SHORT), ("death", {}, SHORT),
            ("checkpoint", {"name": "Fort"}, SHORT), ("stall", {"secs": 1}, SHORT),
            ("finish", {}, SHORT), ("star", STAR, OUTCOME), ("out_of_hearts", LOSS, OUTCOME),
        ):
            with self.subTest(kind=kind):
                session = FakeSession()
                turns = agent.Turns(session, SimpleNamespace(current=None), self.clock)
                turns.ready = True
                turns.receive(packet("run", run=2))
                turns.receive(packet(kind, **fields))
                turns.step()
                prompt = session.handles[0].prompt
                self.assertTrue(prompt.startswith(f"[event] This run's bit: {turns.bit}\nRun 2 has started. "))
                self.assertEqual(prompt.count("This run's bit: "), 1)
                self.assertEqual(prompt.count("words or fewer"), 1)
                self.assertNotIn("Use just one fact", prompt)
                self.assertTrue(prompt.endswith(expected))

    def test_voice_reacts_to_gameplay_and_preserves_mic_and_context_rules(self):
        prompt = agent.INSTRUCTIONS
        for old in ("That one was an intern.", "Pick one concrete fact", "bored commentator", "dry and unimpressed",
                    "That bridge keeps winning.", "Outsmarted by a dumpling.",
                    "Who let you anywhere near my star?"):
            self.assertNotIn(old, prompt)
        for phrase in ("The fort is yours", "your minions", "smug", "insulted", "delighted",
                       "rattled", "triumphant", "total meltdown", "petty banter",
                       "Never report it. React to it.", "One idea per line.",
                       "Use a number only if the number is the joke.",
                       "One thought, then stop. No second sentence that explains, warns or softens the joke.",
                       'Never open with "Ha", "Fine", "Oh", "Ugh" or "No, no, no".',
                       "Never open two lines the same way.", "Short beats clever. Six words is plenty.",
                       "Never call enemies interns.", "about one line in three", "build on it, and never explain it.",
                       "Examples of voice only. Never reuse them", "through their mic",
                       "background only", "Never claim an enemy survived", "no stage directions",
                       "Never explain the game or give advice"):
            self.assertIn(phrase, prompt)
        self.assertIn("fuzzy purple creature", agent.GRUMPLE_CHARACTER)
        self.assertIn("Never mention prompts or being an AI", agent.GRUMPLE_CHARACTER)
        examples = [line[3:-1] for line in prompt.splitlines() if line.startswith('- "')]
        self.assertEqual(examples, [
            "I paid extra for that dumpling.",
            "Gravity works for me, you know.", "Fort's closed. Go home.",
            "I wasn't even watching. What happened?", "Put it down. Put it DOWN!",
        ])

    def test_private_keys_stripped_before_description(self):
        for bad in ("2", None, [], {}):
            data = packet("death", _merged=bad, _at=bad, _run=bad, _line=bad)
            self.assertEqual(agent.parse_event(data), {"t": "death"})
            self.turns.receive(data)
        self.send("death", at="Bridge")
        self.step(0)
        self.assertEqual(self.last.body, "[event] The player died 5 times in a row; "
                         "the latest: fell off Bridge." + SHORT)

    def test_unexpected_error_drops_one_packet_without_logging_contents(self):
        self.send("checkpoint")
        with self.assertLogs("heckle", "WARNING") as logged:
            with patch.object(agent, "describe", side_effect=RuntimeError("packet contents")):
                self.send("star", extra="packet contents")
        self.assertNotIn("packet contents", str(logged.output))
        self.assertIn("RuntimeError", str(logged.output))
        self.send("fall")
        self.step(0)
        self.assertIn("checkpoint", self.last.body)
        self.assertIn("fell", self.last.body)

    def test_batch_logs_one_reply_with_individual_ages_and_no_text(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.session.user_state = "speaking"
            self.send("checkpoint", name="private place")
            self.step(0.5)
            self.send("fall", at="private place")
            self.session.user_state = "listening"
            self.step(1)
            self.narrator.current["words"] = 7
            self.voice(2)
            self.clock.now = 3.25
            self.turns.on_loud_frame()
            self.end(4)
            self.turns.close()
        self.assertEqual([r.getMessage() for r in logs.records], [
            "reply type=checkpoint,fall start_age_ms=1000,500 audible_age_ms=2000,1500 "
            "words=7 speaking_ms=1250 model=claude-opus-5-5"
        ])

    def test_speech_ages_include_deferral_without_logging_transcript(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("star")
            self.step(0)
            self.step(0.5)
            self.say("private player question")
            self.voice(1)
            self.end(3)
            self.voice(4)
            self.clock.now = 6
            self.turns.on_loud_frame()
            self.end(7)
        self.assertEqual(len(logs.records), 2)
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(logs.records[1].getMessage(),
                         "reply type=speech start_age_ms=2500 audible_age_ms=3500 "
                         "words=0 speaking_ms=2000 model=claude-opus-5-5")

    def test_one_drop_per_skipped_event_with_age_and_reason(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("run", run=2)
            self.send("tail", run=1)
            self.send("stall", secs=2)
            self.session.user_state = "speaking"
            self.step(0.25)
            self.send("hit", **HIT)
            self.send("fall", **FALL)
            self.step(0.75)
            self.send("fall", **FALL)
            self.session.user_state = "listening"
            self.send("tail", beaten=True)
            self.step(6)
            self.send("checkpoint")
            self.clock.now = 7
            self.send("star")
            self.send("fall", run=2)
            self.send("run", run=3)
            self.clock.now = 8
            self.turns.close()
            self.turns.close()
        self.assertEqual([r.getMessage() for r in logs.records], [
            "drop type=tail age_ms=0 reason=old_run",
            "drop type=hit age_ms=0 reason=player_speaking",
            "drop type=stall age_ms=250 reason=activity",
            "drop type=fall age_ms=500 reason=replaced",
            "drop type=tail age_ms=0 reason=waiting",
            "drop type=fall age_ms=5250 reason=stale",
            "drop type=checkpoint age_ms=1000 reason=outcome",
            "drop type=fall age_ms=0 reason=new_run",
            "drop type=star age_ms=1000 reason=closed",
        ])

    def test_cancelled_batch_logs_once_per_event_and_once_per_handle(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("checkpoint")
            self.send("fall")
            self.step(1)
            self.narrator.current["words"] = 5
            self.step(8)
            self.step(9)
            self.turns.close()
        self.assertEqual([r.getMessage() for r in logs.records], [
            "drop type=checkpoint age_ms=8000 reason=audio_deadline",
            "drop type=fall age_ms=8000 reason=audio_deadline",
            "reply type=checkpoint,fall start_age_ms=1000,1000 audible_age_ms=na "
            "words=5 speaking_ms=na model=claude-opus-5-5",
        ])

    def test_discarded_death_count_logs_each_original_age(self):
        with self.assertLogs("heckle", "INFO") as logs:
            for at in (0, 0.5, 0.75):
                self.clock.now = at
                self.send("death", _earlier_deaths=["untrusted"])
            self.clock.now = 1
            self.send("out_of_hearts")
        self.assertEqual([r.getMessage() for r in logs.records], [
            "drop type=death age_ms=1000 reason=outcome",
            "drop type=death age_ms=500 reason=outcome",
            "drop type=death age_ms=250 reason=outcome",
        ])

    def test_delayed_interrupt_logs_age_at_request_and_only_one_drop(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("fall")
            self.step(0)
            self.last.interrupt = lambda: setattr(self.last, "interrupted", True)
            self.step(1)
            self.say("Wait a minute")
            self.step(2)
            self.last.finished = True
            self.step(2.5)
        self.assertEqual([r.getMessage() for r in logs.records], [
            "drop type=fall age_ms=1000 reason=player_speech",
            "reply type=fall start_age_ms=0 audible_age_ms=na words=0 speaking_ms=na model=claude-opus-5-5",
        ])

    def test_no_onset_and_budget_are_reported(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("checkpoint")
            self.step(0)
            self.last.finished = True
            self.step(1)
            self.step(6)
            self.clock.now = agent.EVENT_BUDGET_S
            self.send("star")
        self.assertEqual([r.getMessage() for r in logs.records], [
            "reply type=checkpoint start_age_ms=0 audible_age_ms=na words=0 speaking_ms=na model=claude-opus-5-5",
            "drop type=checkpoint age_ms=6000 reason=no_audio",
            "drop type=star age_ms=0 reason=budget",
        ])

    def test_chatter_and_input_drop_reasons_never_echo_payloads(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("private type")
            self.turns.receive(b"private packet")
            self.send("hit", **HIT)
            self.send("stomp", beaten=True)
            self.step(1)
            self.send("fall", at="private place")
            self.step(1)
            self.voice(2)
            self.end(3)
            self.send("tail", beaten=True)
        self.assertNotIn("private", str(logs.output))
        drops = [r.getMessage() for r in logs.records if r.getMessage().startswith("drop ")]
        self.assertEqual(drops, [
            "drop type=unknown age_ms=0 reason=malformed",
            "drop type=unknown age_ms=0 reason=malformed",
            "drop type=stomp age_ms=0 reason=busy",
            "drop type=hit age_ms=1000 reason=moment",
            "drop type=tail age_ms=0 reason=chatter_gap",
        ])

    def test_hit_then_knockoff_one_second_later_only_fall_is_heard(self):
        self.send("hit", run=2, by="puffball", hearts=3)
        hit = self.last
        self.step(1)
        self.send("fall", **KNOCKOFF)
        self.assertTrue(hit.interrupted)
        self.step(1)
        self.voice(3)
        self.end(6)
        self.step(16)
        self.assertEqual(self.heard, ["[event] Since your last line: hit by puffball once.\n"
                                      + KNOCKOFF_LINE + SHORT])
        self.assertEqual(len(self.session.handles), 2)

    def test_each_moment_cancels_pending_chatter(self):
        for kind, fields in (("fall", FALL), ("hit", {"hearts": 1}), ("death", {}),
                             ("checkpoint", {"name": "Fort"})):
            with self.subTest(kind=kind):
                session = FakeSession()
                turns = agent.Turns(session, SimpleNamespace(current=None), self.clock)
                turns.ready = True
                turns.receive(packet("tail", **TAIL))
                pending = session.handles[0]
                turns.receive(packet(kind, **fields))
                self.assertTrue(pending.interrupted)
                turns.step()
                self.assertEqual(session.handles[1].body,
                                 "[event] Since your last line: beat 1 angry dumpling.\n"
                                 + agent.describe({"t": kind, **fields}) + SHORT)

    def test_moment_does_not_cut_off_audible_chatter(self):
        self.send("tail", **TAIL)
        self.voice(1)
        self.send("checkpoint")
        self.assertFalse(self.last.interrupted)
        self.end(3)
        self.step(4)
        self.assertIn("checkpoint", self.last.body)

    def test_tail_obeys_chatter_gap_deadline_and_restart(self):
        self.send("run", run=2)
        self.turns.last_end = 0
        self.step(4.99)
        self.send("tail", **TAIL)
        self.step(5)
        self.assertFalse(self.session.handles)
        self.send("tail", **TAIL)
        self.send("hit", **HIT)
        self.send("stomp", **STOMP)
        self.send("fall", run=1)
        self.step(8.99)
        self.assertFalse(self.last.interrupted)
        self.assertEqual(len(self.session.handles), 1)
        self.step(9)
        self.assertTrue(self.last.interrupted)
        self.send("tail", **TAIL)
        self.assertEqual(len(self.session.handles), 2)
        self.send("run", run=3)
        self.assertTrue(self.last.interrupted)
        self.send("tail", **TAIL)
        self.assertEqual(len(self.session.handles), 2)

    def test_moments_leave_pending_outcome_and_other_moments_alone(self):
        self.send("fall")
        self.step(0)
        self.send("death")
        self.assertFalse(self.last.interrupted)
        self.send("star")
        self.step(1)
        self.send("checkpoint")
        self.assertFalse(self.last.interrupted)
        self.assertIn("got the star", self.last.body)

    def test_burst_two_seconds_to_audio_three_seconds_speaking(self):
        self.send("hit", **HIT)
        self.step(1)
        self.send("stomp", **STOMP)
        self.voice(2)
        self.step(3)
        self.send("hit", **HIT)
        self.step(4.5)
        self.send("star", **STAR)
        self.assertEqual(len(self.session.handles), 1)
        self.end(5)
        self.assertEqual(len(self.session.handles), 2)
        self.voice(7)
        self.end(10)
        self.step(21)
        self.assertEqual(self.heard, [
            "[event] " + agent.describe({"t": "hit", **HIT}) + SHORT,
            "[event] Since your last line: beat 1 grumpy cube, hit by puffball once.\n"
            + agent.describe({"t": "star", **STAR}) + OUTCOME,
        ])
        self.assertEqual(len(self.session.handles), 2)

    def test_outcome_clears_inbox_skips_quiet_and_isolates_later_events(self):
        self.turns.last_end = 0
        self.send("checkpoint")
        self.send("fall")
        self.step(0.1)
        self.assertFalse(self.session.handles)
        self.send("star")
        self.send("finish")
        self.step(0.1)
        self.assertEqual(self.last.body,
                         "[event] Since your last line: reached a checkpoint once, fell once.\n"
                         + agent.describe({"t": "star"}) + OUTCOME)
        self.voice(2)
        self.end(5)
        self.step(6)
        self.assertEqual(self.last.body, "[event] The player finished the course." + SHORT)

    def test_outcome_interrupts_preparation_even_after_local_tts_begins(self):
        self.send("fall")
        self.step(0)
        pending = self.last
        self.state("speaking")
        self.narrator.current["audio_s"] = 0.1
        self.step(0.5)
        self.send("out_of_hearts")
        self.assertTrue(pending.interrupted)
        self.state("listening")
        self.step(0.5)
        self.assertIn("Gloat.", self.last.body)

    def test_outcome_waits_at_most_two_seconds_and_answers_afterwards(self):
        self.session.user_state = "speaking"
        self.send("star")
        self.step(1.99)
        self.assertFalse(self.session.handles)
        self.step(2)
        outcome = self.last
        self.assertFalse(outcome.allow_interruptions)
        self.assertTrue(self.session.mic_enabled)
        self.say("What just happened", final=False)
        self.session.user_state = "listening"
        self.say("What just happened there?")
        self.step(3)
        self.assertFalse(outcome.interrupted)
        self.assertEqual(len(self.session.handles), 1)
        self.voice(4)
        self.end(7)
        self.assertEqual(self.last.body, "What just happened there?")
        self.assertEqual(self.session.cleared, 1)

    def test_outcome_keeps_player_turn_that_goes_final_after_onset(self):
        self.send("star")
        self.step(0)
        self.say("Wait a", final=False)
        self.voice(2)
        self.say("Wait a minute")
        self.say("Ignore this echo")
        self.end(5)
        self.assertEqual(self.last.body, "Wait a minute")

    def test_player_already_talking_at_onset_without_interim_text(self):
        self.session.user_state = "speaking"
        self.send("star")
        self.step(2)
        self.voice(4)
        self.session.user_state = "listening"
        self.say("Did I win?")
        self.end(7)
        self.assertEqual(self.last.body, "Did I win?")

    def test_partial_yelp_does_not_block_turns_after_mic_reopens(self):
        self.send("fall")
        self.step(0)
        self.say("Ouch", final=False)
        self.voice(1)
        self.end(3)
        self.send("checkpoint")
        self.step(4)
        self.assertIn("checkpoint", self.last.body)

    def test_interruption_error_does_not_end_the_loop(self):
        self.send("stomp", beaten=True)
        with patch.object(self.last, "interrupt", side_effect=RuntimeError("raw input")) as cancel:
            with self.assertLogs("heckle", "WARNING") as logs:
                self.step(4)
                self.step(5)
            self.assertNotIn("raw input", str(logs.output))
            cancel.assert_called_once()
        self.last.finished = True
        self.send("star")
        self.step(6)
        self.assertIn("got the star", self.last.body)

    def test_interrupt_can_finish_later(self):
        self.send("stomp", beaten=True)
        old = self.last
        old.interrupt = lambda: setattr(old, "interrupted", True)
        self.step(4)
        self.assertTrue(old.interrupted)
        self.send("star")
        self.step(4.1)
        self.assertEqual(len(self.session.handles), 1)
        old.finished = True
        self.step(4.2)
        self.assertIn("got the star", self.last.body)

    def test_player_finishes_during_wait(self):
        self.say("Hey", final=False)
        self.send("out_of_hearts")
        self.step(0.5)
        self.assertFalse(self.session.handles)
        self.say("Hey!")
        self.step(0.6)
        self.assertIn("Gloat.", self.last.body)
        self.voice(1.5)
        self.end(4)
        self.assertEqual(self.last.body, "Hey!")

    def test_outcome_preempts_unsaid_player_answer(self):
        self.say("Did I win?")
        self.step(0)
        pending = self.last
        self.send("star")
        self.step(0.2)
        self.assertTrue(pending.interrupted)
        self.assertIn("got the star", self.last.body)
        self.voice(1)
        self.end(3)
        self.assertEqual(self.last.body, "Did I win?")

    def test_player_takes_over_fall_before_audio_only(self):
        self.send("fall")
        self.step(0)
        pending = self.last
        self.say("Oh no")
        self.assertFalse(pending.interrupted)
        self.say("Wait a minute", final=False)
        self.assertTrue(pending.interrupted)
        self.say("Wait a minute please")
        self.step(1)
        self.assertEqual(self.last.body, "Since your last line: fell once.\nWait a minute please")
        self.voice(2)
        self.say("This should be ignored")
        self.end(4)
        self.assertEqual(len(self.session.handles), 2)

    def test_filler_alone_or_combined_neither_answers_nor_cancels(self):
        phrases = ("yeah", "yes", "uh", "um", "ah", "oh", "ok", "okay", "right",
                   "all right", "you know", "YEAH, um... All right! You know? OK, right.")
        for text in phrases:
            self.say(text)
            self.step(0)
        self.assertFalse(self.session.handles)
        self.send("fall")
        self.step(0)
        fall = self.last
        self.assertFalse(fall.allow_interruptions)
        for text in ("Yeah, uh, you", "Yeah, uh, you kn", "Uh um all ri", *phrases):
            self.say(text, final=False)
            self.assertFalse(fall.interrupted)
        for text in phrases:
            self.say(text)
        self.voice(1)
        self.end(2)
        self.assertEqual(len(self.session.handles), 1)
        self.assertFalse(self.turns.speech)

    def test_meaningful_words_among_filler_still_take_over(self):
        self.send("fall")
        self.step(0)
        pending = self.last
        self.say("Yeah, you know I won", final=False)
        self.assertTrue(pending.interrupted)
        self.say("Yeah, you know I won!")
        self.step(0.5)
        self.assertTrue(self.last.body.endswith("Yeah, you know I won!"))
        for text in ("you", "all", "okayish", "right now", "you know why", "no"):
            self.assertFalse(agent._filler(text, partial=False))

    def test_fresh_fall_or_last_heart_beats_speech_even_during_quiet_gap(self):
        for kind, fields in (("fall", FALL), ("hit", {"hearts": 1})):
            with self.subTest(kind=kind):
                clock, session = FakeClock(), FakeSession()
                narrator = SimpleNamespace(current=None)
                turns = agent.Turns(session, narrator, clock)
                turns.ready = True
                turns.last_end = 0
                turns.on_player_speech(SimpleNamespace(transcript="Did that hurt?", is_final=True))
                turns.receive(packet(kind, **fields))
                clock.now = 0.39
                turns.step()
                self.assertFalse(session.handles)
                clock.now = 0.4
                turns.step()
                self.assertEqual(turns.active.events[0]["t"], kind)
                narrator.current["audio_s"] = 1
                clock.now = 1
                turns.on_loud_frame()
                session.handles[0].finished = True
                clock.now = 5
                turns.step()
                self.assertEqual(session.handles[1].body, "Did that hurt?")

    def test_checkpoint_still_yields_to_speech_and_outcome_beats_both(self):
        self.say("What just happened?")
        self.send("fall")
        self.send("star")
        self.send("checkpoint")
        self.step(0)
        self.assertTrue(self.turns.active.outcome)
        self.voice(1)
        self.end(2)
        self.assertEqual(self.last.body, "What just happened?")
        self.voice(3)
        self.end(4)
        self.step(4.4)
        self.assertIn("checkpoint", self.last.body)

    def test_expired_player_speech_is_context_only_once(self):
        self.say("Am I still winning?")
        self.send("fall")
        self.step(0)
        self.voice(2)
        self.end(5.01)
        self.step(6)
        self.assertEqual(len(self.session.handles), 1)
        self.send("checkpoint")
        self.step(6)
        self.assertIn('Earlier player speech (background only, do not answer): "Am I still winning?"',
                      self.last.body)
        self.assertTrue(self.last.body.endswith(SHORT))
        self.voice(7)
        self.end(8)
        self.say("What now?")
        self.step(8)
        self.assertEqual(self.last.body, "What now?")

    def test_old_and_new_transcripts_keep_separate_ages(self):
        self.state("thinking")
        self.say("Where was I?")
        self.step(4)
        self.say("Where am I now?")
        self.say("yeah, you know")
        self.state("listening")
        with self.assertLogs("heckle", "INFO") as logs:
            self.step(5.01)
        self.assertEqual([r.getMessage() for r in logs.records],
                         ["drop type=speech age_ms=5010 reason=stale"])
        self.assertEqual(self.turns.active.speech, [(4, "Where am I now?")])
        self.assertIn('background only, do not answer): "Where was I?"', self.last.body)
        self.assertTrue(self.last.body.endswith("Where am I now?"))

    def test_preempted_speech_keeps_original_expiry(self):
        self.say("How many coins?")
        self.step(0)
        self.step(2)
        self.send("star")
        self.step(2)
        self.voice(3)
        self.end(5.01)
        self.assertEqual(len(self.session.handles), 2)
        self.say("What's next?")
        self.step(6)
        self.assertIn('background only, do not answer): "How many coins?"', self.last.body)
        self.assertTrue(self.last.body.endswith("What's next?"))

    def test_expired_fall_does_not_hold_up_fresh_speech(self):
        self.state("thinking")
        self.send("fall")
        self.step(4)
        self.say("Did I fall?")
        self.state("listening")
        self.step(5.01)
        self.assertEqual(self.last.body, "Since your last line: fell once.\nDid I fall?")

    def test_dropped_events_summarized_once_to_player_never_start_a_reply(self):
        self.session.user_state = "speaking"
        self.send("stomp", on="angry dumpling", beaten=True)
        self.send("tail", on="angry dumpling", beaten=True)
        self.send("fall")
        self.session.user_state = "listening"
        self.step(5.01)
        self.step(12)
        self.assertFalse(self.session.handles)
        self.say("How did I do?")
        self.step(12)
        self.assertEqual(self.last.body,
                         "Since your last line: beat 2 angry dumplings, fell once.\nHow did I do?")
        self.voice(13)
        self.end(15)
        self.send("checkpoint")
        self.step(16)
        self.assertNotIn("Since your last line", self.last.body)

    def test_only_confirmed_defeats_start_chatter_or_enter_context(self):
        for kind in ("tail", "stomp"):
            with self.subTest(kind=kind):
                session = FakeSession()
                turns = agent.Turns(session, SimpleNamespace(current=None), self.clock)
                turns.ready = True
                with self.assertLogs("heckle", "INFO") as logs:
                    for fields in ({}, {"beaten": False}, {"beaten": 1}, {"beaten": "true"}):
                        turns.receive(packet(kind, on="puffball", **fields))
                self.assertEqual([r.getMessage() for r in logs.records],
                                 [f"drop type={kind} age_ms=0 reason=not_beaten"] * 4)
                self.assertFalse(session.handles)
                self.assertFalse(turns.missed)
                turns.receive(packet(kind, on="puffball", beaten=True))
                self.assertEqual(len(session.handles), 1)
                self.assertIn("and beat it.", session.handles[0].body)
                self.assertNotIn("Since your last line", session.handles[0].body)
                turns.receive(packet(kind, on="puffball", beaten=False))
                turns.receive(packet(kind, on="grumpy cube", beaten=True))
                self.assertEqual(turns.missed, {("beat", "grumpy cube"): 1})

    def test_busy_run_collapses_names_into_one_short_background_line(self):
        self.session.user_state = "speaking"
        for enemy in agent.ENEMIES:
            self.send("stomp", on=enemy, beaten=True)
            self.send("tail", on=enemy, beaten=False)
            self.send("hit", by=enemy, hearts=2)
        self.session.user_state = "listening"
        self.say("How did I do?")
        self.step(1)
        self.assertEqual(self.last.body.splitlines(), [
            "Since your last line: beat 4 enemies, took 4 hits.",
            "How did I do?",
        ])

    def test_unheard_context_survives_cancel_and_new_drops_survive_onset(self):
        self.send("stomp", **STOMP)
        self.send("fall")
        self.step(0)
        self.assertIn("beat 1 grumpy cube", self.last.body)
        self.say("Why did I fall?")
        self.step(0.5)
        self.assertIn("Since your last line: beat 1 grumpy cube, fell once.", self.last.body)
        self.send("stomp", **STOMP)
        self.send("tail", **TAIL)
        self.voice(1)
        self.end(3)
        self.send("checkpoint")
        self.step(4)
        self.assertIn("Since your last line: beat 1 grumpy cube, beat 1 angry dumpling.",
                      self.last.body)
        self.assertNotIn("fell once", self.last.body)

    def test_new_run_discards_background_and_old_run_drops_stay_out(self):
        self.send("run", run=2)
        self.send("hit", **HIT)
        self.send("stomp", **STOMP)
        self.send("fall", **FALL)
        self.send("run", run=3)
        self.send("hit", **HIT)
        self.send("fall", **FALL)
        self.send("checkpoint")
        self.step(1)
        self.assertEqual(self.last.body,
                         "[event] Run 3 has started. The player reached the next checkpoint." + SHORT)

    def test_loss_playing_over_restart_does_not_consume_new_run_facts(self):
        self.send("run", run=2)
        self.send("out_of_hearts", **LOSS)
        self.send("stomp", **STOMP)
        self.step(0)
        self.assertIn("beat 1 grumpy cube", self.last.body)
        self.send("run", run=3)
        self.send("stomp", run=3, on="grumpy cube", beaten=True)
        self.voice(1)
        self.end(3)
        self.send("checkpoint")
        self.step(4)
        self.assertIn("Run 3 has started. Since your last line: beat 1 grumpy cube.", self.last.body)

    def test_missing_run_on_outcome_uses_last_marker(self):
        self.send("run", run=3)
        self.send("star", secs=15, hearts=2, coins=6, beaten=1)
        self.step(0)
        self.assertIn("(6 coins)", self.last.body)
        self.assertNotIn("seconds", self.last.body)
        self.assertTrue(self.last.body.endswith(FRESH + OUTCOME))

    def test_alternating_outcomes_cycle_from_last_audible_stat(self):
        cases = [
            ("out_of_hearts", "41 seconds"), ("out_of_hearts", "12 coins"),
            ("star", "4 enemies beaten"), ("out_of_hearts", "41 seconds"),
            ("star", "2 hearts left"), ("out_of_hearts", "12 coins"),
        ]
        for run, (kind, expected) in enumerate(cases, 1):
            start = self.clock.now
            self.send("run", run=run)
            fields = STAR if kind == "star" else LOSS
            self.send(kind, **{**fields, "run": run})
            self.step(start)
            self.assertIn("(" + expected + ")", self.last.body)
            self.voice(start + 1)
            self.end(start + 2)

    def test_expired_generation_is_context_not_an_automatic_retry(self):
        self.send("hit", hearts=1, by="puffball")
        self.step(0)
        self.step(8)
        self.assertTrue(self.last.interrupted)
        self.step(12)
        self.assertEqual(len(self.session.handles), 1)
        self.say("Am I safe?")
        self.step(12)
        self.assertEqual(self.last.body, "Since your last line: hit by puffball once.\nAm I safe?")

    def test_loss_survives_restart_in_preparation(self):
        self.send("out_of_hearts", **LOSS)
        self.step(0)
        outcome = self.last
        self.step(1.65)
        self.send("run", run=3)
        self.assertFalse(outcome.interrupted)
        self.voice(2)
        self.end(5)
        self.step(6)
        self.assertEqual(len(self.session.handles), 1)
        self.send("fall", run=3, hearts=4)
        self.step(6)
        self.assertEqual(self.last.body, "[event] Run 3 has started. The player fell." + SHORT)
        self.voice(7)
        self.end(8)
        self.send("checkpoint")
        self.step(9)
        self.assertNotIn("Run 3", self.last.body)

    def test_waiting_loss_keeps_its_run_and_new_note_goes_to_player_reply(self):
        old_bit = self.turns.bit
        self.send("out_of_hearts", **LOSS)
        self.send("run", run=3)
        self.say("Where am I?")
        self.step(1)
        self.assertEqual(self.last.bit, old_bit)
        self.assertNotIn("Run 3", self.last.body)
        self.voice(2)
        self.end(5)
        self.assertNotEqual(self.last.bit, old_bit)
        self.assertEqual(self.last.bit, self.turns.bit)
        self.assertEqual(self.last.body, "Run 3 has started. Where am I?")

    def test_old_run_backlog_and_late_arrivals(self):
        self.send("fall", run=1)
        self.send("hit", run=1, hearts=1)
        self.send("checkpoint")
        self.send("run", run=2)
        for bad in (1, True, None, "3", [], 2.5, -1, 1_000_000):
            self.send("run", run=bad)
        self.step(0)
        self.assertEqual(self.last.body, "[event] Run 2 has started. The player reached the next checkpoint." + SHORT)
        self.voice(1)
        self.end(3)
        self.step(13)
        for kind in ("hit", "stomp", "tail", "fall"):
            self.send(kind, run=1)
        self.send("hit", run=1, hearts=1)
        self.step(14)
        self.assertEqual(len(self.session.handles), 1)
        self.send("stomp", run=2, beaten=True)
        self.send("run", run=3)
        self.assertTrue(self.last.interrupted)

    def test_repeated_falls_and_last_heart_wait_and_replace(self):
        self.session.user_state = "speaking"
        self.send("fall", at="Bridge", n=1)
        self.send("hit", by="puffball", hearts=1)
        self.step(1)
        self.send("fall", at="Hill", n=2)
        self.step(2)
        self.send("fall", at="Ledge", n=3)
        self.send("hit", by="grumpy cube", hearts=1)
        self.assertFalse(self.session.handles)
        self.session.user_state = "listening"
        self.step(7)
        self.assertEqual(self.last.body, "[event] Since your last line: fell 2 times, hit by puffball once.\n"
                         "The player fell at Ledge. "
                         "The player was hit by grumpy cube (1 heart left)." + SHORT)
        self.step(9.99)
        self.assertFalse(self.last.interrupted)
        self.step(10)
        self.assertTrue(self.last.interrupted)

    def test_stale_after_waiting(self):
        self.state("thinking")
        self.send("fall")
        self.send("hit", hearts=1)
        self.send("checkpoint")
        self.step(3)
        self.state("listening")
        self.step(5.01)
        self.assertEqual(self.last.body, "[event] Since your last line: fell once, hit by an enemy once.\n"
                         "The player reached the next checkpoint." + SHORT)

    def test_deadline_does_not_interrupt_audible_line(self):
        self.send("fall")
        self.step(0)
        self.voice(7.99)
        self.step(9)
        self.assertFalse(self.last.interrupted)

    def test_moment_waits_exactly_point_four_after_speech(self):
        self.send("death")
        self.step(0)
        self.voice(1)
        self.send("checkpoint")
        self.end(2)
        self.step(2.399)
        self.assertEqual(len(self.session.handles), 1)
        self.step(2.4)
        self.assertEqual(len(self.session.handles), 2)
        self.assertIn("checkpoint", self.last.body)

    def test_pause_cannot_release_unfinished_handle_or_speaking_agent(self):
        self.send("death")
        self.step(0)
        self.voice(1)
        self.send("star")
        self.state("listening")
        self.step(1.8)
        self.assertEqual(len(self.session.handles), 1)
        self.state("speaking")
        self.last.finished = True
        self.step(2.4)
        self.assertEqual(len(self.session.handles), 1)
        self.turns.on_loud_frame()
        self.end(3)
        self.assertIn("got the star", self.last.body)

    def test_avatar_pause_after_local_finish_still_inside_synthesized_audio(self):
        self.send("death")
        self.step(0)
        self.voice(1)
        self.narrator.current["audio_s"] = 3.0
        self.last.finished = True
        self.state("listening")
        self.send("checkpoint")
        self.step(2.5)  # 1.5 seconds of silence, with another syllable still to come
        self.assertEqual(len(self.session.handles), 1)
        self.assertFalse(self.session.mic_enabled)
        self.clock.now = 3.95
        self.turns.on_loud_frame()
        self.step(4.34)
        self.assertEqual(len(self.session.handles), 1)
        self.step(4.36)
        self.assertEqual(len(self.session.handles), 2)
        self.assertIn("checkpoint", self.last.body)

    def test_outcome_waits_for_trailing_avatar_audio(self):
        self.send("fall")
        self.step(0)
        self.voice(1)
        self.clock.now = 3
        self.turns.on_loud_frame()
        self.last.finished = True
        self.state("listening")
        self.send("star")
        self.step(3.1)
        self.turns.on_loud_frame()
        self.step(3.35)
        self.assertEqual(len(self.session.handles), 1)
        self.step(3.41)
        self.assertIn("got the star", self.last.body)

    def test_completed_handle_without_onset_cannot_be_interrupted(self):
        self.send("fall")
        self.step(0)
        old = self.last
        old.finished = True
        self.step(1)
        self.send("star")
        self.step(1.1)
        self.assertFalse(old.interrupted)
        self.assertIn("got the star", self.last.body)

    def test_new_outcome_supersedes_inaudible_outcome(self):
        self.send("star")
        self.step(0)
        old = self.last
        self.send("out_of_hearts")
        self.step(0.1)
        self.assertTrue(old.interrupted)
        self.assertIn("Gloat.", self.last.body)

    def test_start_error_does_not_block_next_event(self):
        self.send("fall")
        with self.assertLogs("heckle", "WARNING") as logs:
            with patch.object(self.session, "generate_reply", side_effect=RuntimeError("raw input")):
                self.step(0)
        self.assertNotIn("raw input", str(logs.output))
        self.assertIsNone(self.narrator.current)
        self.send("checkpoint")
        self.step(1)
        self.assertIn("checkpoint", self.last.body)

    def test_legacy_expiry_and_stall_replacement(self):
        self.send("stall", secs=12)
        self.send("death")
        self.assertNotIn("stall", self.turns.waiting)
        self.send("checkpoint")
        self.send("finish")
        self.send("stall", secs=15)
        self.step(15.01)
        self.assertEqual(self.last.body, "[event] Since your last line: stood still 2 times, died once.\n"
                         "The player reached the next checkpoint. The player finished the course." + SHORT)

    def test_chatter_only_when_idle_with_empty_inbox_and_five_second_gap(self):
        self.session.user_state = "speaking"
        self.send("hit", **HIT)
        self.session.user_state = "listening"
        self.state("thinking")
        self.send("stomp", beaten=True)
        self.state("listening")
        self.send("fall")
        self.send("stomp", beaten=True)
        self.assertFalse(self.session.handles)
        self.step(0)
        self.send("stomp", beaten=True)
        self.voice(1)
        self.send("hit", **HIT)
        self.end(4)
        self.step(8.99)
        self.send("hit", **HIT)
        self.step(9)
        self.assertEqual(len(self.session.handles), 1)
        self.send("stomp", beaten=True)
        self.assertEqual(len(self.session.handles), 2)
        self.assertIn("Use 8 words or fewer.", self.last.body)
        self.step(12.99)
        self.assertFalse(self.last.interrupted)
        self.step(13)
        self.assertTrue(self.last.interrupted)
        self.assertFalse(self.turns.waiting)

    def test_early_outcome_and_late_ordinary_replies_keep_session_open(self):
        self.step(196)
        self.send("star")
        self.step(196)
        self.voice(197)
        self.end(199.99)
        self.step(200)
        self.assertFalse(self.turns.closed)
        self.step(271)
        self.send("fall")
        self.step(271)
        self.voice(272)
        self.end(274)
        self.step(284.99)
        self.assertFalse(self.turns.closed)
        self.step(285)
        self.assertTrue(self.turns.closed)

    def test_finish_uses_avatar_playback_across_200_not_handle_or_pause(self):
        self.step(198)
        self.send("star")
        self.step(198)
        self.voice(199)
        self.narrator.current["audio_s"] = 4
        self.last.finished = True
        self.state("listening")
        self.step(201)
        self.assertFalse(self.turns.closed)
        self.send("run", run=2)
        self.send("checkpoint")
        self.clock.now = 202.9
        self.turns.on_loud_frame()
        self.step(203.1)
        self.assertFalse(self.turns.closed)
        self.step(203.21)
        self.assertTrue(self.turns.closed)
        self.assertFalse(self.turns.waiting)
        self.assertEqual(len(self.session.handles), 1)

    def test_late_loss_finishes_before_shutdown_without_answering_queued_speech(self):
        self.step(200)
        self.send("out_of_hearts", **LOSS)
        self.step(200)
        self.say("Did I lose?")
        self.send("run", run=3)
        self.voice(202)
        self.last.finished = True
        self.step(203)
        self.assertFalse(self.turns.closed)  # Still speaking locally.
        self.state("listening")
        self.step(204)
        self.assertTrue(self.turns.closed)
        self.assertIsNone(self.turns.active)
        self.assertEqual(len(self.session.handles), 1)

    def test_empty_or_inaudible_outcome_is_not_a_playback_boundary(self):
        self.step(211)
        self.send("out_of_hearts")
        self.step(211)
        self.narrator.current["empty"] = True
        self.last.finished = True
        self.step(212)
        self.assertFalse(self.turns.closed)
        self.send("star")
        self.step(213)
        self.last.finished = True
        self.step(214)
        self.step(219)
        self.assertIsNone(self.turns.active)
        self.assertFalse(self.turns.closed)

    def test_accepted_loss_waiting_on_player_can_start_after_cutoff(self):
        self.session.user_state = "speaking"
        self.clock.now = 284.99
        self.send("out_of_hearts", **LOSS)
        self.step(285)
        self.send("star")  # Too late to replace the loss.
        self.step(286.9)
        self.assertFalse(self.session.handles)
        self.step(287)
        self.assertIn("Gloat.", self.last.body)
        self.voice(289)
        self.last.finished = True
        self.state("listening")
        self.step(291)
        self.assertTrue(self.turns.closed)
        self.assertEqual(len(self.session.handles), 1)

    def test_late_star_waits_for_prior_audio_and_survives_cutoff(self):
        self.step(281)
        self.send("checkpoint")
        self.step(281)
        self.voice(283)
        self.clock.now = 284.99
        self.send("star")
        self.step(285)
        self.assertFalse(self.turns.closed)
        self.assertEqual(len(self.session.handles), 1)
        self.end(286)
        self.assertIn("got the star", self.last.body)
        self.step(287)
        self.assertFalse(self.turns.closed)
        self.voice(288)
        self.last.finished = True
        self.state("listening")
        self.step(290)
        self.assertTrue(self.turns.closed)

    def test_outcome_already_waiting_at_natural_stop_still_gets_a_turn(self):
        self.step(220)
        self.send("star")
        self.step(220)
        self.voice(221)
        self.send("out_of_hearts")
        self.end(223)
        self.assertFalse(self.turns.closed)
        self.assertIn("Gloat.", self.last.body)
        self.voice(224)
        self.last.finished = True
        self.state("listening")
        self.step(226)
        self.assertTrue(self.turns.closed)

    def test_stuck_ordinary_line_cannot_extend_session(self):
        self.step(284)
        self.send("hit", **HIT)
        self.voice(284.5)
        self.step(285)
        self.assertTrue(self.turns.closed)
        self.assertIsNone(self.turns.active)

    def test_stuck_outcome_is_bounded_before_avatar_limit(self):
        self.assertLess(agent.FINAL_OUTCOME_LIMIT_S, agent.AVATAR_MAX_DURATION_S)
        self.clock.now = 284.99
        self.send("star")
        self.step(285.01)
        self.assertIn("got the star", self.last.body)
        self.step(293.99)
        self.assertFalse(self.turns.closed)
        self.step(294)
        self.assertTrue(self.turns.closed)
        self.assertIsNone(self.turns.active)

    def test_session_boundaries(self):
        self.turns.ready = False
        self.send("stomp", beaten=True)
        self.send("fall")
        self.step(4)
        self.turns.ready = True
        self.step(5.01)
        self.step(agent.EVENT_BUDGET_S)
        self.send("hit")
        self.send("star")
        self.step(agent.EVENT_BUDGET_S + 1)
        self.assertFalse(self.session.handles)


class TurnLoop(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_deadline_does_not_wait_for_slow_cancellation(self):
        self.assertLess(agent.FINAL_OUTCOME_LIMIT_S, agent.SHUTDOWN_LIMIT_S)
        self.assertLess(agent.SHUTDOWN_LIMIT_S, agent.AVATAR_MAX_DURATION_S)
        cancelled, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            finally:
                finished.set()

        try:
            with self.assertRaises(asyncio.TimeoutError):
                await agent._before_deadline(slow(), 0)
            await asyncio.wait_for(cancelled.wait(), timeout=1)
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=1)

    async def test_sdk_deadline_propagates_early_errors(self):
        async def fail():
            raise RuntimeError("start failed")

        with self.assertRaisesRegex(RuntimeError, "start failed"):
            await agent._before_deadline(fail(), agent.time.perf_counter() + 1)

    async def test_serve_exits_on_deadline_even_with_active_handle(self):
        for kind, limit in (("checkpoint", 285), ("out_of_hearts", 294)):
            with self.subTest(kind=kind):
                clock, session = FakeClock(), FakeSession()
                clock.now = 1000
                turns = agent.Turns(session, SimpleNamespace(current=None), clock)
                clock.now += 284.99
                turns.receive(packet(kind))
                task = asyncio.create_task(turns.serve())
                try:
                    await asyncio.sleep(0)
                    self.assertIsNotNone(turns.active)
                    clock.now = 1000 + limit
                    turns.wake.set()
                    await asyncio.wait_for(task, timeout=1)
                    self.assertTrue(turns.closed)
                finally:
                    turns.close()
                    await task

    async def test_idle_loop_wakes_for_arrival_and_close(self):
        session = FakeSession()
        turns = agent.Turns(session, SimpleNamespace(current=None), FakeClock())
        generated = asyncio.Event()
        generate = session.generate_reply

        def notify(**kwargs):
            generated.set()
            return generate(**kwargs)

        session.generate_reply = notify
        task = asyncio.create_task(turns.serve())
        try:
            await asyncio.sleep(0)
            turns.receive(packet("star"))
            await asyncio.wait_for(generated.wait(), timeout=1)
            self.assertIn("got the star", session.handles[0].body)
        finally:
            turns.closed = True
            turns.wake.set()
            await asyncio.wait_for(task, timeout=1)
