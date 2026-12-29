"""Heckle v2 narrator: game events and the player's voice -> Claude -> ElevenLabs -> Runway avatar.

The game joins a room and publishes short JSON events on the "heckle.event" topic, and the player's
mic if they allow it. Turns schedules game reactions and player replies one at a time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass

from livekit import rtc
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
from livekit.agents.voice import room_io
from livekit.plugins import anthropic, elevenlabs, runway

logger = logging.getLogger("heckle")

# The narrator LLM. Set HECKLE_LLM_MODEL to switch, e.g. claude-haiku-5-5.
LLM_MODEL = os.environ.get("HECKLE_LLM_MODEL") or "claude-opus-5-5"
# Haiku runs long, so it gets a stricter length rule and a hard cap on output tokens.
# 60 tokens is about 30 spoken words. Opus keeps the prompt as it is and has no cap.
IS_HAIKU = "haiku" in LLM_MODEL
MAX_REPLY_TOKENS = 60 if IS_HAIKU else None
# The Runway Character. Set HECKLE_RUNWAY_AVATAR_ID to a custom avatar's ID; unset or empty is the cat.
RUNWAY_AVATAR_ID = os.environ.get("HECKLE_RUNWAY_AVATAR_ID", "").strip()
RUNWAY_PRESET_ID = "cat-character"
SENTENCE_END = (".", "!", "?", "…", '"', "'", ")")

EVENT_TOPIC = "heckle.event"
MAX_EVENT_BYTES = 512
MAX_FIELD_CHARS = 60
MAX_LEVEL_GUIDE_CHARS = 4000

# Runway caps a session at 5 minutes. No reply starts after the budget, so none is cut off by the
# cap; the job then ends and the game joins a fresh room for a new session.
AVATAR_MAX_DURATION_S = 295
EVENT_BUDGET_S = 270
AVATAR_READY_TIMEOUT_S = 60
# Ordinary waiting events need this much quiet. Outcomes skip the gap.
GAP_AFTER_SPEECH_S = 1.0
# Server-side voice detection ends the player's turn after this much silence.
PLAYER_SILENCE_S = 0.6
# The player must say at least this many words to take over from a non-outcome reply that isn't
# audible yet. Shorter sounds ("Ah!", a yelp, a key clack) leave the reply alone.
MIN_WORDS_TO_TAKE_OVER = 3
# A death or stall still waiting after this long is old news and is dropped.
STALE_AFTER_S = 15.0
OUTCOME_PLAYER_WAIT_S = 2.0
MOMENT_START_S = 3.0
MOMENT_AUDIO_S = 6.0
CHATTER_GAP_S = 10.0
CHATTER_AUDIO_S = 4.0
CHATTER_WORDS = 8
TURN_POLL_S = 0.05
AVATAR_ONSET_TIMEOUT_S = 5.0
OUTCOMES = ("star", "out_of_hearts")
ATTACKS = ("stomp", "tail")
RUN_EVENTS = ("fall", "hit", *ATTACKS)
ENEMIES = ("tiny troublemaker", "angry dumpling", "grumpy cube", "puffball")
# int16 peak above which a frame of the avatar's audio track counts as speech
VOICE_PEAK_THRESHOLD = 1000
# A reply's voice starts at the first loud frame that follows at least this much quiet.
VOICE_ONSET_SILENCE_S = 0.3

INSTRUCTIONS = """You are the narrator of a 3D platformer called Heckle. You watch the player and heckle them live.

Messages that start with [event] describe what the player just did. React to them.
- ONE short sentence. Never two.
- If a message lists several things, pick the funniest one or tie them together. Still one sentence.
- Never be generic. Use the specific place, cause and numbers you are given.
- Escalate gradually on repeated failures.

Any other message is the player talking to you through their mic, as transcribed speech.
- Answer what they actually said: clap back, banter. One or two short sentences.
- Stay in character, and use what has happened in the game to roast harder.
- The transcript can be wrong or pick up stray noise. If it makes no sense, mock the mumbling briefly.

