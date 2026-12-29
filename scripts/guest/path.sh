#!/usr/bin/env bash
set -euo pipefail

path_name=${1:?usage: path.sh machine setup|build comma-separated-services comma-separated-component-revisions}
action=${2:-setup}
inventory=${3:-}
component_revisions=${4:-}
root=/opt/5g-nwdaf-infrastructure
source_root=$root/source
work_root=$root/work
bin_root=/usr/local/libexec/5g-nwdaf-infrastructure/bin
provision_lock=$source_root/provisioning.lock.yaml
components_lock=$source_root/components.lock.yaml
provision_tool=$source_root/scripts/guest/provisioning-lock.py
test "$(id -u)" -eq 0 || { echo "path setup requires root" >&2; exit 1; }

stage() {
  local source=$1 name=$2
  install -d "$work_root/$name"
  rsync -a --delete --exclude .git "$source_root/$source/" "$work_root/$name/"
  chown -R 5g-nwdaf:5g-nwdaf "$work_root/$name"
}

[[ "$path_name" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "invalid path machine: $path_name" >&2; exit 2; }
[ -n "$inventory" ] && [ -n "$component_revisions" ] || {
  echo "setup/build requires service and component revision inventories" >&2
  exit 2
}
IFS=, read -r -a selected_services <<<"$inventory"
[ "${#selected_services[@]}" -gt 0 ] || { echo "path service inventory is empty" >&2; exit 2; }

build_gtp5g() {
  apt-get update
  apt-get install -y --no-install-recommends "linux-headers-$(uname -r)"
  stage kernel/gtp5g gtp5g
  make -C "$work_root/gtp5g" clean
  make -C "$work_root/gtp5g"
  if lsmod | grep -q '^gtp5g '; then
    modprobe --remove gtp5g
  fi
  make -C "$work_root/gtp5g" install
}

build_ueransim() {
  apt-get install -y --no-install-recommends cmake libsctp-dev lksctp-tools
  stage RAN/UERANSIM ueransim
  cmake -S "$work_root/ueransim" -B "$work_root/ueransim/build" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$work_root/ueransim/build" --parallel "$(nproc)"
  install -m 0755 "$work_root/ueransim/build/nr-gnb" "$work_root/ueransim/build/nr-ue" "$bin_root/"
}

build_go() {
  local source=$1 name=$2
  stage "$source" "$name"
  runuser -u 5g-nwdaf -- env PATH=/usr/local/go/bin:/usr/local/bin:/usr/bin \
    go -C "$work_root/$name" build -trimpath -o "$work_root/$name/$name" ./cmd
  install -m 0755 "$work_root/$name/$name" "$bin_root/$name"
}

build_selected() {
  local service need_nwdaf=false need_upf=false need_ueransim=false
  for service in "${selected_services[@]}"; do
    case "$service" in
      nwdaf-*) need_nwdaf=true ;;
      upf-*) need_upf=true ;;
      gnb-*|ue[0-9]*) need_ueransim=true ;;
      *) echo "unsupported path service: $service" >&2; exit 2 ;;
    esac
  done
  if $need_upf; then
    build_gtp5g
    build_go NFs/upf upf
  fi
  if $need_nwdaf; then
    build_go NFs/nwdaf nwdaf
  fi
  if $need_ueransim; then
    build_ueransim
  fi
}

write_provisioning_manifest() {
  local -a component_args=()
  local record
  IFS=, read -r -a revision_records <<<"$component_revisions"
  for record in "${revision_records[@]}"; do
    component_args+=(--component "$record")
  done
  python3 "$provision_tool" write-manifest "$provision_lock" \
    --machine "$path_name" --components-lock "$components_lock" \
    "${component_args[@]}" \
    --output /etc/5g-nwdaf-infrastructure/provisioning-manifest.yaml
}

case "$action" in
  setup) build_selected; write_provisioning_manifest ;;
  build) build_selected; write_provisioning_manifest ;;
  *) echo "usage: path.sh machine setup|build comma-separated-services comma-separated-component-revisions" >&2; exit 2;;
esac
