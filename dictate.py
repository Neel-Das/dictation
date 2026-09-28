#!/usr/bin/env python3
"""
dictate.py — global-hotkey voice dictation for macOS.

Tap the hotkey (default: Control+Option+D) to toggle recording, or hold it to
push-to-talk; speak, and the cleaned-up transcript is pasted into whatever text
field has focus.

Design goal: NO Accessibility / Input Monitoring permission. The global hotkey
uses the Carbon RegisterEventHotKey API (permission-free), and pasting uses
AppleScript via System Events (a one-time auto-prompting Automation consent).
The only prompts you ever see are Microphone and "control System Events" — both
appear automatically the first time; there is nothing to add by hand in
System Settings.

Transcription runs locally with Whisper (mlx-whisper, Apple Silicon). A cleanup
pass removes fillers (um/uh), stutter repeats ("I I I think"), false starts
("wha- what"), and spoken retractions ("...scratch that..."). Optional --polish
pipes the text through the `claude` CLI for smarter self-correction handling.
"""

import argparse
import collections
import ctypes
import ctypes.util
import json
import os
import queue
import struct
import re
import shutil
import subprocess
import sys
import threading
import time
from ctypes import (CFUNCTYPE, POINTER, Structure, byref, c_int32, c_uint32,
                    c_ulong, c_void_p)

import numpy as np
import sounddevice as sd

SAMPLE_RATE = 16000
TAP_THRESHOLD_S = 0.25    # press shorter than this = hands-free toggle
MIN_AUDIO_S = 0.3         # ignore accidental taps
MIN_AMPLITUDE = 1e-3      # ignore silence
SENTENCE_GAP_S = 0.65     # a speech pause longer than this implies a new sentence
MAX_RECORD_S = 300        # auto-stop runaway recordings (5 min) and transcribe

# Streaming: while you are still speaking, completed stretches of audio are sent
# off to be transcribed, so when you stop only the tail is left to decode. This
# is what keeps the wait roughly constant instead of growing with how long you
# talked. Chunks are cut only during a silence, so no word is ever split.
CHUNK_MIN_S = 12.0        # don't cut a chunk shorter than this
CHUNK_QUIET_S = 0.45      # trailing silence needed before cutting

# "Silence" is measured against the room, not a fixed number. A constant gate
# fails in a noisy room: the level never drops below it, so chunks never get
# cut and a recording never notices you stopped talking. The floor below is the
# quietest the room has recently been, and anything near it counts as quiet.
NOISE_FLOOR_PCT = 20      # percentile of recent levels taken as the floor
NOISE_FLOOR_MULT = 2.5    # quiet = below floor * this
# How far above the floor the loud percentile must sit before we believe speech
# is in the history. Steady room noise still varies ~1.5x between its own
# percentiles, so a low value here mistakes noise for speech, caps the gate
# below the noise, and nothing is ever "quiet". Real speech is 10x+ the floor.
NOISE_SPEECH_RATIO = 3.0
NOISE_GATE_MIN = 1.5e-3   # absolute floor, for a genuinely silent mic
NOISE_CALIBRATE_BLOCKS = 12   # audio blocks sampled to gauge the room
SILENCE_STOP_S = 8.0      # stop after this much quiet (0 disables)

# The waveform overlay binary, built by install.sh. Runs as a separate process
# (see app/overlay.swift for why); absence is non-fatal — dictation still works.
#
# It lives NEXT TO this script rather than inside Dictate.app on purpose: adding
# a file to the bundle breaks its code signature, which would revoke the
# Microphone/Automation grants. The overlay only draws a window and needs no
# permissions of its own.
OVERLAY_CANDIDATES = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "DictateOverlay"),
]

SOUND_START = "/System/Library/Sounds/Pop.aiff"
SOUND_STOP = "/System/Library/Sounds/Bottle.aiff"
SOUND_ERROR = "/System/Library/Sounds/Basso.aiff"

# --- Carbon hotkey combos: name -> (virtual keycode, modifier mask) ----------
# Carbon modifier masks (from <Carbon/Carbon.h>):
_CTRL, _OPT, _CMD, _SHIFT = 0x1000, 0x0800, 0x0100, 0x0200
HOTKEYS = {
    "ctrl_opt_d": (0x02, _CTRL | _OPT),       # ⌃⌥D  (default)
    "ctrl_opt_space": (0x31, _CTRL | _OPT),   # ⌃⌥Space
    "cmd_shift_d": (0x02, _CMD | _SHIFT),      # ⌘⇧D
    "f6": (0x61, 0),                           # F6 (bare)
    "f7": (0x62, 0),                           # F7 (bare)
}

POLISH_PROMPT = (
    "You clean up dictated speech into polished written text. Remove filler "
    "words, stutters, and false starts. Apply the speaker's self-corrections "
    "and retractions: when they take words back ('send it Tuesday, no wait, "
    "Wednesday' -> 'send it Wednesday'; 'meet at noon, oh nevermind, at one' "
    "-> 'meet at one'; 'buy milk, scratch that, buy eggs' -> 'buy eggs'), keep "
    "only what they landed on and drop the retracted words and the corrective "
    "phrase itself. If they abandon a thought entirely ('...oh nevermind') "
    "with no replacement, drop that whole aborted part. "
    "Fix punctuation and capitalization, and split run-on speech into properly "
    "structured sentences with correct sentence boundaries. Do NOT summarize, "
    "rephrase, or add anything; keep the speaker's own words and tone. Output "
    "ONLY the cleaned text with no commentary.\n\nDictated text:\n"
)


def play(sound_path):
    subprocess.Popen(["afplay", sound_path],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ------------------------------------------------------ sentence assembly ---
#
# Whisper sometimes drops the period between two sentences, so a long dictation
# collapses into one run-on. The most reliable offline signal for a sentence
# boundary is a *pause*: Whisper timestamps each speech segment, and a gap
# between segments almost always means the speaker finished a thought. We insert
# a break at those gaps, then _structure_sentences() fixes capitalization and
# terminal punctuation.

_ABBREV = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc",
           "e.g", "i.e", "a.m", "p.m", "u.s", "u.k"}