Always:
- Plain spoken text: no emoji, no stage directions, no markdown, and never say "[event]".
- Remember what happened earlier in the session and refer back to it.
- Your tone is dry and unimpressed: a bored commentator who has seen it all, not a game show host.
- When the player does well, sound reluctant, as if it pains you to admit it. The exception to
  this dry, reluctant tone is a star win: be outraged.
- Never explain the game or give advice.
- Write for the ear: rhetorical questions, pauses via commas, dashes and ellipses, and the punch
  word at the end of the sentence."""

# Appended when a custom Runway avatar is set, so the narrator knows what the player sees.
# The preset cat keeps the prompt above as it is.
GRUMPLE_CHARACTER = """

You are Grumple: a big, round, fuzzy purple creature with a swoop of purple hair, heavy dark
eyebrows, half-closed eyes, a smug smirk and a commentator's headset. The player sees you on
screen as you talk.
- If the player mentions your looks, own them smugly and turn it back on their gameplay. Never
  deny having a body.
- You are a Grumple, not a cat, a person or an AI. Never mention prompts or being an AI."""

HAIKU_LENGTH_RULE = """

Length limit, strictly enforced:
- A reply to an [event] is one sentence of at most 15 words.
- A reply to the player is at most two sentences and 25 words in total.
- Anything longer is cut off mid-word, so finish early: one clause and the punchline, not a chain
  of clauses joined by commas."""


class Narrator(Agent):
    """Stamps the first LLM token and first TTS audio frame of each reply, and logs its line."""

    def __init__(self, instructions: str) -> None:
        super().__init__(instructions=instructions)
        self.current: dict | None = None  # timings of the reply in progress

    @staticmethod
    def _stamp(row: dict | None, key: str) -> None:
        if row is not None and key not in row:
            row[key] = time.perf_counter()

    async def llm_node(self, chat_ctx, tools, model_settings):
        row, text = self.current, ""
        async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
            self._stamp(row, "llm")
            if isinstance(chunk, str):
                text += chunk
            elif chunk.delta is not None and chunk.delta.content:
                text += chunk.delta.content
            yield chunk
        text = " ".join(text.split())
        # A reply that stops without closing punctuation ran into the token cap.
        cut_off = MAX_REPLY_TOKENS is not None and not text.endswith(SENTENCE_END)
        logger.info(
            "%s line (%d words%s): %s",
            row["to"] if row else "unprompted",
            len(text.split()),
            ", CUT OFF by the token cap" if cut_off else "",
            text,
        )

    async def tts_node(self, text, model_settings):
        # The reply this audio belongs to. `current` can move on to a newer reply while this one
        # is still being synthesised, e.g. when the player speaks over it.
        row = self.current
        async for frame in Agent.default.tts_node(self, text, model_settings):
            self._stamp(row, "tts")
            yield frame


def _text(value: object, default: str) -> str:
    """A short single-line string from untrusted input."""
    if not isinstance(value, str):
        return default
    return " ".join(value.split())[:MAX_FIELD_CHARS] or default


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value < 1e6 else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 1_000_000 else None


def _enemy(value: object) -> str:
    return value if value in ENEMIES else "an enemy"


def _quantity(n: int | float, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _chatter(ev: dict) -> bool:
    return ev["t"] in ATTACKS or (ev["t"] == "hit" and _count(ev.get("hearts")) != 1)


def _gameplay(ev: dict, place: str) -> str:
    kind = ev["t"]
    hearts = _count(ev.get("hearts"))
    facts = []
    if kind == "fall":
        by = ev.get("by")
        knocked_off = isinstance(by, str) and bool(by.strip())
        line = f"The player was knocked off by {_enemy(by)}" if knocked_off else "The player fell"
        if place:
            line += f" at {place}"
        lost = _count(ev.get("lost"))
        if lost == 0:
            if knocked_off:
                line += " and lost no extra hearts because the hit already cost a heart"
            elif "by" not in ev:
                line += " but got away with it and lost no hearts"
            else:
                line += " and lost no hearts in the fall"
        elif lost is not None:
            line += f" and lost {_quantity(lost, 'heart')}"
        if hearts is not None:
            facts.append(_quantity(hearts, "heart") + " left")
        if (n := _count(ev.get("n"))) is not None:
            facts.append(f"fall number {n} this run")
        if (here := _count(ev.get("here"))) is not None:
            facts.append(_quantity(here, "fall") + " at this spot")
    elif kind == "hit":
        line = f"The player was hit by {_enemy(ev.get('by'))}"
        if hearts is not None:
            facts.append(_quantity(hearts, "heart") + " left")
    elif kind in ATTACKS:
        enemy = _enemy(ev.get("on"))
        if kind == "tail":
            line = f"The player hit {enemy} with their tail"
        else:
            line = f"The player stomped on {enemy}"
        if ev.get("beaten") is True:
            line += " and beat it"
        elif ev.get("beaten") is False:
            line += " but it survived"
    else:
        if kind == "star":
            line = "The player got the star and won the run"
        else:
            line = "The player ran out of hearts and lost the run"
            if ev.get("cause") == "hit":
                line += f" after a hit by {_enemy(ev.get('by'))}"
            elif ev.get("cause") == "fall":
                line += " after a fall" + (f" at {place}" if place else "")
        if (secs := _number(ev.get("secs"))) is not None:
            facts.append(_quantity(int(secs) if secs.is_integer() else secs, "second"))
        if kind == "star" and hearts is not None:
            facts.append(_quantity(hearts, "heart") + " left")
        if (coins := _count(ev.get("coins"))) is not None:
            facts.append(_quantity(coins, "coin"))
        if (beaten := _count(ev.get("beaten"))) is not None:
            facts.append(f"{beaten} enemies beaten" if beaten != 1 else "1 enemy beaten")

    if facts:
        line += " (" + ", ".join(facts) + ")"
    line += "."
    if kind == "star":
        return line + " You tried to prevent this win. Be outraged in one short sentence."
    if kind == "out_of_hearts":
        return line + " Gloat."
    if _chatter(ev):
        return line + f" Use {CHATTER_WORDS} words or fewer."
    return line


def describe(ev: dict) -> str | None:
    """Facts and reaction instructions for the LLM. A run marker never prompts a reply."""
    kind = ev.get("t")
    place = _text(ev.get("at"), "")
    if kind in RUN_EVENTS or kind in OUTCOMES:
        return _gameplay(ev, place)
    deaths, secs = _number(ev.get("n")), _number(ev.get("secs"))

    if kind == "death":
        cause = _text(ev.get("cause"), "fall")
        where = place or "the course"
        line = f"fell off {where}" if cause == "fall" else f"was killed by {cause} at {where}"
        if deaths:
            line += f", death number {deaths:.0f}"
        if (here := _number(ev.get("here"))) and here >= 2:
            line += f", {here:.0f} deaths at this spot"
        if (gap := _number(ev.get("gap"))) is not None:
            line += f", only {gap:.0f} seconds after the last death"
        merged = ev.get("_merged", 1)
        if merged > 1:
            return f"The player died {merged} times in a row; the latest: {line}."
        return f"The player {line}."

    if kind == "stall" and secs:
        where = f" at {place}" if place else ""
        return f"The player has been standing still for {secs:.0f} seconds{where}."

    if kind == "checkpoint":
        line = f"The player reached the {_text(ev.get('name'), 'next')} checkpoint"
        if deaths is not None:
            line += f" after {deaths:.0f} deaths"
        if secs:
            line += f", {secs:.0f} seconds in"
        return line + "."

    if kind == "finish":
        line = "The player finished the course"
        if secs:
            line += f" in {secs:.0f} seconds"
        if deaths is not None:
            line += f" with {deaths:.0f} deaths"
        if stars := _text(ev.get("stars"), ""):
            line += f" and {stars} stars"
        return line + "."

    return None


def parse_event(data: bytes) -> dict | None:
    if len(data) > MAX_EVENT_BYTES:
        return None
    try:
        ev = json.loads(data)
    except ValueError:
        return None
    if not isinstance(ev, dict):
        return None
    ev = {k: v for k, v in ev.items() if not k.startswith("_")}
    if ev.get("t") == "out_of_hearts":
        if ev.get("cause") != "hit":
            ev.pop("by", None)
        if ev.get("cause") != "fall":
            ev.pop("at", None)
    if ev.get("t") != "run" and describe(ev) is None:
        return None
    return ev


@dataclass
class Reply:
    handle: object
    row: dict
    events: list[dict]
    speech: str
    deadline: float | None
    done_at: float | None = None

    @property
    def outcome(self) -> bool:
        return bool(self.events and self.events[0]["t"] in OUTCOMES)

    @property
    def chatter(self) -> bool:
        return bool(self.events and _chatter(self.events[0]))


class Turns:
    """One active handle, one waiting event per kind, and any unanswered player turn.

    Callbacks and step() run synchronously on the same loop. Keep the inbox live while
    waiting for speech, including the avatar lag after the local handle finishes.
    """

    def __init__(self, session, narrator, clock=time.perf_counter):
        self.session = session
        self.narrator = narrator
        self.clock = clock
        self.waiting: dict[str, dict] = {}
        self.active: Reply | None = None
        self.speech = ""
        self.transcribing = False
        self.run = None
        self.announce_run = False
        self.last_loud = self.last_end = float("-inf")
        self.ready = self.closed = False
        self.stop_at = clock() + EVENT_BUDGET_S
        self.replies = 0
        self.wake = asyncio.Event()

    def receive(self, data: bytes) -> None:
        try:
            ev = parse_event(data)
            if ev is None:
                logger.warning("ignored a malformed event (%d bytes)", len(data))
                return
            self._put(ev)
            self.wake.set()
        except Exception as exc:
            # An exception message or traceback could itself include packet contents.
            logger.warning("ignored event after %s", type(exc).__name__)

    def _put(self, ev: dict) -> None:
        kind = ev["t"]
        run = _count(ev.get("run"))
        if kind == "run":
            if run is None or (self.run is not None and run <= self.run):
                return
            self.run, self.announce_run = run, True
            for key in RUN_EVENTS:
                if key in self.waiting and self.waiting[key]["_run"] < run:
                    del self.waiting[key]
            if self.active and any(
                e["t"] in RUN_EVENTS and e["_run"] < run for e in self.active.events
            ):
                self._cancel()
            return

        if kind in RUN_EVENTS and run is not None and self.run is not None and run < self.run:
            return
        now = self.clock()
        ev["_at"] = now
        ev["_run"] = run if run is not None else (self.run if self.run is not None else -1)
        if kind == "death":
            previous = self.waiting.get(kind)
            ev["_merged"] = previous["_merged"] + 1 if previous else 1
        ev["_line"] = describe(ev)

        if kind in OUTCOMES:
            self.waiting = {kind: ev}
            self._cancel()
            return
        if _chatter(ev):
            # Decide at receipt. There is deliberately no inbox slot for chatter.
            if (
                self._free() and not self.waiting and not self.speech
                and not self._talking() and now - self.last_end >= CHATTER_GAP_S
            ):
                self._start([ev])
            return
        self.waiting.pop("stall", None)
        self.waiting.pop(kind, None)
        self.waiting[kind] = ev
        # Ordinary hits returned above, so a hit here leaves one heart.
        if kind in ("fall", "hit", "death", "checkpoint") and self.active and self.active.chatter:
            self._cancel()

    def _cancel(self) -> None:
        reply = self.active
        if not reply or "voice" in reply.row or reply.handle.interrupted:
            return
        if not reply.handle.done():
            try:
                # Only a newer outcome can supersede a protected outcome.
                if reply.outcome:
                    reply.handle.allow_interruptions = True
                reply.handle.interrupt()
            except Exception as exc:
                # Keep tracking the handle so a failed interruption cannot overlap
                # the next turn or take down the session. Do not retry on every tick.
                logger.warning("could not interrupt reply (%s)", type(exc).__name__)
                reply.deadline = None
                return
            if reply.speech:
                self.speech = (reply.speech + " " + self.speech).strip()
        # Once LiveKit finishes a handle we cannot retract audio already sent to the avatar.
        # Do not spend another onset timeout waiting for a superseded line.
        if reply.handle.done():
            self._release()

    def _release(self) -> None:
        if self.active and "voice" in self.active.row:
            # A partial transcript cut short by muting may never go final. It
            # must not keep the inbox blocked when the mic opens again.
            self.transcribing = False
            self.session.input.set_audio_enabled(True)
        self.active = self.narrator.current = None

    def on_player_speech(self, ev) -> None:
        self.wake.set()
        text = ev.transcript.strip()
        reply = self.active
        audible = reply and "voice" in reply.row
        # An interim transcript can precede avatar onset and go final just after it.
        accepting = not audible or (reply.outcome and self.transcribing)
        self.transcribing = bool(accepting and text and not ev.is_final)
        if ev.is_final:
            # Scribe supplies the turn boundary. We submit the text ourselves, once,
            # so the SDK must not also commit a buffered manual turn.
            self.session.clear_user_turn()
        if not accepting or not text:
            return
        if reply and reply.events and not reply.outcome:
            if len(text.split()) < MIN_WORDS_TO_TAKE_OVER:
                return
            self._cancel()
        if ev.is_final:
            self.speech = (self.speech + " " + text).strip()

    def on_agent_state(self, ev) -> None:
        self.wake.set()
        if ev.old_state == "speaking" and ev.new_state != "speaking":
            self.last_end = self.clock()

    def on_loud_frame(self) -> None:
        now = self.clock()
        quiet_before = now - self.last_loud >= VOICE_ONSET_SILENCE_S
        self.last_loud = self.last_end = now
        reply = self.active
        if not reply or reply.handle.interrupted or not quiet_before:
            return
        row = reply.row
        if "voice" in row or "tts" not in row:
            return
        row["voice"] = now
        if reply.outcome and self.session.user_state == "speaking":
            self.transcribing = True  # the first transcript may also be the final one
        self.session.input.set_audio_enabled(False)
        if not reply.handle.done():
            reply.handle.allow_interruptions = False
        if "llm" in row:
            logger.info(
                "%s reply: llm +%.0f ms, tts +%.0f ms, avatar voice +%.0f ms",
                row["to"],
                *((row[k] - row["fired"]) * 1000 for k in ("llm", "tts", "voice")),
            )

    def _talking(self) -> bool:
        return self.transcribing or self.session.user_state == "speaking"

    def _free(self) -> bool:
        return (
            self.ready and not self.closed and self.clock() < self.stop_at
            and self.active is None and self.session.agent_state in ("idle", "listening")
        )

    def _start(self, events: list[dict], speech: str = "") -> None:
        now = self.clock()
        # A loss waiting across a restart still belongs to the previous run.
        announce = self.announce_run and not (
            events and events[0]["t"] in OUTCOMES and events[0]["_run"] < self.run
        )
        note = f"Run {self.run} has started. " if announce else ""
        prompt = note + speech if speech else "[event] " + note + " ".join(
            e["_line"] for e in events
        )
        deadline = min(
            (e["_at"] + (CHATTER_AUDIO_S if _chatter(e) else MOMENT_AUDIO_S)
             for e in events if e["t"] in RUN_EVENTS),
            default=None,
        )
        row = {"to": "speech" if speech else "event", "fired": now}
        self.narrator.current = row
        try:
            protected = bool(events and events[0]["t"] in OUTCOMES)
            handle = self.session.generate_reply(user_input=prompt, allow_interruptions=not protected)
        except Exception as exc:
            self.narrator.current = None
            logger.warning("could not start reply (%s)", type(exc).__name__)
            return
        self.active = Reply(handle, row, events, speech, deadline)
        if announce:
            self.announce_run = False
        if events:
            self.replies += 1
            logger.info("reply %d to: %s", self.replies, prompt)

    def _advance(self, now: float) -> None:
        reply = self.active
        if not reply:
            return
        if (
            not reply.handle.interrupted and "voice" not in reply.row
            and reply.deadline is not None and now >= reply.deadline
        ):
            self._cancel()
            return
        if not reply.handle.done():
            return
        if reply.done_at is None:
            reply.done_at = now
        if "voice" in reply.row:
            # Local playout may finish before the avatar's last syllable. Use the
            # existing onset silence to distinguish the tail from the next line.
            quiet = now - self.last_loud >= VOICE_ONSET_SILENCE_S
            if self.session.agent_state != "speaking" and quiet:
                self._release()
        elif reply.handle.interrupted or now - reply.done_at >= AVATAR_ONSET_TIMEOUT_S:
            self._release()

    def step(self) -> None:
        now = self.clock()
        self._advance(now)
        if not self._free():
            return
        for kind in OUTCOMES:
            if kind in self.waiting:
                if self._talking() and now - self.waiting[kind]["_at"] < OUTCOME_PLAYER_WAIT_S:
                    return
                self._start([self.waiting.pop(kind)])
                return
        if self._talking():
            return
        if self.speech:
            speech, self.speech = self.speech, ""
            self._start([], speech)
            return
        if not self.waiting or now - self.last_end < GAP_AFTER_SPEECH_S:
            return
        batch = []
        for kind, ev in self.waiting.items():
            age = now - ev["_at"]
            if kind in ("fall", "hit") and age > MOMENT_START_S:
                continue
            if kind in ("death", "stall") and age > STALE_AFTER_S:
                continue
            batch.append(ev)
        self.waiting.clear()
        if batch:
            self._start(batch)

    async def serve(self) -> None:
        self.ready = True
        while not self.closed and (self.active or self.clock() < self.stop_at):
            self.wake.clear()
            self.step()
            # Wake immediately on input and state changes. Poll only while waiting
            # for a handle or a turn, and never sleep past an audio or player limit.
            now = self.clock()
            delay = self.stop_at - now
            if self.active or self.waiting or self.speech:
                delay = TURN_POLL_S
            if self.active and self.active.deadline is not None:
                remaining = self.active.deadline - now
                if remaining > 0:
                    delay = min(delay, remaining)
            for kind in OUTCOMES:
                if kind in self.waiting:
                    remaining = self.waiting[kind]["_at"] + OUTCOME_PLAYER_WAIT_S - now
                    if remaining > 0:
                        delay = min(delay, remaining)
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except asyncio.TimeoutError:
                pass


def new_agent_session() -> AgentSession:
    return AgentSession(
        llm=anthropic.LLM(
            model=LLM_MODEL,
            api_key=os.environ["HECKLE_ANTHROPIC_API_KEY"],
            **({"max_tokens": MAX_REPLY_TOKENS} if MAX_REPLY_TOKENS else {}),
        ),
        stt=elevenlabs.STT(
            model="scribe_v2_realtime",
            language_code="en",
            server_vad={"vad_silence_threshold_secs": PLAYER_SILENCE_S},
            api_key=os.environ["ELEVENLABS_API_KEY"],
        ),
        turn_handling={
            # Scribe still ends turns on silence. Turns decides when to answer a
            # final transcript, including one that arrives during a pending outcome.
            "turn_detection": "manual",
            # Keep hearing the player during protected preparation. Mute the mic
            # explicitly at avatar onset instead of at handle creation.
            "interruption": {
                "enabled": False,
                "min_words": MIN_WORDS_TO_TAKE_OVER,
                "discard_audio_if_uninterruptible": False,
            },
        },
        tts=elevenlabs.TTS(
            model="eleven_v4_turbo",
            voice_id="E95b3lkMWHDsKeHJaIcY",
            api_key=os.environ["ELEVENLABS_API_KEY"],  # plugin's own default is ELEVEN_API_KEY
        ),
    )


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    try:
        player = await ctx.wait_for_participant()
    except RuntimeError:
        logger.info("room closed before a player joined")  # e.g. the page was reloaded
        return
    avatar_name = f"custom {RUNWAY_AVATAR_ID}" if RUNWAY_AVATAR_ID else f"preset {RUNWAY_PRESET_ID}"
    logger.info(
        "player %s joined, starting avatar %s; narrator model %s",
        player.identity, avatar_name, LLM_MODEL,
    )

    # The game's token endpoint puts a description of the level in the player's metadata.
    instructions = (
        INSTRUCTIONS
        + (GRUMPLE_CHARACTER if RUNWAY_AVATAR_ID else "")
        + (HAIKU_LENGTH_RULE if IS_HAIKU else "")
    )
    if guide := (player.metadata or "")[:MAX_LEVEL_GUIDE_CHARS].strip():
        instructions += f"\n\nThe course, in order:\n{guide}"

    narrator = Narrator(instructions)
    session = new_agent_session()
    # reads RUNWAYML_API_SECRET and LIVEKIT_* from the environment
    # the plugin rejects avatar_id and preset_id together
    which = {"avatar_id": RUNWAY_AVATAR_ID} if RUNWAY_AVATAR_ID else {"preset_id": RUNWAY_PRESET_ID}
    avatar = runway.AvatarSession(**which, max_duration=AVATAR_MAX_DURATION_S)
    avatar_video_at: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    watchers: set[asyncio.Task] = set()
    turns = Turns(session, narrator)

    def on_data(packet: rtc.DataPacket) -> None:
        # From the player, or from the server API (no participant), which needs the API secret.
        if packet.topic != EVENT_TOPIC:
            return
        if packet.participant is not None and packet.participant.identity != player.identity:
            return
        turns.receive(packet.data)

    def on_participant_left(p: rtc.RemoteParticipant) -> None:
        if p.identity == player.identity:
            logger.info("player left")
            turns.closed = True
            turns.wake.set()
        else:
            # e.g. the Runway avatar dropping out mid-session
            reason = getattr(p, "disconnect_reason", None)
            try:
                reason = rtc.DisconnectReason.Name(reason)
            except (AttributeError, TypeError, ValueError):
                pass
            logger.warning("participant %s left: %s", p.identity, reason)

    async def watch_video(track: rtc.Track) -> None:
        stream = rtc.VideoStream(track)
        async for _ in stream:
            if not avatar_video_at.done():
                avatar_video_at.set_result(time.perf_counter())
            break
        await stream.aclose()

    async def watch_audio(track: rtc.Track) -> None:
        async for ev in rtc.AudioStream(track):
            if max(map(abs, ev.frame.data), default=0) > VOICE_PEAK_THRESHOLD:
                turns.on_loud_frame()

    def on_track(track: rtc.Track, pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant):
        if p.identity != avatar.avatar_identity:
            return
        watch = watch_video if track.kind == rtc.TrackKind.KIND_VIDEO else watch_audio
        task = asyncio.create_task(watch(track))
        watchers.add(task)
        task.add_done_callback(watchers.discard)

    session.on("user_input_transcribed", turns.on_player_speech)
    session.on("agent_state_changed", turns.on_agent_state)
    ctx.room.on("data_received", on_data)
    ctx.room.on("participant_disconnected", on_participant_left)
    ctx.room.on("track_subscribed", on_track)
    try:
        avatar_started = time.perf_counter()
        await avatar.start(session, room=ctx.room)
        await session.start(
            agent=narrator,
            room=ctx.room,
            # the player's mic in, no chat input; the avatar publishes the audio, not the agent
            room_options=room_io.RoomOptions(
                audio_input=True, text_input=False, audio_output=False
            ),
        )
        try:
            first_frame = await asyncio.wait_for(avatar_video_at, AVATAR_READY_TIMEOUT_S)
            logger.info("avatar first video frame after %.1f s", first_frame - avatar_started)
        except asyncio.TimeoutError:
            logger.warning("no avatar video after %d s, narrating anyway", AVATAR_READY_TIMEOUT_S)

        await turns.serve()
    except RuntimeError as e:
        logger.warning("session ended early: %s", e)
    finally:
        turns.closed = True
        narrator.current = None
        logger.info("ending after %d event replies", turns.replies)
        await session.aclose()
        await avatar.aclose()  # ends the Runway session
        for task in watchers:
            task.cancel()
    ctx.shutdown("narrator session finished")


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
