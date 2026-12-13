#!/usr/bin/env python3
"""Evaluate UE receipts, applying campaign arrival/send selection when applicable."""

import argparse
from collections import Counter
import json
import hashlib
import sqlite3
from pathlib import Path
import numpy as np

from campaign_selection import SELECTION_RULE, selection_reason, send_evidence


def read_events(path):
    with Path(path).open() as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def context(event):
    return tuple(event.get(k) for k in ("campaign_id", "scenario_id", "attempt_id"))


def frame_key(event):
    return (*context(event), event.get("run_id"), event["video_id"], event["frame_id"])


def is_warmup(event):
    return event.get("purpose") == "warmup" or str(event.get("scenario_id", "")).startswith("warmup-")


def campaign_attempts(campaign_dir):
    """Read accepted attempts without modifying checkpoint or analysis outputs."""
    manifest_path = campaign_dir / "scenarios.jsonl"
    manifest = {s["scenario_id"]: s for s in read_events(manifest_path)}
    lock_path = campaign_dir / "manifest.lock.json"
    if lock_path.exists():
        lock = json.loads(lock_path.read_text())
        if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != lock["scenarios_sha256"]:
            raise ValueError("Manifest hash does not match its lock")
    attempts = {}
    with sqlite3.connect((campaign_dir / "state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        for sid, aid, evidence in db.execute(
            "SELECT scenario_id,attempt_id,evidence_json FROM scenarios WHERE status='valid'"
        ):
            if sid not in manifest or not aid:
                raise ValueError(f"Invalid checkpoint identity: {sid}/{aid}")
            ev = json.loads(evidence or "{}")
            start = ev.get("release", {}).get("start_monotonic_ns")
            if type(start) is not int or start < 0:
                raise ValueError(f"{sid}/{aid}: missing usable MEC start_monotonic_ns")
            run = ev.get("confirmation", {}).get("association_snapshot", {}).get("run_id")
            attempts[(manifest[sid]["campaign_id"], sid, aid)] = (start, run)
    if not attempts:
        raise ValueError("No valid scenarios in the checkpoint")
    return attempts


def accepted(event, attempts):
    if is_warmup(event) or context(event) not in attempts:
        return False
    expected = attempts[context(event)][1]
    if not event.get("run_id") or (expected is not None and event["run_id"] != expected):
        raise ValueError(f"{context(event)}: missing run ID or run ID conflicts with checkpoint")
    return True


def select_campaign_frames(frames, attempts, mec_root):
    """Select MEC jobs for the videos represented in this UE log."""
    videos = {key[:-1] for key in frames}
    contexts = {key[:3] for key in videos}
    sends = {}
    for event in read_events(mec_root / "events.jsonl"):
        if context(event) not in contexts or not accepted(event, attempts):
            continue
        send = send_evidence(event)
        if send is not None:
            rid, timestamp = send
            key = (*context(event), rid)
            sends[key] = min(timestamp, sends.get(key, timestamp))
    jobs = {}
    for job in read_events(mec_root / "jobs.jsonl"):
        if job.get("type") != "frame_result" or not accepted(job, attempts):
            continue
        key = frame_key(job)
        if key[:-1] not in videos:
            continue
        measurement = ((job.get("stage_times") or {}).get("first_packet_monotonic_ns"),
                       job.get("result_id"), job.get("outcome"))
        if key in jobs and jobs[key] != measurement:
            raise ValueError(f"Conflicting MEC job records: {key}")
        jobs[key] = measurement
    counts = Counter(selected=0, arrival_window=0, outside_window=0, unknown_window=0,
                     missing_send_evidence=0, sent_after_cutoff=0)
    selected = {}
    for key in frames.keys() | jobs.keys():
        arrival, rid, outcome = jobs.get(key, (None, None, None))
        sent = sends.get((*key[:3], rid))
        reason = selection_reason(attempts[key[:3]][0], arrival, rid, sent)
        if reason not in ("unknown_window", "outside_window"):
            counts["arrival_window"] += 1
        counts[reason] += 1
        if reason != "selected":
            continue
        frame = frames.get(key, {})
        if "transmitted" not in frame:
            raise ValueError(f"Selected frame missing UE transmission evidence: {key}")
        receipt = frame.get("receipt")
        if receipt and receipt.get("outcome") != outcome:
            raise ValueError(f"MEC/UE outcome mismatch: {key}")
        selected[key] = frame
    return selected, dict(counts)


def evaluate(path, campaign_dir=None, mec_root=None):
    path = Path(path).resolve()
    if campaign_dir is None:
        campaign_dir = next((p for p in path.parents if (p / "scenarios.jsonl").is_file()
                             and (p / "state.sqlite3").is_file()), None)
    campaign_dir = Path(campaign_dir).resolve() if campaign_dir is not None else None
    if mec_root is not None and campaign_dir is None:
        raise ValueError("--mec-root requires --campaign-dir or a log inside a campaign directory")
    attempts = campaign_attempts(campaign_dir) if campaign_dir is not None else None
    frames = {}
    admissions = []
    suspensions = 0
    for m in read_events(path):
        # Raw logs may include runner-managed warm-up before measured frames.
        if is_warmup(m):
            continue
        if attempts is not None:
            if not accepted(m, attempts):
                continue
        elif any(context(m)):
            raise ValueError("Campaign UE logs require checkpoint and MEC evidence; supply --campaign-dir")
        kind = m["type"]
        if kind == "admission_decision":
            admissions.append(bool(m["accepted"]))
        elif kind == "admission_denied":
            # Retain compatibility with logs produced before unified decisions.
            admissions.append(False)
        if kind == "suspension":
            suspensions += 1
        if "video_id" not in m or "frame_id" not in m:
            continue
        if kind not in ("transmitted", "result_receipt", "deadline_miss"):
            continue
        key = frame_key(m)
        f = frames.setdefault(key, {})
        if kind in ("transmitted", "result_receipt"):
            label, field = ("transmitted", "tx_mono_ns") if kind == "transmitted" else ("receipt", "receipt_mono_ns")
            if attempts is None:
                # Preserve the standalone evaluator's original reconciliation.
                if kind == "transmitted" or label not in f:
                    f[label] = m
                continue
            timestamp = m.get(field)
            if type(timestamp) is not int or timestamp < 0:
                raise ValueError(f"{key}: missing or invalid {field}")
            if label not in f or (timestamp is not None and
                                 (f[label].get(field) is None or timestamp < f[label][field])):
                f[label] = m
        elif kind == "deadline_miss":
            f["expired"] = True
    window_counts = None
    if attempts is not None:
        root = Path(mec_root) if mec_root is not None else campaign_dir / "diagnostics/mec"
        frames, window_counts = select_campaign_frames(frames, attempts, root)
    # Standalone logs retain every transmission; campaign logs use selected frames.
    tx = [f for f in frames.values() if "transmitted" in f]
    receipts = [f["receipt"] for f in tx if "receipt" in f]
    for f in tx:
        r = f.get("receipt")
        if r and r.get("receipt_mono_ns") is not None:
            r["latency_ns"] = r["receipt_mono_ns"] - f["transmitted"]["tx_mono_ns"]
            if attempts is not None and r["latency_ns"] < 0:
                raise ValueError("Negative UE latency")
            r["slo_success"] = (
                0 <= r["latency_ns"] <= 150_000_000 and r["outcome"] == "completed"
            )
    successes = sum(bool(f.get("receipt", {}).get("slo_success")) for f in tx)
    lat = [m["latency_ns"] / 1e6 for m in receipts if m.get("latency_ns") is not None]
    failures = Counter()
    for f in tx:
        receipt = f.get("receipt")
        if receipt and receipt.get("outcome") != "completed":
            failures[receipt.get("reason") or receipt["outcome"]] += 1
        elif not receipt:
            failures["missing_result"] += 1
        elif f.get("expired"):
            failures["ue_deadline_miss"] += 1
    result = dict(
        transmitted_frames=len(tx),
        received_results=len(receipts),
        slo_success_frames=successes,
        slo_compliance=successes / len(tx) if tx else None,
        missing_results=len(tx) - len(receipts),
        received_latency_ms={
            f"p{p}": float(np.percentile(lat, p)) for p in [50, 95, 99]
        }
        if lat
        else {},
        admission_attempts=len(admissions),
        admitted_sessions=sum(admissions),
        denied_attempt_events=len(admissions) - sum(admissions),
        admission_rate=sum(admissions) / len(admissions) if admissions else None,
        suspension_events=suspensions,
        failures_by_reason=dict(sorted(failures.items())),
        denominator="all transmitted frames excluding warmup",
        finalization="collect through last deadline + 5 seconds; later arrivals are amendments",
    )
    if attempts is not None:
        result.update(selection_rule=SELECTION_RULE, window_counts=window_counts,
                      campaign_directory=str(campaign_dir),
                      denominator="accepted valid attempts; MEC first RTP packet in [2,7) s and earliest successful MEC result send <=7 s relative to release; selected frames missing UE receipts fail; later UE receipts are retained")
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("ue_log")
    p.add_argument("--output")
    p.add_argument("--campaign-dir", help="Campaign checkpoint/manifest directory (auto-detected for logs inside it)")
    p.add_argument("--mec-root", help="Directory containing MEC jobs.jsonl and events.jsonl; defaults to CAMPAIGN/diagnostics/mec")
    a = p.parse_args()
    raw = json.dumps(evaluate(a.ue_log, a.campaign_dir, a.mec_root), indent=2)
    print(raw)
    if a.output:
        Path(a.output).write_text(raw + "\n")
