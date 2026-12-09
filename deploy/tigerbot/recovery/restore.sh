#!/usr/bin/env bash
# Rebuild one replacement worker from the accompanying release kit.
set -euo pipefail
umask 022
fail() { echo "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || fail 'Run on the replacement worker as root.'
mode=${1:-}
case "$mode" in prepare|activate|status) ;; *) fail 'Usage: restore.sh prepare|activate|status' ;; esac
kit=$(cd -- "$(dirname -- "$0")" && pwd -P)
rev=$(cat "$kit/REVISION")
[[ $rev =~ ^[0-9a-f]{40}$ ]] || fail 'Invalid kit revision.'
repo=/opt/tigerbot
conf=/etc/tigerbot
state=/var/lib/tigerbot
stamp=$conf/recovery-source
timers=(tigerbot-tick.timer tigerbot-publish.timer)
units=(tigerbot-web.service tigerbot-tick.service tigerbot-publish.service "${timers[@]}")
exec 9>/run/lock/tigerbot-recovery.lock
flock -n 9 || fail 'Another worker recovery is in progress.'
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]] || fail 'This kit targets Ubuntu 24.04 x86_64.'
if [[ $mode == status ]]; then
 runuser -u tigerbot -- git -C "$repo" rev-parse HEAD
 systemctl is-active tigerbot-web.service "${timers[@]}"
 systemctl list-timers --all "${timers[@]}"
 exit 0
fi
if [[ $mode == prepare ]]; then
 for unit in "${units[@]}"; do
  if systemctl is-active --quiet "$unit"; then fail "Existing active unit: $unit"; fi
 done
 if [[ -e $repo || -L $repo ]]; then
  [[ -f $stamp && $(cat "$stamp") == "$rev" && ! -L $repo ]] || fail 'Existing unmanaged worker checkout.'
 fi
 (cd "$kit" && sha256sum --check --quiet SHA256SUMS)
 [[ $(git --version 2>/dev/null || true) ]] || { apt-get update; apt-get install -y git; }
 missing=()
 for pkg in python3.12-venv ca-certificates tzdata; do
  if [[ $(dpkg-query -W -f='${db:Status-Abbrev}' "$pkg" 2>/dev/null || true) != ii* ]]; then missing+=("$pkg"); fi
 done
 if (( ${#missing[@]} )); then apt-get update; DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"; fi
 [[ $(git --git-dir="$kit/source.git" rev-parse refs/heads/main) == "$rev" ]] || fail 'Wrong source commit.'
 if ! id tigerbot >/dev/null 2>&1; then useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin tigerbot; fi
 install -d -m 0755 "$conf"
 if [[ ! -e $repo ]]; then
  stage=$(mktemp -d /opt/.tigerbot-restore.XXXXXXXX)
  trap 'rm -rf -- "$stage"' EXIT
  git clone --quiet --no-local --no-checkout --depth=1 "file://$kit/source.git" "$stage/repo"
  git -C "$stage/repo" checkout --quiet --detach "$rev"
  git -C "$stage/repo" remote set-url origin https://github.com/geniusdapeng-collab/TigerBot.git
  chown -R tigerbot:tigerbot "$stage/repo"
  printf '%s\n' "$rev" > "$stamp"
  mv -T "$stage/repo" "$repo"
 fi
 [[ $(runuser -u tigerbot -- git -C "$repo" rev-parse HEAD) == "$rev" ]] || fail 'Unexpected checkout revision.'
 runuser -u tigerbot -- git -C "$repo" diff --quiet HEAD -- || fail 'Worker checkout has tracked changes.'
 install -d -m 0755 /opt/tigerbot-runtime
 install -m 0755 "$kit/runtime/node" /opt/tigerbot-runtime/node
 runuser -u tigerbot -- python3.12 -m venv "$repo/.venv"
 # The kit can be unpacked inside a private root directory. Stage the
 # verified wheels where the unprivileged installer can traverse the path.
 wheels=$(mktemp -d "$repo/.wheels.XXXXXXXX")
 cp "$kit"/wheels/*.whl "$wheels/"
 chmod 0755 "$wheels"; chmod 0644 "$wheels"/*.whl
 if runuser -u tigerbot -- "$repo/.venv/bin/python" -m pip install --no-index --find-links "$wheels" -r "$repo/requirements.txt"; then
  rm -rf -- "$wheels"
 else
  rm -rf -- "$wheels"; fail 'Offline Python installation failed.'
 fi
 runuser -u tigerbot -- "$repo/.venv/bin/python" -m pip check
 install -d -m 0700 -o tigerbot -g tigerbot "$state"
 for name in worker web; do
  if [[ ! -e $conf/$name.env ]]; then install -m 0600 "$repo/deploy/tigerbot/$name.env.example" "$conf/$name.env"; fi
 done
 if [[ ! -e $conf/web-password ]]; then
  (umask 077; set -o noclobber; python3.12 -c 'import secrets; print(secrets.token_urlsafe(36))' > "$conf/web-password")
 fi
 for unit in "${units[@]}"; do install -m 0644 "$repo/deploy/tigerbot/$unit" "/etc/systemd/system/$unit"; done
 for service in tigerbot-web.service tigerbot-tick.service tigerbot-publish.service; do
  dropin="/etc/systemd/system/$service.d"
  install -d -m 0755 "$dropin"
  printf '[Service]\nEnvironment="PATH=/opt/tigerbot-runtime:/opt/tigerbot/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n' > "$dropin/50-tigerbot-runtime.conf"
 done
 systemd-analyze verify "${units[@]}"
 systemctl daemon-reload
 echo "Prepared TigerBot $rev. Supply the private inputs before activating the replacement."
 exit 0
fi
[[ -f $stamp && $(cat "$stamp") == "$rev" ]] || fail 'First prepare this replacement from the same kit.'
[[ $(runuser -u tigerbot -- git -C "$repo" rev-parse HEAD) == "$rev" ]] || fail 'Worker revision changed.'
for name in deepseek-key tiger-pnl-research-key web-password; do
 path="$conf/$name"
 [[ -s $path && -f $path && ! -L $path && $(stat -c '%u:%a' "$path") == 0:600 ]] || fail "Missing root-owned mode 0600 credential: $name"
done
[[ -f $conf/model-budget.json && ! -L $conf/model-budget.json && $(stat -c '%u' "$conf/model-budget.json") == 0 ]] || fail 'Missing owner-approved budget.'
runuser -u tigerbot -- "$repo/.venv/bin/python" - "$conf/model-budget.json" <<'PY'
import json, sys
from datetime import date, datetime
from zoneinfo import ZoneInfo
with open(sys.argv[1], encoding="utf-8") as f:
    p = json.load(f)
if type(p.get("daily_cny")) is not int or p["daily_cny"] < 1 or date.fromisoformat(p["valid_through"]) < datetime.now(ZoneInfo("Asia/Shanghai")).date():
    raise SystemExit("Budget is expired or invalid.")
PY
systemctl enable --now tigerbot-web.service
systemctl is-active --quiet tigerbot-web.service || fail 'Private workbench failed.'
systemctl enable --now "${timers[@]}"
systemctl is-active "${timers[@]}"
systemctl list-timers --all "${timers[@]}"
