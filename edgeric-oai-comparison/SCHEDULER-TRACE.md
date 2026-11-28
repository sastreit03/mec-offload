# Buffered scheduler tracing

Added October 19, 2026 to repaired OAI baseline
`0769d8df7817bba5cc40916b4002cc716709aead`. No allocation, weight-lifetime,
normalization, MCS, protocol, or producer-policy changes are included.

## Enable on a future gNB launch

Set this environment variable **in the gNB process/container**:

```bash
OAI_SCHED_TRACE_FILE=/path/to/writable/scheduler.csv
```

The directory must exist and be writable. For containers, use a bind-mounted
output directory to retain the file. Use a different file for each gNB process
and preferably each capture. The variable is read during EdgeRIC initialization;
leaving it unset or empty disables tracing. There is no live toggle. This work
has not restarted or reconfigured the deployed gNB.

The file is append-only CSV. Each process launch adds a comment with PID and
monotonic/realtime clock anchors, then a column header. Times in records are
`CLOCK_MONOTONIC` nanoseconds; the startup anchors allow approximate wall-clock
correlation. Ignore `#` comment lines when reading CSV; if reusing a file, handle
repeated headers as separate sessions. Local policy sequences restart with a new
process, so do not join policies across sessions using sequence alone.

## Records and interpretation

| `kind` | Meaning |
| --- | --- |
| 1 | Accepted combined policy; gives DL/UL entry counts. Empty directions are valid. |
| 2 | One normalized weight entry; shares the accepted policy's sequence and receive time. |
| 3 | One allocation candidate outcome: committed grant or rejection. |
| 4 | Queue/drop/I/O counters, emitted approximately every second and on clean shutdown. |

| Field | Meaning |
| --- | --- |
| `time_ns` | Policy/weight record creation or allocation-decision entry time; not OTA transmission time. |
| `policy_seq` | Local monotonically increasing acceptance number. Zero means the snapshot was cleared by an empty receive, or no policy has been accepted on that scheduler thread. |
| `receive_ns` | Time immediately after successful nonblocking receive, before decoding/validation. |
| `ran_index` | Controller-echoed index, kept separately from the local sequence; it is not an absolute radio-slot sequence. |
| `direction`, `rnti` | Direction 0=DL, 1=UL; policy-summary direction is -1. RNTI is decimal. |
| `frame`, `slot` | Frame/slot of the scheduler invocation. |
| `target_frame`, `target_slot` | Grant's transmission frame/slot. UL includes k2/NTN lookahead and frame wraparound. |
| `beam` | Data-beam index when available. UL retransmission helpers receive a map rather than its beam index, so report -1. |
| `weight_present`, `weight` | 1 plus normalized value if present; 0 and -1 if absent. Explicit zero is present. |
| `reference` | Fixed first-span DL or post-retransmission UL reference budget. -1 for HARQ, where weights do not cap grants, or if not yet calculated. |
| `free_span` | Free extent examined by the scheduler, not necessarily the entire free BWP run. DL new data and changed-TDA HARQ measure their full first span; UL new data stops at the physical budget; reused-TDA HARQ stops once the required span is found. No extra map scan is added for logging. |
| `remaining` | Remaining beam PRB budget before this allocation. |
| `quota` | `floor(weight × reference)` when a weight cap applies; -1 for missing weights, exemptions, or uncalculated values. |
| `cap` | Effective quota/physical cap before UL minimum-grant, transform and power adjustments. For exempt HARQ, records the observed physical bound instead. |
| `sizing_cap` | Cap passed toward final sizing after UL grant-minimum/transform/power adjustments; may be below `cap`. |
| `stage` | Last allocation step reached. Only stage 9 means committed. |
| `exemption` | 0=none, 1=HARQ retransmission, 2=due DL timing advance, 3=UL SR/inactivity. A present weight does not constrain exempt grants. |
| `retransmission` | 1 for HARQ, 0 for new data; retransmissions retain original-TBS requirements. |
| `rb_start`, `bwp_start` | BWP-relative grant start and absolute BWP start. |
| `prbs`, `tbs`, `mcs` | Final committed PRBs, TBS in bytes and MCS. Rejections have zero PRBs/TBS; their MCS may be a preselected candidate or -1. |
| `start_symbol`, `symbols` | Final grant's symbol start/count, including the actual reused/changed retransmission TDA. |
| `dl_entries`, `ul_entries` | Expected weight-entry counts for kind 1. |
| `queued`, `dropped`, `io_errors` | Cumulative counters sampled by the writer, not at the allocation timestamp. |

