# Linux UE ping, UDP, and TCP throughput tests

Run ping to the MEC application at `192.168.72.136` and iperf3 to
`oai-ext-dn` at `192.168.72.135`. Run the clients inside `oai-nr-ue`, using
`oaitun_ue1`, on linux1 (Orin) and linux2 (desktop). Results are saved on each
UE host and collected onto the RAN Spark under
`multi-ue/runs/linux-network-speeds/`.

The original `network-test-01` used TCP and JSON. This procedure uses a new
run directory for UDP and TCP human-readable text, preserving those results.
Commands assume Bash and a checkout at `~/mec-offload-ad` on each machine.
Adjust that path if a checkout is named differently.

## 1. RAN Spark and test conditions

Keep the existing gNB/SRK and core running, with both UEs attached. Stop video
streaming and unrelated test traffic. Keep radio and scheduler settings fixed
across cases. The inactive UE may remain attached during a single-UE test.
No iperf3 server is needed on the RAN Spark.

Open separate terminals from the RAN Spark:

```bash
# linux1
ssh orin-ue
```

```bash
# linux2
ssh pc3-desktop-ue
```

Set the same fresh `RUN` on **both Linux UEs** and on the **RAN Spark**:

```bash
RUN=network-01
```

## 2. MEC Spark: servers

Check that `oai-ext-dn` and the MEC application container `multi-ue-mec` are
running. Keep the latter running for the ping endpoint.

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}'
docker exec oai-ext-dn ip -4 addr show eth0
docker exec oai-ext-dn ip route show 12.1.1.0/24
docker exec oai-ext-dn iperf3 --version
```

The external-DN address should be `192.168.72.135`, and its UE-subnet route
should go through UPF `192.168.72.134`. If the route is missing:

```bash
# Only run if UE subnet route through UPF is missing
docker exec -u 0 oai-ext-dn \
  ip route replace 12.1.1.0/24 via 192.168.72.134 dev eth0
```

Start one server per UE in separate MEC Spark terminals. If these servers are
already running, reuse them; do not launch duplicates on the same ports.
The existing default-port server on 5201 can stay running.

```bash
# MEC terminal 1: linux1
docker exec oai-ext-dn iperf3 -s -p 5202
```

```bash
# MEC terminal 2: linux2
docker exec oai-ext-dn iperf3 -s -p 5203
```

The same servers support TCP and UDP; `-u` belongs on the client command.
iperf3 still uses TCP for control, so both TCP and UDP must be reachable on
the selected ports. The MEC compose's route-init service supplies the
application container's return route to the UE subnet for ping.

## 3. UE setup

On **linux1**, run:

```bash
cd ~/mec-offload-ad
UE=linux1
PORT=5202
```

On **linux2**, run:

```bash
cd ~/mec-offload-ad
UE=linux2
PORT=5203
```

Then run this block on **both UEs**, in those same terminals:

```bash
set -o pipefail
RATE=2M # UDP offered rate per UE; not used by the TCP commands
CASE=both
BASE="$PWD/multi-ue/runs/linux-network-speeds/$RUN/$UE"
OUT="$BASE/$CASE"
mkdir -p "$OUT"

bash multi-ue/scripts/softue-route.sh
UE_IP=$(docker exec oai-nr-ue ip -4 -o addr show dev oaitun_ue1 |
  awk '{sub(/\/.*/, "", $4); print $4; exit}')
test -n "$UE_IP" || { echo 'Missing UE tunnel IPv4 address'; return 1; }

docker exec oai-nr-ue ip route get 192.168.72.135
docker exec oai-nr-ue ip route get 192.168.72.136

{
  date -u
  printf 'run=%s ue=%s case=%s ip=%s port=%s udp_rate=%s udp_payload=1200 tcp_rate=adaptive\n' \
    "$RUN" "$UE" "$CASE" "$UE_IP" "$PORT" "$RATE"
  docker exec oai-nr-ue iperf3 --version
} 2>&1 | tee "$OUT/settings.txt"
```

Require both routes to show `dev oaitun_ue1` and the current tunnel address.
If attachment changes, rerun routing and rediscover `UE_IP` before testing.
If tools are missing in an Ubuntu/Debian UE container:

```bash
docker exec -u 0 oai-nr-ue sh -c \
  'apt-get update && apt-get install -y iperf3 iputils-ping'
