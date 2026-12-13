# Fixed-policy data-collection mode

Decision recorded October 28, 2026. This document defines the intended
experimental behavior for collecting joined RAN, MEC, and UE features. The
source implementation is present; deployment and live multi-UE validation
remain outstanding.

## Experiment policy

- OAI uses proportional-fair (PF) radio scheduling. EdgeRIC runs in `shadow`
  mode, receives RAN telemetry, and logs features and counterfactual heuristic
  weights without publishing weights to OAI.
- The MEC uses three persistent workers, one each for detection, tracking, and
  segmentation. Each worker has one CUDA stream at priority `-3`.
- A scenario selects one fixed DNN/bitrate candidate for each application. The
  candidate remains fixed for the scenario; the MEC performs no heuristic
  admission, GoP candidate selection, suspension, or frame-priority decision.
- Each application has an independent FIFO queue. Frames from UEs using the
  same application share that queue in arrival order. Tracking additionally
  preserves frame order within each video before updating ByteTrack state.
- The MEC issues a stop command eight seconds after it begins releasing the
  scenario, using monotonic elapsed time. UEs stop when the command arrives.
  The MEC then drains accepted work and sends the remaining results.

## Completion and failure semantics

Deadline and SLO timestamps remain evidence for later analysis, but they must
not cause a frame to be discarded. Collection mode disables policy failures
such as `nonpositive_slack`, `decode_deadline_expired`, `deadline_expired`, and
`tracking_cutoff`. It also disables predicted-resource suspension and
admission rejection.

A transmitted frame must ultimately be recorded as completed or as a real
failure. Real failures include incomplete or corrupt transport, decoder
failure, model execution failure, invalid metadata, or an internal worker
error. Collection mode cannot convert missing radio data into a processable
frame, but lateness alone is not a failure. Results are returned even after
the nominal SLO.

Queue bounds remain resource-safety controls rather than expected loss
mechanisms. They must be sized for the full eight-second offered load plus stop-command
delay, rather than only the five-second export window. If a
hard bound or drain watchdog is reached, the entire scenario is invalid and
the reason is recorded instead of silently treating the loss as normal data.

## Profiling requirements

Fixed collection does not require the MEC network estimator's Kalman
parameters (`P0_s2`, `R_s2`, `q_s2_per_s`, or `V_frame_s2`) or heuristic
budgets (`radio_budget`, `compute_budget_s_per_s`,
`global_queue_initial_s`, or `radio_bps_per_unit`) to make decisions. Raw
observations are still logged so estimators can be fitted or evaluated later.

ByteTrack's internal Kalman filter remains part of the tracking algorithm. It
does not require testbed calibration; it requires ordered frames and a reset
at each video boundary. Model artifacts, dependencies, worker warmup, and
successful execution remain required. Measured latency and quality profiles
remain experimental metadata but do not qualify or reject a fixed candidate.

The preliminary 90-percent-of-reference quality threshold has been removed.
The four bitrates remain 0.5, 1, 2, and 4 Mbit/s while their final DNN pairing
may be revised after profiling.

`config/profiles.measured.yaml` now contains all 48 catalog candidates. It uses
the median processing and ByteTrack times measured at CUDA priority `-3`, mean
I/P-frame sizes from the four encoding profiles, and BDD100K detection and
segmentation quality results. Each entry is marked unqualified so this
collection profile cannot enable heuristic scheduling. Tracking HOTA and the
network Kalman parameters remain unmeasured. Until ten live completions provide
a residence estimate, collection mode initializes that nonbinding estimate
from measured processing time. `tools/build_collection_profiles.py` reproduces
the file and records SHA-256 hashes for every input artifact.

## Scenario set

CUDA priority and both schedulers are fixed. The selected design contains
2,664 scenarios:

- 111 channel conditions: AWGN at three SINRs, plus TDL-C, TDL-D, CDL-C, and
  CDL-D across three SINRs, three RMS delay spreads, and three speeds;
- three cyclic application assignments;
- four common DNN/bitrate tiers; and
- separate one-UE and four-UE cases.