`stage`: 0=candidate, 1=beam, 2=budget, 3=TDA, 4=span,
5=cap/minimum, 6=sizing/validation, 7=CCE, 8=PUCCH, 9=committed.
A rejection stage describes where evaluation stopped, not an independent error
classification. The associated budgets/caps help explain the result. -1 means
unavailable or not applicable for limit/location fields, not zero resources.

Coverage includes every candidate entering the new-data PF allocation loops,
both retransmission helpers and retransmission beam failures before helper entry.
UEs excluded before allocation (for example UL failure, no eligible demand, or an
already exhausted overall UE limit in the ranking loop) are not grant decisions
and are not logged. SR/inactivity retains the scheduler's existing combined flag;
this trace does not infer which of the two originally triggered it.

For a committed row, first check `exemption`. If it is zero, `weight_present=1`
means a weight cap was considered, while 0 means OAI physical-limit fallback.
Compare `reference`, `quota`, `cap`, `sizing_cap` and final `prbs`; a cap is a
maximum, not a promised share. Match its `policy_seq` to kind 1/2 records to inspect
the full normalized policy. Invalid policy messages retain the previous snapshot
and sequence; an empty receive clears them. Logging does not alter these rules.

## Empty policy receive frequency (trace v2)

Trace v2 appends three columns to the existing CSV. They are populated only on
`kind=4` status rows, approximately once per second and at clean shutdown;
other kinds contain zero in these columns.

| Field | Meaning |
| --- | --- |
| `policy_receive_attempts` | Completed combined DL/UL policy receives while tracing is enabled; messages + empty receives. |
| `policy_receive_messages` | Receives returning a message, including malformed/rejected messages. This is not the accepted-policy count. |
| `policy_receive_empty` | Nonblocking receives returning no message; both weight maps follow the existing clearing behavior. |

For two successive status rows, compute differences in these cumulative counters:

- Empty percentage = `100 * delta(policy_receive_empty) / delta(policy_receive_attempts)`.
- Empty receives/second = `delta(policy_receive_empty) * 1e9 / delta(time_ns)`.
- If there are no attempts in the interval, the percentage is undefined, not zero.

Counters start at zero for each gNB process. Filter status intervals to the period
after EdgeRIC has started with corrected RNTIs when evaluating steady operation;
startup/discovery empty receives are included in the full-run totals. A combined
receive is counted once, not separately for UL, DL, each UE, or each grant. The
separate MCS receive socket is excluded. An exception thrown by receive is not a
completed receive and is not counted.

The producer performs one lock-free atomic increment per completed receive when
tracing is enabled, without enqueuing a per-receive record. Thus queue drops do
not lose these counts. The background writer samples the two counters separately
and derives attempts from their sum; samples have a small boundary skew during
concurrent receives and are not an exact atomic snapshot of a radio slot. Final
shutdown totals are exact once producers stop. File failures or abrupt termination
can still lose the latest unsaved totals. No weight lifetime or scheduling behavior
is changed.

An empty receive means **no message was queued when OAI checked**. It is useful
for measuring policy availability at the receive point, but does not establish
packet loss, sender-to-gNB latency, or violation of a specified delivery deadline.
Existing v1 captures cannot provide these counters retroactively. Rebuild the gNB
build/runtime images and recreate the gNB on the next planned run to enable v2;
no EdgeRIC rebuild or Compose change is needed.