```

`RATE=2M` starts with **2 Mbps per UE**, or 4 Mbps total for both UEs.
The previous 20 Mbps-per-UE downlink test delivered about 4 Mbps to the Orin
and showed a large sender/receiver datagram-count mismatch. Start lower and
increase the offered rate to characterize the path. UDP does not adapt
its rate like TCP: compare receiver throughput, loss, and jitter, not just
the sender's rate. Change `RATE` to test other loads and choose a fresh `RUN`
name for each rate or repetition. Omitting `-b` would use UDP's 1 Mbps default.
`RATE=0` disables UDP pacing by bitrate and can heavily overload the path.
The TCP commands below do not use `RATE`; TCP adapts to network conditions.

## 4. Save idle ping results

On each UE, before throughput tests:

```bash
docker exec oai-nr-ue \
  ping -n -D -I oaitun_ue1 -i 1 -c 60 -W 2 192.168.72.136 \
  2>&1 | tee "$BASE/ping-idle.txt"
```

This sends 60 probes at one-second intervals. `-n` disables hostname lookup,
`-D` prints Unix timestamps, and `-I` selects the cellular tunnel. `-W 2`
sets the reply timeout when no replies arrive. `tee` displays and saves the
output, including the final loss and RTT summary. Skip this step if retaining
the earlier idle-ping measurements is sufficient.

## 5. Both UEs: 30 seconds downlink, then 30 seconds uplink

With `CASE=both` on both UEs, manually start the downlink command at
approximately the same time in the two UE terminals. Wait for both commands
to finish before starting uplink on both. No automatic synchronization is used.
Choose the same protocol on both UEs for each concurrent test. Complete both
directions for one protocol before testing the other. UDP and TCP use separate
filenames, so they can share a run directory without overwriting each other.

### 5a. UDP commands

**UDP: 30 seconds downlink (MEC sends, UE receives):**

```bash
docker exec oai-nr-ue iperf3 \
  -c 192.168.72.135 -p "$PORT" -B "$UE_IP" \
  -u -b "$RATE" -l 1200 -R -t 30 -i 1 \
  --forceflush --get-server-output \
  2>&1 | tee "$OUT/udp-downlink.txt"
```

**UDP: 30 seconds uplink (UE sends, MEC receives):**

```bash
docker exec oai-nr-ue iperf3 \
  -c 192.168.72.135 -p "$PORT" -B "$UE_IP" \
  -u -b "$RATE" -l 1200 -t 30 -i 1 \
  --forceflush --get-server-output \
  2>&1 | tee "$OUT/udp-uplink.txt"
```

These same commands work on either UE because its setup selects port 5202
or 5203. `-R` is downlink; omitting it is uplink. `-u` selects UDP, `-b`
sets the sender's target rate in either direction, and `-l 1200` fixes the
UDP payload at 1200 bytes (check the tunnel MTU if changing this size).
`-t 30` requests 30 seconds of traffic and `-i 1` requests one-second reports.

### 5b. TCP commands

**TCP: 30 seconds downlink (MEC sends, UE receives):**

```bash
docker exec oai-nr-ue iperf3 \
  -c 192.168.72.135 -p "$PORT" -B "$UE_IP" \
  -R -t 30 -i 1 \
  --forceflush --get-server-output \
  2>&1 | tee "$OUT/tcp-downlink.txt"
```

**TCP: 30 seconds uplink (UE sends, MEC receives):**

```bash
docker exec oai-nr-ue iperf3 \
  -c 192.168.72.135 -p "$PORT" -B "$UE_IP" \
  -t 30 -i 1 \
  --forceflush --get-server-output \
  2>&1 | tee "$OUT/tcp-uplink.txt"
