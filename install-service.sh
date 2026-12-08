#!/usr/bin/env bash
# Installs the dashboard as a service that starts on boot and restarts if it crashes.
#
#   Install:    bash install-service.sh
#   Uninstall:  bash install-service.sh --uninstall
#
# Run it as your normal user from anywhere; it finds its own folder and asks for
# your password when it needs sudo. It checks everything before changing anything.
set -euo pipefail

SERVICE=dashboard
UNIT=/etc/systemd/system/$SERVICE.service
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_AS="${SUDO_USER:-$(id -un)}"   # the real user, even if started with sudo
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mSTOPPED:\033[0m %s\nNothing was changed.\n' "$*" >&2; exit 1; }

if [ "${1:-}" = "--uninstall" ]; then
  say "Removing the $SERVICE service"
  $SUDO systemctl disable --now "$SERVICE" 2>/dev/null || true
  $SUDO rm -f "$UNIT"
  $SUDO systemctl daemon-reload
  echo "Removed. Your dashboard files in $DIR are untouched."
  exit 0
fi

# ---------- checks: nothing is changed until all of these pass ----------
say "Checking"
[ -f "$DIR/server.py" ]   || fail "server.py isn't in $DIR. Put this script in the dashboard folder, next to server.py."
[ -f "$DIR/index.html" ]  || fail "index.html isn't in $DIR."
[ -f "$DIR/config.json" ] || fail "config.json isn't in $DIR."
id "$RUN_AS" >/dev/null 2>&1 || fail "user '$RUN_AS' doesn't exist."
PY="$(command -v python3 || true)"
[ -n "$PY" ] || fail "python3 isn't installed. Install it with: sudo apt install python3"
command -v systemctl >/dev/null || fail "systemctl not found. This needs a systemd system such as Raspberry Pi OS."
case "$DIR" in *[[:space:]]*) fail "the folder path has a space in it ($DIR). Move the dashboard to a folder without spaces, e.g. ~/pi-dashboard.";; esac
if grep -q $'\r' "$DIR/server.py" "$DIR/config.json" 2>/dev/null; then
  fail "the files have Windows line endings. Fix them with: sed -i 's/\r\$//' \"$DIR\"/*.py \"$DIR\"/*.json \"$DIR\"/*.html"
fi
PORT="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("port", 8080))' "$DIR/config.json" 2>/dev/null)" \
  || fail "config.json isn't valid JSON. Check it for a missing comma or quote."
[ "$RUN_AS" = "root" ] && echo "Note: the dashboard will run as root. It works, but running as your normal user is safer."
echo "Folder:  $DIR"
echo "User:    $RUN_AS"
echo "Python:  $PY"
echo "Port:    $PORT"

# a copy started by hand would block the port
if command -v ss >/dev/null && ss -ltn "sport = :$PORT" | grep -q LISTEN; then
  if ! systemctl is-active --quiet "$SERVICE"; then
    fail "something is already using port $PORT, probably a copy of the dashboard you started by hand. Stop it (Ctrl+C in its terminal, or: pkill -f server.py) and run this again."
  fi
fi

# ---------- install ----------
say "Installing $UNIT"
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
cat > "$TMP" <<EOF
[Unit]
Description=Pi home dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_AS
WorkingDirectory=$DIR
ExecStart=$PY $DIR/server.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
$SUDO systemctl unmask "$SERVICE" >/dev/null 2>&1 || true   # clears an earlier empty/masked install
$SUDO install -m 0644 "$TMP" "$UNIT"
$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE" >/dev/null 2>&1
STARTED="$(date '+%Y-%m-%d %H:%M:%S')"
$SUDO systemctl restart "$SERVICE"

say "Starting"
sleep 3
if systemctl is-active --quiet "$SERVICE"; then
  IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  printf '\033[32mRunning.\033[0m It will now start automatically on boot.\n'
  echo "Open:    http://localhost:$PORT  (or http://${IP:-<pi-ip>}:$PORT from another device)"
  echo
  echo "Useful commands:"
  echo "  sudo systemctl restart $SERVICE     after you change server.py or config.json"
  echo "  systemctl status $SERVICE           is it running?"
  echo "  journalctl -u $SERVICE -f           live log"
else
  printf '\033[31mThe service did not start.\033[0m Log from this attempt:\n\n'
  journalctl -u "$SERVICE" --since "$STARTED" --no-pager || true
  exit 1
fi
