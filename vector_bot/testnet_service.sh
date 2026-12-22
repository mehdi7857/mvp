#!/usr/bin/env bash
# Keep the TESTNET bot running on an Ubuntu server, also after a crash or a reboot.
#   sudo bash testnet_service.sh install 0xACCOUNT_ADDRESS   install or update, then start
#   sudo bash testnet_service.sh status | log | stop | start | remove
# The API wallet key is typed hidden and stored encrypted for this machine, readable by root only.
set -euo pipefail
name=vector-testnet
app="/opt/$name"
secrets="/etc/$name"
unit="/etc/systemd/system/$name.service"
credential=HL_TESTNET_PRIVATE_KEY
source_dir="$(cd "$(dirname "$0")" && pwd)"
cd /
stop_with() { echo "STOP: $*"; exit 2; }
main_pid() { systemctl show -p MainPID --value "$name"; }

wait_running() {  # a new, stable process that logged its start
  local since="$1" old="${2:-0}" pid
  for _ in $(seq 60); do
    sleep 1
    pid="$(main_pid)"
    if [ "$pid" != 0 ] && [ "$pid" != "$old" ] && journalctl -u "$name" --since "$since" -o cat 2>/dev/null | grep -q "RUNNING"; then
      sleep 5
      [ "$(main_pid)" = "$pid" ] && return 0
    fi
  done
  return 1
}

install_service() {
  local address="${1:-}" user python="" p key load
  [[ "$address" =~ ^0x[0-9a-fA-F]{40}$ ]] || stop_with "usage: sudo bash testnet_service.sh install 0xACCOUNT_ADDRESS"
  user="${SUDO_USER:-}"
  [ -n "$user" ] && [ "$user" != root ] || stop_with "run this with sudo from your normal user"
  for p in python3.12 python3.11 python3.13 python3.10 python3; do
    if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then python="$p"; break; fi
  done
  [ -n "$python" ] || stop_with "Python 3.9 or newer is needed"

  echo "[1/5] Copying the code to $app (saved trades and logs are kept)"
  systemctl stop "$name" 2>/dev/null || true
  mkdir -p "$app"
  if [ "$source_dir" != "$app" ]; then
    tar -C "$source_dir" --exclude=./.venv --exclude=./logs --exclude='./.env*' --exclude=__pycache__ -cf - . | tar -C "$app" --no-same-owner -xf -
  fi
  mkdir -p "$app/logs"
  local home; home="$(getent passwd "$user" | cut -d: -f6)"
  install -d -o "$user" -g "$(id -gn "$user")" "$home/.vector_bot"

  echo "[2/5] Installing packages"
  if ! "$app/.venv/bin/python" -m pip --version >/dev/null 2>&1; then
    "$python" -m venv --clear "$app/.venv" || stop_with "run this once, then try again: sudo apt install -y python3-venv"
  fi
  "$app/.venv/bin/python" -m pip install -q --disable-pip-version-check python-dotenv==1.0.1 requests==2.32.3 hyperliquid-python-sdk==0.24.1
  chown -R "$user" "$app/logs"

  mkdir -p "$secrets"; chmod 700 "$secrets"
  if [ -s "$secrets/key.cred" ] || [ -s "$secrets/key" ]; then
    echo "[3/5] Using the key that is already stored (to change it: remove, then install)"
  else
    echo "[3/5] Paste the API wallet PRIVATE KEY and press Enter. Nothing will be shown."
    IFS= read -rs key; echo
    key="${key//[[:space:]]/}"
    [[ ! "$key" =~ ^(0x)?[0-9a-fA-F]{40}$ ]] || stop_with "that is an address, not a private key"
    [[ "$key" =~ ^(0x)?[0-9a-fA-F]{64}$ ]] || stop_with "a private key has 64 characters after 0x"
    if printf '%s' "$key" | systemd-creds encrypt --name="$credential" - "$secrets/key.cred" 2>/dev/null; then
      echo "Key stored encrypted for this machine."
    else
      rm -f "$secrets/key.cred"
      (umask 077; printf '%s' "$key" > "$secrets/key")
      echo "This systemd cannot encrypt it; the key is stored in a file only root can read."
    fi
    key=""
  fi
  chmod 600 "$secrets"/key*
  if [ -s "$secrets/key.cred" ]; then load="LoadCredentialEncrypted=$credential:$secrets/key.cred"
  else load="LoadCredential=$credential:$secrets/key"; fi

  echo "[4/5] Creating the service"
  cat > "$unit" <<UNIT
[Unit]
Description=Vector bot, Hyperliquid TESTNET only
Wants=network-online.target
After=network-online.target time-sync.target
StartLimitIntervalSec=0

[Service]
User=$user
WorkingDirectory=$app
Environment=HOME=$home PYTHONUNBUFFERED=1 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1
Environment=HL_TESTNET_ADDRESS=$address VECTOR_TESTNET_DAILY_LOSS_LIMIT=0.01
$load
ExecStart=$app/.venv/bin/python -m run_testnet run
Restart=always
RestartSec=15
WatchdogSec=300
NotifyAccess=main
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
ReadWritePaths=$app/logs $home/.vector_bot

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable -q "$name"

  echo "[5/5] Starting, then killing it once to prove that it comes back"
  local since pid
  since="$(date '+%Y-%m-%d %H:%M:%S')"
  systemctl restart "$name"
  if ! wait_running "$since"; then journalctl -u "$name" --since "$since" -o cat | tail -15; stop_with "the bot did not start; see the lines above"; fi
  pid="$(main_pid)"
  sleep 1; since="$(date '+%Y-%m-%d %H:%M:%S')"
  systemctl kill -s SIGKILL "$name"
  if ! wait_running "$since" "$pid"; then journalctl -u "$name" --since "$since" -o cat | tail -15; stop_with "the bot did not come back after a crash"; fi
  echo
  echo "CRASH RESTART: OK"
  [ "$(systemctl is-enabled "$name")" = enabled ] && echo "START AFTER REBOOT: enabled"
  status
}

status() {
  echo "bot: $(systemctl is-active "$name" || true) | after reboot: $(systemctl is-enabled "$name" 2>/dev/null || true) | running since: $(systemctl show -p ActiveEnterTimestamp --value "$name") | restarts: $(systemctl show -p NRestarts --value "$name")"
  journalctl -u "$name" -n 8 -o short-iso --no-pager 2>/dev/null || true
}

[ "$(id -u)" = 0 ] || stop_with "run this with sudo"
case "${1:-}" in
  install) install_service "${2:-}" ;;
  status) status ;;
  log) journalctl -u "$name" -n "${2:-200}" -o short-iso --no-pager ;;
  start) systemctl enable -q --now "$name"; status ;;
  stop) systemctl disable -q --now "$name"; echo "Stopped, also after a reboot. An open trade keeps its stop on the exchange, but nobody manages it." ;;
  remove)
    systemctl disable -q --now "$name" 2>/dev/null || true
    rm -f "$unit" "$secrets/key" "$secrets/key.cred"; systemctl daemon-reload
    echo "Service and stored key removed. Saved trades and logs stay in $app/logs" ;;
  *) stop_with "use install, status, log, stop, start or remove" ;;
esac
