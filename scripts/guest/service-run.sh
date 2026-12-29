#!/usr/bin/env bash
set -euo pipefail

service=${1:?service instance is required}
config=/etc/5g-nwdaf-infrastructure/active
bin=/usr/local/libexec/5g-nwdaf-infrastructure/bin
machine=$(cat /etc/5g-nwdaf-infrastructure/machine)
test -L "$config" || { echo "no active config set" >&2; exit 1; }

service_kind=$(python3 - "$config/manifest.yaml" "$machine" "$service" <<'PY'
import sys
import yaml
with open(sys.argv[1], encoding="utf-8") as stream:
    manifest = yaml.safe_load(stream) or {}
matches = [
    item for item in manifest.get("runtime", {}).get("guestServices", [])
    if item.get("machine") == sys.argv[2] and item.get("unit") == sys.argv[3]
]
if len(matches) != 1:
    raise SystemExit("service {} is not assigned to {}".format(sys.argv[3], sys.argv[2]))
print(matches[0].get("kind", ""))
PY
)

as_runtime() { exec setpriv --reuid=5g-nwdaf --regid=5g-nwdaf --init-groups "$@"; }
go_nf() { as_runtime "$bin/$1" -c "$config/$2"; }
ueransim() {
  # Every UERANSIM process of the machine shares this directory; creating it up front keeps
  # processes that start together from racing for it.
  mkdir -p /tmp/UERANSIM.proc-table
  exec "$bin/$1" -c "$config/ueransim/$service.yaml"
}
case "$service_kind:$service" in
  core:mongodb) as_runtime /usr/bin/mongod --dbpath /var/lib/5g-nwdaf-infrastructure/mongodb --bind_ip 192.168.57.18 --port 27017 --wiredTigerCacheSizeGB 0.25 --quiet ;;
  core:nrf|core:nssf|core:udr|core:udm|core:ausf|core:pcf|core:amf)
    go_nf "$service" "${service}cfg.yaml" ;;
  core:smf) as_runtime "$bin/smf" -c "$config/smfcfg.yaml" -u "$config/uerouting.yaml" ;;
  core:adrf)
    # The ADRF writes its retrieval snapshots below its working directory.
    storage=$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["configuration"]["mlModelStorage"]["localDirectory"])' "$config/adrfcfg.yaml")
    install -d -o 5g-nwdaf -g 5g-nwdaf "$storage"
    cd "$storage"
    go_nf adrf adrfcfg.yaml ;;
  nwdaf:nwdaf-*) suffix=${service#nwdaf-}; go_nf nwdaf "nwdafcfg-${suffix}.yaml" ;;
  upf:upf-*)
    modprobe gtp5g
    exec "$bin/upf" -c "$config/upfcfg-${service#upf-}.yaml" ;;
  gnb:gnb-*) ueransim nr-gnb ;;
  ue:ue[0-9]*) ueransim nr-ue ;;
  *) echo "unsupported service mapping $service_kind/$service on $machine" >&2; exit 2;;
esac
