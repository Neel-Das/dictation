# dictate — global-hotkey voice dictation for macOS

Local, private, Wispr-Flow-style dictation. **Tap ⌃⌥D** (Control+Option+D),
speak, tap again — cleaned-up text is pasted into whatever text field has
focus. Runs Whisper locally on Apple Silicon (mlx-whisper): no API key, no
cloud, nothing leaves your machine.

## The important design choice: no Accessibility permission

Most dictation tools (and the earlier version of this one) use a keyboard
*event tap*, which needs the **Accessibility** permission — and that permission
is notoriously broken for background/login apps because macOS attributes it to
the wrong process. This version sidesteps that entirely:

- **Global hotkey** → Carbon `RegisterEventHotKey`, which needs **no permission
  at all**.
- **Paste** → AppleScript through System Events (already Apple-trusted); the app
  only needs the **Automation** consent, which pops up automatically the first
  time and you click **Allow**.

So the only prompts you ever see are **Microphone** and **"Dictate wants to
control System Events"** — both appear on their own the first time you use it.
There is nothing to add by hand in System Settings.

## Requirements

- **Apple Silicon Mac** (M1 or later) — `mlx` runs Whisper on the GPU/ANE
- **macOS 12+**
- **Python 3.10+** (`brew install python@3.12`; macOS ships 3.9, which is too old)
- **Xcode command line tools** (`xcode-select --install`) to compile the launcher

## Install

```sh
git clone https://github.com/Neel-Das/dictation.git
cd dictation
./install.sh
```

This creates the virtualenv, builds and signs `~/Applications/Dictate.app`,
installs the login agent, and starts it. Re-run it any time to update. Use
`./install.sh --no-login` to skip auto-start at login.

The first dictation downloads the Whisper model (~1.5 GB) to
`~/.cache/huggingface`. After that it runs fully offline.

## Usage

It's installed as **Dictate.app** and starts automatically at login (running in
the background, no window). To use it:

- **Tap ⌃⌥D** → starts recording; **tap ⌃⌥D again** → transcribe + paste
- **Hold ⌃⌥D** → push-to-talk; release to transcribe + paste
- Start/stop chimes confirm recording state

The first time: a **Microphone** prompt appears when you start recording, and a
**"control System Events"** prompt appears when it pastes. Click **Allow** on
both — you'll never see them again.

## First-run checklist

1. Tap ⌃⌥D in any text field and say a sentence.
2. Allow **Microphone** when asked.
3. Tap ⌃⌥D again to stop — allow **"control System Events"** when asked.
4. The text appears. Done.

If nothing pastes, the transcript is still on your clipboard (just press Cmd+V),
and the reason is logged to `/tmp/dictate.log`.

## Managing the app

```sh
# See what it's doing
tail -f /tmp/dictate.log

# Restart it (e.g. after editing dictate.py)
pkill -f dictate.py; open ~/Applications/Dictate.app

# Stop it for this session
pkill -f dictate.py

# Disable auto-start at login
launchctl bootout gui/$(id -u)/com.user.dictate

# Re-enable auto-start
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.dictate.plist
```

You can also run it in a Terminal window for debugging: `~/dictate/dictate.sh`
(supports the options below). This works too — no Accessibility needed there
either.

## Options (Terminal runs)

| Flag | What it does |
|---|---|
| `--key ctrl_opt_space\|cmd_shift_d\|f6\|f7` | different hotkey combo (default `ctrl_opt_d`) |
| `--model REPO` | Whisper model; default `whisper-large-v3-turbo`. Try `mlx-community/whisper-small-mlx` for faster/smaller |
| `--language auto` | auto-detect language (default: `en`) |
| `--polish` | resolves ambiguous self-corrections: "Send it Tuesday, no wait, Wednesday" → "Send it Wednesday" (without it: "Wednesday"). Uses the Jev decision model if `TYPESAFE_API_KEY` is set, else the `claude` CLI. See [How cleanup works](#how-cleanup-works) |
| `--no-restore` | leave dictated text on the clipboard instead of restoring the previous clipboard |
| `--check` | register the hotkey and exit (setup smoke test) |
| `--transcribe-file f.wav` | transcribe a 16 kHz mono WAV and exit (testing) |

To change the default hotkey for the background app, edit the `exec` line in
`~/Applications/Dictate.app/Contents/MacOS/Dictate`… actually that's a compiled
binary — instead pass the flag by editing `dictate.py`'s `--key` default, or
ask Claude to rebuild the launcher with a different combo.

## Speed

Measured on this machine (M-series, 40s of speech, `temperature=0`):

| model | 40s clip | realtime factor | WER* |
|---|---|---|---|
| `whisper-base-mlx` | 1.3s | 32x | 5.6% |
| **`whisper-small-mlx`** (default) | **3.7s** | **11x** | 7.3% |
| `distil-whisper-large-v3` | 7.9s | 5x | — |
| `whisper-large-v3-turbo` | 7.1s | 6x | 7.3% |

\* on clean synthetic speech — it does **not** predict accented or noisy audio,
where the larger models are meaningfully better. Switch with `--model`.

Four things keep the wait short:

1. **Streaming chunks** — completed stretches of speech are transcribed while
   you're still talking, cut only during a silence so no word is split. A 90s
   dictation waits ~0.6s after you stop instead of ~8s.
2. **Separate process** — the decode can't block the hotkey (it used to hold the
   GIL and freeze the app).
3. **`temperature=0`** — a single greedy pass. Whisper's default fallback ladder
   re-decodes a segment up to 6x when it trips its heuristics; repetitive speech
   made one 54s clip take 28.8s instead of ~8s.
