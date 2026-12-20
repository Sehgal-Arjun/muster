#!/usr/bin/env bash
#
# Install Muster so it never needs a terminal again.
#
#   1. Muster.app -> /Applications
#   2. `muster serve` -> a LaunchAgent that starts at login and restarts on crash
#   3. Muster.app -> a login item, so the panel is always there on the hotkey
#
# The index is deliberately NOT inside the .app. Bundling Python would mean
# shipping a second copy of torch and the embedding model, and would put a
# multi-hour backfill behind a double-click. The panel talks to the server over
# loopback and says so plainly when it is not running.
#
# Undo everything with packaging/uninstall.sh.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_SRC="$REPO/ui/src-tauri/target/release/bundle/macos/Muster.app"
APP_DST="/Applications/Muster.app"
LABEL="dev.muster.desktop.serve"
AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"
MUSTER_BIN="$REPO/.venv/bin/muster"

say() { printf "  %s\n" "$*"; }

[ -x "$MUSTER_BIN" ] || { echo "No muster at $MUSTER_BIN — run 'make install' first." >&2; exit 1; }
[ -d "$APP_SRC" ] || { echo "No app at $APP_SRC — run 'cd ui && npm run tauri build' first." >&2; exit 1; }

echo "Installing Muster"

# First, because it is the step that can refuse: the new code may expect a newer
# schema, and until this succeeds nothing has been replaced.
"$MUSTER_BIN" init >/dev/null
say "database   up to date"

# --- 1. the app ------------------------------------------------------------
# Quit a running copy first: replacing a bundle under a live process leaves it
# in a state where the panel is up but its resources are gone.
#
# Copied beside the old one first, so a full disk leaves the old one in place.
rm -rf "$APP_DST.new"
cp -R "$APP_SRC" "$APP_DST.new"
osascript -e 'quit app "Muster"' >/dev/null 2>&1 || true
pkill -f "Muster.app/Contents/MacOS/muster-ui" 2>/dev/null || true
sleep 1
rm -rf "$APP_DST"
mv "$APP_DST.new" "$APP_DST"
say "app        $APP_DST"

# --- 2. the server ---------------------------------------------------------
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.muster"
sed -e "s|__MUSTER_BIN__|$MUSTER_BIN|g" \
    -e "s|__HOME__|$HOME|g" \
    -e "s|__REPO__|$REPO|g" \
    "$REPO/packaging/muster.serve.plist" > "$AGENT"

# bootout before bootstrap: launchctl refuses to load a label already present,
# and this script has to be safe to re-run after every rebuild.
#
# bootout returns before the job's process has actually exited, and bootstrapping
# while the old one is still alive fails with a bare "Input/output error" — which
# under `set -e` aborts the install half-done, with the app copied but no login
# item. So wait for it to go, then retry rather than trusting one attempt.
launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
for _ in $(seq 1 10); do
    pgrep -f "$MUSTER_BIN serve" >/dev/null 2>&1 || break
    sleep 1
done
for attempt in 1 2 3; do
    if launchctl bootstrap "gui/$UID" "$AGENT" 2>/dev/null; then
        break
    fi
    [ "$attempt" = 3 ] && { echo "Could not start the server: launchctl bootstrap $LABEL failed." >&2; exit 1; }
    pkill -f "$MUSTER_BIN serve" 2>/dev/null || true
    sleep 2
done
say "server     launchd $LABEL (log: ~/.muster/serve.log)"

# --- the background sync ---------------------------------------------------
# Rewritten every time, so a change to its interval or its arguments actually
# reaches launchd. This also ends a run that is stuck.
"$MUSTER_BIN" schedule install >/dev/null
say "sync       launchd dev.muster.desktop.sync (log: ~/.muster/logs/sync.log)"

# --- 3. launch at login ----------------------------------------------------
osascript -e 'tell application "System Events" to delete every login item whose name is "Muster"' >/dev/null 2>&1 || true
osascript -e "tell application \"System Events\" to make login item at end with properties {path:\"$APP_DST\", hidden:true}" >/dev/null 2>&1 \
    && say "login item Muster (hidden)" \
    || say "login item NOT added — macOS refused. Add Muster under System Settings > General > Login Items."

# --- wait for the server, so the first hotkey press is not a broken panel ---
printf "  waiting for the index"
up=
for _ in $(seq 1 30); do
    if curl -sf -o /dev/null --max-time 1 http://127.0.0.1:8765/status; then
        printf " up\n"; up=1; break
    fi
    printf "."; sleep 1
done

open -a "$APP_DST"
[ -n "$up" ] || { printf "\n" >&2; echo "The app is installed, but the server is not answering. See ~/.muster/serve.log" >&2; exit 1; }

cat <<EOF

Done. Press ⌘⇧Space.

  The panel has no Dock icon and no window until you summon it — that is
  correct, not a failure to launch.

  server log   ~/.muster/serve.log
  uninstall    $REPO/packaging/uninstall.sh
EOF