This is `111 × 3 × 4 × 2 = 2,664`. The five-second export window `[2 s, 7 s)`
provides `2,664 × 5 = 13,320` seconds (3.70 hours) of retained scenario
windows. Collection still runs for eight seconds per scenario, so the minimum
collection time is `2,664 × 8 = 21,312` seconds (5.92 hours), excluding
attachment, settling, stop-command delay, draining, validation, and transitions.

The three statistical-channel speeds are 0, 1, and 10 m/s, and the
`delay_spread_ns` values are RMS delay spreads of 0, 100, and 300 ns. The SRK
channel scope is `common_bidirectional`: one SISO realization filters the
aggregate uplink and downlink waveforms, so all active UEs experience the same
filter in both directions during a scenario. A channel condition reuses its
realization seed across UE-count, application-rotation, and DNN/bitrate
ablations to support paired comparisons.

## Precomputed channel traces

The gNB exposes CIR control on TCP port 5560, separate from EdgeRIC's ZMQ
ports. Campaign runs select a precomputed trace once at the scenario boundary;
the gNB then advances through local `config.json`/`cirs.bin` data without
per-slot ZMQ messages. Each trace slot is reused for the RX and TX emulator
calls so the common SISO realization has the same time evolution in UL and DL.
The loader reports the active condition, SHA-256, playback generation, and
slot position.

`tools/build_channel_trace_bank.py` creates AWGN traces and Sionna PHY 3GPP
TDL-C, TDL-D, CDL-C, and CDL-D traces. Delays are quantized using the gNB FFT
size and subcarrier spacing returned by `config_req`; valid tap indices are
0 through 255. `tools/channel_preflight.py` checks the complete 111-condition
bank, SISO gNB configuration, Docker port mapping, radio-parameter agreement,
file hashes, binary sizes, finite coefficients, and tap-delay bounds before a
campaign starts.

Each UE stores 42 source videos with at least 1,200 frames. Eight 150-frame
segments per video provide 336 slots, of which 333 are assigned without
replacement to the 111 channel conditions and three application rotations.
The same segment is reused across all four DNN/bitrate tiers and, for Pixel 1,
the one-UE/four-UE comparison. A UE-specific deterministic permutation avoids
synchronizing identical source traffic across devices. The manifest records
the source asset hash, starting frame, and 150-frame limit.

`config/campaigns/aetheredge-fixed-policy-v1.yaml` is the authored campaign
definition. `tools/generate_campaign_manifest.py` combines it with the task
catalog and a hashed per-device media inventory to produce an immutable
`scenarios.jsonl` and `manifest.lock.json`. Scenario IDs are hashes of the
experimental factors and do not depend on randomized execution order. Runtime
attempt IDs are deliberately excluded from the manifest because retries are
preserved separately by the checkpoint database.

Before each attempt, the runner arms an idle MEC with the manifest
`campaign_id` and `scenario_id` plus a newly generated `attempt_id`. The MEC is
the runtime authority for this three-field join key. It puts the key on durable
MEC evidence and replay payloads, synchronizes it to EdgeRIC, and broadcasts it
to connected UEs. EdgeRIC radio reports and both Linux and Android UE evidence
carry the same key. Collection-mode video lifecycle commands are rejected when
the MEC is unarmed or the supplied key differs. Records created before arming
retain null scenario fields; an attempt is never inferred from timestamps.

Each assigned UE acknowledges the exact context and admitted video only after
preparing its source, encoder and media socket. Prerecorded clients retain the
first decoded source frame while waiting for release. The runner
requires a fresh acknowledgement from every expected alias before it trusts the
attempt. This prevents an uplink-associated UE with a failed downlink bearer
from silently omitting its video while the other UEs continue.