## Buffering, loss and overhead

- A pre-touched, fixed-size queue holds 8,192 records. Producers make one atomic
  gate attempt, copy a fixed record, and return. They never spin, sleep, format
  CSV, allocate heap memory, or write files. Busy/full queues increment `dropped`.
- A background `SCHED_OTHER` thread drains bounded batches approximately every
  10 ms, writes buffered CSV and flushes approximately every second. No new
  per-grant console output is added; existing OAI/EdgeRIC diagnostics are unchanged.
- The writer counts file errors separately in `io_errors`. File-open/thread-start
  failures leave scheduling running. Counters can also be read through
  `ric_trace_counters()`, including when a failed output file cannot report them.
- `queued` counts successful enqueue operations, not durable disk writes.
  `dropped` counts queue contention/overflow loss. I/O errors mean file completeness
  is unknown; they are not an exact lost-record count. Nonzero drops or missing
  policy entries mean a capture is incomplete, not that the policy never arrived.
- Clean final shutdown drains and flushes the queue. Forced termination/crashes
  can lose buffered records; there is no per-record fsync. Shutdown joins the
  writer outside scheduling and can wait for storage. There is no automatic file
  rotation; select capture duration/storage accordingly.
- Tracing is opt-in and adds timestamp, read-only weight lookup and queue-copy work
  when enabled. Disabling it skips those lookups/timestamps but leaves lightweight
  instrumentation checks. No zero-overhead or 0.5-ms deadline claim is made.
  The policy context is scheduler-thread-local, matching the existing shared
  receive followed by UL/DL scheduling on that thread. The queue supports multiple
  producers; this does not change the existing global EdgeRIC map ownership model.

## Source locations

All OAI paths below are relative to `gnb-core/ext/openairinterface5g/`:

| File | Change |
| --- | --- |
| `executables/edgeric/scheduler_trace.h` | C API, record layout, scope-exit logging macros. |
| `executables/edgeric/scheduler_trace.cpp` | Bounded queue, counters, background CSV writer and lifecycle. |
| `executables/edgeric/CMakeLists.txt` | Build the trace source and link Threads. |
| `executables/edgeric/wrapper.cpp` | Start at initialization; drain at final destruction. |
| `executables/edgeric/edgeric.cpp` | Timestamp accepted receives; log normalized maps and track clearing. |
| `openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c` | DL candidate/rejection and committed-grant records. |
| `openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c` | UL records including future target frame/slot. |

## Validation

From the parent project root:

```bash
python3 edgeric-oai-comparison/tests/test_scheduler_trace.py
python3 edgeric-oai-comparison/tests/test_scheduler_repairs.py
python3 edgeric-oai-comparison/tests/test_adapter.py
python3 edgeric-oai-comparison/tests/test_telemetry.py

docker run --rm --network none \
  -v "$PWD/gnb-core/ext/openairinterface5g:/work:ro" \
  -v "$PWD/edgeric-oai-comparison/tests:/checks:ro" \
  --entrypoint python3 ran-build-cuda:edgeric-v1 /checks/check_build.py \
  > /tmp/oai-trace-build.log 2>&1
```

Passed: production-source scheduler tests with tracing off/on and normal/debug
occupancy checks; UBSan; source comparison confirming allocation logic is unchanged
when trace statements are removed; production adapter normalized-policy records;
queue FIFO, deterministic overflow/contention loss, concurrent producers, CSV
fields, missing/zero weights, UL target wraparound, open/write failures and clean
explicit/process-exit shutdown. External resource/config/transport dependencies
remain stubbed in the focused tests.

The disposable container compiled and linked `nr-softmodem` with saved SRK/CUDA
flags and the new source, and found no unresolved libraries. Existing
`nr-uesoftmodem`/`lte-softmodem` link checks also passed. A separate fresh CMake
configure/build/link validated the EdgeRIC target and its Threads dependency;
the smoke executable was not run. This is not a full fresh OAI image rebuild.
The pre-existing `conf_file.c.o` executable-stack warning remains.

