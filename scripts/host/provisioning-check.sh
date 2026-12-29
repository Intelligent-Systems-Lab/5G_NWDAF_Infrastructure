#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/lib.sh"

testbed=${1:?usage: provisioning-check.sh testbed config-dir}
config_dir=${2:?usage: provisioning-check.sh testbed config-dir}
select_testbed_machines "$testbed"

snapshot_dir=$(mktemp -d -t 5g-nwdaf-provisioning.XXXXXX)
cleanup() { rm -rf -- "$snapshot_dir"; }
trap cleanup EXIT

pids=()
for machine in "${MACHINES[@]}"; do
  vssh "$machine" "sudo cat /etc/5g-nwdaf-infrastructure/provisioning-manifest.yaml" \
    >"$snapshot_dir/$machine.yaml" &
  pids+=("$!")
done
failed=false
for pid in "${pids[@]}"; do
  if ! wait "$pid"; then
    failed=true
  fi
done
if $failed; then
  echo "Guest provisioning manifest collection failed" >&2
  exit 1
fi

PYTHONPATH="$HOST_ROOT/scripts/host" python3 - \
  "$testbed" "$config_dir" "$HOST_ROOT/components.lock.yaml" "$snapshot_dir" <<'PY'
import sys
from pathlib import Path

from configlib import guest_component_paths, load_runtime_manifest, load_yaml, resolve_path


testbed_path, config_path, lock_path, snapshot_path = sys.argv[1:]
definition = load_yaml(resolve_path(testbed_path))
runtime = load_runtime_manifest(resolve_path(config_path))["runtime"]
locked = {
    item["path"]: item["commit"]
    for item in load_yaml(Path(lock_path))["components"]
}
machines = list(definition["machines"])
services = runtime["guestServices"]
for machine in machines:
    paths = {
        path
        for service in services
        if service["machine"] == machine
        for path in guest_component_paths(service)
    }
    if not paths:
        raise SystemExit("component revision inventory is empty for " + machine)
    expected = {path: locked[path] for path in paths}
    actual = load_yaml(Path(snapshot_path) / (machine + ".yaml"))
    if actual.get("machine") != machine:
        raise SystemExit("provisioning manifest machine mismatch for " + machine)
    # A machine provisioned for another deployment too has more components than selected.
    provisioned = {item["path"]: item["revision"] for item in actual.get("components", [])}
    if {path: provisioned.get(path) for path in expected} != expected:
        raise SystemExit("provisioned component revisions differ for " + machine)
    print("PROVISIONING machine={} components={} state=matched".format(machine, len(expected)))
PY