After all readiness acknowledgements, the runner requests immediate release.
The MEC releases linux1 at t=0 and linux2 at `gop_frames / fps / 2` seconds
(0.5 s for 10 frames at 10 FPS). Other aliases start at t=0. The delay yields
the event loop, and an aborted attempt cannot enqueue the delayed start.
Warmup uses the same stagger but retains its five-second common stop.
Release evidence includes `start_delays_s` and actual control-write timestamps.
The MEC queues `scenario_start` for every participating UE before waiting for
local WebSocket write results. One 0.2-second wait covers the initial batch;
one additional 0.2-second stage allows at most one replacement of an unsent or
failed command. A write already in progress is awaited without overlapping it
with another write. Unresolved sends invalidate the attempt. Queued withdrawn
or obsolete starts are skipped, and UEs ignore duplicate starts for the same
attempt. No application acknowledgment is sent for the start command.
The existing readiness timeout bounds preparation, and first-media timeouts
begin at release rather than admission. MEC evidence records queue-loop and
write timing; UE evidence records local release time. Local write completion
does not prove UE receipt or simultaneous transmission. Every release also prints
one `START` summary and a per-UE write table to the MEC terminal after send checks.
Times use milliseconds; the table includes each retry separately. The summary
shows queue time, write-start spread (including retries), elapsed release time,
retry count, and success/failure. Missing timestamps display as `n/a`; pending
writes remain labeled pending. Terminal output runs outside the event loop. No future timestamp or
release-delay command is used, and `--start-lead-s` is no longer a runner option.

Two seconds after release begins, MEC checks that every participating UE has
provided its first packet. A complete frame is not required. Missing UEs
invalidate the attempt with `scenario_first_packet_timeout`; the existing abort
path stops all participating UEs and the runner retries the scenario. The check
uses the receiver timestamp, so packets at or after the deadline cannot satisfy it.

Eight seconds after measurement release begins, MEC queues `scenario_stop` for every
participating UE. Each UE checks a stop flag between UDP packets, excludes an
interrupted frame from `frames_fully_sent`, and reports that count in the existing
`video_end` message with `end_reason: scenario_stop`. The control connection stays
open for results. The existing end-message retention and acknowledgement handle
reconnection; duplicate end reports cannot extend the arrival window.

MEC reuses `final_arrival_s` (0.5 seconds) and the existing bounded decoder grace
(2 seconds) before closing input. Incomplete frames receive existing transport-loss
outcomes; complete queued work drains normally. MEC counts unique complete frame
receptions independently of inference results. An absolute sent/received count
difference of at least the configured FPS invalidates the attempt (10 frames at
10 FPS). Missing end reports are bounded by the existing drain timeout. Early
source exhaustion is unsuccessful, even if its report arrives after the deadline.

The runner requires confirmed frame counts and final association confirmation.
Exporter validation uses terminal outcome totals from accepted attempt evidence,
not the manifest's historical fixed frame count; sent/received counts appear in
`videos.csv`. Source files must contain enough frames after the assigned start
position for eight seconds plus stop-command delay. Existing 150-frame segment
validation alone does not establish that. Export selects frames arriving in the
middle five seconds of each accepted attempt whose results the MEC sends by
seven seconds, as described below.

The arm payload also carries the complete per-UE assignment. Each UE registers
a stable alias (`pixel1` through `pixel3`, or `linux1`), resolves the exact
manifest media file, seeks to `source_start_frame`, selects the assigned
application/DNN/bitrate, and transmits until the MEC stop command. Normal camera
and shuffled prerecorded operation remain unchanged outside collection mode.
An assignment is single-use within an attempt: both the MEC and UE reject a
second video start until a new `attempt_id` supplies a new scenario context.

`tools/prepare_campaign_media.py` deterministically selects 42 videos from a
BDD100K archive or directory, verifies video metadata, optionally decodes each
file fully, and can validate all eight 150-frame random-access segments used by
the campaign. Candidates that fail a segment seek or decode are skipped and
replaced deterministically from the remaining source pool. It calculates
SHA-256 values and writes both `SHA256SUMS` and the per-device media inventory.
The same bytes are copied to every UE; Android
resolves the manifest filename within its persisted document-tree directory,
while the Linux softUE reads the `/datasets/campaign` mount.