No running service/image was changed, and no commit/push was performed. Live CSV
capture, sustained-load drop rate, and enabled-tracing latency remain unmeasured.

## Version 3: SR and UL demand evidence

The existing columns and kinds 1–4 retain their meanings. Version 3 appends
nullable integer detail columns; an empty CSV cell means **unavailable**, never
zero. The header declares v3. Readers must select columns by name and ignore
unknown kinds. `kind` is the event type; `subtype` and `outcome` are interpreted
within that event type, not globally.

On a **future** gNB launch, enable the additional records with:

```bash
export OAI_SCHED_TRACE_DETAIL=1
# Optional: one current RNTI, decimal or 0x-prefixed; omit for both UEs.
# export OAI_SCHED_TRACE_RNTI=0x9433
```

The gNB Compose service passes these variables to the process. Detail defaults
to off; the existing `OAI_SCHED_TRACE_FILE` capture remains enabled by its current
entrypoint. These variables are read at process initialization, not live. An
invalid nonempty RNTI filter disables detail and prints an error. The filter
applies only to detail kinds, not the existing allocation/policy records.
Rebuild the gNB image before enabling; no UE, MEC, or EdgeRIC application rebuild
is required for these OAI-local records. Recreating the gNB and its network
namespace also requires recreating the attached EdgeRIC container under the
existing deployment procedure. Do not restart a testbed just to inspect a CSV.

### Identity, timestamps, loss, and alignment

* `session_id` is this writer initialization's monotonic-nanosecond identifier;
  use it together with the file/process identity from the header. `ue_generation`
  is allocated when an OAI UE context is created. `tb_generation` identifies a
  new UL transport block and is retained through retransmissions. Join a TB by
  session, UE generation, and TB generation, not HARQ PID alone.
* `harq_pid`, `ndi`, `harq_round`, and existing `retransmission` distinguish
  initial transmissions from repeated attempts. `tb_generation=0` means no
  traced initial grant is known (for example a random-access PDU); do not join
  such records as one block. PHY does not access MAC-owned UE state: join SR
  events by session, RNTI, and extended occasion, then use MAC UE generation.
* Existing `frame,slot` are the scheduling decision occasion for grant records;
  `target_frame,target_slot` identify the expected PUSCH occasion. For SR/receive
  records, the occurrence frame/slot is used. `decision_ext_slot` and
  `target_ext_slot` extend the 1024-frame cycle using the scheduler's radio tick.
  They are radio-slot identifiers, **not host nanoseconds**. Extension selects
  the nearest cycle to the current scheduler tick, assuming events lie within
  half an SFN cycle. Scope: the existing single-gNB/single-numerology process;
  multi-instance/mixed-numerology use needs separate anchors.
* `time_ns` is record-entry CLOCK_MONOTONIC time. `counter_update_ns` is sampled
  immediately after the traced counter update/clamp; `sr_update_ns` follows an
  SR mutation. Enqueue order may differ from entry-time order because scoped
  records emit on function/block exit. Neither timestamp is an OTA timestamp.
* `producer_id` identifies a thread; its `producer_seq` advances **before every
  enqueue attempt**, including dropped attempts, across all kinds/UEs. Inspect
  sequences before filtering by UE, kind, or time. A gap marks incomplete
  evidence between surrounding records. Thread-final drops may have no following
  sequence number: inspect the aggregate counters too. Filtered-out detail events
  do not consume sequence numbers.
* Kind-4 status rows include `event_kind,event_dropped`; additional rows with
  `event_outcome,event_count` count detail attempts by kind/outcome, including
  dropped records. Outcome bucket 15 means absent/outside 0–14. Counters are
  process-wide; filter them by `event_kind`, not `rnti`. Counter snapshots are
  asynchronous observations, not an atomic snapshot of all producers.
