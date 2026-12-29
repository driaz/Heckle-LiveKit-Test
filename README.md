# Heckle v2 narrator agent

The narrator for [Heckle](https://github.com/driaz/Heckle), running as a LiveKit agent:

game event or player speech → Claude (Opus 5.5 by default) → ElevenLabs v4 Turbo → Runway Characters avatar (the preset cat `cat-character` by default, or a custom Character set by `HECKLE_RUNWAY_AVATAR_ID`)

Player speech is transcribed by ElevenLabs Scribe v2 realtime, using the same ElevenLabs key.

This repo started as a latency rig that fired 20 scripted events. Those results are in
[RESULTS.md](RESULTS.md). The agent now takes real events from the game instead.

## How it works

The game joins a new LiveKit room on page load. LiveKit dispatches this agent to the room; it
starts the avatar straight away (about 6 seconds to the first video frame) and then waits for
events and for the player to speak.

Events are short JSON messages on the data topic `heckle.event`, sent by the player:

| Event | Example |
| --- | --- |
| Run | `{"t":"run","run":2}` |
| Fall | `{"t":"fall","run":2,"at":"<area>","lost":1,"hearts":3,"n":2,"here":2}` |
| Fall after a hit | `{"t":"fall","run":2,"at":"<area>","lost":0,"hearts":3,"n":3,"here":1,"by":"puffball"}` |
| Hit | `{"t":"hit","run":2,"by":"puffball","hearts":2}` |
| Stomp | `{"t":"stomp","run":2,"on":"grumpy cube","beaten":true}` |
| Tail attack | `{"t":"tail","run":2,"on":"angry dumpling","beaten":false}` |
| Out of hearts | `{"t":"out_of_hearts","run":2,"cause":"hit","by":"puffball","secs":41,"coins":12,"beaten":3}` |
| Out of hearts after a fall | `{"t":"out_of_hearts","run":2,"cause":"fall","at":"<area>","secs":41,"coins":12,"beaten":3}` |
| Star | `{"t":"star","run":2,"secs":62,"hearts":2,"coins":18,"beaten":4}` |
| Death | `{"t":"death","cause":"fall","at":"The Wobbly Bridge","n":4,"here":3,"gap":2.1}` |
| Stall | `{"t":"stall","at":"Start Island","secs":23}` |
| Checkpoint | `{"t":"checkpoint","name":"Crystal Gauntlet","n":3,"secs":95}` |
| Finish | `{"t":"finish","n":12,"secs":301,"stars":"7/10"}` |

The worker ignores invalid JSON, unknown event types and messages over 512 bytes. It strips
underscore-prefixed fields before reading the event. Only `t` is required, except that a stall
needs positive `secs`. Invalid optional facts are omitted or given a generic description. Text
is collapsed to one line and limited to 60 characters. Numbers must be nonnegative and below
one million. New counts and run numbers must be integers.

- `run` identifies a run within this session. On restart or replay, send a silent `run` marker.
  The worker drops waiting and still-inaudible falls, hits, stomps and tail attacks from
  earlier runs and ignores late ones. Chat history continues. The first prompt for the new run
  announces its number. A loss from the previous run can still play after the restart.
- A fall costs `lost` hearts. If an enemy knocked the player off, `by` names the enemy and
  `lost` is zero because the hit already cost a heart. Zero without `by` means protection
  saved the player. `hearts` is the remaining total, `n` counts falls this run and `here`
  counts falls at this spot this run.
- The player's two attacks are `stomp` and `tail`. Both use `on` for the target and boolean
  `beaten` for whether the player defeated it. Only `beaten: true` qualifies for chatter
  or background facts. False, missing or invalid values never start the chatter gap.
  Enemy names in `by` and `on` are tiny
  troublemaker, angry dumpling, grumpy cube and puffball. Other names become “an enemy”.
- Send `out_of_hearts` in place of the fatal hit or fall. Include `by` only for a `hit`
  and `at` only for a `fall`. A star wins the run. For both outcomes, `secs`, `coins` and the
  integer `beaten` describe time played, coins collected and enemies beaten in that run.
- The four older events still work. For deaths, `cause` is `fall` or a hazard name, `here`
  counts deaths in that area and `gap` gives seconds since the previous death when under five.
  In these older events `n` counts deaths.

The level description (each area's name and what it is) arrives once, in the player's participant
metadata, which the game's token endpoint sets. It is appended to the narrator's instructions.

### Grumple's voice and event messages

Grumple owns the fort, the star and the minions. He treats the player as an intruder.
He takes credit for falls, makes excuses for his minions and panics when the player
reaches his fort. Each line should react to what the player saw. A number belongs
in the line only if it makes the joke work. The prompt encourages a single thought
in about six words. Grumple should vary his opening, skip “Ha”, “Fine”, “Oh”, “Ugh”
and “No, no, no”, and stop before he explains or softens the joke. He should never
call enemies interns.

Each session shuffles ten running jokes. The first one belongs to the opening run,
including an initial `run` marker for run 1. Each new run draws the next joke. Duplicate
and stale run markers leave it alone. After all ten have appeared, the worker shuffles
again and prevents an immediate repeat. A waiting loss keeps the joke from its own run.

Every event and mic prompt includes the current joke. Grumple should build on it in
about one line in three and never explain it. The model chooses when to use it.
For example, a fall and the player's next question in the same run could look like this.

```text
[event] This run's bit: The star is borrowed and due back tomorrow.
The player fell at Bridge. Use 8 words or fewer.
```

```text
This run's bit: The star is borrowed and due back tomorrow.
Why are you so nervous?
```

Fall messages keep the place and name the enemy responsible for a knockoff. They omit
the cost and run total. One remaining heart takes priority over the local fall count,
which appears only from the second fall at the same spot.

The table shows what follows the bit line for each example packet, assuming
no pending run announcement, background or previous outcome. A `run` marker
adds `Run 2 has started.` to the next prompt and never requests its own reply.

| Event | Message after the bit line |
| --- | --- |
| Fall | `The player fell at <area> (2 falls at this spot). Use 8 words or fewer.` |
| Fall after a hit | `The player was knocked off by puffball at <area>. Use 8 words or fewer.` |
| Hit | `The player was hit by puffball (2 hearts left). Use 8 words or fewer.` |
| Stomp | `The player stomped on grumpy cube and beat it. Use 8 words or fewer.` |
| Tail attack with `beaten: false` | No message. The worker logs a `not_beaten` drop. |
| Same tail attack with `beaten: true` | `The player hit angry dumpling with their tail and beat it. Use 8 words or fewer.` |
| Either loss | `The player ran out of hearts and lost the run (12 coins). Gloat. Never reuse wording from your earlier star or loss lines. Use 15 words or fewer.` |
| Star | `The player got the star and won the run (2 hearts left). Total meltdown. You can ignore the number. Never reuse wording from your earlier star or loss lines. Use 15 words or fewer.` |

### Turn-taking

The narrator speaks one line at a time. Event prompts start with `[event]` and end with
one word target for the entire reply, even when several events share a prompt.
All age limits start when the worker receives the packet.

- **Outcomes** get a prompt of their own. Grumple gloats over `out_of_hearts` and reacts to
  `star` with a meltdown. Both have a 15-word target. An outcome clears
  waiting game events and cancels a reply still in preparation. An audible line finishes first.
  Outcomes skip the 0.4-second gap and wait at most two seconds for a talking player.
  Each outcome asks for fresh wording. Grumple can ignore the rotating star statistic.
  The run number sets the initial choice. Audible outcomes advance the cycle through time, remaining hearts
  (wins only), coins and enemies beaten, skipping missing or invalid values. With no usable
  statistic, the prompt gives only the result. If the model returns no speakable first
  line, the worker asks once more immediately within the same turn. It keeps the same
  model, prompt and history. A second empty response ends the turn. Other event types
  and player replies get no empty-response retry.
- **Moments** include falls, hits leaving one heart, deaths and checkpoints. They cancel
  chatter that has yet to become audible, then wait until the player and narrator are free
  and the narrator has been quiet for 0.4 seconds. The latest event of each kind goes into
  one prompt, with repeated deaths counted. The whole batch gets eight words, including
  falls, last-heart hits, checkpoints (the fort), deaths, stalls and finishes.
  A waiting fall or a hit leaving one heart takes priority over a waiting player reply.
  It can start up to five seconds after arrival. If the reply is still inaudible at eight
  seconds from arrival, the worker cancels it. Deaths and stalls expire
  after 15 seconds in the inbox. Checkpoints and finishes have no age limit. A newer queued
  event replaces a waiting stall.
- **Chatter** includes other hits and successful stomps and tail attacks. It starts only on arrival while
  idle, with nobody talking, nothing waiting and five seconds since the last line ended. The first
  line can start immediately. Grumple gets a limit of eight words. The worker cancels chatter
  still inaudible at four seconds.

### Player speech

Scribe ends a turn after 0.6 seconds of silence. The worker ignores filler-only speech,
including combinations of `yeah`, `yes`, `uh`, `um`, `ah`, `oh`, `ok`, `okay`, `right`,
`all right` and `you know`, regardless of case or punctuation. Filler cannot interrupt a
reply. Other speech of three or more words, even in a partial transcript, can take over
an ordinary event reply before audio starts. Outcomes survive speech and restarts.

The prompt asks Grumple to answer the player in one sentence of at most 12 words. Each final transcript
keeps its own arrival time, even if an outcome interrupts the answer. Speech over five
seconds old becomes background for the next reply. It never starts an answer, even if
the player says something new. The worker stops all replies at the first line break
before sending any second line to speech synthesis.

### Context for the next line

Eligible events that got no line contribute one short background line to the next event or
player reply. Grumple might see `Since your last line: beat 2 angry dumplings, fell once.`
Counts include skipped chatter, replaced or expired events and replies canceled
before audio. The worker groups long lists by action. The prompt tells Grumple to respect
these facts and never claim an enemy survived without explicit evidence.

Background never triggers a reply. The first audible frame clears only the facts used by
that reply. New drops during preparation carry forward. A new run clears missed gameplay
facts, and late events from older runs cannot repopulate them. Chat history continues.

### Playback

The first loud frame on the avatar track after quiet marks audible speech. The mic is muted
during playback to avoid echo. A pause alone cannot start another reply. The worker waits for
the LiveKit handle to finish, the agent to stop speaking, the synthesized audio duration to
elapse from avatar onset and at least 0.3 seconds of quiet on the avatar track. The 0.4-second
gap for ordinary events runs from the later of the last loud frame and local speech ending.
Outcomes skip that gap. The worker cannot recall audio already delivered to the avatar.
There are no audio delivery receipts. Only an empty model response to an outcome gets a retry.

Run the offline tests with `python3 -B -m unittest`. They use fake LiveKit modules, a fake
session and a simulated clock.

### Session length

The session clock starts just before avatar startup. The game joins a fresh room when
the worker leaves. A player disconnect still ends narration immediately.

- **200 seconds** — The worker ends the session when the next audible `star` or
  `out_of_hearts` line finishes playing. This includes a line that started before 200
  seconds and finished afterwards. The usual playback checks above still apply.
  A restart, an empty response or a pause inside a line cannot trigger this early exit.
- **285 seconds** — The worker stops accepting events and ends ordinary narration,
  even mid-run. An outcome received before the cutoff keeps its turn, including while
  it waits for the player or an earlier line. No new player or ordinary event reply starts.
- **294 seconds** — Narration stops even if an accepted outcome is still waiting or
  playing. The worker starts closing the avatar and local session together and stops
  waiting for cleanup at 294.5 seconds, before the avatar's 295-second limit.

### Reading the pacing logs

The worker logs one `reply` line when each started reply ends and one `drop` line per discarded
event. These lines contain no IDs, prompts, transcripts or generated text. For example,

```text
reply type=fall start_age_ms=350 audible_age_ms=1830 words=6 speaking_ms=1470 model=claude-opus-5-5
empty type=star output_tokens=300 model=claude-opus-5-5 attempt=1
drop type=stomp age_ms=0 reason=busy
drop type=hit age_ms=4000 reason=audio_deadline
```

- Both ages measure milliseconds since receipt. The first ends at the start of generation
  and the second at the first loud avatar frame. In a batch, comma-separated ages match the
  event types in order. For `speech`, ages start at the first fresh final transcript in the
  reply. An expired transcript produces a `drop type=speech` record with reason `stale`.
- `words` counts words sent to speech synthesis. `speaking_ms` spans the first to last loud avatar frame,
  including pauses between words and excluding trailing quiet. If no onset was detected,
  both audio measurements are `na`.
- `model` identifies the selected model. Each empty attempt also produces an `empty` warning.
  `output_tokens` comes from the stream's completion usage, or is `na` when usage is missing.
  A retry shares the original reply record. A final empty result releases the finished
  handle without waiting for avatar audio. A generated line with no audible onset still
  follows the usual audio timeout and never triggers a second generation.
- A canceled generation produces one reply record and a drop for each affected event.
  Count audible replies by filtering out `audible_age_ms=na`. A drop records age at discard
  and a reason such as `chatter_gap`, `replaced`, `stale`, `moment`, `outcome` or `player_speech`.
  Repeated deaths folded into a count use the latest death's age in a reply. If the whole
  batch is dropped, each death gets its own drop record with its own age.

## Narrator model

`agent.py` reads `HECKLE_LLM_MODEL` and falls back to `claude-opus-5-5` when it is unset or empty.
On LiveKit Cloud changing this agent secret restarts the agent.

With `HECKLE_LLM_MODEL_BIG` unset, switch to Haiku:

```bash
lk agent update-secrets --secrets "HECKLE_LLM_MODEL=claude-haiku-5-5"
```

Back to Opus:

```bash
lk agent update-secrets --secrets "HECKLE_LLM_MODEL=claude-opus-5-5"
```

The worker creates one model client for the entire session, including ordinary hits,
successful stomps and tail attacks, outcomes, retries and replies to the player.

| Configuration | Model for every line | Token cap |
| --- | --- | ---: |
| `HECKLE_LLM_MODEL_BIG` set | `HECKLE_LLM_MODEL_BIG` | 300 |
| `HECKLE_LLM_MODEL_BIG` unset or blank | `HECKLE_LLM_MODEL` | 60 |

Every request using `HECKLE_LLM_MODEL_BIG` asks for low effort through `output_config.effort`
and uses adaptive thinking unless the model is Haiku. Haiku always gets
`thinking={"type":"disabled"}`. Other fallback models keep their existing defaults.
The worker passes these options through `chat(extra_kwargs=...)`. Word targets stay at
eight for ordinary gameplay, 15 for outcomes and 12 for player replies.

For each turn the worker copies only message roles and text into the model request.
Thinking blocks, redacted thinking, signatures and provider metadata stay out of
the history. Only first-line text goes back to the session and speech synthesis.
Word targets guide the model. The token cap is the only hard length limit.

`requirements.txt` specifies `livekit-plugins-anthropic~=1.8`, a compatible version range.
The offline tests check the arguments sent to the plugin using a fake client. They
cannot verify the exact version installed in a deployment or the provider's response.

## Deploy

The agent runs on LiveKit Cloud in region `us-east`, built from the `Dockerfile`. `livekit.toml`
holds the project and agent ID. Run these from the repo root; the `lk` CLI reads `LIVEKIT_URL`,
`LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` from the environment.

Redeploy after a code change:

```bash
lk agent deploy
```

Check that it is running, and read its logs:

```bash
lk agent status
```

```bash
lk agent logs
```

If the agent has been deleted, create a new one; this rewrites `livekit.toml`:

```bash
lk agent create --region us-east --secrets-file <file with the three keys below>
```

Secrets live in LiveKit Cloud, never in the repo. To change one:

```bash
lk agent update-secrets --secrets "ELEVENLABS_API_KEY=<value>"
```

| Secret | Used by |
| --- | --- |
| `HECKLE_ANTHROPIC_API_KEY` | passed to the Anthropic plugin as `api_key=` |
| `ELEVENLABS_API_KEY` | passed to the ElevenLabs plugin as `api_key=` (its own default name is `ELEVEN_API_KEY`) |
| `RUNWAYML_API_SECRET` | read by the Runway plugin directly |
| `HECKLE_LLM_MODEL` | optional; the Claude model, default `claude-opus-5-5` |
| `HECKLE_LLM_MODEL_BIG` | Optional Claude model for every reply. Takes priority over `HECKLE_LLM_MODEL`. |
| `HECKLE_RUNWAY_AVATAR_ID` | optional; the ID of a custom Runway Character. Unset or empty uses the preset `cat-character`. When set, the prompt also tells the narrator it is Grumple, the purple creature on screen |

`LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` are injected by LiveKit Cloud.

The agent has no dispatch name, so it joins every new room in the project, and each room with a
player in it starts a Runway session. Delete the agent (`lk agent delete`) when you are not using it.

## Run locally instead

Needs the six variables above in your shell and a network that allows WebRTC. Stop the cloud agent
first or both will compete for the same rooms.

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
```

```bash
.venv/bin/python agent.py dev
```
