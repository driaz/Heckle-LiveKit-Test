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


def fake_livekit():
    modules = {
        name: ModuleType(name)
        for name in ("livekit", "livekit.agents", "livekit.agents.voice", "livekit.plugins")
    }
    modules["livekit"].rtc = SimpleNamespace()
    for name in ("Agent", "AgentSession", "JobContext", "WorkerOptions", "cli"):
        setattr(modules["livekit.agents"], name, object)
    modules["livekit.agents"].Agent = FakeAgent
    modules["livekit.agents.voice"].room_io = SimpleNamespace()
    for name in ("anthropic", "elevenlabs", "runway"):
        setattr(modules["livekit.plugins"], name, SimpleNamespace())
    return modules


with patch.dict(sys.modules, fake_livekit()):
    import agent


def packet(kind, **fields):
    return json.dumps({"t": kind, **fields}).encode()


SHORT = " Use just one fact. Use 8 words or fewer."
OUTCOME = " Use just one fact. Use 12 words or fewer."
FALL = dict(run=2, at="<area>", lost=1, hearts=3, n=2, here=2)
KNOCKOFF = dict(run=2, at="<area>", lost=0, hearts=3, n=3, here=1, by="puffball")
KNOCKOFF_LINE = (
    "The player was knocked off by puffball at <area> and lost no extra hearts because the hit "
    "already cost a heart (3 hearts left, fall number 3 this run, 1 fall at this spot)."
)
HIT = dict(run=2, by="puffball", hearts=2)
STOMP = dict(run=2, on="grumpy cube", beaten=True)
TAIL = dict(run=2, on="angry dumpling", beaten=False)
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
                         "The player fell at <area> and lost 1 heart (3 hearts left, "
                         "fall number 2 this run, 2 falls at this spot).")
        self.assertEqual(self.line("hit", **HIT),
                         "The player was hit by puffball (2 hearts left).")
        self.assertEqual(self.line("stomp", **STOMP),
                         "The player stomped on grumpy cube and beat it.")
        self.assertEqual(self.line("tail", **TAIL),
                         "The player hit angry dumpling with their tail but it survived.")
        self.assertEqual(self.line("out_of_hearts", **LOSS),
                         "The player ran out of hearts and lost the run after a hit by puffball "
                         "(41 seconds, 12 coins, 3 enemies beaten). Gloat.")
        self.assertEqual(self.line("star", **STAR),
                         "The player got the star and won the run (62 seconds, 2 hearts left, "
                         "18 coins, 4 enemies beaten). You tried to prevent this win. "
                         "Be outraged in one short sentence.")

    def test_knockoff_is_distinct_from_a_protected_fall(self):
        self.assertEqual(self.line("fall", **KNOCKOFF), KNOCKOFF_LINE)
        self.assertIn("got away with it", self.line("fall", lost=0))
        self.assertEqual(self.line("fall", by="unknown", lost=1),
                         "The player was knocked off by an enemy and lost 1 heart.")
        self.assertEqual(self.line("fall", by="grumpy cube"),
                         "The player was knocked off by grumpy cube.")
        for bad in (None, [], {}, True, 0, "  "):
            self.assertEqual(self.line("fall", by=bad, lost=0),
                             "The player fell and lost no hearts in the fall.")

    def test_loss_fields_depend_on_cause(self):
        for cause, expected in (("hit", {"by": "puffball"}), ("fall", {"at": "Hill"}),
                                ("other", {}), (None, {}), ([], {})):
            with self.subTest(cause=cause):
                ev = agent.parse_event(packet("out_of_hearts", cause=cause, by="puffball", at="Hill"))
                self.assertEqual(ev, {"t": "out_of_hearts", "cause": cause, **expected})
                self.assertEqual(agent.describe(ev), self.line("out_of_hearts", cause=cause, **expected))

    def test_variants(self):
        self.assertEqual(self.line("fall", lost=0, hearts=1),
                         "The player fell but got away with it and lost no hearts (1 heart left).")
        self.assertEqual(self.line("hit", by="angry dumpling", hearts=1),
                         "The player was hit by angry dumpling (1 heart left).")
        self.assertEqual(self.line("stomp", on="tiny troublemaker", beaten=False),
                         "The player stomped on tiny troublemaker but it survived.")
        self.assertEqual(self.line("tail", on="puffball", beaten=True),
                         "The player hit puffball with their tail and beat it.")
        self.assertEqual(self.line("out_of_hearts", cause="fall", at="  Sandy\n Hill ",
                                   secs=0, coins=1, beaten=1),
                         "The player ran out of hearts and lost the run after a fall at Sandy Hill "
                         "(0 seconds, 1 coin, 1 enemy beaten). Gloat.")
        self.assertIn("0 coins, 0 enemies beaten", self.line("star", coins=0, beaten=0))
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
            self.assertIn("an enemy", self.line("out_of_hearts", cause="hit", by=bad))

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