Campaign-wide preflight runs at initial start and after runner resumption.
A lightweight readiness and channel-application check runs before every
scenario. Post-run completeness validation runs for every scenario; the final
campaign check verifies that all 2,664 scenarios have one valid attempt.
`tools/run_campaign.py` stores attempt state in SQLite using WAL mode, marks a
running attempt interrupted after process death, and skips every scenario
already marked valid. It verifies MEC readiness, fresh EdgeRIC reports and UE
associations, selects and hashes the CIR trace, monitors terminal frame counts,
and confirms that the channel generation did not change. Transient failures
receive a new attempt ID. `scripts/campaign_recover.sh` restarts EdgeRIC
whenever it restarts the gNB so stale RNTIs and radio-source generations are
discarded together. It also restarts an independently unavailable EdgeRIC and,
when passwordless SSH is configured, the remote MEC.
MEC media/drain stalls restart the MEC attempt without restarting a healthy
gNB. When RAN recovery is required, the hook recreates the gNB container rather
than retaining process or network-namespace state with `docker restart`.
At video end, completely received access units receive a short decoder grace
period. Units that still produce no decoded frame become explicit
`decode_incomplete_after_video_end` outcomes, allowing ordered tracking to
advance while the longer GPU/result drain remains available.
`--scenario-id` and `--limit` support pilots without creating a second manifest
or a separate checkpoint; a later full invocation skips pilot rows already valid.
An operator interrupt records the active attempt as interrupted, preserves
recovery evidence, and restarts the MEC so reconnecting UEs cannot receive the
abandoned assignment. Resuming the runner gives that scenario a new attempt ID.
A normally completed runner invocation disarms its final attempt through the
MEC control API, keeping resident workers warm and avoiding a restart.

Association loss invalidates the entire attempt, even if reassociation succeeds
before the next radio report. EdgeRIC retains the first loss per UE in its
existing reports; the MEC stops participating senders and drains outstanding
work before the runner retries with a new attempt ID. A reporting-source change
or prolonged reporting outage also invalidates an active attempt.

Before accepting a drained attempt, the runner calls `/api/scenario/finalize`.
The MEC requests one final association snapshot over the existing EdgeRIC RPC,
checks its identity, freshness, current mappings and retained losses, and saves
the confirmation with the attempt evidence. Snapshot creation at EdgeRIC defines
the association-monitoring endpoint; repeated finalization requests reuse that
snapshot. A failed confirmation cannot produce a valid attempt. This completion
check depends on draining, not on a particular media duration or frame count.

MEC awareness messages now include a process generation UUID. EdgeRIC accepts
a reset revision counter only from a new generation, replaces associations
from its authoritative snapshot, and rejects delayed messages from retired
generations. This allows MEC restart recovery even when `run_id` is fixed.

## Implemented collection controls

`config/mec.collection.yaml` validates one fixed candidate per enabled
application and exactly one CUDA stream at priority `-3`. Collection mode
bypasses radio/compute feasibility, heuristic candidate and priority choices,
periodic reselection, and suspension. It retains receiver, model, worker, and
input-profile checks.

Decoded frames enter the existing per-application deque at fixed priority.
Deadline expiration and tracking cutoffs are not execution gates. End-of-input
waits for frames, serialized tracking, durable result preparation, and result
enqueueing. Terminal status is ordered after queued frame results. Linux and
Android retain late-frame state until those results arrive.

At end-of-input, a received access unit that cannot produce a decoded frame is
returned as an explicit per-frame decode failure; an incomplete access unit is
returned as transport loss. These are channel/media outcomes rather than a
stuck MEC drain, so they do not wait for or trigger the collection watchdog.

The existing buffer configuration permits 192 pending decoded
frames and 512 MiB per video, a 192-frame tracking reorder allowance, and a
120-second drain watchdog. A hard limit or watchdog produces a failed outcome
and a `collection_run_invalid` event. These values require live peak-memory
and worst-case segmentation validation before the full campaign.

