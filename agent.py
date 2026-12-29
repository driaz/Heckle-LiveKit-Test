"""Heckle v2 narrator: game events and the player's voice -> Claude -> ElevenLabs -> Runway avatar.

The game joins a room and publishes short JSON events on the "heckle.event" topic, and the player's
mic if they allow it. Turns schedules game reactions and player replies one at a time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from collections import Counter
from dataclasses import dataclass

from livekit import rtc
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, llm
from livekit.agents.voice import room_io
from livekit.plugins import anthropic, elevenlabs, runway

logger = logging.getLogger("heckle")

# One model serves the whole session. The optional big model takes priority.
LLM_MODEL = os.environ.get("HECKLE_LLM_MODEL") or "claude-opus-5-5"
LLM_MODEL_BIG = os.environ.get("HECKLE_LLM_MODEL_BIG", "").strip()
MAX_REPLY_TOKENS = 60
MAX_BIG_REPLY_TOKENS = 300
PLAYER_WORDS = 12
EVENT_WORDS = 8
OUTCOME_WORDS = 15
# The Runway Character. Set HECKLE_RUNWAY_AVATAR_ID to a custom avatar's ID; unset or empty is the cat.
RUNWAY_AVATAR_ID = os.environ.get("HECKLE_RUNWAY_AVATAR_ID", "").strip()
RUNWAY_PRESET_ID = "cat-character"

EVENT_TOPIC = "heckle.event"
MAX_EVENT_BYTES = 512
MAX_FIELD_CHARS = 60
MAX_LEVEL_GUIDE_CHARS = 4000
MAX_NAMED_FACT_CHARS = 120

# Stop at a natural break when possible. Only an already accepted outcome
# can use the tail of the avatar session, leaving a second to shut down.
AVATAR_MAX_DURATION_S = 295
FINISH_AFTER_S = 200
EVENT_BUDGET_S = 285
FINAL_OUTCOME_LIMIT_S = AVATAR_MAX_DURATION_S - 1
SHUTDOWN_LIMIT_S = AVATAR_MAX_DURATION_S - 0.5
AVATAR_READY_TIMEOUT_S = 60
# Ordinary waiting events need this much quiet. Outcomes skip the gap.
GAP_AFTER_SPEECH_S = 0.4
# Server-side voice detection ends the player's turn after this much silence.
PLAYER_SILENCE_S = 0.6
# The player must say at least this many words to take over from a non-outcome reply that isn't
# audible yet. Shorter sounds ("Ah!", a yelp, a key clack) leave the reply alone.
MIN_WORDS_TO_TAKE_OVER = 3
FILLERS = ("yeah", "yes", "uh", "um", "ah", "oh", "ok", "okay", "right", "all right", "you know")
# A death or stall still waiting after this long is old news and is dropped.
STALE_AFTER_S = 15.0
OUTCOME_PLAYER_WAIT_S = 2.0
SPEECH_START_S = 5.0
MOMENT_START_S = 5.0
MOMENT_AUDIO_S = 8.0
CHATTER_GAP_S = 5.0
CHATTER_AUDIO_S = 4.0
TURN_POLL_S = 0.05
AVATAR_ONSET_TIMEOUT_S = 5.0
OUTCOMES = ("star", "out_of_hearts")
OUTCOME_STATS = ("secs", "hearts", "coins", "beaten")
ATTACKS = ("stomp", "tail")
RUN_EVENTS = ("fall", "hit", *ATTACKS)
ENEMIES = ("tiny troublemaker", "angry dumpling", "grumpy cube", "puffball")
# int16 peak above which a frame of the avatar's audio track counts as speech
VOICE_PEAK_THRESHOLD = 1000
# A reply's voice starts at the first loud frame that follows at least this much quiet.
VOICE_ONSET_SILENCE_S = 0.3

RUN_BITS = (
    "His minions are threatening to strike.",
    "The star is borrowed and due back tomorrow.",
    "A buyer is touring the fort today.",
    "He told his mother he's winning.",
    "The fort's insurance lapsed this morning.",
    "It's his birthday and nobody remembered.",
    "He insists this is all a training exercise.",
    "Everything wrong with the islands is the fault of Gary, his contractor.",
    "He claims he once did this run in nine seconds.",
    "He's on hold with customer support about the launch springs.",
)


def _run_bits():
    """Deal a fresh shuffle per session and after every ten runs."""
    previous = None
    while True:
        bits = list(RUN_BITS)
        random.shuffle(bits)
        if bits[0] == previous:
            bits[0], bits[1] = bits[1], bits[0]
        yield from bits
        previous = bits[-1]


INSTRUCTIONS = f"""You are the narrator of a 3D platformer called Heckle. You watch the player and heckle them live.