class ModelRouting(unittest.IsolatedAsyncioTestCase):
    async def test_caps_share_context_and_count_split_words(self):
        calls = []

        async def chunks():
            yield "Outsmar"
            yield SimpleNamespace(delta=SimpleNamespace(content="ted by a dumpling."))

        def model(*, max_tokens, **kwargs):
            @asynccontextmanager
            async def chat(*, chat_ctx, tools):
                calls.append((max_tokens, chat_ctx, tools))
                yield chunks()
            return SimpleNamespace(chat=chat)

        async def default_node(narrator, chat_ctx, tools, settings):
            async with session.llm.chat(chat_ctx=chat_ctx, tools=tools) as stream:
                async for chunk in stream:
                    yield chunk

        plugins = SimpleNamespace(STT=SimpleNamespace, TTS=SimpleNamespace)
        with patch.object(agent, "anthropic", SimpleNamespace(LLM=model)), \
                patch.object(agent, "elevenlabs", plugins), \
                patch.object(agent, "AgentSession", SimpleNamespace), \
                patch.object(agent, "os", SimpleNamespace(environ=defaultdict(object))):
            session = agent.new_agent_session()
            narrator = agent.Narrator("", agent._model(agent.EVENT_MAX_TOKENS))

        context, tools = object(), []
        with patch.object(FakeAgent.default, "llm_node", default_node, create=True), \
                patch.object(agent, "logger") as logger:
            for target in ("event", "speech", "event"):
                narrator.current = {"to": target}
                result = [c async for c in narrator.llm_node(context, tools, None)]
                self.assertEqual(len(result), 2)
                self.assertEqual(narrator.current["words"], 4)
            self.assertFalse(logger.mock_calls)
        self.assertEqual(calls, [(30, context, tools), (60, context, tools), (30, context, tools)])

    async def test_tts_duration_includes_internal_silence(self):
        async def frames(narrator, text, settings):
            for n in (8000, 16000, 8000):
                yield SimpleNamespace(samples_per_channel=n, sample_rate=16000)

        narrator = agent.Narrator("", None)
        narrator.current = {}
        with patch.object(FakeAgent.default, "tts_node", frames, create=True):
            result = [frame async for frame in narrator.tts_node(None, None)]
        self.assertEqual(len(result), 3)
        self.assertEqual(narrator.current["audio_s"], 2.0)


