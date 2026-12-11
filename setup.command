#!/bin/bash
# Luxury Deal Finder - one-time setup. Double-click this file in Finder.
# It installs everything, asks for your keys, runs the first search,
# and schedules the daily run at 7:23 am.

cd "$(dirname "$0")" || exit 1
HERE="$(pwd)"
clear
echo "=============================================="
echo "  Luxury Deal Finder - setup"
echo "=============================================="
echo

finish() { echo; read -r -n 1 -s -p "Press any key to close this window."; echo; exit "${1:-0}"; }

# 1. Python 3.10 or newer
PY=""
for c in python3.15 python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10 or newer is needed. Opening python.org now."
  echo "Install it, then double-click setup.command again."
  open "https://www.python.org/downloads/macos/"
  finish 1
fi
echo "[1/4] Using $("$PY" --version)"

# 2. Install the program's parts
echo "[2/4] Installing (a few minutes the first time)..."
rm -rf .venv
"$PY" -m venv .venv || finish 1
# shellcheck disable=SC1091
. .venv/bin/activate
pip install -q -r requirements.txt || { echo "Install failed - see the messages above."; finish 1; }
python -m playwright install chromium >/dev/null 2>&1 || echo "    (headless browser not installed; JavaScript-only sites will be skipped)"

# 3. Keys
echo
echo "[3/4] Keys"
echo "Gemini key: aistudio.google.com > Get API key (free, no card)."
echo "eBay keys: developer.ebay.com > Application Keys (press Enter to skip for now)."
echo
saved() { grep -s "^$1=" .env | head -1 | cut -d= -f2-; }
ask() {
  local cur v
  cur="$(saved "$1")"
  read -r -p "$2${cur:+ [Enter keeps saved key]}: " v
  echo "${v:-$cur}"
}
GEMINI="$(ask GEMINI_API_KEY "Paste Gemini key")"
if [ -z "$GEMINI" ]; then echo "A Gemini key is required. Run setup.command again when you have one."; finish 1; fi
EBAY_ID="$(ask EBAY_CLIENT_ID "eBay App ID")"
EBAY_SECRET="$(ask EBAY_CLIENT_SECRET "eBay Cert ID")"
cat > .env <<ENVEOF
GEMINI_API_KEY=$GEMINI
EBAY_CLIENT_ID=$EBAY_ID
EBAY_CLIENT_SECRET=$EBAY_SECRET
ENVEOF
chmod 600 .env
mkdir -p data
chmod +x run.sh

# 4. Daily schedule
PLIST="$HOME/Library/LaunchAgents/com.dealfinder.daily.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.dealfinder.daily</string>
  <key>ProgramArguments</key><array><string>$HERE/run.sh</string></array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>7</integer><key>Minute</key><integer>23</integer></dict>
</dict></plist>
PLISTEOF
launchctl unload "$PLIST" 2>/dev/null
launchctl load "$PLIST"
echo
echo "[4/4] Daily run scheduled for 7:23 am."

# First search, in this window so you can watch it
echo
echo "Running the first search now. This takes 1.5-2 hours; leave this window open."
echo "----------------------------------------------"
set -a; . ./.env; set +a
.venv/bin/python -m dealfinder.main --no-email
open docs/index.html 2>/dev/null
echo
echo "Done. The report is docs/index.html in this folder (it just opened)."
finish 0