This is your world. The fort is yours, the star behind it is yours, and the enemies are your minions. The player is an intruder trying to steal your star.

How you feel:
- Early in a run: smug. They'll never make it.
- They beat a minion: insulted. Blame the minion, make excuses, or pretend you planned it.
- They fall or get hit: delighted. Take credit, even when it was gravity.
- They reach the fort: rattled, and badly hiding it.
- They run out of hearts: triumphant.
- They take the star: total meltdown. Denial, accusations, bargaining.
- They talk to you: petty banter. React to what they actually said.

How to be funny:
- The player just saw what happened. Never report it. React to it.
- Give an excuse, a lie, a threat, a complaint or a terrible theory. One idea per line.
- Avoid the shape "X happened, and you Y". Vary it: a question, an order, a mutter, a confession.
- Use a number only if the number is the joke.
- One thought, then stop. No second sentence that explains, warns or softens the joke.
- Never open with "Ha", "Fine", "Oh", "Ugh" or "No, no, no". Never open two lines the same way.
- Short beats clever. Six words is plenty.
- Never call enemies interns.
- The cue "This run's bit" is your running joke, not player speech. Use it in about one line in three,
  build on it, and never explain it. Leave earlier runs' bits behind.

Examples of voice only. Never reuse them:
- "I paid extra for that dumpling."
- "Gravity works for me, you know."
- "Fort's closed. Go home."
- "I wasn't even watching. What happened?"
- "Put it down. Put it DOWN!"

Messages starting with [event] describe gameplay. Follow the word limit at the end of the message.

Any other message is the player talking to you through their mic, as transcribed speech.
- Answer the current remark in one sentence of {PLAYER_WORDS} words or fewer.
- Stay in character. You can refer back to earlier gameplay in this session.
- The transcript can be wrong or pick up stray noise. If it makes no sense, mock the mumbling briefly.

Always:
- Give only the spoken line. Never add a correction, apology or comment about the rules.
- Lines marked "Since your last line" or "Earlier player speech" are background only.
  Do not answer them, recap them or contradict them. They describe the past.
- Never claim an enemy survived unless an event explicitly says it survived.
- Plain spoken text: no emoji, no stage directions, no markdown, and never say "[event]".
- Never explain the game or give advice.
- Write for the ear. Finish on the punch word."""

# Appended when a custom Runway avatar is set, so the narrator knows what the player sees.
# The preset cat keeps the prompt above as it is.
GRUMPLE_CHARACTER = """

You are Grumple: a big, round, fuzzy purple creature with a swoop of purple hair, heavy dark
eyebrows, half-closed eyes, a smug smirk and a commentator's headset. The player sees you on
screen as you talk.
- If the player mentions your looks, own them smugly and turn it back on their gameplay. Never
  deny having a body.