class FakeHandle:
    def __init__(self, prompt, allow_interruptions):
        self.prompt = prompt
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
        self.heard.append(self.last.prompt)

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

    def test_every_event_message_ends_with_one_limit(self):
        for kind, fields in (
            ("fall", FALL), ("hit", HIT), ("hit", {"hearts": 1}), ("stomp", STOMP),
            ("tail", TAIL), ("death", {}), ("checkpoint", {}), ("stall", {"secs": 1}),
            ("finish", {}), ("star", STAR), ("out_of_hearts", LOSS),
        ):
            with self.subTest(kind=kind):
                session = FakeSession()
                turns = agent.Turns(session, SimpleNamespace(current=None), self.clock)
                turns.ready = True
                turns.receive(packet("run", run=2))
                turns.receive(packet(kind, **fields))
                turns.step()
                prompt = session.handles[0].prompt
                self.assertTrue(prompt.startswith("[event] Run 2 has started. "))
                self.assertEqual(prompt.count("words or fewer"), 1)
                expected = OUTCOME if kind in ("star", "out_of_hearts") else SHORT
                self.assertTrue(prompt.endswith(expected))

    def test_short_event_guidance_and_examples(self):
        prompt = agent.INSTRUCTIONS + agent.HAIKU_LENGTH_RULE
        for old in ("15 words", "tie them together", "place, cause and numbers", "ellipses"):
            self.assertNotIn(old, prompt)
        self.assertIn("Never reuse", prompt)
        examples = [line for line in prompt.splitlines() if line.startswith('- "')]
        self.assertIn(len(examples), (2, 3))
        self.assertTrue(all(len(line[2:].split()) <= 8 for line in examples))

    def test_private_keys_stripped_before_description(self):
        for bad in ("2", None, [], {}):
            data = packet("death", _merged=bad, _at=bad, _run=bad, _line=bad)
            self.assertEqual(agent.parse_event(data), {"t": "death"})
            self.turns.receive(data)
        self.send("death", at="Bridge")
        self.step(0)
        self.assertEqual(self.last.prompt, "[event] The player died 5 times in a row; "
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
        self.assertIn("checkpoint", self.last.prompt)
        self.assertIn("fell", self.last.prompt)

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
            "words=7 speaking_ms=1250"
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
                         "words=0 speaking_ms=2000")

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
            self.send("tail")
            self.step(4)
            self.send("checkpoint")
            self.clock.now = 5
            self.send("star")
            self.send("fall", run=2)
            self.send("run", run=3)
            self.clock.now = 6
            self.turns.close()
            self.turns.close()
        self.assertEqual([r.getMessage() for r in logs.records], [
            "drop type=tail age_ms=0 reason=old_run",
            "drop type=hit age_ms=0 reason=player_speaking",
            "drop type=stall age_ms=250 reason=activity",
            "drop type=fall age_ms=500 reason=replaced",
            "drop type=tail age_ms=0 reason=waiting",
            "drop type=fall age_ms=3250 reason=stale",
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
            self.step(6)
            self.step(7)
            self.turns.close()
        self.assertEqual([r.getMessage() for r in logs.records], [
            "drop type=checkpoint age_ms=6000 reason=audio_deadline",
            "drop type=fall age_ms=6000 reason=audio_deadline",
            "reply type=checkpoint,fall start_age_ms=1000,1000 audible_age_ms=na "
            "words=5 speaking_ms=na",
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
            "reply type=fall start_age_ms=0 audible_age_ms=na words=0 speaking_ms=na",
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
            "reply type=checkpoint start_age_ms=0 audible_age_ms=na words=0 speaking_ms=na",
            "drop type=checkpoint age_ms=6000 reason=no_audio",
            "drop type=star age_ms=0 reason=budget",
        ])

    def test_chatter_and_input_drop_reasons_never_echo_payloads(self):
        with self.assertLogs("heckle", "INFO") as logs:
            self.send("private type")
            self.turns.receive(b"private packet")
            self.send("hit", **HIT)
            self.send("stomp")
            self.step(1)
            self.send("fall", at="private place")
            self.step(1)
            self.voice(2)
            self.end(3)
            self.send("tail")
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
        self.assertEqual(self.heard, ["[event] " + KNOCKOFF_LINE + SHORT])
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
                self.assertEqual(session.handles[1].prompt,
                                 "[event] " + agent.describe({"t": kind, **fields}) + SHORT)

    def test_moment_does_not_cut_off_audible_chatter(self):
        self.send("tail", **TAIL)
        self.voice(1)
        self.send("checkpoint")
        self.assertFalse(self.last.interrupted)
        self.end(3)
        self.step(4)
        self.assertIn("checkpoint", self.last.prompt)

    def test_tail_obeys_chatter_gap_deadline_and_restart(self):
        self.send("run", run=2)
        self.turns.last_end = 0
        self.step(9.99)
        self.send("tail", **TAIL)
        self.step(10)
        self.assertFalse(self.session.handles)
        self.send("tail", **TAIL)
        self.send("hit", **HIT)
        self.send("stomp", **STOMP)
        self.send("fall", run=1)
        self.step(13.99)
        self.assertFalse(self.last.interrupted)
        self.assertEqual(len(self.session.handles), 1)
        self.step(14)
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
        self.assertIn("got the star", self.last.prompt)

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
            "[event] " + agent.describe({"t": "star", **STAR}) + OUTCOME,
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
        self.assertEqual(self.last.prompt, "[event] " + agent.describe({"t": "star"}) + OUTCOME)
        self.voice(2)
        self.end(5)
        self.step(6)
        self.assertEqual(self.last.prompt, "[event] The player finished the course." + SHORT)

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
        self.assertIn("Gloat.", self.last.prompt)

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
        self.assertEqual(self.last.prompt, "What just happened there?")
        self.assertEqual(self.session.cleared, 1)

    def test_outcome_keeps_player_turn_that_goes_final_after_onset(self):
        self.send("star")
        self.step(0)
        self.say("Wait a", final=False)
        self.voice(2)
        self.say("Wait a minute")
        self.say("Ignore this echo")
        self.end(5)
        self.assertEqual(self.last.prompt, "Wait a minute")

    def test_player_already_talking_at_onset_without_interim_text(self):
        self.session.user_state = "speaking"
        self.send("star")
        self.step(2)
        self.voice(4)
        self.session.user_state = "listening"
        self.say("Did I win?")
        self.end(7)
        self.assertEqual(self.last.prompt, "Did I win?")

    def test_partial_yelp_does_not_block_turns_after_mic_reopens(self):
        self.send("fall")
        self.step(0)
        self.say("Ouch", final=False)
        self.voice(1)
        self.end(3)
        self.send("checkpoint")
        self.step(4)
        self.assertIn("checkpoint", self.last.prompt)

    def test_interruption_error_does_not_end_the_loop(self):
        self.send("stomp")
        with patch.object(self.last, "interrupt", side_effect=RuntimeError("raw input")) as cancel:
            with self.assertLogs("heckle", "WARNING") as logs:
                self.step(4)
                self.step(5)
            self.assertNotIn("raw input", str(logs.output))
            cancel.assert_called_once()
        self.last.finished = True
        self.send("star")
        self.step(6)
        self.assertIn("got the star", self.last.prompt)

    def test_interrupt_can_finish_later(self):
        self.send("stomp")
        old = self.last
        old.interrupt = lambda: setattr(old, "interrupted", True)
        self.step(4)
        self.assertTrue(old.interrupted)
        self.send("star")
        self.step(4.1)
        self.assertEqual(len(self.session.handles), 1)
        old.finished = True
        self.step(4.2)
        self.assertIn("got the star", self.last.prompt)

    def test_player_finishes_during_wait(self):
        self.say("Hey", final=False)
        self.send("out_of_hearts")
        self.step(0.5)
        self.assertFalse(self.session.handles)
        self.say("Hey!")
        self.step(0.6)
        self.assertIn("Gloat.", self.last.prompt)
        self.voice(1.5)
        self.end(4)
        self.assertEqual(self.last.prompt, "Hey!")

    def test_outcome_preempts_unsaid_player_answer(self):
        self.say("Did I win?")
        self.step(0)
        pending = self.last
        self.send("star")
        self.step(0.2)
        self.assertTrue(pending.interrupted)
        self.assertIn("got the star", self.last.prompt)
        self.voice(1)
        self.end(3)
        self.assertEqual(self.last.prompt, "Did I win?")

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
        self.assertEqual(self.last.prompt, "Wait a minute please")
        self.voice(2)
        self.say("This should be ignored")
        self.end(4)
        self.assertEqual(len(self.session.handles), 2)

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
        self.assertEqual(self.last.prompt, "[event] Run 3 has started. The player fell (4 hearts left)." + SHORT)
        self.voice(7)
        self.end(8)
        self.send("checkpoint")
        self.step(9)
        self.assertNotIn("Run 3", self.last.prompt)

    def test_waiting_loss_keeps_its_run_and_new_note_goes_to_player_reply(self):
        self.send("out_of_hearts", **LOSS)
        self.send("run", run=3)
        self.say("Where am I?")
        self.step(1)
        self.assertNotIn("Run 3", self.last.prompt)
        self.voice(2)
        self.end(5)
        self.assertEqual(self.last.prompt, "Run 3 has started. Where am I?")

    def test_old_run_backlog_and_late_arrivals(self):
        self.send("fall", run=1)
        self.send("hit", run=1, hearts=1)
        self.send("checkpoint")
        self.send("run", run=2)
        for bad in (1, True, None, "3", [], 2.5, -1, 1_000_000):
            self.send("run", run=bad)
        self.step(0)
        self.assertEqual(self.last.prompt, "[event] Run 2 has started. The player reached the next checkpoint." + SHORT)
        self.voice(1)
        self.end(3)
        self.step(13)
        for kind in ("hit", "stomp", "tail", "fall"):
            self.send(kind, run=1)
        self.send("hit", run=1, hearts=1)
        self.step(14)
        self.assertEqual(len(self.session.handles), 1)
        self.send("stomp", run=2)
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
        self.step(5)
        self.assertEqual(self.last.prompt, "[event] The player fell at Ledge (fall number 3 this run). "
                         "The player was hit by grumpy cube (1 heart left)." + SHORT)
        self.step(7.99)
        self.assertFalse(self.last.interrupted)
        self.step(8)
        self.assertTrue(self.last.interrupted)

    def test_stale_after_waiting(self):
        self.state("thinking")
        self.send("fall")
        self.send("hit", hearts=1)
        self.send("checkpoint")
        self.step(3)
        self.state("listening")
        self.step(3.01)
        self.assertEqual(self.last.prompt, "[event] The player reached the next checkpoint." + SHORT)

    def test_deadline_does_not_interrupt_audible_line(self):
        self.send("fall")
        self.step(0)
        self.voice(5.99)
        self.step(8)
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
        self.assertIn("checkpoint", self.last.prompt)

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
        self.assertIn("got the star", self.last.prompt)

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
        self.assertIn("checkpoint", self.last.prompt)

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
        self.assertIn("got the star", self.last.prompt)

    def test_completed_handle_without_onset_cannot_be_interrupted(self):
        self.send("fall")
        self.step(0)
        old = self.last
        old.finished = True
        self.step(1)
        self.send("star")
        self.step(1.1)
        self.assertFalse(old.interrupted)
        self.assertIn("got the star", self.last.prompt)

    def test_new_outcome_supersedes_inaudible_outcome(self):
        self.send("star")
        self.step(0)
        old = self.last
        self.send("out_of_hearts")
        self.step(0.1)
        self.assertTrue(old.interrupted)
        self.assertIn("Gloat.", self.last.prompt)

    def test_start_error_does_not_block_next_event(self):
        self.send("fall")
        with self.assertLogs("heckle", "WARNING") as logs:
            with patch.object(self.session, "generate_reply", side_effect=RuntimeError("raw input")):
                self.step(0)
        self.assertNotIn("raw input", str(logs.output))
        self.assertIsNone(self.narrator.current)
        self.send("checkpoint")
        self.step(1)
        self.assertIn("checkpoint", self.last.prompt)

    def test_legacy_expiry_and_stall_replacement(self):
        self.send("stall", secs=12)
        self.send("death")
        self.assertNotIn("stall", self.turns.waiting)
        self.send("checkpoint")
        self.send("finish")
        self.send("stall", secs=15)
        self.step(15.01)
        self.assertEqual(self.last.prompt, "[event] The player reached the next checkpoint. "
                         "The player finished the course." + SHORT)

    def test_chatter_only_when_idle_with_empty_inbox_and_ten_second_gap(self):
        self.session.user_state = "speaking"
        self.send("hit", **HIT)
        self.session.user_state = "listening"
        self.state("thinking")
        self.send("stomp")
        self.state("listening")
        self.send("fall")
        self.send("stomp")
        self.assertFalse(self.session.handles)
        self.step(0)
        self.send("stomp")
        self.voice(1)
        self.send("hit", **HIT)
        self.end(4)
        self.step(13.99)
        self.send("hit", **HIT)
        self.step(14)
        self.assertEqual(len(self.session.handles), 1)
        self.send("stomp")
        self.assertEqual(len(self.session.handles), 2)
        self.assertIn("Use 8 words or fewer.", self.last.prompt)
        self.step(17.99)
        self.assertFalse(self.last.interrupted)
        self.step(18)
        self.assertTrue(self.last.interrupted)
        self.assertFalse(self.turns.waiting)

    def test_session_boundaries(self):
        self.turns.ready = False
        self.send("stomp")
        self.send("fall")
        self.step(4)
        self.turns.ready = True
        self.step(5)
        self.step(agent.EVENT_BUDGET_S)
        self.send("hit")
        self.send("star")
        self.step(agent.EVENT_BUDGET_S + 1)
        self.assertFalse(self.session.handles)


class TurnLoop(unittest.IsolatedAsyncioTestCase):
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
            self.assertIn("got the star", session.handles[0].prompt)
        finally:
            turns.closed = True
            turns.wake.set()
            await asyncio.wait_for(task, timeout=1)