* Once per second and at clean shutdown, status records contain a bracketed
  CLOCK_MONOTONIC/CLOCK_REALTIME sample: `clock_mono_ns` is the midpoint,
  `clock_real_ns` the sampled wall time, and `clock_bracket_ns` the local sampling
  interval width. `clock_maxerror_ns` and `clock_esterror_ns` are the kernel's
  reported wall-clock error estimates; `clock_synced` reflects its synchronization
  status. Blank means the query failed. This is **not** proof of cross-host
  synchronization. To align MEC N3 timestamps, retain the MEC clock synchronization
  state/error estimates too; account for both hosts' errors and sampling brackets.
  Do not make sub-millisecond causal claims when that uncertainty is unknown.

### Event definitions

| Kind | Event | Boundary and interpretation |
| --- | --- | --- |
| 5 | `sr_occasion` | Every periodic SR occasion actually evaluated after OAI's existing UE/configuration eligibility guards, including failed allocation. `sr_resource` is the configured list index; `pucch_resource` is the configured resource ID. Outcome 1=new allocation, 2=multiplexed existing entry, 3=active-entry mismatch, 4=PRBs unavailable. Mismatch records preserve `existing_frame,existing_slot,existing_resource,existing_harq_bits` and `entry_cleared=1`. `existing_resource` is the resource indicator/index. A second record with `subtype=1` marks NFAPI dispatch: outcome 5=handed to the future UL request, 6=request list full. On dispatch `pucch_resource` is the resource indicator and `pucch_format` is the actual configured format. Allocation alone does not prove dispatch or PHY observation. |
| 6 | `sr_phy_result` | Actual format-0/format-2 PHY decode completion when SR was expected. Includes actual `pucch_format`, `harq_bits`, and `sr_indication`. Format 0 includes `sr_confidence`, raw `ul_cqi`, `phy_snr_x10` and `phy_threshold_x10` (tenths of dB), `phy_noise_db`, and `phy_branch` (0/1/2 HARQ bits). Standalone SR also includes `phy_peak_x10` and its `phy_detection_threshold_x10`; multiplexed SR instead includes the selected `phy_decision_index`. Format 2 records decoder state in `outcome`; unused format-0 confidence/CQI fields are blank. The current runtime supports PUCCH formats 0 and 2; the format-1 simulator does not imply a runtime receive path. |
| 7 | `sr_mac_result` | SR-indication handling: outcome 0=not positive, 1=accepted, 2=confidence rejection, 3=CQI rejection, 4=format-2/3/4 SR unhandled. Records `sr_before,sr_after` and the predicates actually reached in the short-circuit acceptance expression. The raw CQI threshold is 148; `mac_cqi_threshold` is populated only when tested. A negative SR leaves confidence/CQI acceptance fields blank. The 2/3/4 handler records its raw UCI format field, which this tree sets to zero even for format 2; use the PHY/dispatch event for actual format. Unhandled does not imply negative SR. |
| 8 | `ul_decision` | Subtype 1=eligibility evaluation. Includes actual `estimated_before,outstanding_before,demand_bytes,has_data,sr_before,inactivity_slots,inactivity_threshold,high_inactivity,eligible`. Byte fields are bytes; inactivity values are radio slots. `demand_bytes=max(estimate-outstanding,0)`; zero demand does not imply a zero estimate. Every evaluation is emitted; no duplicate suppression (`repeat_count=1`, `last_evaluated_slot` retained). Subtype 2=committed grant: TBS, target, TB/HARQ identity, SR before/after clear, and outstanding-byte before/after update. New transmissions add the full TBS; retransmissions do not add it again. |
| 9 | `ul_accounting` | Subtype 3=RX, 4=data SDU, 5=BSR, 6=HARQ abort, 8=other parsed sub-PDU, 9=padding. All carry available UE/TB identity and counter snapshots. RX separates `pdu_bytes` from `byte_quantity` actually deducted. `crc_failed` reflects this MAC API's failed/no-SDU indication (`sduP==NULL`); it is not an independent raw PHY CRC measurement. `dtx` is OAI's local no-SDU/CQI classification, not proof that the UE was silent. CRC failure leaves decoded SDU/BSR fields blank. |