- You are a Grumple, not a cat, a person or an AI. Never mention prompts or being an AI."""

LINE_BREAK = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def _text_history(chat_ctx: llm.ChatContext) -> llm.ChatContext:
    """Copy only conversational text. Drop provider blocks, signatures and metadata."""
    history = llm.ChatContext()
    for item in chat_ctx.items:
        if item.type != "message":
            continue
        content = [item.content] if isinstance(item.content, str) else item.content
        parts = [part for part in content if isinstance(part, str)]
        if parts:
            history.add_message(role=item.role, content=parts)
    return history


class Narrator(Agent):
    """Pass only the first line to chat history and speech synthesis."""

    def __init__(self, instructions: str) -> None:
        super().__init__(instructions=instructions)
        self.current: dict | None = None  # timings of the reply in progress

    async def _chunks(self, row, chat_ctx, tools):
        haiku = "haiku" in row["model"].lower()
        kwargs = {}
        if row["big"]:
            kwargs["extra_kwargs"] = {
                "thinking": {"type": "disabled" if haiku else "adaptive"},
                "output_config": {"effort": "low"},
            }
        elif haiku:
            kwargs["extra_kwargs"] = {"thinking": {"type": "disabled"}}
        async with self.session.llm.chat(chat_ctx=_text_history(chat_ctx), tools=tools, **kwargs) as stream:
            async for chunk in stream:
                yield chunk

    async def llm_node(self, chat_ctx, tools, model_settings):
        row = self.current
        if row is None:
            return
        # Retry inside the same handle, with the same input and history. Nothing
        # from an empty attempt should reach speech or create another player turn.
        attempts = 2 if row["kind"] in OUTCOMES else 1
        for attempt in range(attempts):
            if self.current is not row or row.get("cancelled"):
                return
            text, tokens, blank_line = "", "na", False
            stream = self._chunks(row, chat_ctx, tools)
            try:
                async for chunk in stream:
                    usage = getattr(chunk, "usage", None)
                    count = getattr(usage, "completion_tokens", None)
                    if count is not None:
                        tokens = count
                    if blank_line:
                        continue  # Drain for usage only. Never speak the second line.
                    # Forward plain text only, even when a chunk also carries
                    # provider metadata or reasoning alongside the spoken words.
                    if isinstance(chunk, str):
                        delta = chunk
                    else:
                        change = getattr(chunk, "delta", None)
                        if getattr(change, "type", None) in (
                            "thinking", "thinking_delta", "redacted_thinking", "signature_delta"
                        ):
                            continue
                        delta = getattr(change, "content", None)
                        if not isinstance(delta, str) or not delta:
                            continue
                    boundary = LINE_BREAK.search(delta)
                    if boundary:
                        delta = delta[:boundary.start()]
                    text += delta
                    row["words"] = len(text.split())
                    if not row["words"]:
                        blank_line = bool(boundary)
                        continue
                    if delta:
                        yield delta
                    if boundary:
                        return
            finally:
                await stream.aclose()
            if text.strip() or self.current is not row or row.get("cancelled"):
                return
            logger.warning("empty type=%s output_tokens=%s model=%s attempt=%d",
                           row["kind"], tokens, row["model"], attempt + 1)
        row["empty"] = True

    async def tts_node(self, text, model_settings):
        # The reply this audio belongs to. `current` can move on to a newer reply while this one
        # is still being synthesised, e.g. when the player speaks over it.
        row = self.current
        async for frame in Agent.default.tts_node(self, text, model_settings):
            if row is not None:
                # Include silence within the synthesized line. The remote avatar can
                # still be playing it after the local speech handle has finished.
                duration = frame.samples_per_channel / frame.sample_rate
                row["audio_s"] = row.get("audio_s", 0.0) + duration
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


def _filler(text: str, *, partial: bool) -> bool:
    # A partial "yeah, uh, you" can still become "yeah, uh, you know".
    words = re.findall(r"\w+", text.casefold())
    index = 0
    while index < len(words):
        if words[index] in FILLERS:
            index += 1
        elif " ".join(words[index:index + 2]) in FILLERS:
            index += 2
        else:
            tail = " ".join(words[index:])
            return partial and any(phrase.startswith(tail) for phrase in FILLERS)
    return True


def _outcome(ev: dict, previous: str | None = None) -> tuple[str, str | None]:
    won = ev["t"] == "star"
    facts = {}
    if (secs := _number(ev.get("secs"))) is not None:
        facts["secs"] = _quantity(int(secs) if secs.is_integer() else secs, "second")
    if won and (hearts := _count(ev.get("hearts"))) is not None:
        facts["hearts"] = _quantity(hearts, "heart") + " left"
    if (coins := _count(ev.get("coins"))) is not None:
        facts["coins"] = _quantity(coins, "coin")
    if (beaten := _count(ev.get("beaten"))) is not None:
        facts["beaten"] = f"{beaten} enemies beaten" if beaten != 1 else "1 enemy beaten"

    if won:
        line = "The player got the star and won the run"
        reaction = "Total meltdown."
    else:
        line = "The player ran out of hearts and lost the run"
        reaction = "Gloat."
    stat = None
    if facts:
        if previous is None:
            run = _count(ev.get("run")) or _count(ev.get("_run")) or 1
            stat = tuple(facts)[(run - 1) % len(facts)]
        else:
            # Keep the same cycle even when a loss has no hearts field.
            start = OUTCOME_STATS.index(previous) + 1
            cycle = OUTCOME_STATS[start:] + OUTCOME_STATS[:start]
            stat = next(key for key in cycle if key in facts)
        line += f" ({facts[stat]})"
        if won:
            reaction += " You can ignore the number."
    prompt = f"{line}. {reaction} Never reuse wording from your earlier star or loss lines."
    return prompt, stat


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
        if hearts == 1:
            facts.append("1 heart left")
        elif (here := _count(ev.get("here"))) is not None and here >= 2:
            facts.append(f"{here} falls at this spot")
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
    if facts:
        line += " (" + ", ".join(facts) + ")"
    return line + "."


def describe(ev: dict) -> str | None:
    """Facts and reaction instructions for the LLM. A run marker never prompts a reply."""
    kind = ev.get("t")
    place = _text(ev.get("at"), "")
    if kind in OUTCOMES:
        return _outcome(ev)[0]
    if kind in RUN_EVENTS:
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


def _missed_fact(ev: dict) -> tuple[str, str]:
    """Aggregate only known actions and allowlisted names, never the raw packet."""
    kind = ev["t"]
    if kind in ATTACKS:
        return "beat", _enemy(ev.get("on"))
    if kind == "hit":
        return "hit by", _enemy(ev.get("by"))
    return {
        "fall": "fell", "death": "died", "checkpoint": "reached a checkpoint",
        "stall": "stood still", "finish": "finished", "star": "won",
        "out_of_hearts": "lost",
    }[kind], ""


def _fact_line(counts: Counter) -> str:
    def phrases(items):
        for (verb, enemy), n in items.items():
            times = "once" if n == 1 else f"{n} times"
            if verb == "beat":
                target = _quantity(n, enemy) if enemy != "an enemy" else (
                    "an enemy" if n == 1 else f"{n} enemies"
                )
                yield f"beat {target}"
            elif verb == "hit by" and enemy == "an enemy" and n > 1:
                yield f"took {n} hits"
            else:
                yield " ".join(part for part in (verb, enemy, times) if part)

    parts = ", ".join(phrases(counts))
    if len(parts) > MAX_NAMED_FACT_CHARS:
        # Collapse enemy names rather than let a busy run produce a second recap.
        totals = Counter()
        for (verb, enemy), n in counts.items():
            totals[verb, "an enemy" if enemy else ""] += n
        parts = ", ".join(phrases(totals))
    return f"Since your last line: {parts}."


@dataclass
class Reply:
    handle: object
    row: dict
    events: list[dict]
    speech: list[tuple[float, str]]
    deadline: float | None
    run: int | None
    facts: Counter
    earlier_speech_count: int
    done_at: float | None = None

    @property
    def cancelled(self) -> bool:
        return self.row.get("cancelled", False)

    @property
    def outcome(self) -> bool:
        return bool(self.events and self.events[0]["t"] in OUTCOMES)

    @property
    def chatter(self) -> bool:
        return bool(self.events and _chatter(self.events[0]))

    def log(self, last_loud: float) -> None:
        # Parallel lists keep the age of each event in a batch without logging facts.
        arrivals = [e["_at"] for e in self.events] or [self.speech[0][0]]

        def ages(at):
            return ",".join(f"{(at - t) * 1000:.0f}" for t in arrivals)

        audible = speaking = "na"
        if "voice" in self.row:
            audible = ages(self.row["voice"])
            speaking = f'{(last_loud - self.row["voice"]) * 1000:.0f}'
        logger.info(
            "reply type=%s start_age_ms=%s audible_age_ms=%s words=%d speaking_ms=%s model=%s",
            self.row["kind"], ages(self.row["fired"]), audible, self.row.get("words", 0),
            speaking, self.row["model"],
        )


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
        self.speech: list[tuple[float, str]] = []
        self.earlier_speech: list[str] = []
        self.missed = Counter()
        self.last_stat = None
        self.transcribing = False
        self.run = None
        self.bits = _run_bits()
        self.bit = next(self.bits)
        self.announce_run = False
        self.last_loud = self.last_end = float("-inf")
        self.ready = self.closed = False
        started = clock()
        self.finish_after = started + FINISH_AFTER_S
        self.stop_at = started + EVENT_BUDGET_S
        self.hard_stop_at = started + FINAL_OUTCOME_LIMIT_S
        self.replies = 0
        self.wake = asyncio.Event()

    def _drop(self, ev: dict, reason: str, level=logging.INFO) -> None:
        now = self.clock()
        if (
            "_line" in ev and reason not in ("old_run", "new_run", "closed", "budget")
            and (self.run is None or ev["_run"] == self.run)
        ):
            self.missed[_missed_fact(ev)] += ev.get("_merged", 1)
        for arrived in (*ev.get("_earlier_deaths", ()), ev["_at"]):
            logger.log(
                level, "drop type=%s age_ms=%.0f reason=%s",
                ev["t"], (now - arrived) * 1000, reason,
            )

    def _discard_waiting(self, reason: str) -> None:
        for ev in self.waiting.values():
            self._drop(ev, reason)
        self.waiting.clear()

    def receive(self, data: bytes) -> None:
        arrived = self.clock()
        ev = None
        try:
            ev = parse_event(data)
            if ev is None:
                self._drop({"t": "unknown", "_at": arrived}, "malformed", logging.WARNING)
                return
            ev["_at"] = arrived
            if self.closed or arrived >= self.stop_at:
                self._drop(ev, "closed" if self.closed else "budget")
                return
            self._put(ev)
            self.wake.set()
        except Exception as exc:
            # An exception message or traceback could itself include packet contents.
            self._drop(ev or {"t": "unknown", "_at": arrived}, type(exc).__name__, logging.WARNING)

    def _put(self, ev: dict) -> None:
        kind = ev["t"]
        run = _count(ev.get("run"))
        if kind == "run":
            if run is None or (self.run is not None and run <= self.run):
                self._drop(ev, "invalid_run" if run is None else "old_run")
                return
            # A run 1 marker names the opening run already drawn at session start.
            if self.run is not None or run != 1:
                self.bit = next(self.bits)
            self.run, self.announce_run = run, True
            self.missed.clear()
            for key in RUN_EVENTS:
                if key in self.waiting and self.waiting[key]["_run"] < run:
                    self._drop(self.waiting.pop(key), "new_run")
            if self.active and any(
                e["t"] in RUN_EVENTS and e["_run"] < run for e in self.active.events
            ):
                self._cancel("new_run")
            return

        if kind in RUN_EVENTS and run is not None and self.run is not None and run < self.run:
            self._drop(ev, "old_run")
            return
        # Only confirmed wins enter chatter or acquire a _line for missed facts.
        if kind in ATTACKS and ev.get("beaten") is not True:
            self._drop(ev, "not_beaten")
            return
        ev["_run"] = run if run is not None else (self.run if self.run is not None else -1)
        if kind == "death":
            previous = self.waiting.get(kind)
            ev["_merged"] = previous["_merged"] + 1 if previous else 1
        if kind in OUTCOMES:
            ev["_bit"] = self.bit  # A waiting loss can outlive its run.
            ev["_line"], ev["_stat"] = _outcome(ev, self.last_stat)
            self._discard_waiting("outcome")
            self.waiting[kind] = ev
            self._cancel("outcome")
            return
        ev["_line"] = describe(ev)
        if _chatter(ev):
            # Decide at receipt. There is deliberately no inbox slot for chatter.
            self._expire_speech(ev["_at"])
            if not self.ready:
                self._drop(ev, "not_ready")
            elif self._talking():
                self._drop(ev, "player_speaking")
            elif self.waiting or self.speech:
                self._drop(ev, "waiting")
            elif not self._free():
                self._drop(ev, "busy")
            elif ev["_at"] < self.last_end + CHATTER_GAP_S:
                self._drop(ev, "chatter_gap")
            else:
                self._start([ev])
            return
        if kind != "stall" and "stall" in self.waiting:
            self._drop(self.waiting.pop("stall"), "activity")
        previous = self.waiting.pop(kind, None)
        if previous:
            if kind == "death":
                # Counted deaths are represented unless the whole batch is dropped.
                # Retain only their arrival times until we know which happened.
                ev["_earlier_deaths"] = previous.get("_earlier_deaths", [])
                ev["_earlier_deaths"].append(previous["_at"])
            else:
                self._drop(previous, "replaced")
        self.waiting[kind] = ev
        # Ordinary hits returned above, so a hit here leaves one heart.
        if kind in ("fall", "hit", "death", "checkpoint") and self.active and self.active.chatter:
            self._cancel("moment")

    def _cancel(self, reason: str) -> None:
        reply = self.active
        if not reply or "voice" in reply.row or reply.cancelled or reply.handle.interrupted:
            return
        if not reply.handle.done():
            try:
                # Let only this scheduler authorize a takeover, after checking filler.
                reply.handle.allow_interruptions = True
                reply.handle.interrupt()
            except Exception as exc:
                # Keep tracking the handle so a failed interruption cannot overlap
                # the next turn or take down the session. Do not retry on every tick.
                logger.warning("could not interrupt reply (%s)", type(exc).__name__)
                reply.deadline = None
                return
            if reply.speech:
                self.speech = reply.speech + self.speech
        reply.row["cancelled"] = True
        for ev in reply.events:
            self._drop(ev, reason)
        # Once LiveKit finishes a handle we cannot retract audio already sent to the avatar.
        # Do not spend another onset timeout waiting for a superseded line.
        if reply.handle.done():
            self._release()

    def _release(self, reason="no_audio") -> None:
        reply = self.active
        self.active = self.narrator.current = None
        reply.log(self.last_loud)
        if "voice" not in reply.row and not reply.cancelled:
            for ev in reply.events:
                self._drop(ev, reason)
        if "voice" in reply.row and not self.closed:
            # A partial transcript cut short by muting may never go final. It
            # must not keep the inbox blocked when the mic opens again.
            self.transcribing = False
            self.session.input.set_audio_enabled(True)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.wake.set()
        reason = "budget" if self.clock() >= self.stop_at else "closed"
        self._discard_waiting(reason)
        if self.active:
            self._release(reason)

    def on_player_speech(self, ev) -> None:
        if self.closed:
            return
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
        if not accepting or not text or _filler(text, partial=not ev.is_final):
            return
        if reply and reply.events and not reply.outcome:
            if len(text.split()) < MIN_WORDS_TO_TAKE_OVER:
                return
            self._cancel("player_speech")
        if ev.is_final:
            self.speech.append((self.clock(), text))

    def _expire_speech(self, now: float) -> None:
        while self.speech and now - self.speech[0][0] > SPEECH_START_S:
            at, text = self.speech.pop(0)
            self.earlier_speech.append(text)
            self._drop({"t": "speech", "_at": at}, "stale")

    def on_agent_state(self, ev) -> None:
        self.wake.set()
        if ev.old_state == "speaking" and ev.new_state != "speaking":
            self.last_end = self.clock()

    def on_loud_frame(self) -> None:
        now = self.clock()
        quiet_before = now - self.last_loud >= VOICE_ONSET_SILENCE_S
        self.last_loud = self.last_end = now
        reply = self.active
        if not reply or reply.cancelled or reply.handle.interrupted or not quiet_before:
            return
        row = reply.row
        if "voice" in row or "audio_s" not in row:
            return
        row["voice"] = now
        # Commit only the context this line used. A cancelled generation never
        # reaches this point, and new drops during preparation belong to later turns.
        if self.run == reply.run:
            self.missed -= reply.facts
        if reply.outcome and reply.events[0]["_stat"]:
            self.last_stat = reply.events[0]["_stat"]
        del self.earlier_speech[:reply.earlier_speech_count]
        if reply.outcome and self.session.user_state == "speaking":
            self.transcribing = True  # the first transcript may also be the final one
        self.session.input.set_audio_enabled(False)
        if not reply.handle.done():
            reply.handle.allow_interruptions = False

    def _talking(self) -> bool:
        return self.transcribing or self.session.user_state == "speaking"

    def _outcome_waiting(self) -> bool:
        return any(kind in self.waiting for kind in OUTCOMES)

    def _session_deadline(self) -> float:
        # A player or a line already playing can hold a timely outcome in the inbox.
        if (self.active and self.active.outcome) or self._outcome_waiting():
            return self.hard_stop_at
        return self.stop_at

    def _free(self) -> bool:
        return (
            self.ready and not self.closed and self.clock() < self._session_deadline()
            and self.active is None and self.session.agent_state in ("idle", "listening")
        )

    def _start(self, events: list[dict]) -> None:
        now = self.clock()
        # A loss waiting across a restart still belongs to the previous run.
        protected = bool(events and events[0]["t"] in OUTCOMES)
        previous_run = protected and self.run is not None and events[0]["_run"] < self.run
        announce = self.announce_run and not previous_run
        note = f"Run {self.run} has started. " if announce else ""
        facts = Counter() if previous_run else self.missed.copy()
        bit = events[0]["_bit"] if protected else self.bit
        context = f"This run's bit: {bit}\n" + note
        if facts:
            context += _fact_line(facts) + "\n"
        if self.earlier_speech:
            earlier = json.dumps(" ".join(self.earlier_speech), ensure_ascii=False)
            context += f"Earlier player speech (background only, do not answer): {earlier}\n"
        speech = []
        if events:
            limit = OUTCOME_WORDS if protected else EVENT_WORDS
            prompt = "[event] " + context + " ".join(e["_line"] for e in events)
            prompt += f" Use {limit} words or fewer."
        else:
            speech, self.speech = self.speech, []
            prompt = context + " ".join(text for _, text in speech)
        deadline = min(
            (e["_at"] + (CHATTER_AUDIO_S if _chatter(e) else MOMENT_AUDIO_S)
             for e in events if e["t"] in RUN_EVENTS),
            default=None,
        )
        row = {
            "kind": ",".join(e["t"] for e in events) or "speech",
            "model": LLM_MODEL_BIG or LLM_MODEL,
            "big": bool(LLM_MODEL_BIG), "fired": now,
        }
        self.narrator.current = row
        try:
            handle = self.session.generate_reply(user_input=prompt, allow_interruptions=False)
        except Exception as exc:
            self.narrator.current = None
            for ev in events:
                self._drop(ev, "start_error", logging.WARNING)
            if speech:
                logger.warning("could not start player reply (%s)", type(exc).__name__)
            return
        self.active = Reply(
            handle, row, events, speech, deadline, self.run, facts, len(self.earlier_speech)
        )
        if announce:
            self.announce_run = False
        if events:
            self.replies += 1

    def _advance(self, now: float) -> None:
        reply = self.active
        if not reply:
            return
        if (
            not reply.cancelled and not reply.handle.interrupted and "voice" not in reply.row
            and reply.deadline is not None and now >= reply.deadline
        ):
            self._cancel("audio_deadline")
            return
        if not reply.handle.done():
            return
        if reply.done_at is None:
            reply.done_at = now
        if "voice" in reply.row:
            # Silence alone cannot end a line, even after local playout finishes.
            played = now >= reply.row["voice"] + reply.row["audio_s"]
            quiet = now >= self.last_loud + VOICE_ONSET_SILENCE_S
            if played and self.session.agent_state != "speaking" and quiet:
                if reply.outcome and now >= self.finish_after and not self._outcome_waiting():
                    self.close()
                else:
                    self._release()
        elif reply.cancelled or reply.handle.interrupted:
            self._release("interrupted")
        elif reply.row.get("empty"):
            self._release("empty")
        elif now - reply.done_at >= AVATAR_ONSET_TIMEOUT_S:
            self._release("no_audio")

    def step(self) -> None:
        now = self.clock()
        if self.closed:
            return
        self._advance(now)
        if now >= self._session_deadline():
            self.close()
            return
        if not self._free():
            return
        self._expire_speech(now)
        for kind in OUTCOMES:
            if kind in self.waiting:
                if self._talking() and now - self.waiting[kind]["_at"] < OUTCOME_PLAYER_WAIT_S:
                    return
                self._start([self.waiting.pop(kind)])
                return
        if self._talking():
            return
        # Expire old moments before they can delay speech. Only last-heart hits queue.
        for kind, ev in list(self.waiting.items()):
            age = now - ev["_at"]
            if (
                (kind in ("fall", "hit") and age > MOMENT_START_S)
                or (kind in ("death", "stall") and age > STALE_AFTER_S)
            ):
                self._drop(self.waiting.pop(kind), "stale")
        if self.speech and "fall" not in self.waiting and "hit" not in self.waiting:
            self._start([])
        elif self.waiting and now >= self.last_end + GAP_AFTER_SPEECH_S:
            batch = list(self.waiting.values())
            self.waiting.clear()
            self._start(batch)

    async def serve(self) -> None:
        self.ready = True
        while not self.closed:
            self.wake.clear()
            self.step()
            if self.closed:
                break
            # Wake immediately on input and state changes. Poll only while waiting
            # for a handle or a turn, and never sleep past an audio or player limit.
            now = self.clock()
            delay = self._session_deadline() - now
            if self.active or self.waiting or self.speech:
                delay = min(delay, TURN_POLL_S)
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


def _model():
    return anthropic.LLM(
        model=LLM_MODEL_BIG or LLM_MODEL,
        api_key=os.environ["HECKLE_ANTHROPIC_API_KEY"],
        max_tokens=MAX_BIG_REPLY_TOKENS if LLM_MODEL_BIG else MAX_REPLY_TOKENS,
    )


def new_agent_session() -> AgentSession:
    return AgentSession(
        llm=_model(),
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


async def _before_deadline(operation, deadline: float) -> None:
    """Bound SDK calls even if cancellation itself takes time."""
    task = asyncio.create_task(operation)
    try:
        done, _ = await asyncio.wait([task], timeout=max(0, deadline - time.perf_counter()))
        if not done:
            raise asyncio.TimeoutError
        task.result()
    finally:
        if not task.done():
            task.cancel()


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    try:
        player = await ctx.wait_for_participant()
    except RuntimeError:
        logger.info("room closed before a player joined")  # e.g. the page was reloaded
        return
    logger.info("player joined, starting narrator")

    # The game's token endpoint puts a description of the level in the player's metadata.
    instructions = INSTRUCTIONS + (GRUMPLE_CHARACTER if RUNWAY_AVATAR_ID else "")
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
            turns.close()
        else:
            logger.warning("participant left")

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

    async def start() -> None:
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

    avatar_started = time.perf_counter()
    try:
        await _before_deadline(start(), turns.stop_at)
        await turns.serve()
    except asyncio.TimeoutError:
        logger.warning("session startup timed out")
    except RuntimeError:
        logger.warning("session ended early")
    finally:
        turns.close()
        logger.info("ending after %d event replies", turns.replies)
        for task in watchers:
            task.cancel()
        # Close the avatar immediately, even if local playout is stuck.
        deadline = avatar_started + SHUTDOWN_LIMIT_S
        results = await asyncio.gather(
            _before_deadline(avatar.aclose(), deadline),
            _before_deadline(session.aclose(), deadline),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.warning("session cleanup failed (%s)", type(result).__name__)
    ctx.shutdown("narrator session finished")


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
