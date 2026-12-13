import csv
import json

import pytest

import export_campaign_dataset as export
from frame_residence import RESIDENCE_COLUMNS, SPAN_COLUMNS, residence_fields


# Above float's exact integer range: reconstructed timestamps must stay integers.
BASE = 100_000_000_000_000_003


def measured_stage():
    return dict(
        first_packet_monotonic_ns=BASE,
        complete_reception_monotonic_ns=BASE + 20_000_000,
        decoded_monotonic_ns=BASE + 25_000_000,
        gpu_completion_observed_ns=BASE + 40_000_000,
        engine_result_polled_ns=BASE + 45_000_000,
        result_ready_monotonic_ns=BASE + 55_000_000,
        cuda_pipeline_s=.012,
        preprocess_s=.002,
        inference_s=.006,
        tracker_s=.008,
        # Original metrics must not be reused as the new accounting spans.
        decode_s=.999, postprocess_s=.999, result_prepare_s=.999,
        reorder_wait_s=.999,
    )


@pytest.mark.parametrize("application", ["detection", "segmentation", "tracking"])
def test_partition_is_contiguous_and_preserves_integer_timestamps(application):
    stage = measured_stage()
    original = dict(stage)
    result = residence_fields(application, stage, BASE + 60_000_000)
    assert stage == original
    assert result["mec_timing_status"] == "complete"
    assert json.loads(result["mec_timing_issues_json"]) == []
    assert result["preprocess_start_est_monotonic_ns"] == BASE + 28_000_000
    assert result["inference_start_est_monotonic_ns"] == BASE + 30_000_000
    assert result["inference_end_est_monotonic_ns"] == BASE + 36_000_000
    if application == "tracking":
        expected_ms = [20, 5, 3, 2, 6, 9, 2, 8, 5]
        assert result["tracker_start_est_monotonic_ns"] == BASE + 47_000_000
        assert result["mec_postprocess_end_monotonic_ns"] == stage["engine_result_polled_ns"]
    else:
        expected_ms = [20, 5, 3, 2, 6, 19, 0, 0, 5]
        assert result["tracker_start_est_monotonic_ns"] is None
        assert result["mec_postprocess_end_monotonic_ns"] == stage["result_ready_monotonic_ns"]
    assert [result[name] for name in SPAN_COLUMNS] == pytest.approx([v / 1000 for v in expected_ms])
    assert sum(result[name] for name in SPAN_COLUMNS) == pytest.approx(result["mec_residence_s"])
    assert result["mec_span_balance_ns"] == 0


def test_fractional_nanosecond_offsets_are_rounded_before_subtracting_host_times():
    stage = measured_stage()
    stage.update(cuda_pipeline_s=.0120000004, preprocess_s=.0020000006,
                 inference_s=.0060000004, tracker_s=.0080000006)
    result = residence_fields("tracking", stage, BASE + 60_000_000)
    assert result["preprocess_start_est_monotonic_ns"] == BASE + 28_000_000
    assert result["inference_start_est_monotonic_ns"] == BASE + 30_000_001
    assert result["inference_end_est_monotonic_ns"] == BASE + 36_000_001
    assert result["tracker_start_est_monotonic_ns"] == BASE + 46_999_999
    assert result["cuda_pipeline_s"] == stage["cuda_pipeline_s"]
    assert result["tracker_s"] == stage["tracker_s"]
    assert result["mec_span_balance_ns"] == 0


def test_failed_reception_keeps_partial_measurements_without_inventing_stages():
    stage = dict(first_packet_monotonic_ns=BASE, result_ready_monotonic_ns=BASE + 55_000_000)
    result = residence_fields("segmentation", stage, BASE + 60_000_000)
    assert result["mec_timing_status"] == "partial"
    assert all(result[name] is None for name in SPAN_COLUMNS[:6])
    assert result[SPAN_COLUMNS[6]] == result[SPAN_COLUMNS[7]] == 0
    assert result[SPAN_COLUMNS[8]] == .005
    assert result["mec_residence_s"] == .06
    assert result["mec_span_balance_ns"] is None
    assert result["preprocess_start_est_monotonic_ns"] is None
    stage["complete_reception_monotonic_ns"] = BASE + 20_000_000
    result = residence_fields("segmentation", stage, BASE + 60_000_000)
    assert result[SPAN_COLUMNS[0]] == .02
    assert result[SPAN_COLUMNS[1]] is None


