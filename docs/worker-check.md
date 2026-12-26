# World 63 narrator check

Static review of main at `44d0cd5cc98fdbbca1d645403f4896b0868535e6`. No live session or SDK tests.

## Verdicts for one session

- [confirmed] **Falls alone — yes.** The existing death path needs neither a place name nor player speech. Several falls can share one reply within the 270-second event budget (`agent.py:39–40,166–179,233–254,469–496`).
- [inferred] **Falls plus talk-back — yes with conditions.** Keep the Grumple configuration and publish the player's mic on opt-in. Prior sessions recorded both kinds of replies with the mic on (`RESULTS.md:105–123`). Confirm late mic activation and recovery after muting on target devices with World 63 audio playing. The repo doesn't establish those behaviors.
- [confirmed] **Required worker changes — none** for these event fields or voice input (`agent.py:152–179,276–298,470–476`). A single session has a time limit (`agent.py:37–41,485–489`).

## Joining and course context

[confirmed] LiveKit automatically dispatches the unnamed worker to every new project room. It connects and waits for a participant, with no mic check. It registers the data listener before starting the avatar and audio-enabled session. Events can queue and age during the wait for first video (up to 60 seconds after session start). On timeout, narration proceeds. There's no greeting. An event can trigger speech without mic input (`README.md:14–16,144–145`, `agent.py:41,307–313,462–496,516–517`).

[confirmed] The worker reads the player's token-supplied participant metadata once, takes the first 4,000 characters, trims whitespace and appends nonempty text as the ordered course guide. The custom avatar adds Grumple's persona. No old course, obstacle, area, star locations or star total are fixed in the prompt or logic. The Wobbly Bridge, Start Island and Crystal Gauntlet are README examples. `7/10` is an example only. Finish can mention supplied stars (`README.md:20–32`, `agent.py:35,56–95,152–203,320–329`).

## Death contract

[confirmed] Send a JSON object of at most 512 bytes on `heckle.event`. The worker accepts the selected player or a packet without a participant. It checks neither reliability nor destination. Only `t` is required (`agent.py:32–34,152–179,264–273,350–360`).

```json
{"t":"death","cause":"fall","at":"Fort approach","n":4,"here":3,"gap":2.1}
```

- [confirmed] `cause` defaults to `fall`. Other nonempty strings name the hazard. Missing, blank or non-string `at` becomes “the course”. Unknown names pass through without a guide lookup. Both strings have whitespace collapsed and are truncated to 60 characters (`agent.py:34,139–143,162–169`).
- [confirmed] `n` counts total deaths, reported if positive. `here` counts deaths at this spot, reported from two onward even without `at`. `gap` is seconds since the previous death, including zero. The documented under-five convention is sender-side. Numbers must be in [0, 1,000,000), excluding booleans. Invalid numbers are omitted and accepted values render rounded to whole numbers (`agent.py:146–149,170–175`, `README.md:27–29`).
- [confirmed] Death ignores `name`, `secs`, `stars` and unrelated game fields. Malformed JSON, non-objects, oversized packets and missing or unknown types produce no reply (`agent.py:162–203,264–273,350–360`).

## Rapid falls and speech timing

[confirmed] The inbox keeps one pending event per type. Each death replaces the details and refreshes the timestamp while counting all pending deaths, even across spots. This count is separate from `here`. Any non-stall clears a waiting stall. When the worker collects the batch, deaths and stalls older than 15 seconds expire. Checkpoints and finishes have no age limit. Survivors form one prompt in latest-arrival order, requesting one sentence. The first fall during generation starts a new pending count (`agent.py:49–50,58–62,172–179,220–254,485–496`).

[confirmed] No separate fall cooldown. After an uninterrupted event reply the worker waits up to five seconds for detected voice onset. Normally the next batch requires idle/listening, player state other than speaking and one second since loud avatar audio. An absolute sample peak above 1,000 counts as loud. The 0.3-second quiet interval identifies avatar onset for timing only (`agent.py:42–54,383–401,451–460,495–502`).

[confirmed] **No two-second cap.** With events waiting, the worker polls all three conditions every 50 ms for up to 30 seconds, ignores the timeout result and collects the batch anyway. A fall can expire before then. A fresh batch can proceed even while someone is speaking. Total silence can last longer than one wait (`agent.py:233–260,416–422,451–460,485–495`).

[inferred] The reported 66-second gap remains unexplained. Compare timestamped player and agent states, avatar audio, queue ages and cancellations during a recurrence to distinguish false speech from other delays.

## Talk-back

[confirmed] LiveKit room audio input stays enabled. The custom track watcher observes only the avatar. No worker callback handles player mute, unpublish or republish (`agent.py:408–414,462–478`).

[inferred] Expect LiveKit to pick up a later publication or unmute. Muting or removing a track cuts new speech mid-sentence. Buffered words might finalize, be lost or leave the speaking state uncleared. Check transcripts and state transitions across both operations and the next spoken turn.

[confirmed] The worker relies on LiveKit's `user_state == "speaking"`. English ElevenLabs Scribe v2 realtime uses server voice detection, 0.6 seconds of silence, STT turn detection and zero minimum extra endpoint delay. The worker sets no player amplitude threshold or minimum words for ordinary turns. Session interruptions default to disabled with a three-word takeover threshold (`agent.py:44–48,283–298,429–443,451–456`).

[confirmed] Event generation temporarily enables interruption. Even an interim transcript of at least three whitespace-separated words can cancel an unfinished reply before the agent enters speaking state. This applies to death, stall, checkpoint, finish and mixed batches. The event remains in history. Speech doesn't directly clear queued events. Once speaking, the worker disables interruption (`agent.py:424–449,490–499`, `README.md:42–48`).

[confirmed] The documented behavior discards overlapping mic audio until agent speech ends. No worker-side echo canceller, music or effects filter is configured. The avatar quiet check gates events only (`README.md:42–48`, `agent.py:283–298,445–460,471–478`).

[inferred] Listening may resume before the last sound reaches the player (`RESULTS.md:169–170,179–184`). Music ducking helps, but speaker leakage, especially growls, could trigger detection. Compare speakers and headphones with footsteps, jumps, coins, growls and Grumple's trailing audio. Check for false transcripts and delayed falls.

## Ending

[confirmed] Player disconnect closes and wakes the inbox. An idle loop can exit immediately. Cleanup awaits `session.aclose()`, then `avatar.aclose()` to end Runway, cancels watchers and shuts down the job. The avatar can outlive the player during startup, readiness waits, an active reply or cleanup. A pending readiness check can even return one batch after closure. No exact shutdown latency is guaranteed (`agent.py:229–261,362–365,464–513`).

[confirmed] The 270-second budget starts before avatar startup and gates new event replies. It doesn't forcibly cancel ongoing work or separately time speech. The avatar requests a 295-second maximum. Without a fresh room, commentary and talk-back end when the job exits. The worker doesn't reconnect itself (`agent.py:37–41,334,469–513`, `README.md:64–68`).

## Optional improvements

- [inferred] For “Tiny Troublemaker spotted Rusty”, add one `describe()` branch in `agent.py:152–203` for a new type such as `spotted`. For a real fort checkpoint, send `{"t":"checkpoint","name":"fort"}` unchanged. Otherwise add a second branch for “reached the fort”. No prompt or parser change should be necessary. Confirm both descriptions and batching with sample packets. New types inherit replacement without expiry (`agent.py:220–240,264–273`).
- [inferred] If traces confirm false player holds, consider bounding only that condition near two seconds in `agent.py:451–460`. Preserve the narrator and avatar checks, and verify genuine longer turns aren't interrupted.