`ul_decision` subtype 10 records entry into PF UE candidate preparation, before
early exits: outcome 0=proceeded toward candidate selection, 1=UL failure,
2=no remaining UE budget, 3=DCI beam unavailable, 4=PUSCH beam unavailable,
5=retransmission branch (not proof of success), 6=no available HARQ process,
7=no eligible demand, 8=transmission interruption. Existing kind-3 records retain
the later allocation stage/rejection result. Combine them with the subtype-2
commit rather than treating eligibility or a retransmission branch as a grant.

For `ul_accounting`, `estimated_before/after` and `outstanding_before/after`
are snapshots around the local branch. `byte_quantity` is the quantity actually
used by that branch, not a normalized assumption about what should be charged.
`pdu_bytes`, grant `tbs`, and `sdu_bytes` remain separate. Data records include
`lcid` and `subpdu_ordinal` (zero-based). Outcome 0=ignored logical channel,
1=accepted where that branch reports forwarding; CCCH outcome may be unavailable.
An SDU's observed length alone does not identify its IP flow. HARQ abort outcome
1=feedback PID mismatch/max-round cleanup, 2=matching failed feedback at max round.
Padding quantity is the remaining PDU length including its padding subheader.

### BSR: preserve the encoded evidence

`bsr_type` retains the MAC LCID: 59=short truncated, 60=long truncated,
61=short, 62=long. `bsr_bitmap` is the raw long bitmap (or the short report's single
LCG bit). `bsr_size_count` is the count of size fields present. `bsr_index0` through
`bsr_index7` retain **encoded size-field order**, not implicit LCG IDs; absent
fields are blank and explicit index zero is numeric zero. The bounded trace
reader never reads beyond the decoded CE length.