def assemble_transcript(result, gap_s=SENTENCE_GAP_S):
    """Rebuild text from Whisper segments, inserting a sentence break wherever
    the speaker paused. Falls back to the flat text if there are no segments."""
    segs = result.get("segments") or []
    flat = (result.get("text") or "").strip()
    if not segs:
        return flat
    parts, prev_end = [], None
    for s in segs:
        chunk = (s.get("text") or "").strip()
        if not chunk:
            continue
        start = s.get("start")
        if (parts and prev_end is not None and start is not None
                and start - prev_end >= gap_s
                and parts[-1][-1] not in ".!?,;:"
                and parts[-1].split()[-1].lower().strip(".") not in _ABBREV):
            parts[-1] += "."               # the pause ended the previous thought
        parts.append(chunk)
        prev_end = s.get("end")
    return " ".join(parts) if parts else flat


def _looks_like_abbrev(tok):
    """True if `tok` (the word before a period) is an abbreviation or acronym
    like 'Dr', 'e.g', 'U.S', 'U.S.A' — i.e. its period is not a sentence end."""
    base = tok.lower().strip(".,;:!?\"')(")
    if base in _ABBREV:
        return True
    return bool(re.fullmatch(r"(?:[a-z]\.)*[a-z]", base))   # a / u.s / u.s.a


def _cap_after_punct(m):
    """Capitalize the letter after . ! ? — unless the period belongs to an
    abbreviation/acronym (e.g. 'the U.S. economy' keeps 'economy' lowercase)."""
    words = m.string[:m.start()].split()
    if words and _looks_like_abbrev(words[-1]):
        return m.group(0)
    return m.group(1) + m.group(2) + m.group(3).upper()


def _structure_sentences(t):
    """Capitalize sentence starts, fix bare 'i', ensure terminal punctuation."""
    if not t:
        return t
    # Capitalize the first letter of the utterance...
    t = re.sub(r"^(\W*)([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)
    # ...and the first letter after each real sentence end (not after U.S. etc).
    t = re.sub(r"([.!?])(\s+)([a-z])", _cap_after_punct, t)
    t = re.sub(r"\bi\b", "I", t)           # standalone i / i'm / i'll -> I
    # End on terminal punctuation when it reads like a sentence.
    if len(t.split()) >= 2 and t[-1] not in ".!?":
        t = t.rstrip(" ,;:") + "."
    return t


# ---------------------------------------------------------------- cleanup ---

FILLER_RE = re.compile(r",?\s*\b(?:u+m+|u+h+m*|erm+|mhm+)\b[,.]?\s*",
                       re.IGNORECASE)
FRAGMENT_RE = re.compile(r"\b\w{1,10}-\s+(?=\w)")          # "wha- what"
BIGRAM_RE = re.compile(r"\b(\w+(?:'\w+)?[ ,]+\w+(?:'\w+)?)(?:[ ,]+\1\b)+",
                       re.IGNORECASE)
UNIGRAM_RE = re.compile(r"\b(\w+(?:'\w+)?)(?:[ ,]+\1\b)+", re.IGNORECASE)

# --- self-correction / retraction handling ---------------------------------
#
# Whisper transcribes retractions literally ("...at three, scratch that, at
# four"). We detect corrective phrases and drop the part the speaker took back.
# To avoid eating normal speech ("don't forget it", "there's no wait time"),
# a marker only counts when it starts a clause — i.e. it sits at the start of
# the utterance or right after sentence/clause punctuation (with an optional
# "oh"/"ok"/"um" lead-in). Ambiguous token-level swaps ("Tuesday, no wait,
# Wednesday" -> "Wednesday") are resolved under --polish; see _resolve_swaps.

# Lead-in: start of string, or just after . ! ? , — plus optional "oh/ok/um".
_LEAD = r"(?:(?<=[.!?,])|^)\s*(?:(?:oh|ok|okay|um|uh|well)[, ]+)?"

# "Redo the thought" markers: keep whatever the speaker said AFTER them.
_CUT = (r"scratch (?:that|all(?: of)? that|everything)"
        r"|(?:let'?s |let me )?start (?:over|again)"
        r"|let me rephrase(?: that)?"
        r"|no,? wait|wait,? no")

# "Abandon the thought" markers: the speaker bailed out entirely.
_CANCEL = (r"never ?mind(?: that)?|forget it|forget that"
           r"|forget (?:i said that|what i said)")

CUT_RE = re.compile(_LEAD + r"(?:" + _CUT + r")\b", re.IGNORECASE)
CANCEL_RE = re.compile(_LEAD + r"(?:" + _CANCEL + r")\b", re.IGNORECASE)
# A marker that trails the utterance with nothing meaningful after it.
TRAIL_RE = re.compile(
    _LEAD + r"(?:" + _CUT + r"|" + _CANCEL + r")\b[\s.,!?]*$", re.IGNORECASE)


def _prev_boundary(pre):
    """Index just after the previous sentence end in `pre` (0 if none)."""
    b = max(pre.rfind("."), pre.rfind("!"), pre.rfind("?"))
    return b + 1 if b >= 0 else 0


# --- swap resolution (--polish) --------------------------------------------
#
# "Send it Tuesday, no wait, Wednesday": the regex below can see THAT a
# correction happened but not HOW MUCH was retracted, so it drops the whole
# clause and outputs "Wednesday". Resolving it needs judgment, but it's a
# multiple-choice judgment — so under --polish we build the candidate readings
# in Python and let a decision model pick one. The model never writes text.
#
# The retracted span is the clause before the marker — or, when the marker
# starts a sentence, the previous sentence. That second case matters because
# the pause before "no wait" usually makes Whisper (and assemble_transcript)
# end the sentence there: real speech arrives as "Send the invoice on Tuesday.
# No wait, Wednesday." Whether the correction replaces one word or the whole
# sentence ("...at 3. Scratch that, it's at 4.") is exactly the judgment call,
# and dropping the whole clause is always one of the offered readings.

SWAP_MAX_WORDS = 4       # candidate readings drop 1..N trailing words
SWAP_MAX_CALLS = 3       # bound the latency on pathological input


def _swap_candidates(clause, after):
    """Candidate readings of '<clause> <marker> <after>', keyed for the model.

    'Send it Tuesday,' + 'Wednesday.' ->
        drop_1: 'Send it Wednesday.'   drop_2: 'Send Wednesday.'
        drop_clause: 'Wednesday.'
    """
    words = clause.strip().rstrip(",;:.!?").split()
    after = after.lstrip(" ,;:")
    out, seen = {}, set()
    for k in range(1, min(SWAP_MAX_WORDS, len(words)) + 1):
        key = "drop_clause" if k == len(words) else f"drop_{k}"
        cand = " ".join(words[:-k] + [after]).strip()
        if cand and cand not in seen:
            out[key] = cand
            seen.add(cand)
    if len(words) > SWAP_MAX_WORDS and after not in seen:
        out["drop_clause"] = after
    return out


def _retracted_span(t, m):
    """Start of the text that marker `m` may retract, or None if nothing does.

    The clause before the marker in its own sentence; if the marker starts a
    sentence, the whole previous sentence.
    """
    s = _prev_boundary(t[:m.start()])
    if re.search(r"\w", t[s:m.start()]):
        return s
    if s == 0:
        return None                           # marker opens the utterance
    prev = _prev_boundary(t[:s - 1])
    return prev if re.search(r"\w", t[prev:s]) else None


def _resolve_swaps(t, resolve):
    """Resolve retractions via `resolve`; stop at the first failure.

    `resolve(state, candidates)` returns a candidate key, or None to give up —
    anything unresolved falls through to the regex steps unchanged.
    """
    for _ in range(SWAP_MAX_CALLS):
        hit = next(((m, s) for rx in (CUT_RE, CANCEL_RE) for m in rx.finditer(t)
                    if re.search(r"\w", t[m.end():])
                    and (s := _retracted_span(t, m)) is not None), None)
        if hit is None:
            return t                          # no retraction left to decide
        m, s = hit
        cands = _swap_candidates(t[s:m.start()], t[m.end():])
        if len(cands) < 2:
            return t                          # only one reading; regex is fine
        state = {"utterance": t[s:].strip(), "marker": m.group(0).strip(" ,.")}
        key = resolve(state, cands)
        if key not in cands:
            return t                          # model unavailable: regex fallback
        t = (t[:s].rstrip() + " " + cands[key]).strip()
    return t


def apply_retractions(text, resolve=None):
    """Drop portions the speaker verbally took back.

    With `resolve` (see --polish), ambiguous same-sentence swaps are decided by
    a model instead of dropping the whole clause.
    """
    t = text
    # 1) Trailing marker with nothing after it -> drop the aborted sentence.
    while (m := TRAIL_RE.search(t)):
        t = t[:_prev_boundary(t[:m.start()])].rstrip()
    if resolve is not None:
        t = _resolve_swaps(t, resolve)
    # 2) "Redo" markers mid-utterance -> keep only what follows the last one.
    cuts = [m for m in CUT_RE.finditer(t) if re.search(r"\w", t[m.end():])]
    if cuts:
        t = t[cuts[-1].end():]
    # 3) "Abandon" markers mid-utterance -> drop the aborted clause, keep rest.
    while (m := CANCEL_RE.search(t)) and re.search(r"\w", t[m.end():]):
        t = t[:_prev_boundary(t[:m.start()])] + " " + t[m.end():]
    return t.strip()


def tidy(text, resolve=None):
    """Regex pass: retractions, fillers, stutter repeats, false-start frags."""
    t = apply_retractions(text.strip(), resolve)
    t = FILLER_RE.sub(" ", t)
    t = FRAGMENT_RE.sub("", t)
    t = BIGRAM_RE.sub(r"\1", t)
    t = UNIGRAM_RE.sub(r"\1", t)
    t = re.sub(r",\s*,", ",", t)             # ", ," left by removed fillers
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)   # space before punctuation
    t = re.sub(r"([,.]){2,}", r"\1", t)      # doubled punctuation
    t = re.sub(r"\s{2,}", " ", t).strip()
    t = re.sub(r"^[,.;:\s]+", "", t)
    t = _structure_sentences(t)
    return t


