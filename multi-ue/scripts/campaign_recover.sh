#!/usr/bin/env bash
# Best-effort Aetheredge control-plane recovery. The runner retries the exact
# scenario with a new attempt ID after this hook; it never changes the manifest.
set -u

repo_root="${AETHEREDGE_REPO_ROOT:-$HOME/mec-offload-ad}"
mec_host="${AETHEREDGE_MEC_HOST:-sstreit@192.168.71.130}"
orin_host="${AETHEREDGE_ORIN_HOST:-srk@130.127.199.100}"
desktop_ue_host="${AETHEREDGE_DESKTOP_UE_HOST:-oai@130.127.199.250}"
linux_hosts=("$orin_host" "$desktop_ue_host")
failed=0

reason="${1:-unknown}"
scenario_id="${2:-unknown-scenario}"
attempt_id="${3:-unknown-attempt}"
echo "Campaign recovery: scenario=$scenario_id attempt=$attempt_id reason=$reason"

# Preserve RAN evidence before Compose can restart or recreate the gNB.
campaign_dir="${AETHEREDGE_CAMPAIGN_DIR:-$repo_root/multi-ue/runs/campaigns/aetheredge-fixed-policy-v1}"
recovery_dir="$campaign_dir/recovery/$scenario_id/$attempt_id"
mkdir -p "$recovery_dir"
docker inspect oai-gnb >"$recovery_dir/oai-gnb-inspect.json" 2>&1 || true
docker logs --since 15m oai-gnb >"$recovery_dir/oai-gnb.log" 2>&1 || true

gnb_running="$(docker inspect -f '{{.State.Running}}' oai-gnb 2>/dev/null || true)"
gnb_health="$(docker inspect -f '{{.State.Health.Status}}' oai-gnb 2>/dev/null || true)"
restart_gnb=false
if [[ "$gnb_running" != true || "$gnb_health" == unhealthy \
  || "$reason" == *"gNB channel controller"* \
  || "$reason" == *"assignment acknowledgement"* \
  || "$reason" == *"UE disconnected during scenario"* \
  || "$reason" == *"UE aliases unavailable"* \
  || "$reason" == *"scenario_first_frame_timeout"* \
  || "$reason" == *"scenario_first_packet_timeout"* \
  || "$reason" == *"media_arrival_timeout"* \
  || "$reason" == *"gnb_telemetry_invalid"* \
  || "$reason" == *"scheduling_counters_invalid"* \
  || "$reason" == *"control_unreachable"* ]]; then
  restart_gnb=true
  # Both Linux UEs must be quiet throughout gNB startup. Attempt every stop,
  # but do not recreate the gNB if any host could not be stopped.
  stop_failed=0
  for host in "${linux_hosts[@]}"; do
    if ! timeout 90 ssh -o BatchMode=yes -o ConnectTimeout=5 "$host" \
      'python3 ~/mec-offload-ad/multi-ue/scripts/recover_orin.py --phase stop'; then
      echo "Could not stop Linux softUE on $host" >&2
      stop_failed=1
    fi
  done
  if [[ "$stop_failed" != 0 ]]; then
    echo "Recovery aborted: not all Linux UEs stopped; gNB was not restarted" >&2
    exit 1
  fi
  # The CIR loader resets to pass-through. The runner selects and verifies the
  # manifest trace again before it arms the retry.
  (
    cd "$repo_root/gnb-core/config/common" || exit 1
    # Recreate the network namespace and OAI process state. A plain Docker
    # restart has repeatedly left UEs cycling between attach and detach.
    USER_ID="$(id -u)" GROUP_ID="$(id -g)" \
      docker compose --env-file ../b200/.env up -d --force-recreate oai-gnb
  ) || {
    echo "Recovery aborted: gNB recreation failed; Linux softUEs remain stopped" >&2
    exit 1
  }

  # Do not let a broken RAN recovery block the campaign indefinitely.
  for _ in $(seq 1 90); do
    health="$(docker inspect -f '{{.State.Health.Status}}' oai-gnb 2>/dev/null || true)"
    [[ "$health" == healthy ]] && break
    sleep 1
  done
  if [[ "$health" != healthy ]]; then
    echo "Recovery aborted: gNB did not become healthy; Linux softUEs remain stopped" >&2
    exit 1
  fi
  # Each host's saved supervisor argv preserves its own source/log paths.
  for host in "${linux_hosts[@]}"; do
    if ! timeout 180 ssh -o BatchMode=yes -o ConnectTimeout=5 "$host" \
      'python3 ~/mec-offload-ad/multi-ue/scripts/recover_orin.py --phase start'; then
      echo "Could not restart Linux softUE on $host" >&2
      failed=1
    fi
  done
fi

if $restart_gnb \
  || ! docker inspect -f '{{.State.Running}}' edgeric-mec 2>/dev/null | grep -qx true \
  || [[ "$reason" == *"EdgeRIC"* || "$reason" == *"edgeric_evidence_failed"* ]]; then
  # EdgeRIC's RNTI bindings and radio-source generation belong to one gNB
  # process. Recreate both sides together instead of aging out stale state.
  "$repo_root/multi-ue/scripts/containers.sh" stop-edgeric || failed=1
  "$repo_root/multi-ue/scripts/containers.sh" start-edgeric || failed=1
fi

restart_mec=false
if ! timeout 5 curl -fsS http://192.168.71.142:8765/readyz >/dev/null 2>&1; then
  restart_mec=true
elif [[ "$reason" == *"scenario timed out"* \
  || "$reason" == *"scenario stalled"* \
  || "$reason" == *"unresolved frames"* \
  || "$reason" == *"terminal frame"* \
  || "$reason" == *"final frame"* \
  || "$reason" == *"candidate mismatch"* \
  || "$reason" == *"candidate quarantined"* \
  || "$reason" == *"scenario context"* \
  || "$reason" == *"scenario arm"* \
  || "$reason" == *"assignment acknowledgement"* \
  || "$reason" == *"runner stopped"* \
  || "$reason" == *"runner completed"* \
  || "$reason" == *"MEC must be idle"* \
  || "$reason" == *"collection"* ]]; then
  # A failed active attempt may not be idle enough to arm its retry.
  restart_mec=true
fi

if $restart_mec; then
  # Batch mode prevents a campaign from blocking on an interactive password.
  timeout 90 ssh -o BatchMode=yes -o ConnectTimeout=5 "$mec_host" \
    "cd ~/mec-offload-ad/multi-ue && ./scripts/containers.sh stop-mec || true; ./scripts/containers.sh start-mec" \
    || failed=1
fi

exit "$failed"
