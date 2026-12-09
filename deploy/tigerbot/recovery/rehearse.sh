#!/usr/bin/env bash
# Execute only on the disposable Linux CI runner.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ! -e /opt/tigerbot && ! -e /etc/tigerbot ]]
archive=${1:?supply worker archive}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
tar -xzf "$archive" -C "$work"
kit="$work/tigerbot-recovery"
sudo bash "$kit/restore.sh" prepare
sudo bash "$kit/restore.sh" prepare
[[ $(sudo -u tigerbot git -C /opt/tigerbot rev-parse HEAD) == "$(cat "$kit/REVISION")" ]]
if sudo bash "$kit/restore.sh" activate; then echo 'Activation unexpectedly accepted missing inputs' >&2; exit 1; fi
for unit in tigerbot-tick.timer tigerbot-publish.timer; do
 if systemctl is-active --quiet "$unit" || systemctl is-enabled --quiet "$unit"; then exit 1; fi
done
sudo systemctl start tigerbot-web.service
for attempt in 1 2 3 4 5 6 7 8 9 10; do
 status=$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:8765/ || true)
 [[ $status == 401 ]] && break
 sleep 1
done
[[ $status == 401 ]]
sudo systemctl stop tigerbot-web.service
cd /opt/tigerbot
sudo -u tigerbot env TIGERBOT_STATE_DIR=/var/lib/tigerbot TIGERBOT_NODE=/opt/tigerbot-runtime/node \
 TIGERBOT_PYTHON=/opt/tigerbot/.venv/bin/python LLM_API_KEY=ci-placeholder \
 /opt/tigerbot/.venv/bin/python -m tigerbot doctor > "$work/doctor.json"
python3 - "$work/doctor.json" <<'PY'
import json, sys
with open(sys.argv[1]) as stream:
    report = json.load(stream)
assert report["ready"] and report["native_ready"] and report["business_deadline_seconds"] == 5400
assert report["execution_mode"] == "paper" and not report["model_key_verified"]
print("Restored worker doctor passed. Private web authentication and inactive paid timers verified.")
PY

# Exercise a real systemd handover on this disposable runner. Delay the
# two test timers and prohibit network access for their jobs.
for kind in tick publish; do
 sudo install -d "/run/systemd/system/tigerbot-$kind.timer.d" "/run/systemd/system/tigerbot-$kind.service.d"
 printf '[Timer]\nOnBootSec=\nOnCalendar=\nOnActiveSec=1d\n' | sudo tee "/run/systemd/system/tigerbot-$kind.timer.d/rehearsal.conf" >/dev/null
 printf '[Service]\nIPAddressDeny=any\n' | sudo tee "/run/systemd/system/tigerbot-$kind.service.d/rehearsal.conf" >/dev/null
done
for name in deepseek-key tiger-pnl-research-key; do
 sudo install -m 0600 /dev/null "/etc/tigerbot/$name"
 printf 'disposable-ci-fixture\n' | sudo tee "/etc/tigerbot/$name" >/dev/null
done
printf '{"daily_cny":1,"valid_through":"%s"}\n' "$(date -u -d tomorrow +%F)" | sudo tee /etc/tigerbot/model-budget.json >/dev/null
sudo chmod 0644 /etc/tigerbot/model-budget.json
sudo systemctl daemon-reload
sudo bash "$kit/restore.sh" activate
sudo bash "$kit/restore.sh" status
for unit in tigerbot-web.service tigerbot-tick.timer tigerbot-publish.timer; do
 systemctl is-enabled --quiet "$unit" && systemctl is-active --quiet "$unit"
done
sudo systemctl disable --now tigerbot-tick.timer tigerbot-publish.timer tigerbot-web.service