def polish(text, fallback=None):
    """LLM pass via the `claude` CLI. Returns `fallback` (default: the input)
    on any failure, so a broken polish never blocks pasting."""
    fallback = text if fallback is None else fallback
    if not shutil.which("claude"):
        return fallback
    try:
        result = subprocess.run(
            ["claude", "-p", "--model", "haiku", POLISH_PROMPT + text],
            capture_output=True, text=True, timeout=60,
        )
        cleaned = result.stdout.strip()
        if result.returncode == 0 and cleaned:
            return cleaned
    except Exception:
        pass
    return fallback


# --- Jev decision model (TypeSafe) ------------------------------------------
#
# Jev returns a typed decision + probabilities in a single non-autoregressive
# pass (~70–500 ms) rather than generating text, which is exactly the shape of
# "which reading did the speaker mean?". API per TypeSafe's docs:
#   POST https://api.typesafe.ai/v1/systemone, Authorization: Bearer <key>
# Set TYPESAFE_API_KEY to enable; TYPESAFE_API_BASE overrides the host.

JEV_TIMEOUT_S = 3.0
JEV_MIN_CONFIDENCE = 0.5     # below this, treat the swap as unresolved
JEV_INSTRUCTIONS = (
    "`utterance` is dictated speech in which the speaker corrected themselves "
    "mid-sentence with the phrase in `marker`. Which option is the sentence "
    "they actually meant to say?"
)


class JevResolver:
    """Callable swap resolver for apply_retractions(). Records whether any call
    failed, so the caller can fall back to the full LLM polish."""

    def __init__(self, api_key, base=None, timeout=JEV_TIMEOUT_S):
        self.url = (base or os.environ.get("TYPESAFE_API_BASE")
                    or "https://api.typesafe.ai").rstrip("/") + "/v1/systemone"
        self.api_key, self.timeout = api_key, timeout
        self.calls, self.failed = 0, False

    def __call__(self, state, candidates):
        import urllib.request
        self.calls += 1
        body = {"model": "jev-latest", "state": state, "questions": {
            "reading": {"type": "choice", "instructions": JEV_INSTRUCTIONS,
                        "criteria": candidates}}}
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                answer = json.load(r)["answers"]["reading"]
            choice = answer.get("choice")
            conf = float(answer.get("confidence", 1.0))
            if choice in candidates and conf >= JEV_MIN_CONFIDENCE:
                print(f"· Jev: {choice!r} ({conf:.2f}) in "
                      f"{(time.time() - t0) * 1000:.0f}ms", flush=True)
                return choice
            print(f"· Jev unsure ({choice!r} at {conf:.2f}); escalating",
                  flush=True)
        except Exception as e:
            print(f"· Jev unavailable ({type(e).__name__}: {e}); escalating",
                  flush=True)
        self.failed = True
        return None


