"""Disjoint MEC residence accounting from existing host and CUDA telemetry.

GPU and tracker boundaries are reconstructions, not observed execution times.
Round duration offsets to integer nanoseconds before combining them with host
timestamps, preserving precision even on hosts with long monotonic uptimes.
"""

import json
import math


RESIDENCE_RULE = "mec-nine-spans-observed-gpu-end-v1"
SPAN_COLUMNS = (
    "mec_span_1_reception_s",
    "mec_span_2_decode_s",
    "mec_span_3_queue_handoff_est_s",
    "mec_span_4_preprocess_s",
    "mec_span_5_inference_s",
    "mec_span_6_postprocess_handoff_est_s",
    "mec_span_7_reorder_overhead_est_s",
    "mec_span_8_tracking_s",
    "mec_span_9_result_preparation_send_s",
)
# Existing frame columns already contain first/complete reception, decoded,
# result-ready, preprocess_s, inference_s, and the successful send-event time.
RESIDENCE_COLUMNS = {
    "gpu_completion_observed_ns": "INTEGER",
    "engine_result_polled_ns": "INTEGER",
    "cuda_pipeline_s": "REAL",
    "tracker_s": "REAL",
    "websocket_send_end_ns": "INTEGER",
    "preprocess_start_est_monotonic_ns": "INTEGER",
    "inference_start_est_monotonic_ns": "INTEGER",
    "inference_end_est_monotonic_ns": "INTEGER",
    "tracker_start_est_monotonic_ns": "INTEGER",
    "mec_postprocess_end_monotonic_ns": "INTEGER",
    **{name: "REAL" for name in SPAN_COLUMNS},
    "mec_residence_s": "REAL",
    "mec_span_balance_ns": "INTEGER",
    "mec_timing_status": "TEXT",
    "mec_timing_issues_json": "TEXT",
}


def residence_fields(application, stage, send_end_ns, send_event_ns=None):
    """Return export columns without dropping frames or replacing missing stages.

    Non-tracking frames have zero spans 7/8 because those stages do not apply.
    Missing required measurements yield NULL spans; negative spans are retained
    and flagged, never clamped. Status describes accounting, not frame outcome.
    """
    result = dict.fromkeys(RESIDENCE_COLUMNS)
    for name in ("gpu_completion_observed_ns", "engine_result_polled_ns",
                 "cuda_pipeline_s", "tracker_s"):
        result[name] = stage.get(name)
    result["websocket_send_end_ns"] = send_end_ns
    issues = []

    def timestamp(name, value):
        if value is None:
            issues.append("missing:" + name)
        elif type(value) is not int or value < 0:
            issues.append("invalid:" + name)
        else:
            return value

    def duration_ns(name):
        value = stage.get(name)
        if value is None:
            issues.append("missing:" + name)
        elif (type(value) not in (int, float) or not math.isfinite(value)
              or value < 0 or not math.isfinite(value * 1e9)):
            issues.append("invalid:" + name)
        else:
            return round(value * 1e9)

    def difference(end, start):
        return end - start if end is not None and start is not None else None

    arrival, complete, decoded, ready, observed = (
        timestamp(name, stage.get(name)) for name in (
            "first_packet_monotonic_ns", "complete_reception_monotonic_ns",
            "decoded_monotonic_ns", "result_ready_monotonic_ns",
            "gpu_completion_observed_ns",
        )
    )
    sent = timestamp("websocket_send_end_ns", send_end_ns)
    if sent is not None and send_event_ns is not None and sent > send_event_ns:
        issues.append("invalid:websocket_send_end_after_send_event")
    pipeline, preprocess, inference = (
        duration_ns(name) for name in ("cuda_pipeline_s", "preprocess_s", "inference_s")
    )
    gpu_start = difference(observed, pipeline)
    inference_start = gpu_start + preprocess if gpu_start is not None and preprocess is not None else None
    inference_end = inference_start + inference if inference_start is not None and inference is not None else None
    result.update(preprocess_start_est_monotonic_ns=gpu_start,
                  inference_start_est_monotonic_ns=inference_start,
                  inference_end_est_monotonic_ns=inference_end)
    if all(v is not None for v in (pipeline, preprocess, inference)) and preprocess + inference > pipeline:
        issues.append("invalid:cuda_pipeline_shorter_than_preprocess_and_inference")

    if application == "tracking":
        post_end = timestamp("engine_result_polled_ns", stage.get("engine_result_polled_ns"))
        tracking = duration_ns("tracker_s")
        tracker_start = difference(ready, tracking)
        result["tracker_start_est_monotonic_ns"] = tracker_start
        reorder = difference(tracker_start, post_end)
    elif application in ("detection", "segmentation"):
        post_end = ready
        reorder = tracking = 0
    else:
        issues.append(("missing:" if application is None else "invalid:") + "application")
        post_end = reorder = tracking = None
    result["mec_postprocess_end_monotonic_ns"] = post_end
    if observed is not None and post_end is not None and observed > post_end:
        issues.append("invalid:gpu_completion_observed_after_postprocess_end")
    spans = (
        difference(complete, arrival), difference(decoded, complete),
        difference(gpu_start, decoded), preprocess, inference,
        difference(post_end, inference_end), reorder, tracking,
        difference(sent, ready),
    )
    for name, value in zip(SPAN_COLUMNS, spans):
        result[name] = value / 1e9 if value is not None else None
        if value is not None and value < 0:
            issues.append("negative:" + name)
    residence = difference(sent, arrival)
    result["mec_residence_s"] = residence / 1e9 if residence is not None else None
    if residence is not None and residence < 0:
        issues.append("negative:mec_residence_s")
    if residence is not None and all(v is not None for v in spans):
        result["mec_span_balance_ns"] = sum(spans) - residence
    result["mec_timing_status"] = (
        "invalid" if any(not issue.startswith("missing:") for issue in issues)
        else "partial" if issues else "complete"
    )
    result["mec_timing_issues_json"] = json.dumps(issues, separators=(",", ":"))
    return result
