#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/lib.sh"

testbed=${1:?usage: services-start.sh testbed [config-dir]}
explicit_config=${2:-}
select_testbed_machines "$testbed"
config_dir=$(effective_config_dir "$testbed" "$explicit_config")
hash=$(config_hash "$config_dir")
echo "EFFECTIVE testbed=$testbed config=$config_dir hash=$hash"
assert_selected_provider_running

rollback() {
  local status=$?
  trap - EXIT
  echo "service startup failed; stopping the experiment stack" >&2
  "$HOST_ROOT/scripts/host/services-stop.sh" "$testbed" "$explicit_config" || true
  exit "$status"
}
trap rollback EXIT
"$HOST_ROOT/scripts/host/guest-tools-sync.sh" "${MACHINES[@]}"
"$HOST_ROOT/scripts/host/provisioning-check.sh" "$testbed" "$config_dir"
stage_config_all "$config_dir" "$hash"
assert_guest_runtime_identity "$config_dir"

# Persistent Netplan aliases should already match the active config.  Reconcile
# only migration or runtime drift before any NF binds its topology address.
verify_network() {
  local machine=$1
  echo "NETWORK VERIFY $machine"
  if ! vssh "$machine" "sudo /usr/local/libexec/5g-nwdaf-infrastructure/network-setup --verify"; then
    echo "NETWORK RECONCILE $machine"
    vssh "$machine" "sudo systemctl restart 5g-nwdaf-network.service"
  fi
}
network_pids=()
for machine in "${MACHINES[@]}"; do
  verify_network "$machine" &
  network_pids+=("$!")
done
network_failed=false
for pid in "${network_pids[@]}"; do
  if ! wait "$pid"; then
    network_failed=true
  fi
done
if $network_failed; then
  echo "Guest network verification failed" >&2
  exit 1
fi

"$HOST_ROOT/scripts/host/clock-check.sh" "$testbed"

service_records=$(config_guest_service_records "$config_dir")
[ -n "$service_records" ] || { echo "selected Guest service inventory is empty" >&2; exit 1; }
core_machine=$(config_guest_service_machine "$config_dir" mongodb)
start_machine_units() {
  local selected_machine=$1 selected_kind=$2 machine unit kind
  while IFS='|' read -r machine unit kind; do
    [ "$machine" = "$selected_machine" ] && [ "$kind" = "$selected_kind" ] || continue
    start_unit "$machine" "$unit" || return
  done <<<"$service_records"
}
start_path_units() {
  local selected_kind=$1 machine pid failed=false
  local -a start_pids=()
  for machine in "${MACHINES[@]}"; do
    [ "$machine" = "$core_machine" ] && continue
    start_machine_units "$machine" "$selected_kind" &
    start_pids+=("$!")
  done
  for pid in "${start_pids[@]}"; do
    if ! wait "$pid"; then
      failed=true
    fi
  done
  if $failed; then
    echo "Guest path startup failed" >&2
    return 1
  fi
}
# The SMF associates with the UPFs when it starts, so they run first.
start_path_units upf
start_machine_units "$core_machine" core
start_machine_units "$core_machine" nwdaf
start_path_units nwdaf
if [ "$(config_deployment_kind "$config_dir")" = integrated-hierarchical ]; then
  "$HOST_ROOT/scripts/host/subscriber-data.sh" apply "$testbed" "$config_dir"
fi
"$HOST_ROOT/scripts/host/registration-check.sh" "$testbed" "$config_dir"
trap - EXIT
echo "Guest experiment services are active; Host ML containers have not been started."
if grep -q '|gnb$' <<<"$service_records"; then
  echo "The gNBs and UEs have not been started; use radio-start.sh once the backends are ready."
fi