@pytest.mark.parametrize("field,value,negative_span", [
    ("cuda_pipeline_s", .1, SPAN_COLUMNS[2]),
    ("tracker_s", .1, SPAN_COLUMNS[6]),
    ("complete_reception_monotonic_ns", BASE - 1, SPAN_COLUMNS[0]),
])
def test_invalid_order_is_reported_without_clamping(field, value, negative_span):
    stage = measured_stage()
    stage[field] = value
    result = residence_fields("tracking", stage, BASE + 60_000_000)
    assert result["mec_timing_status"] == "invalid"
    assert result[negative_span] < 0
    assert "negative:" + negative_span in json.loads(result["mec_timing_issues_json"])


def test_missing_and_inconsistent_cuda_measurements_are_not_complete():
    stage = measured_stage()
    del stage["cuda_pipeline_s"]
    result = residence_fields("detection", stage, BASE + 60_000_000)
    assert result["mec_timing_status"] == "partial"
    assert result["preprocess_start_est_monotonic_ns"] is None
    assert result[SPAN_COLUMNS[2]] is None
    assert result[SPAN_COLUMNS[3]] == .002  # Independently observed duration survives.
    stage["cuda_pipeline_s"] = .001
    result = residence_fields("detection", stage, BASE + 60_000_000)
    assert result["mec_timing_status"] == "invalid"
    assert "invalid:cuda_pipeline_shorter_than_preprocess_and_inference" in result["mec_timing_issues_json"]


def test_csv_contains_spans_sources_and_earliest_send_from_same_result(tmp_path):
    ctx = dict(campaign_id="c", scenario_id="s", attempt_id="a")
    stage = measured_stage()
    events = tmp_path / "events.jsonl"

    def send(rid, end, logged, **extra):
        return dict(ctx, type="send_attempt", message_type="frame_result", result_id=rid,
                    monotonic_ns=logged, stage_times={} if end is None else {"websocket_send_end_ns": end},
                    **extra)

    records = [
        send("r0", BASE + 80_000_000, BASE + 80_000_001),  # Replay appears first.
        send("r0", BASE + 60_000_000, BASE + 60_000_001),
        send("r0", BASE + 70_000_000, BASE + 70_000_001),
        dict(send("r0", 1, 2), campaign_id="other"),
        dict(send("r0", 1, 2), attempt_id="rejected"),
        send("r1", None, BASE + 60_000_001),  # Never borrow a replay's end time.
        send("r1", BASE + 80_000_000, BASE + 80_000_001),
    ]
    events.write_text("".join(json.dumps(r) + "\n" for r in records))
    jobs = tmp_path / "jobs.jsonl"
    jobs.write_text("".join(json.dumps(dict(ctx, type="frame_result", video_id="v", frame_id=i,
                                           result_id=f"r{i}", application="tracking", outcome="completed",
                                           stage_times=stage)) + "\n" for i in range(2)))
    originals = [events.read_bytes(), jobs.read_bytes()]
    db = export.create_database(tmp_path / "dataset.sqlite3")
    export.ingest_mec_events(db, [events], {("s", "a")})
    export.ingest_jobs(db, [jobs], {"s": dict(campaign_id="c", execution_index=0)},
                       {"s": ("valid", 1, "a")}, {}, {})
    export.export_table(db, "frames", tmp_path / "frames.csv")
    with (tmp_path / "frames.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    first, second = sorted(rows, key=lambda r: r["frame_id"])
    assert set(RESIDENCE_COLUMNS) <= first.keys()
    assert first["mec_send_monotonic_ns"] == str(BASE + 60_000_001)
    assert first["websocket_send_end_ns"] == str(BASE + 60_000_000)
    assert first["preprocess_start_est_monotonic_ns"] == str(BASE + 28_000_000)
    assert first["gpu_completion_observed_ns"] == str(stage["gpu_completion_observed_ns"])
    assert first["engine_result_polled_ns"] == str(stage["engine_result_polled_ns"])
    assert float(first["cuda_pipeline_s"]) == stage["cuda_pipeline_s"]
    assert float(first["preprocess_s"]) == stage["preprocess_s"]
    assert float(first["inference_s"]) == stage["inference_s"]
    assert float(first["tracker_s"]) == stage["tracker_s"]
    assert float(first["postprocess_s"]) == .999
    assert float(first[SPAN_COLUMNS[5]]) == .009
    assert first["mec_timing_status"] == "complete"
    assert first["mec_span_balance_ns"] == "0"
    assert json.loads(first["stage_times_json"]) == stage
    assert second["mec_timing_status"] == "partial"
    assert second["websocket_send_end_ns"] == second[SPAN_COLUMNS[8]] == ""
    assert second["mec_span_balance_ns"] == ""
    report = export.frame_summary(db)
    assert report["mec_timing_status_counts"] == {"complete": 1, "partial": 1}
    assert report["mec_residence_rule"] == "mec-nine-spans-observed-gpu-end-v1"
    db.close()
    assert [events.read_bytes(), jobs.read_bytes()] == originals