4. **Silence trimming** — Whisper pads every input to a 30s window, so dead air
   costs full compute. Internal pauses are shortened but kept above
   `SENTENCE_GAP_S` so sentence splitting still works.

Not implemented, but the next step if this ever isn't fast enough:
[WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) runs Whisper through
CoreML on the Neural Engine and reports a further 1.3–1.8x over Metal, with
sub-100ms streaming. It would mean rewriting the transcriber in Swift.

## How cleanup works

Whisper drops most disfluencies itself. On top of that, `tidy()` runs:

1. **Retractions** — recognizes spoken self-corrections and drops what you took
   back. "The meeting's at 3, scratch that, it's at 4." → "It's at 4."
   "I'll meet you at noon. Oh, nevermind." → "I'll meet you at noon."
   Markers: *nevermind, forget it, forget that, scratch that, no wait, start
   over, let me rephrase*. A marker only fires when it starts a clause, so
   normal speech is safe ("don't **forget it**", "there's **no wait** time").
2. **Fillers** — removes um/uh/erm.
3. **Stutters** — collapses "I I I think" → "I think", "the the" → "the".
4. **False starts** — deletes "wha- what" fragments.
5. Punctuation/capitalization tidy-up.

### `--polish`: resolving ambiguous corrections

The regex can see *that* you corrected yourself but not *how much* you took
back. "Send it Tuesday, no wait, Wednesday" could retract one word or the whole
clause, so without `--polish` it drops the whole clause and outputs
"Wednesday". The same goes when the pause before "no wait" makes Whisper end the
sentence there ("…on Tuesday. No wait, Wednesday.").

`--polish` resolves it one of two ways:

- **Jev** (if `TYPESAFE_API_KEY` is set) — TypeSafe's decision model. Python
  builds the candidate readings ("Send it Wednesday" / "Send Wednesday" /
  "Wednesday") and Jev only *picks one* in a single ~70–500ms pass. It never
  writes text. It's called **only when a correction is actually detected**, so
  a dictation with no retraction makes zero network calls. If Jev errors, times
  out, or is below 0.5 confidence, it escalates to the claude CLI.
- **`claude` CLI** otherwise — a full rewrite with Haiku. Costs ~3–4s on every
  dictation, mostly CLI startup, whether or not there was anything to fix.

Either way it's a cloud call, which trades away the local-only default; without
`--polish`, nothing leaves your machine. Get a key at
[console.typesafe.ai](https://console.typesafe.ai) and set `TYPESAFE_API_KEY`.

Known trade-offs:
- Intentional doubled words ("had had") get collapsed. Only the claude path
  keeps them; Jev resolves corrections and leaves the rest to the regex.
- Without `--polish`, ambiguous swaps drop the whole clause (see above).
- The mic stream stays warm while the app runs (orange indicator stays on) so
  recording starts instantly; audio is only kept while the hotkey is engaged.

## Troubleshooting

**It seems frozen after a long recording.** It isn't. Whisper runs in a separate
process so the hotkey stays live while it decodes, and audio is streamed off in
chunks while you talk, so the wait after you stop is ~1s regardless of length.
`tail -f /tmp/dictate.log` shows the work in progress. **Don't force-quit** —
you'd kill the app and lose the hotkey; restart with the command above instead.
Recordings auto-stop at `MAX_RECORD_S` (5 min).

**Nothing happens when I press the hotkey.** Check it's actually running:
`pgrep -f dictate.py`. If there's no PID it exited; if there is one, the log may
just be missing (macOS periodically clears `/tmp`) — that looks identical to a
freeze. Either way: `pkill -9 -f dictate.py; launchctl kickstart -k gui/$(id -u)/com.user.dictate`

**It records but logs `peak amplitude 0.00000`.** The app is getting silence
because it has no Microphone permission. Check System Settings → Privacy &
Security → Microphone for **Dictate**. If Dictate isn't listed *at all*, the
bundle is missing `NSMicrophoneUsageDescription` — macOS rejects the request
before prompting. Re-run `./install.sh`.

**Text is transcribed (visible in the log) but never pasted.** The Automation
consent was denied. The transcript is still on your clipboard, so Cmd+V works.
Re-allow under System Settings → Privacy & Security → Automation → Dictate →
System Events.

**Sentences run together, or split in the wrong places.** Sentence breaks are
inferred from speech pauses — tune `SENTENCE_GAP_S` in `dictate.py` (default
`0.65`). Lower it if sentences run on, raise it if one sentence gets split.

**`RegisterEventHotKey failed`.** Another app owns that combo. Pick a different
one with `--key` (see options above).

## Layout

- `dictate.py` — the whole app
- `install.sh` — one-shot setup: venv, app bundle, login agent
- `dictate.sh` — Terminal launcher (uses the bundled `.venv`)
- `app/launcher.c` — the compiled binary inside Dictate.app (comments explain
  why it can't be a shell script — macOS attributes permissions to the
  "responsible process")
- `app/Info.plist` — bundle metadata, including the usage-description strings
  macOS requires before it will even prompt for the microphone
- `requirements.txt` — pinned dependencies
- `.venv/` — Python env, created by `install.sh` (git-ignored)
- `~/Applications/Dictate.app` — the login/background app; a small compiled
  launcher that runs `dictate.py`. This is what makes the Microphone/Automation
  prompts show up as "Dictate", and gives a stable identity across Python
  upgrades.
- `~/Library/LaunchAgents/com.user.dictate.plist` — opens Dictate.app at login

Note: `pynput` is no longer used (it required Accessibility). You can leave any
old `python3.12` / `Python` entries in System Settings → Accessibility / Input
Monitoring, or remove them with the **−** button — they do nothing now.