def clean_transcript(raw, polish_on):
    """Full cleanup pipeline. Never raises; always returns something to paste.

    Without --polish: regex only.
    With --polish and TYPESAFE_API_KEY: regex, with ambiguous swaps decided by
      Jev. No retraction in the text -> zero model calls. Only if Jev can't
      decide does it escalate to the claude CLI.
    With --polish and no key: the claude CLI, as before.

    The claude pass is given the RAW transcript: once tidy() has run, a
    mis-resolved swap is already destroyed ("Send it Tuesday, no wait,
    Wednesday" -> "Wednesday") and no rewrite can recover it.
    """
    baseline = tidy(raw)
    if not polish_on:
        return baseline
    key = os.environ.get("TYPESAFE_API_KEY")
    if key:
        jev = JevResolver(key)
        resolved = tidy(raw, resolve=jev)
        if not jev.failed:
            return resolved
        baseline = resolved          # Jev failed partway: keep what it did get
    return polish(raw, fallback=baseline)


# ----------------------------------------------------------------- typing ---

clipboard_lock = threading.Lock()

_PASTE_OSA = ('tell application "System Events" to keystroke "v" '
              'using command down')


def insert_text(text, restore_clipboard=True):
    """Paste text into the focused app via clipboard + AppleScript Cmd+V.

    Uses System Events, which is pre-trusted for Accessibility; our app only
    needs the auto-prompting Automation consent to drive it. No Accessibility
    grant on this app is required.
    """
    with clipboard_lock:
        old = subprocess.run(["pbpaste"], capture_output=True).stdout
        subprocess.run(["pbcopy"], input=text.encode("utf-8"))
        time.sleep(0.1)
        result = subprocess.run(["osascript", "-e", _PASTE_OSA],
                                capture_output=True, text=True)
        if result.returncode != 0:
            print(f"! paste failed ({result.stderr.strip()}); text is on the "
                  f"clipboard — press Cmd+V. If macOS asked to 'control System "
                  f"Events', click Allow.")
            return  # leave our text on the clipboard so Cmd+V works
        if restore_clipboard:
            time.sleep(0.6)  # let the app read the clipboard first
            subprocess.run(["pbcopy"], input=old)


# ------------------------------------------------------- carbon hotkey ------

_Carbon = ctypes.CDLL(ctypes.util.find_library("Carbon"))


class _EventTypeSpec(Structure):
    _fields_ = [("eventClass", c_uint32), ("eventKind", c_uint32)]


class _EventHotKeyID(Structure):
    _fields_ = [("signature", c_uint32), ("id", c_uint32)]


def _fourcc(s):
    return (ord(s[0]) << 24) | (ord(s[1]) << 16) | (ord(s[2]) << 8) | ord(s[3])


_KEYBOARD = _fourcc("keyb")
_HK_PRESSED, _HK_RELEASED = 5, 6
_HANDLER_T = CFUNCTYPE(c_int32, c_void_p, c_void_p, c_void_p)

_Carbon.GetApplicationEventTarget.restype = c_void_p
_Carbon.GetEventKind.restype = c_uint32
_Carbon.GetEventKind.argtypes = [c_void_p]
_Carbon.InstallEventHandler.restype = c_int32
_Carbon.InstallEventHandler.argtypes = [c_void_p, _HANDLER_T, c_ulong,
                                        POINTER(_EventTypeSpec), c_void_p,
                                        c_void_p]
_Carbon.RegisterEventHotKey.restype = c_int32
_Carbon.RegisterEventHotKey.argtypes = [c_uint32, c_uint32, _EventHotKeyID,
                                        c_void_p, c_uint32, POINTER(c_void_p)]
_Carbon.RunApplicationEventLoop.restype = None
_Carbon.RunApplicationEventLoop.argtypes = []

# CoreFoundation: a repeating no-op timer keeps the run loop alive so
# RunApplicationEventLoop blocks forever instead of returning immediately when
# nothing else has a run-loop source registered.
_CF = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
_CF_TIMER_CB = CFUNCTYPE(None, c_void_p, c_void_p)
_CF.CFRunLoopGetMain.restype = c_void_p
_CF.CFAbsoluteTimeGetCurrent.restype = ctypes.c_double
_CF.CFRunLoopTimerCreate.restype = c_void_p
_CF.CFRunLoopTimerCreate.argtypes = [c_void_p, ctypes.c_double, ctypes.c_double,
                                     c_uint32, ctypes.c_long, _CF_TIMER_CB,
                                     c_void_p]
_CF.CFRunLoopAddTimer.argtypes = [c_void_p, c_void_p, c_void_p]
_kCFRunLoopCommonModes = c_void_p.in_dll(_CF, "kCFRunLoopCommonModes")


def install_keepalive_timer():
    """Add a 1 s repeating no-op timer to the main run loop; return the C
    callback (which the caller MUST keep referenced)."""
    cb = _CF_TIMER_CB(lambda _t, _i: None)
    fire = _CF.CFAbsoluteTimeGetCurrent() + 1.0
    timer = _CF.CFRunLoopTimerCreate(None, fire, 1.0, 0, 0, cb, None)
    _CF.CFRunLoopAddTimer(_CF.CFRunLoopGetMain(), timer, _kCFRunLoopCommonModes)
    return cb


def install_hotkey(keycode, modifiers, on_press, on_release):
    """Register a global hotkey (no Accessibility permission needed).

    Returns the C callback (which the caller MUST keep referenced for the
    lifetime of the process, or it gets garbage-collected and crashes).
    """
    def _dispatch(_call_ref, event, _user_data):
        try:
            kind = _Carbon.GetEventKind(event)
            if kind == _HK_PRESSED:
                on_press()
            elif kind == _HK_RELEASED:
                on_release()
        except Exception as e:                       # never crash the loop
            print(f"! hotkey handler error: {e}")
        return 0

    handler = _HANDLER_T(_dispatch)
    target = _Carbon.GetApplicationEventTarget()
    types = (_EventTypeSpec * 2)(
        _EventTypeSpec(_KEYBOARD, _HK_PRESSED),
        _EventTypeSpec(_KEYBOARD, _HK_RELEASED),
    )
    if _Carbon.InstallEventHandler(target, handler, 2, types, None, None) != 0:
        raise RuntimeError("InstallEventHandler failed")
    ref = c_void_p()
    hkid = _EventHotKeyID(_fourcc("dct8"), 1)
    status = _Carbon.RegisterEventHotKey(keycode, modifiers, hkid, target, 0,
                                         byref(ref))
    if status != 0:
        raise RuntimeError(f"RegisterEventHotKey failed (status {status}); the "
                           f"combo may already be taken — try a different --key")
    return handler