RAN reports now preserve explicit UL/DL MCS and BLER, PUSCH/PUCCH SNR,
latest and cumulative UL/DL PRB/TBS grants, frame/slot, RLC DL occupancy, and
direction-labelled MAC/RLC-interface byte totals. EdgeRIC writes local C-RNTI evidence and 100-ms grant deltas while
keeping BSR, CQI, and opaque HARQ state out of policy features. MEC results
write the selected candidate and bitrate directly, and 100-ms resource events
include per-stream host queues plus whole-device NVML utilization. Device
utilization does not measure individual CUDA-stream or kernel residency.

## Joined campaign export

Frame rows are selected from `[2 s, 7 s)` relative to the accepted attempt's
`release.start_monotonic_ns`, using `first_packet_monotonic_ns` from the same MEC
clock. Exactly 2 seconds is included and exactly 7 seconds is excluded. The
earliest successful MEC result send must also occur at or before 7 seconds,
matched by `result_id` within the same campaign/scenario/attempt. Missing sends
are counted as `missing_send_evidence`; later sends as `sent_after_cutoff`.
Selected frames retain their outcomes and later UE receipts. Failed results
remain eligible when both timing conditions are met. Frames
without a usable arrival timestamp are excluded and counted as `unknown_window`
in `validation.json`; loss rates calculated only from the exported frames can
therefore understate total loss. Exclusions are reported per attempt and overall.
An attempt without a usable MEC start timestamp cannot be exported; no media
frame-number or wall-clock fallback is used.

Full-attempt terminal counts are validated before filtering. Scenario/video
metadata and sent/received counts still describe the full eight-second attempt;
`full_attempt_frame_rows` and ingestion `counts` also describe the unfiltered
evidence. `frame_rows`, join statistics, and `collection_window` describe the
filtered dataset. Unrelated descriptors, sends, UE transmissions/receipts, and telemetry
are removed. Measurement intervals linked to retained frames keep their original
bounds even if they cross the selection boundary. Media events are restricted to
the same elapsed-time window. Raw source logs are never modified.

`tools/export_campaign_dataset.py` builds a canonical SQLite dataset from the
immutable campaign manifest/checkpoint plus MEC, EdgeRIC, and optional UE
evidence. Only the latest attempt marked `valid` enters the canonical frame
table; all rejected attempts remain in the raw logs. The export retains nested
radio and resource evidence as JSON and writes convenient CSV tables.

Frames have one-to-many bridge tables for RAN and MEC observation windows.
`frame_ran_features.csv` contains one row per frame and overlapping 100-ms RAN
window. `frame_mec_features.csv` contains one row per frame and overlapping MEC
resource window. `overlap_ns` supports weighted aggregation without pretending
that a frame maps to one slot or one utilization sample. RAN joins cover UE
transmission through MEC complete reception, or through the last received packet
for incomplete frames. MEC records the Unix reception endpoint in the receiver
callback alongside its monotonic timestamp. `ran_join_basis` identifies the
endpoint and any fallback: missing UE transmit timing uses descriptor arrival as
the start; older logs without reception endpoints retain descriptor-arrival joins.
An endpoint earlier than the start is labeled `invalid_timestamp_order` and is
not joined. MEC resource joins remain first-packet-to-result-ready intervals.

MEC resource reports include host-wide and per-logical-CPU utilization from
psutil on the existing 100-ms reporting schedule. The CPU object records its
actual measurement interval; the initial baseline and sampling errors are
explicitly invalid. `mec_resources.csv` and `frame_mec_features.csv` expose this
object as `cpu_json` alongside `gpu_json`. Older logs export JSON `null` for CPU
measurements. See [collection_output_files.md](collection_output_files.md) for
the fields and their interpretation.

After copying the gNB EdgeRIC evidence and Pixel/Linux UE evidence under a
local staging directory on the MEC Spark, run:

```bash
cd ~/mec-offload-ad/multi-ue

python3 tools/export_campaign_dataset.py \
  --campaign-dir runs/campaigns/aetheredge-fixed-policy-v1 \
  --mec-root runs \
  --edgeric-root runs/export-input/edgeric \
  --ue-log pixel1=runs/export-input/ue/pixel1-events.jsonl \
  --ue-log pixel2=runs/export-input/ue/pixel2-events.jsonl \
  --ue-log pixel3=runs/export-input/ue/pixel3-events.jsonl \
  --ue-log linux1=runs/export-input/ue/linux1-events.jsonl \
  --output runs/campaigns/aetheredge-fixed-policy-v1/dataset \
  --strict
```

