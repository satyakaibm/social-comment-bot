#!/usr/bin/env bash
# Start, stop or check the shared Jenkins build VM used by this project.
#
#   scripts/build-vm.sh start    # before a Jenkins build
#   scripts/build-vm.sh stop     # once all jobs on the shared agent have finished
#   scripts/build-vm.sh status
#
# Use the dedicated buildvm gcloud configuration and name the shared VM
# explicitly. Jenkins reconnects automatically after the VM starts.
set -euo pipefail

CONFIG=buildvm
ZONE=asia-south1-a
VM=cmt-build-vm

case "${1:-}" in
  start)
    gcloud compute instances start "$VM" --zone="$ZONE" --configuration="$CONFIG"
    echo "Started. Jenkins reconnects the build-vm node within a minute or two."
    ;;
  stop)
    gcloud compute instances stop "$VM" --zone="$ZONE" --configuration="$CONFIG"
    echo "Stopped. Only the disk and reserved IP bill now."
    ;;
  status)
    gcloud compute instances describe "$VM" --zone="$ZONE" --configuration="$CONFIG" \
      --format='value(name,machineType.basename(),status,networkInterfaces[0].accessConfigs[0].natIP)'
    ;;
  *)
    echo "usage: $0 start|stop|status" >&2
    exit 2
    ;;
esac