# ------------------------------------------------------- silence trimming ---
#
# Whisper zero-pads every input to a 30 s window, so dead air costs the same
# compute as speech: trimming it is a direct latency win, and dictation is full
# of pauses. Internal gaps are shortened but deliberately NOT removed — they are
# collapsed to just above SENTENCE_GAP_S so pause-based sentence splitting still
# sees them.

VAD_FRAME = 480               # 30 ms at 16 kHz
VAD_KEEP_S = 0.7              # internal silence is collapsed to this
VAD_EDGE_S = 0.15             # padding kept around speech so words aren't clipped


def trim_silence(audio, sr=SAMPLE_RATE):
    """Energy-gate the audio: drop edge silence, shorten long internal gaps."""
    n = len(audio) // VAD_FRAME
    if n < 4:
        return audio
    frames = audio[:n * VAD_FRAME].reshape(n, VAD_FRAME)
    rms = np.sqrt(np.mean(np.square(frames), axis=1))
    peak = float(rms.max())
    if peak <= 0:
        return audio
    # Relative gate, floored so near-silent recordings aren't all "speech".
    speech = rms > max(peak * 0.08, 2e-3)
    if not speech.any():
        return audio

    pad = max(1, int(VAD_EDGE_S * sr / VAD_FRAME))
    keep_gap = max(1, int(VAD_KEEP_S * sr / VAD_FRAME))
    idx = np.flatnonzero(speech)
    keep = np.zeros(n, dtype=bool)
    keep[max(0, idx[0] - pad):min(n, idx[-1] + pad + 1)] = True   # trim edges

    # Shorten any internal run of silence longer than keep_gap.
    for a, b in zip(idx[:-1], idx[1:]):
        gap = b - a - 1
        if gap > keep_gap:
            keep[a + 1 + keep_gap // 2: b - keep_gap // 2] = False

    if keep.all():
        return audio
    return frames[keep].reshape(-1)


# ----------------------------------------------------- transcribe worker ----
#
# Whisper runs in a SEPARATE PROCESS, not a thread.
#
# In-process, the decode held the GIL for its whole duration, starving the main
# thread that pumps the Carbon event loop. During a long transcription macOS
# marked the app "not responding" and the hotkey stopped working — which looks
# exactly like a hang, and tempts you to force-quit the whole app.
#
# A subprocess keeps the parent responsive no matter how long a decode takes,
# and lets a wedged transcription be killed and respawned on its own.
#
# Wire protocol (parent -> worker): uint32 big-endian sample count, then that
# many float32 little-endian samples. (worker -> parent): one JSON line.

def _worker_main(args):
    """--worker mode: transcribe audio frames arriving on stdin."""
    import mlx_whisper
    inp, outp = sys.stdin.buffer, sys.stdout
    lang = None if args.language == "auto" else args.language

    def emit(obj):
        outp.write(json.dumps(obj) + "\n")
        outp.flush()

    def run(audio):
        return mlx_whisper.transcribe(
            audio, path_or_hf_repo=args.model, language=lang,
            # temperature=0 does a single greedy pass. The default is a
            # fallback ladder (0.0, 0.2 ... 1.0) that re-decodes a segment up to
            # 6x whenever it trips the compression-ratio/logprob heuristics —
            # repetitive speech can make one utterance take 4x longer. Bounded
            # latency matters more than the rare recovery for dictation.
            temperature=0.0,
            condition_on_previous_text=False, verbose=None)

    try:                                    # warm up: load/compile the model
        run(np.zeros(SAMPLE_RATE // 2, dtype=np.float32))
    except Exception as e:
        emit({"fatal": f"{type(e).__name__}: {e}"})
        return
    emit({"ready": True})

    while True:
        head = inp.read(4)
        if not head or len(head) < 4:
            return                          # parent closed the pipe -> exit
        want = struct.unpack(">I", head)[0] * 4
        buf = b""
        while len(buf) < want:
            chunk = inp.read(want - len(buf))
            if not chunk:
                return
            buf += chunk
        try:
            audio = trim_silence(np.frombuffer(buf, dtype=np.float32))
            emit({"text": assemble_transcript(run(audio)),
                  "secs": len(audio) / SAMPLE_RATE})
        except Exception as e:
            emit({"error": f"{type(e).__name__}: {e}"})


# ------------------------------------------------------------------ app ----


class Dictation:
    def __init__(self, args):
        self.args = args
        self.keycode, self.modifiers = HOTKEYS[args.key]
        self.recording = False
        self.handsfree = False
        self.key_down = False
        self.press_time = 0.0
        self.ignore_release = False
        self.frames = []
        self.frames_lock = threading.Lock()
        self.jobs = queue.Queue()
        self.overlay = None
        self.level = 0.0
        self.chunks_sent = 0
        self.chunk_texts = []
        self.last_voice = None
        self.noise_baseline = None
        self.calib = []
        self.want_recording = False      # intent, set on the hotkey thread
        self.ctrl = queue.Queue()        # start/stop work, off that thread
        self.rms_hist = collections.deque(maxlen=400)   # ~10 s of levels
        self.overlay_bin = next(
            (p for p in OVERLAY_CANDIDATES if os.path.isfile(p)), None)
        if self.overlay_bin is None and not args.no_overlay:
            print("· waveform overlay not built (run ./install.sh); "
                  "dictation works without it", flush=True)

        print(f"Loading model {args.model} (first run downloads it)...",
              flush=True)
        self.tproc = None
        self.tproc_lock = threading.Lock()
        self.record_start = None
        self._spawn_worker()
        print("Model ready.", flush=True)

        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self._watchdog, daemon=True).start()
        threading.Thread(target=self._control_loop, daemon=True).start()

        # The mic stream is opened per-recording (see start_recording): it
        # surfaces the Microphone prompt at tap time and recovers cleanly from
        # transient CoreAudio errors.
        self.stream = None
        try:
            dev = sd.query_devices(kind="input")
            print(f"Input device: {dev['name']}", flush=True)
        except Exception as e:
            print(f"! no input device found: {e}", flush=True)

    def _spawn_worker(self):
        """Start the transcriber subprocess and wait for it to load the model."""
        self.tproc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--worker",
             "--model", self.args.model, "--language", self.args.language],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )                       # stderr inherited, so its logs land in our log
        line = self.tproc.stdout.readline()
        msg = json.loads(line) if line else {}
        if msg.get("fatal"):
            raise RuntimeError(f"transcriber failed to start: {msg['fatal']}")

    def transcribe(self, audio):
        """Send audio to the worker process and wait for the transcript."""
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        with self.tproc_lock:
            if self.tproc is None or self.tproc.poll() is not None:
                print("· transcriber died — restarting it", flush=True)
                self._spawn_worker()
            p = self.tproc
            p.stdin.write(struct.pack(">I", len(audio)))
            p.stdin.write(audio.tobytes())
            p.stdin.flush()
            line = p.stdout.readline()      # blocks this worker thread only
        if not line:
            raise RuntimeError("transcriber exited mid-request")
        msg = json.loads(line)
        if msg.get("error"):
            raise RuntimeError(msg["error"])
        return msg.get("text", "")

    def _cut_chunk_if_ready(self):
        """While recording, hand off a completed stretch of speech early.

        Only cuts during a silence, so words are never split across chunks.
        """
        with self.frames_lock:
            if not self.frames:
                return
            total = sum(len(f) for f in self.frames)
            if total < CHUNK_MIN_S * SAMPLE_RATE:
                return
            # Take enough trailing frames to actually cover CHUNK_QUIET_S. A
            # fixed frame count silently never reaches it: the device picks the
            # block size, and a few hundred samples each is common.
            n = int(CHUNK_QUIET_S * SAMPLE_RATE)
            tail_frames, got = [], 0
            for f in reversed(self.frames):
                tail_frames.append(f)
                got += len(f)
                if got >= n:
                    break
            if got < n:
                return
            tail = np.concatenate(tail_frames[::-1])[:, 0]
            if float(np.sqrt(np.mean(np.square(tail[-n:])))) > self.quiet_gate():
                return                      # still talking; wait for a pause
            audio = np.concatenate(self.frames)[:, 0]
            self.frames = []
        self.chunks_sent += 1
        print(f"· streaming chunk {self.chunks_sent} "
              f"({len(audio) / SAMPLE_RATE:.1f}s) while you keep talking",
              flush=True)
        self.jobs.put((audio, False))

    def _watchdog(self):
        """Cut streaming chunks, and stop recordings that have run away."""
        while True:
            time.sleep(0.25)
            if not self.recording:
                continue
            now = time.time()
            # Stop once you've clearly stopped talking. Without this, a missed
            # second tap leaves it recording until MAX_RECORD_S, which is long
            # enough that it just looks broken.
            quiet_for = now - (self.last_voice or self.record_start or now)
            if self.args.silence_stop and quiet_for > self.args.silence_stop:
                print(f"· {quiet_for:.0f}s of silence — stopping and "
                      f"transcribing", flush=True)
                self._request("stop")
                continue
            if self.record_start and now - self.record_start > MAX_RECORD_S:
                print(f"· hit the {MAX_RECORD_S}s recording limit — "
                      f"stopping and transcribing", flush=True)
                self._request("stop")
                continue
            try:
                self._cut_chunk_if_ready()
            except Exception as e:
                print(f"· chunking skipped: {e}", flush=True)

    def audio_callback(self, indata, _frames, _time, _status):
        if self.recording:
            with self.frames_lock:
                self.frames.append(indata.copy())
            # Cheap RMS for the overlay. No I/O on the audio thread — the
            # feeder thread picks this up and writes it to the overlay.
            rms = float(np.sqrt(np.mean(np.square(indata))))
            self.level = min(1.0, (rms ** 0.5) * 2.2)   # perceptual-ish curve
            self.rms_hist.append(rms)
            # Baseline from the first blocks of the recording, counted rather
            # than timed so it is always sampled, and taken as the MINIMUM so
            # that starting to talk immediately can't poison it. Anything that
            # raises this floor would push the gate above your own voice.
            if len(self.calib) < NOISE_CALIBRATE_BLOCKS:
                self.calib.append(rms)
                if len(self.calib) == NOISE_CALIBRATE_BLOCKS:
                    self.noise_baseline = float(min(self.calib))
            if rms > self.quiet_gate():
                self.last_voice = time.time()

    def quiet_gate(self):
        """Level below which the room counts as quiet, relative to its own
        noise floor — a fixed threshold never trips in a noisy room.

        Capped below the current speech level: after a long unbroken sentence
        the history is *all* speech, which drags the floor up, and an uncapped
        gate would rise above your voice and cut you off mid-sentence.
        """
        if len(self.rms_hist) < 8:
            return NOISE_GATE_MIN
        hist = np.fromiter(self.rms_hist, dtype=np.float32)
        # Baseline: the room in the first moments after the hotkey, before you
        # start talking. This is the only absolute reference available — from
        # levels alone, steady quiet noise and steady quiet speech look alike.
        floor = float(np.percentile(hist, NOISE_FLOOR_PCT))
        if self.noise_baseline is not None:
            floor = min(floor, self.noise_baseline)
        gate = floor * NOISE_FLOOR_MULT
        loud = float(np.percentile(hist, 90))
        if loud > floor * NOISE_SPEECH_RATIO:   # speech present: stay under it
            gate = min(gate, loud * 0.3)
        return max(NOISE_GATE_MIN, gate)

    # -- waveform overlay --

    def _start_overlay(self):
        if self.args.no_overlay:
            return
        if self.overlay_bin is None:
            print("· no overlay binary; run ./install.sh", flush=True)
            return
        try:
            # stderr is inherited, NOT discarded: when the overlay dies it is
            # the only sign you are still recording, so a silent death is the
            # worst case. Its crash output belongs in the log.
            self.overlay = subprocess.Popen(
                [self.overlay_bin], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
            )
        except Exception as e:
            self.overlay = None
            print(f"· overlay failed to start: {e}", flush=True)
            return
        print(f"· overlay started (pid {self.overlay.pid})", flush=True)
        threading.Thread(target=self._feed_overlay, daemon=True).start()

    def _feed_overlay(self):
        """Stream the mic level to the overlay at ~60 fps until recording ends.

        Restarts the overlay if it dies mid-recording, and says so — the
        overlay is the only on-screen cue that recording is still running.
        """
        restarts = 0
        while self.recording:
            proc = self.overlay
            if proc is None:
                return
            try:
                while proc.poll() is None and self.recording:
                    proc.stdin.write(f"{self.level:.3f}\n".encode())
                    proc.stdin.flush()
                    time.sleep(1 / 60)
            except (BrokenPipeError, ValueError, OSError):
                pass                       # fall through to the death check
            if not self.recording or self.overlay is not proc:
                return                     # normal stop, or already replaced
            rc = proc.poll()
            if rc is None:
                return
            if restarts >= 2:
                print(f"· overlay died (exit {rc}) and will not be restarted "
                      f"again; recording is STILL RUNNING — tap the hotkey to "
                      f"stop", flush=True)
                self.overlay = None
                return
            restarts += 1
            print(f"· overlay died (exit {rc}); restarting it ({restarts}/2)",
                  flush=True)
            try:
                self.overlay = subprocess.Popen(
                    [self.overlay_bin], stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL)
            except Exception as e:
                print(f"· overlay restart failed: {e}", flush=True)
                self.overlay = None
                return

    def _stop_overlay(self):
        proc, self.overlay = self.overlay, None
        if proc is None:
            return
        try:
            proc.stdin.close()        # EOF makes the overlay exit on its own
        except Exception:
            pass

        def reap():                   # off-thread: never stall the next tap
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        threading.Thread(target=reap, daemon=True).start()

    # -- recording state --

    def start_recording(self):
        with self.frames_lock:
            self.frames = []
        try:
            self.stream = self._open_stream()
        except Exception as e:
            self.stream = None
            play(SOUND_ERROR)
            self.want_recording = False
            print(f"! mic open failed ({e}); if macOS didn't just ask, enable "
                  f"Dictate under System Settings > Privacy & Security > "
                  f"Microphone", flush=True)
            return
        self.recording = True
        self.record_start = time.time()
        self.last_voice = None          # set by audio_callback on real speech
        self.noise_baseline = None      # re-sampled at the start of each recording
        self.calib = []
        self.rms_hist.clear()           # the room may have changed since last time
        self.chunks_sent = 0
        self.chunk_texts = []
        self.level = 0.0
        self._start_overlay()
        play(SOUND_START)
        print("● recording...", flush=True)

    def _new_stream(self):
        s = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                           callback=self.audio_callback)
        s.start()
        return s

    def _open_stream(self):
        """Open the mic, retrying once with a refreshed device list.

        PortAudio snapshots the audio devices when it initializes, and this
        process runs for days. Plugging in headphones after startup
        invalidates that snapshot, and from then on every open fails
        (-9986 / AUHAL -10851) even though a fresh process works fine.
        """
        try:
            return self._new_stream()
        except Exception as e:
            print(f"· mic open failed ({e}); refreshing audio devices",
                  flush=True)
            try:
                sd._terminate()
                sd._initialize()
            except Exception as e2:
                print(f"· device refresh failed: {e2}", flush=True)
            return self._new_stream()      # raises if it still won't open

    def _close_stream(self):
        """Shut the mic down without ever blocking the caller.

        PortAudio's stop()/close() can wedge inside CoreAudio. When that
        happened on the hotkey thread it froze the whole app: the event loop
        died, the hotkey stopped responding, and macOS marked Python
        unresponsive. abort() discards buffered audio instead of waiting for
        it, and the close runs on a throwaway thread so a stuck CoreAudio call
        can only leak a stream, never hang dictation.
        """
        st, self.stream = self.stream, None
        if st is None:
            return

        def shut():
            for step in (st.abort, st.close):
                try:
                    step()
                except Exception:
                    pass

        # Fire and forget: waiting here would stall the control thread, and
        # the taps queued behind it (start/stop) would appear dead.
        threading.Thread(target=shut, daemon=True).start()

    def stop_recording(self, cancel=False):
        self.recording = False
        self.record_start = None
        self.handsfree = False
        # Take the audio and queue it BEFORE touching the mic or the overlay:
        # shutdown can be slow, and the transcript must not depend on it.
        with self.frames_lock:
            frames, self.frames = self.frames, []
        try:
            self._enqueue_final(frames, cancel)
        finally:
            self._stop_overlay()
            self._close_stream()

    def _enqueue_final(self, frames, cancel=False):
        if cancel:
            play(SOUND_ERROR)
            print("✗ cancelled", flush=True)
            return
        play(SOUND_STOP)
        # If chunks were already streamed off, the final job must still run even
        # when the tail is empty or silent — otherwise that text never pastes.
        empty = np.zeros(0, dtype=np.float32)
        pending = self.chunks_sent > 0
        if not frames:
            if pending:
                self.jobs.put((empty, True))
            return
        audio = np.concatenate(frames)[:, 0]
        secs, peak = len(audio) / SAMPLE_RATE, float(np.abs(audio).max())
        if len(audio) < MIN_AUDIO_S * SAMPLE_RATE or peak < MIN_AMPLITUDE:
            if pending:
                self.jobs.put((empty, True))
            else:
                print(f"· skipped: {secs:.1f}s, peak amplitude {peak:.5f} "
                      f"(peak ~0 means Dictate has no Microphone access — enable "
                      f"it in System Settings > Privacy & Security > Microphone)",
                      flush=True)
            return
        self.jobs.put((audio, True))

    def worker(self):
        while True:
            audio, final = self.jobs.get()
            t0 = time.time()
            secs = len(audio) / SAMPLE_RATE
            if secs > 0:
                print(f"· transcribing {secs:.1f}s of audio...", flush=True)
            try:
                raw = self.transcribe(audio) if secs > 0 else ""
            except Exception as e:
                if not final:
                    print(f"! chunk failed: {e}", flush=True)
                    continue
                play(SOUND_ERROR)
                print(f"! transcription failed: {e}", flush=True)
                self.chunk_texts = []
                continue
            if not final:
                self.chunk_texts.append(raw)      # keep decoding; paste later
                continue
            # Final piece: join everything spoken this session, then clean up.
            pieces = [p for p in (self.chunk_texts + [raw]) if p.strip()]
            self.chunk_texts = []
            text = clean_transcript(" ".join(pieces), self.args.polish)
            if not text:
                print("· nothing recognized", flush=True)
                continue
            print(f"→ ({secs:.1f}s audio, {time.time() - t0:.1f}s) {text}",
                  flush=True)
            insert_text(text, restore_clipboard=not self.args.no_restore)

    # -- hotkey handling (called on the Carbon event-loop thread) --

    # These run on the Carbon event-loop thread, so they must never do real
    # work: opening and closing the mic can block for seconds inside CoreAudio,
    # and blocking here freezes the event loop, which kills the hotkey itself.
    # They record the intent; _control_loop performs it.

    def _request(self, cmd):
        if cmd == "start":
            if self.want_recording:
                return
            self.want_recording = True
        else:
            if not self.want_recording:
                return
            self.want_recording = False
            self.handsfree = False
        self.ctrl.put(cmd)

    def _control_loop(self):
        while True:
            cmd = self.ctrl.get()
            try:
                if cmd == "start":
                    self.start_recording()
                else:
                    self.stop_recording()
            except Exception as e:
                play(SOUND_ERROR)
                print(f"! {cmd} failed: {type(e).__name__}: {e}", flush=True)
                if cmd == "start":
                    self.want_recording = False

    def on_hotkey_press(self):
        if self.key_down:                 # ignore auto-repeat
            return
        self.key_down = True
        if self.want_recording and self.handsfree:
            self._request("stop")          # tap again to stop hands-free
            self.ignore_release = True
        elif not self.want_recording:
            self.press_time = time.time()
            self._request("start")

    def on_hotkey_release(self):
        self.key_down = False
        if self.ignore_release:
            self.ignore_release = False
            return
        if not self.want_recording:
            return
        if time.time() - self.press_time < TAP_THRESHOLD_S:
            self.handsfree = True          # quick tap -> keep recording
            print("  (hands-free — tap again to stop)", flush=True)
        else:
            self._request("stop")          # hold-to-talk release

    def run(self):
        # Keep a reference to the callback so it is not garbage-collected.
        self._hk = install_hotkey(self.keycode, self.modifiers,
                                  self.on_hotkey_press, self.on_hotkey_release)
        self._ka = install_keepalive_timer()   # keep the run loop from exiting
        print(f"Ready. Tap [{self.args.key}] to toggle, hold to push-to-talk.",
              flush=True)
        # RunApplicationEventLoop normally blocks forever, but it returns if
        # anything quits the app — including a user (or a "force quit frozen
        # apps" tool) acting on a stall. That used to end the process and take
        # the hotkey with it, so re-enter the loop instead of dying. Bounded,
        # so a loop that returns instantly can't spin.
        for attempt in range(1, 6):
            _Carbon.RunApplicationEventLoop()
            print(f"! event loop exited; restarting it ({attempt}/5) — "
                  f"dictation stays available", flush=True)
            time.sleep(0.5)
        print("! event loop kept exiting; giving up. Restart with: "
              "launchctl kickstart -k gui/$(id -u)/com.user.dictate", flush=True)