`validation.json` records input hashes, counts, RAN join coverage, and any
valid scenario/UE whose frame rows do not equal the manifest frame count.
`dataset.sqlite3` is the canonical result; CSV files are derived views.

Summarize requested versus achieved encoded-payload throughput after export:

```bash
python3 tools/analyze_uplink_throughput.py \
  --database runs/campaigns/aetheredge-paired-per-ue-51prb-no-emulator-v2/dataset/dataset.sqlite3 \
  --output runs/campaigns/aetheredge-paired-per-ue-51prb-no-emulator-v2/dataset/uplink
```

The report uses the observed first-to-last frame interval. Per-stream evidence
comes from UE transmission logs when available and otherwise from MEC frame
descriptors. Aggregate scenario throughput uses the common MEC descriptor
arrival interval so streams from different device clocks can be added. These
are encoded application-payload rates and exclude RTP/UDP/IP and radio-layer
overhead. `uplink-throughput.md` and the accompanying CSV files retain sample
counts, percentiles, requested-rate deltas, and evidence coverage.

## Remaining work before collection

1. Keep EdgeRIC in shadow mode and verify at startup that no weight publisher
   controls OAI.
2. Calibrate requested emulator SINR against measured PUSCH/PUCCH SNR and BLER
   with pass-through and AWGN pilots.
3. Run a one-UE and four-UE pilot through the scenario runner, including one
   forced runner termination and resume, before starting all 2,664 scenarios.

## Failure recovery and control reconnection

Collection permits a control reconnect within one second only with the same IP.
The association identity is retained for that brief reconnect, while socket
ownership still changes generation. IP changes, a longer disconnect, or an
actual radio association loss invalidate the attempt. UE clients stop locally
when the disconnect grace expires and refuse to restart that attempt.
Existing control exchanges also detect a silent/unreachable MEC after two seconds
without replies; Android uses one clock-sync request per second in collection
mode. No separate probe stream is added.

After the first complete frame, each participating UE must continue delivering
complete frames at intervals shorter than one second. This watchdog is disabled
when MEC issues the normal stop command: subsequent silence is intentional and
the existing arrival/drain deadlines apply. Buffer overflow, result delivery
exceptions, worker execution failure/death, and recording failure invalidate
collection immediately; ordinary transport/decode measurement outcomes retain
the existing frame-count rules. Runner-detected errors call the attempt-specific
abort API before cleanup. Recovery-hook failures prevent another attempt from
starting until recovery succeeds.

The runner allows three recovery invocations without MEC confirming a scenario
start. Each recovery gets a chance to restore readiness and start an attempt;
if another recovery is needed, the runner records `campaign_aborted` and exits
with an error instead of invoking recovery a fourth time. Only a successful
scenario start resets this count, not passing preflight or preparing the UEs.
The count applies across scenarios during one runner process; existing
checkpoints and accepted data remain available when the runner is relaunched.

When recovery recreates the gNB, it first uses SSH to stop both Linux UEs and
aborts if either stop fails. After the gNB becomes healthy, it restarts each
existing `oai-nr-ue` container, waits for the tunnel address through the existing
route helper, then relaunches that host's supervisor. The destinations default to
`srk@130.127.199.100` (`ORIN_HOST` overrides it) and `oai@130.127.199.250`
(`DESKTOP_UE_HOST` overrides it; use `pc3-desktop-ue` for the desktop SSH alias).
Authentication must work noninteractively from the runner host to both UEs.
Each supervisor records its exact
argv and selected environment in `runs/softue-client-launch.json`; recovery can
also discover a running supervisor's argv. This preserves run-specific media,
alias, and log paths without guessing. If neither is available, recovery fails
and waits for an operator to launch the supervisor with the intended arguments.
No recovery action resets the campaign manifest or accepted evidence.
