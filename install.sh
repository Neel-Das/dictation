#!/bin/bash
#
# install.sh — set up dictate on this Mac.
#
#   ./install.sh              full install (venv + app bundle + login agent)
#   ./install.sh --no-login   skip the login agent (run from Terminal instead)
#
# Safe to re-run: it updates in place.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$REPO/.venv"
APP="$HOME/Applications/Dictate.app"
PLIST="$HOME/Library/LaunchAgents/com.user.dictate.plist"
LOG="/tmp/dictate.log"
WANT_LOGIN=1
[[ "${1:-}" == "--no-login" ]] && WANT_LOGIN=0

say() { printf '\033[1;34m==>\033[0m %s\n' "$1"; }
die() { printf '\033[1;31mError:\033[0m %s\n' "$1" >&2; exit 1; }

# --- preflight -------------------------------------------------------------

[[ "$(uname -s)" == "Darwin" ]] || die "macOS only."
[[ "$(uname -m)" == "arm64" ]] || die "Apple Silicon required (mlx needs an M-series chip)."
command -v clang >/dev/null || die "clang not found. Install Xcode command line tools: xcode-select --install"

# Find a Python 3.10+ interpreter (system python3 on macOS is often 3.9).
PYTHON=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
    p="$(command -v "$c" 2>/dev/null || true)"
    [[ -n "$p" ]] || continue
    if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
        PYTHON="$p"; break
    fi
done
[[ -n "$PYTHON" ]] || die "Need Python 3.10+. Install with: brew install python@3.12"
say "Using $($PYTHON --version) at $PYTHON"

# --- python environment ----------------------------------------------------

if [[ ! -d "$VENV" ]]; then
    say "Creating virtualenv (.venv)"
    "$PYTHON" -m venv "$VENV"
fi
say "Installing dependencies (first run downloads ~2 GB of PyTorch-free mlx wheels)"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$REPO/requirements.txt"

# --- app bundle ------------------------------------------------------------
#
# The bundle is what makes macOS permissions work. See app/launcher.c for why
# the executable must be a compiled binary rather than a shell script.

say "Building Dictate.app"
mkdir -p "$APP/Contents/MacOS"
cp "$REPO/app/Info.plist" "$APP/Contents/Info.plist"
clang -O2 \
    -DPYTHON_PATH="\"$VENV/bin/python\"" \
    -DSCRIPT_PATH="\"$REPO/dictate.py\"" \
    -DLOG_PATH="\"$LOG\"" \
    -o "$APP/Contents/MacOS/Dictate" "$REPO/app/launcher.c"

# Ad-hoc sign so the bundle has a stable identity for TCC.
codesign --force --deep -s - "$APP" >/dev/null 2>&1
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2>/dev/null || true

# --- waveform overlay ------------------------------------------------------
#
# Built OUTSIDE the app bundle on purpose: adding a file inside Dictate.app
# breaks its code signature and revokes the Microphone/Automation grants.
# The overlay only draws a window, so it needs no permissions itself.

if command -v swiftc >/dev/null; then
    say "Building waveform overlay"
    swiftc -O -o "$REPO/DictateOverlay" "$REPO/app/overlay.swift"
else
    say "swiftc not found — skipping overlay (dictation still works)"
fi

# --- login agent -----------------------------------------------------------

pkill -f "dictate.py" 2>/dev/null || true

if [[ $WANT_LOGIN -eq 1 ]]; then
    say "Installing login agent"
    mkdir -p "$(dirname "$PLIST")"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.user.dictate</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/open</string>
    <string>$APP</string>
  </array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)/com.user.dictate" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    say "Started. It will now launch automatically at login."
else
    say "Skipped login agent. Start it with: ./dictate.sh"
fi

cat <<'EOF'

Done.

First use — tap Control+Option+D in any text field and say a sentence, then
tap again to stop. macOS will ask twice, once each:

  1. "Dictate would like to access the microphone"  -> Allow
  2. "Dictate wants to control System Events"       -> Allow

That's the entire setup; nothing needs to be added by hand in System Settings.
Watch what it's doing with:  tail -f /tmp/dictate.log
EOF