```

TCP is iperf3's default protocol: these commands omit `-u`, `-b`, and the UDP
payload setting. They use one TCP stream and no explicit sending-rate cap.
`-R` still means downlink; without it the test is uplink.

### Output for both protocols

There is no `-J`: output is readable text. `--forceflush` makes local interval
output appear promptly through `tee`. `--get-server-output` appends the MEC's
text report after successful completion, so uplink receiver intervals are
available from the UE. That remote report is not streamed live. Headers can
vary by iperf3 version; UDP receiver reports additionally include **Jitter**
and **Lost/Total Datagrams**. Errors are included in the same text file.

Files are written on the UE **host**, outside the container. Repeating a
command with the same output path overwrites its file.
The 30-second duration refers to traffic generation; setup, queued traffic,
and final result exchange can make the shell command take longer.

## 6. Single-UE cases

After both concurrent commands have finished, on **linux1 only**:

```bash
CASE=linux1-only
OUT="$BASE/$CASE"
mkdir -p "$OUT"
printf 'run=%s ue=%s case=%s udp_rate=%s udp_payload=1200 tcp_rate=adaptive\n' \
  "$RUN" "$UE" "$CASE" "$RATE" > "$OUT/settings.txt"
```

Run the UDP downlink and uplink commands from section 5a sequentially, then
the TCP downlink and uplink commands from section 5b sequentially. If testing
only one protocol, run only its pair. Keep linux2 idle throughout.

After linux1 finishes, on **linux2 only**:

```bash
CASE=linux2-only
OUT="$BASE/$CASE"
mkdir -p "$OUT"
printf 'run=%s ue=%s case=%s udp_rate=%s udp_payload=1200 tcp_rate=adaptive\n' \
  "$RUN" "$UE" "$CASE" "$RATE" > "$OUT/settings.txt"
```

Run the same protocol pairs sequentially. Keep linux1 idle.
Each protocol produces eight throughput text files: four for the simultaneous
case, two for linux1 alone, and two for linux2 alone. Running all three cases
for both protocols produces sixteen throughput text files.

## 7. Collect onto the RAN Spark

Run locally on the **RAN Spark**, using its passwordless SSH aliases:

```bash
cd ~/mec-offload-ad
DEST="$PWD/multi-ue/runs/linux-network-speeds/$RUN"
mkdir -p "$DEST"

scp -r \
  "orin-ue:~/mec-offload-ad/multi-ue/runs/linux-network-speeds/$RUN/linux1" \
  "$DEST/"

scp -r \
  "pc3-desktop-ue:~/mec-offload-ad/multi-ue/runs/linux-network-speeds/$RUN/linux2" \
  "$DEST/"
```

Use the actual `RUN` selected on the UEs. Collect only after tests finish.
The SSH aliases provide the remote usernames and addresses. These commands
copy results to the RAN Spark, not the MEC Spark.

## 8. Interpret results

Use the **receiver** summary for delivered throughput. For uplink, the MEC
is the receiver; for downlink, the UE is the receiver. UDP sender throughput
primarily describes offered load. Receiver loss is missing UDP datagrams,
and jitter describes variation in transit time, not ping RTT. UDP does not
provide TCP-style retransmission recovery.

UDP loss is inferred from gaps in received sequence numbers. A trailing
backlog can leave the displayed loss at zero even when the sender reports
many more datagrams than the receiver. Compare both totals; zero reported
loss alone does not establish delivery of all offered traffic.

For TCP, compare receiver bitrate and sender retransmissions. Retransmissions
are TCP events, not radio HARQ counts. Sender and receiver measurement windows
can differ; their bitrate difference is not a packet-loss percentage.

The client intervals are sender-side during uplink and receiver-side during
downlink. The appended server output provides the opposite perspective.
Record rate, packet size, versions, radio settings, and repetitions when
comparing runs. Approximate manual starts leave short intervals with only
one active UE; whole-run sums are approximate concurrent aggregate rates.

Reference: [iperf3 invocation documentation](https://software.es.net/iperf/invoking.html).
