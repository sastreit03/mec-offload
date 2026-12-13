"""Shared frame inclusion rules, using only the MEC's monotonic clock."""

SELECTION_RULE = "mec-arrival-[2,7)-send-by-7-v1"
ARRIVAL_START_NS = 2_000_000_000
ARRIVAL_END_NS = SEND_CUTOFF_NS = 7_000_000_000


def send_evidence(event):
    """Return successful frame-result send evidence (including replays).

    The server logs send_attempt only after the WebSocket send completes.
    Callers match by attempt and result_id and retain the earliest timestamp.
    """
    if event.get("type") != "send_attempt" or event.get("message_type") != "frame_result":
        return None
    rid, timestamp = event.get("result_id"), event.get("monotonic_ns")
    if not isinstance(rid, str) or not rid or type(timestamp) is not int or timestamp < 0:
        raise ValueError("Frame-result send event lacks valid result_id/monotonic_ns")
    return rid, timestamp


def selection_reason(start, arrival, result_id, sent):
    """Classify one frame from an accepted attempt; never substitute UE clocks."""
    if type(start) is not int or start < 0:
        raise ValueError("missing usable MEC start_monotonic_ns")
    if type(arrival) is not int or arrival < 0:
        return "unknown_window"
    if not start + ARRIVAL_START_NS <= arrival < start + ARRIVAL_END_NS:
        return "outside_window"
    if not isinstance(result_id, str) or not result_id:
        raise ValueError("MEC job lacks result_id required for send matching")
    if sent is None:
        return "missing_send_evidence"
    if type(sent) is not int or sent < 0:
        raise ValueError("invalid MEC send timestamp")
    if sent < arrival:
        raise ValueError("result send precedes first packet arrival")
    if sent > start + SEND_CUTOFF_NS:
        return "sent_after_cutoff"
    return "selected"