def main():
    p = argparse.ArgumentParser(description="Global-hotkey dictation for macOS")
    p.add_argument("--key", choices=sorted(HOTKEYS), default="ctrl_opt_d",
                   help="hotkey combo (default: ctrl_opt_d = Control+Option+D)")
    p.add_argument("--model", default="mlx-community/whisper-small-mlx",
                   help="Whisper model repo. Default: whisper-small-mlx (~11x "
                        "realtime, same WER as turbo in local tests). Use "
                        "mlx-community/whisper-large-v3-turbo for best accuracy "
                        "on hard audio, or whisper-base-mlx for max speed")
    p.add_argument("--language", default="en",
                   help='language code, or "auto" to detect (default: en)')
    p.add_argument("--polish", action="store_true",
                   help="resolve ambiguous self-corrections ('Tuesday, no wait, "
                        "Wednesday'). Uses the Jev decision model if "
                        "TYPESAFE_API_KEY is set (fast; only called when a "
                        "correction is detected), else the `claude` CLI")
    p.add_argument("--silence-stop", type=float, default=SILENCE_STOP_S,
                   metavar="SECONDS",
                   help=f"stop recording after this much silence "
                        f"(default: {SILENCE_STOP_S:g}; 0 disables)")
    p.add_argument("--no-overlay", action="store_true",
                   help="don't show the waveform overlay while recording")
    p.add_argument("--no-restore", action="store_true",
                   help="leave dictated text on the clipboard instead of "
                        "restoring the previous clipboard")
    p.add_argument("--worker", action="store_true",
                   help=argparse.SUPPRESS)   # internal: transcriber subprocess
    p.add_argument("--check", action="store_true",
                   help="register the hotkey and exit (setup smoke test)")
    p.add_argument("--transcribe-file", metavar="WAV",
                   help="transcribe a 16 kHz mono WAV file and exit (testing)")
    args = p.parse_args()

    if args.worker:
        _worker_main(args)
        return

    if (args.polish and not shutil.which("claude")
            and not os.environ.get("TYPESAFE_API_KEY")):
        sys.exit("--polish needs TYPESAFE_API_KEY (Jev) or the `claude` CLI "
                 "on PATH")

    if args.check:
        install_hotkey(*HOTKEYS[args.key], lambda: None, lambda: None)
        print(f"OK: hotkey '{args.key}' registered without Accessibility.")
        return

    if args.transcribe_file:
        import wave
        with wave.open(args.transcribe_file, "rb") as w:
            assert w.getframerate() == SAMPLE_RATE and w.getnchannels() == 1, \
                "need 16 kHz mono WAV"
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        audio = pcm.astype(np.float32) / 32768.0
        import mlx_whisper
        result = mlx_whisper.transcribe(
            audio, path_or_hf_repo=args.model,
            language=None if args.language == "auto" else args.language,
            condition_on_previous_text=False, verbose=None)
        raw = assemble_transcript(result)
        text = clean_transcript(raw, args.polish)
        print(f"raw:   {raw}\nclean: {text}")
        return

    Dictation(args).run()


if __name__ == "__main__":
    main()