For a complete long report or a short report, `bsr_present_bitmap` identifies
reported groups. For a partial long/truncated report it stays unavailable: do
not assign the existing size fields to the lowest set LCG IDs without validating
LCG selection/priorities. The bitmap indicates data availability for long
truncated BSR; it does not promise that every indicated LCG has a size field.
These distinctions follow [TS 38.321 §5.4.5 and §6.1.3.1](https://www.etsi.org/deliver/etsi_ts/138300_138399/138321/16.16.00_60/ts_138321v161600p.pdf).

`estimated_after` is **what the current OAI estimator actually applied**, separate
from the raw evidence. This implementation does not fix the estimator: the
existing long-BSR helper lacks a CE-length argument and iterates bitmap groups.
Thus its estimate for a partial long truncated BSR can depend on bytes beyond
that CE. Trace decoding is length-bounded; OAI's behavior is deliberately unchanged.
Likewise, the softUE LCG-counting issue is not changed. Compare actual BSR types,
not assumed Pixel/Linux behavior. Sub-PDU order can diagnose an unexpected
BSR/data sequence without promoting it to the primary hypothesis.

### Analyze and validate a future capture

```bash
python3 edgeric-oai-comparison/tools/summarize_ul_trace.py scheduler.csv --rnti 0x9433
# Optional half-open CLOCK_MONOTONIC window:
# --start-mono-ns START --end-mono-ns END
```

For an N3 UL silence exceeding 100 ms, first establish its mapping to RAN time
and uncertainty. Inspect producer gaps and drop-counter changes. Then reconstruct:

1. Each evaluated SR occasion: discarded, dispatched without observed PHY,
   PHY-negative, or PHY-positive/MAC-rejected/accepted. Missing PHY is a missing
   observation, not a synthesized negative indication.
2. Eligibility inputs, including positive estimate masked by outstanding bytes;
   follow both decision and PUSCH target occasions.
3. Each TB's initial grant, retransmissions, RX, SDU LCIDs, BSRs, and aborts. Do
   not count a retransmission as another addition to outstanding bytes.
4. Last user-plane-bearing reception before the gap and first after it. Small
   grants containing only control/padding are distinct from no grant. User-plane
   SDUs during N3 silence narrow the investigation but do not identify the flow.

The summary tool accepts older CSVs: absence of v3 events means unavailable
instrumentation, not a count of successfully observed zero SRs. Preserve the raw
CSV for transaction-level review. Tests cover a synthetic episode, SFN wrap,
loss identification, raw/truncated BSR bounds and nulls, and clock samples.
Historical v2 captures cannot satisfy the proposed new-record acceptance test;
a fresh authorized capture is required. No radio test or service restart is
performed by the build or tests.

Queue capacity remains 8192; no synchronous file writes or waiting for the writer
are added to PHY/MAC. Detail is potentially high volume, especially eligibility
records, so start with a short capture and inspect loss/CPU cost. Optional RNTI
filtering reduces that volume. The bounded queue can drop on capacity or producer
contention. A successful compile/unit test does not establish overhead on a live
radio workload. DL packet correlation and UE behavior changes are outside scope.

Validation commands (repository root):

```bash
python3 edgeric-oai-comparison/tests/test_scheduler_trace.py --runtime-only
ASAN_OPTIONS=detect_leaks=0 python3 edgeric-oai-comparison/tests/test_ul_demand_trace.py
python3 edgeric-oai-comparison/tests/test_scheduler_repairs.py
```

The historical full-file allocation comparison remains the default in
`test_scheduler_trace.py`; it already fails on the pre-existing DL edits in this
working tree. `--runtime-only` runs its queue, concurrency, serialization, file
error and shutdown tests independently; it does not claim that historical source
comparison passed. The production scheduler regression suite separately exercises
allocation behavior with tracing on/off. The gNB compile/link was checked in an
isolated build container; no image was tagged or deployed. Validation results are
retained under `multi-ue/runs/diagnostics/20261128-ul-demand-trace-build/`.

## November 28: preserve SR on UL retransmission commits

This is a separate, narrow behavior change following the instrumentation above.
`post_process_ulsch()` clears a pending SR only when the selected HARQ process
has round zero: committing a new transport block. A committed retransmission
preserves the flag. The check occurs before `disable_harq` handling can reset
HARQ state. Retransmission priority, allocation, byte accounting, and inactivity
updates are unchanged. A failed allocation still does not reach the commit path.

In kind-8/subtype-2 records, `sr_before` and `sr_after` now remain equal for
retransmissions. `sr_update_ns` is unavailable on those commits; it is populated
when the new-TB branch executes its clear. Historical v3 captures before this
change retain the old unconditional clear: v3 alone does not identify the
behavior. Retain the deployed image ID/source revision with every A/B capture.

Focused production-source regression:

```bash
python3 edgeric-oai-comparison/tests/test_ul_sr_commit.py
```

The test executes the actual commit prefix through HARQ selection and SR handling,
with list-operation stubs and the real trace writer. It covers pending/clear SR,
new TBs and HARQ rounds 1–3, automatic/preselected HARQ IDs, trace off/on, and the
sequence accepted SR → retransmission → new grant without another SR. It fails
against the pre-change source. Existing production allocation/retransmission
regressions are also run; this is not an over-the-air test.

For a future authorized A/B run, compare **accepted SR → first new-TB grant**,
particularly episodes where the first intervening grant is a retransmission.
Do not use accepted SR → next grant of either type as proof that fresh data was
served. Also inspect first successful reception, new-grant payload/BSR/padding,
and trace losses. Preserving a stale SR may cause an extra new grant. A small
LCID-4 MAC SDU alone does not prove IP payload: it may contain RLC control bytes.
No claim is made that this low-frequency behavior explains most Pixel latency
spikes. Rebuild/recreate the gNB at a planned deployment; no MEC/UE code changes
are required. This change has not been deployed or tested on live radio traffic.
