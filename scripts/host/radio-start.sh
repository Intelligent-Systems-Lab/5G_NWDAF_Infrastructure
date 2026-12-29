#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/lib.sh"

# The tracking areas attach one after another: the SMF hands out addresses in that order, and
# the replayed traffic of each area belongs to the addresses its UEs are expected to get.
testbed=${1:?usage: radio-start.sh testbed config-dir [timeout-seconds]}
config_dir=${2:?usage: radio-start.sh testbed config-dir [timeout-seconds]}
timeout_seconds=${3:-60}
select_testbed_machines "$testbed"
config_dir=$(effective_config_dir "$testbed" "$config_dir")
areas=$(PYTHONPATH="$HOST_ROOT/scripts/host" python3 - "$testbed" <<'PY'
import sys
from configlib import expected_ue_addresses, load_yaml, resolve_path
testbed = load_yaml(resolve_path(sys.argv[1]))
machines = {
    unit: machine for machine in testbed["machines"] for unit in testbed["placement"][machine]
}
for name, addresses in expected_ue_addresses(testbed).items():
    area = testbed["areas"][name]
    print(name, machines[area["gnb"]], area["gnb"], " ".join(area["ues"]),
          " ".join(addresses), sep="|")
PY
)
for machine in $(cut -d'|' -f2 <<<"$areas" | sort -u); do
  guest_upload "$HOST_ROOT/scripts/guest/radio-start.sh" /tmp/5g-nwdaf-radio-start.sh "$machine"
done
while IFS='|' read -r area machine gnb ues expected; do
  echo "RADIO area=$area gnb=$machine/$gnb ues=$ues"
  result=$(vssh "$machine" "sudo bash /tmp/5g-nwdaf-radio-start.sh '$timeout_seconds' $gnb $ues" | tr -d '\r')
  addresses=$(awk -F'|' '$1 == "UE" {print $3}' <<<"$result" | sort)
  if [ "$addresses" != "$(tr ' ' '\n' <<<"$expected" | sort)" ]; then
    echo "area $area received unexpected UE addresses: $(paste -sd' ' <<<"$addresses"); expected $expected" >&2
    exit 1
  fi
  echo "RADIO area=$area addresses=$(paste -sd, <<<"$addresses") state=ready"
done <<<"$areas"
