#!/usr/bin/env bash
set -euo pipefail

# Start one tracking area's gNB, then its UEs, and report the address each UE received.
timeout_seconds=${1:?usage: radio-start.sh timeout-seconds gnb-unit ue-unit...}
gnb=${2:?usage: radio-start.sh timeout-seconds gnb-unit ue-unit...}
shift 2
test "$(id -u)" -eq 0 || { echo "radio start requires root" >&2; exit 1; }
test "$#" -gt 0 || { echo "at least one UE unit is required" >&2; exit 2; }
deadline=$((SECONDS + timeout_seconds))

journal() {
  local service="5g-nwdaf@$1.service" invocation
  invocation=$(systemctl show "$service" --property=InvocationID --value)
  journalctl -u "$service" "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat
}

wait_for() {
  local unit=$1 pattern=$2
  until journal "$unit" | grep -q "$pattern"; do
    if [ "$SECONDS" -ge "$deadline" ] || ! systemctl is-active --quiet "5g-nwdaf@$unit.service"; then
      echo "$unit did not report: $pattern" >&2
      journal "$unit" | tail -n 30 >&2
      return 1
    fi
    sleep 0.5
  done
}

systemctl start "5g-nwdaf@$gnb.service"
wait_for "$gnb" 'NG Setup procedure is successful'
for ue in "$@"; do
  systemctl start "5g-nwdaf@$ue.service"
done
for ue in "$@"; do
  wait_for "$ue" 'TUN interface\[.*\] is up'
  journal "$ue" | sed -n "s/.*TUN interface\[[^,]*, \([0-9.]*\)\] is up.*/UE|$ue|\1/p" | tail -n 1
done
