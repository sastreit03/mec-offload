"""Offline checks for reordered plan evidence at the MEC."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mec_contracts.rtp import Descriptor
from mec_server.engine import Engine, UE, Video
from mec_server.policies import HeuristicPriority


def plan(version, first_frame, boundary):
    return dict(
        candidate_id=f"candidate-{version}",
        config_version=version,
        plan_version=version,
        control_version=version,
        epoch_unix_ns=0,
        offset_frames=0,
        activation_cycle=version,
        boundary_unix_ns=boundary,
        first_frame_id=first_frame,
        fps=30,
        gop_frames=30,
    )


def descriptor(frame, version, tx_ns):
    return Descriptor(
        "video",
        1,
        frame,
        0,
        version,
        version,
        1,
        1000,
        tx_unix_ns=tx_ns,
        flags=8,
    )


def engine_with_plans():
    engine = Engine.__new__(Engine)
    engine.cfg = SimpleNamespace(
        max_clock_uncertainty_ns=1_000_000,
        allow_scheduled_throughput_estimate=False,
    )
    engine.frames = {}
    engine.residence = {}
    engine.record = Mock()
    engine.aware = Mock()
    engine.resolve_missing = Mock()
    engine.progress = {}
    engine.last_progress = {}
    engine.last_report = None
    engine.candidates = {
        f"candidate-{version}": dict(
            id=f"candidate-{version}",
            application="detection",
            model=f"model-{version}",
            bitrate_bps=1_000_000,
            input_hw=[640, 640],
            precision="fp16",
            residence_s=0.01,
            frame_bytes_I=1000,
            frame_bytes_P=100,
        )
        for version in (1, 2)
    }
    video = Video("video", "ue", "detection", 1, 0, state="ACTIVE")
    video.plans = {1: plan(1, 0, 1_000), 2: plan(2, 10, 2_000)}
    video.configs = {
        version: engine.candidates[f"candidate-{version}"] for version in (1, 2)
    }
    video.pending = video.plans[2]
    engine.videos = {video.vid: video}
    user = UE(video.uid, "token")
    user.network = SimpleNamespace(mu=0.01, observe=Mock(), propagate=Mock())
    engine.ues = {video.uid: user}
    return engine, video


def test_delayed_old_descriptor_does_not_roll_back_applied_plan():
    engine, video = engine_with_plans()
    engine.candidates["candidate-1"]["bitrate_bps"] = 500_000
    engine.candidates["candidate-2"]["bitrate_bps"] = 4_000_000
    engine.ues[video.uid].clock_uncertainty_ns = 0
    first = descriptor(0, 1, 1_000)
    engine.receive_descriptor(first, 1)
    engine.receive_descriptor(descriptor(10, 2, 2_000), 2)
    engine.receive_descriptor(descriptor(9, 1, 1_900), 3)

    assert video.applied["plan_version"] == 2
    assert engine.frames[("video", 9)].config["id"] == "candidate-1"
    # EdgeRIC also receives the latest applied state with the delayed frame.
    awareness = engine.aware.call_args.kwargs
    assert awareness["plan_version"] == 1
    assert awareness["applied_expectation"]["plan_version"] == 2
    assert awareness["network_deadline_unix_ns"] == 1_900 + 84_000_000
    assert awareness["applied_expectation"]["network_budget_ns"] == 105_000_000

    # The job record retains both network reception boundaries.
    assert engine.frames[("video", 0)].times["first_packet_monotonic_ns"] == 1
    engine.progress_event(first, 1000, True, 4)
    assert engine.frames[("video", 0)].times["complete_reception_monotonic_ns"] == 4


def test_old_plan_at_pending_boundary_marks_switch_unapplied():
    engine, video = engine_with_plans()
    engine.receive_descriptor(descriptor(0, 1, 1_000), 1)
    engine.receive_descriptor(descriptor(10, 1, 2_000), 2)

    assert video.applied["plan_version"] == 1
    assert video.pending is None
    engine.record.event.assert_any_call(
        "configuration_unapplied",
        video_id="video",
        frame_id=10,
        config_version=2,
        plan_version=2,
    )


@pytest.mark.parametrize(
    "bitrate_bps,expected_budget_ns",
    [
        (250_000, 84_000_000),
        (500_000, 84_000_000),
        (1_000_000, 91_000_000),
        (1_500_000, 94_500_000),
        (2_000_000, 98_000_000),
        (4_000_000, 105_000_000),
        (8_000_000, 105_000_000),
    ],
)
def test_predicted_and_actual_radio_deadlines_reserve_downlink_time(
    bitrate_bps, expected_budget_ns
):
    engine, video = engine_with_plans()
    engine.candidates["candidate-1"]["bitrate_bps"] = bitrate_bps
    engine.ues[video.uid].clock_uncertainty_ns = 0

    expectation = engine.expectation(video, video.plans[1], False)
    assert expectation["network_budget_ns"] == expected_budget_ns

    frame = descriptor(0, 1, 1_000)
    engine.receive_descriptor(frame, 1)
    awareness = engine.aware.call_args.kwargs
    expected_deadline = frame.tx_unix_ns + expected_budget_ns
    assert awareness["network_deadline_unix_ns"] == expected_deadline
    assert awareness["applied_expectation"]["network_budget_ns"] == expected_budget_ns
    assert awareness["clock_valid"] is True
    assert awareness["nonpositive_network_budget"] is False
    assert video.radio_frames[0]["network_deadline_unix_ns"] == expected_deadline
    assert engine.record.event.call_args.kwargs["network_deadline_unix_ns"] == expected_deadline

    stored_frame = engine.frames[(video.vid, 0)]
    expected_reserve_ns = 140_000_000 - expected_budget_ns
    assert stored_frame.downlink_reserve_s == expected_reserve_ns / 1e9
    engine.progress_event(frame, 1000, True, 5_000_000_000)
    # Retain the existing bitrate-scaled uplink filter and also reserve downlink.
    expected_uplink_ns = bitrate_bps * 10
    assert stored_frame.network_s == pytest.approx(expected_uplink_ns / 1e9)
    assert stored_frame.deadline_ns == (
        5_000_000_000 + 150_000_000 - expected_uplink_ns - expected_reserve_ns
    )


@pytest.mark.parametrize("uncertainty_ns,flags", [(None, 8), (1_000_001, 8), (0, 0)])
def test_downlink_reserve_keeps_actual_deadlines_clock_qualified(uncertainty_ns, flags):
    engine, video = engine_with_plans()
    engine.ues[video.uid].clock_uncertainty_ns = uncertainty_ns
    frame = replace(descriptor(0, 1, 1_000), flags=flags, tx_unix_ns=1_000 if flags else 0)

    engine.receive_descriptor(frame, 1)

    awareness = engine.aware.call_args.kwargs
    assert awareness["network_deadline_unix_ns"] is None
    assert awareness["clock_valid"] is False
    assert awareness["applied_expectation"]["network_budget_ns"] == 91_000_000
    assert video.radio_frames[0]["network_deadline_unix_ns"] is None


@pytest.mark.parametrize("residence_s,expected_budget_ns", [(0.15, 0), (0.16, -10_000_000)])
def test_downlink_reserve_preserves_exhausted_network_budgets(residence_s, expected_budget_ns):
    engine, video = engine_with_plans()
    engine.candidates["candidate-1"]["residence_s"] = residence_s
    engine.ues[video.uid].clock_uncertainty_ns = 0

    assert engine.expectation(video, video.plans[1], False)["network_budget_ns"] == expected_budget_ns
    frame = descriptor(0, 1, 1_000)
    engine.receive_descriptor(frame, 1)

    awareness = engine.aware.call_args.kwargs
    assert awareness["network_deadline_unix_ns"] == frame.tx_unix_ns + expected_budget_ns
    assert awareness["nonpositive_network_budget"] is True
    assert awareness["applied_expectation"]["network_budget_ns"] == expected_budget_ns
    assert engine.frames[(video.vid, 0)].downlink_reserve_s == 0


def configure_priority(engine):
    engine.quarantined = set()
    engine.priority = Mock(wraps=HeuristicPriority())
    engine.processing = Mock(return_value=0.02)
    engine.queue_history = SimpleNamespace(value=0.01)
    engine.workers = SimpleNamespace(submit=Mock(return_value=True))
    engine.inflight = {}
    engine.fail_frame = Mock()


def test_mec_deadline_and_priority_keep_the_advertised_frame_reserve(monkeypatch):
    engine, video = engine_with_plans()
    configure_priority(engine)
    engine.ues[video.uid].clock_uncertainty_ns = 0
    frame = descriptor(0, 1, 1_000)
    engine.receive_descriptor(frame, 1)
    assert engine.aware.call_args.kwargs["network_deadline_unix_ns"] == 91_001_000

    # Other completions may change the residence estimate while this frame arrives.
    residence = engine.residence_for(video, "candidate-1")
    for _ in range(10):
        residence.add(0.1)
    assert engine.expectation(video, video.plans[1], True)["network_budget_ns"] == 32_500_000
    engine.progress_event(frame, 1000, True, 5_000_000_000)

    stored_frame = engine.frames[(video.vid, 0)]
    assert stored_frame.downlink_reserve_s == 0.049
    assert stored_frame.deadline_ns == 5_091_000_000

    # It may change again before decoding; the original 49 ms reserve stays fixed.
    for _ in range(10):
        residence.add(0.14)
    monkeypatch.setattr("mec_server.engine.time.monotonic_ns", lambda: 5_010_000_000)
    engine.decoded(frame, None, 5_010_000_000)

    assert stored_frame.deadline_ns == 5_091_000_000
    assert engine.priority.propose.call_args.args == pytest.approx(
        (0.15, 0.059, 0.01, 0.01, 0.02)
    )
    assert stored_frame.priority == -3


@pytest.mark.parametrize(
    "waiting_ms,queue_ms,expected_priority",
    [(10, 10, -3), (50, 10, -5), (75, 10, None), (50, 50, -5)],
)
def test_downlink_reserve_changes_urgency_and_keeps_elapsed_waiting(
    monkeypatch, waiting_ms, queue_ms, expected_priority
):
    engine, video = engine_with_plans()
    configure_priority(engine)
    engine.queue_history.value = queue_ms / 1000
    frame = descriptor(0, 1, 1_000)
    engine.receive_descriptor(frame, 1)
    engine.progress_event(frame, 1000, True, 5_000_000_000)
    now_ns = 5_000_000_000 + waiting_ms * 1_000_000
    monkeypatch.setattr("mec_server.engine.time.monotonic_ns", lambda: now_ns)

    engine.decoded(frame, None, now_ns)

    stored_frame = engine.frames[(video.vid, 0)]
    assert stored_frame.priority == expected_priority
    assert stored_frame.deadline_ns == 5_091_000_000
    assert engine.priority.propose.call_args.args == pytest.approx(
        (0.15, 0.059, waiting_ms / 1000, queue_ms / 1000, 0.02)
    )
    decision = next(
        call.kwargs for call in engine.record.event.call_args_list
        if call.args[0] == "priority_decision"
    )
    assert decision["network_s"] == pytest.approx(0.01)
    assert decision["downlink_reserve_s"] == 0.049
    if expected_priority is None:
        engine.fail_frame.assert_called_once_with(video.vid, 0, "nonpositive_slack")
        engine.workers.submit.assert_not_called()
    else:
        engine.fail_frame.assert_not_called()
        assert engine.workers.submit.call_args.args[1] == expected_priority


def test_mec_deadline_can_expire_between_priority_and_submission(monkeypatch):
    engine, video = engine_with_plans()
    configure_priority(engine)
    frame = descriptor(0, 1, 1_000)
    engine.receive_descriptor(frame, 1)
    engine.progress_event(frame, 1000, True, 5_000_000_000)
    monkeypatch.setattr("mec_server.engine.time.monotonic_ns", lambda: 5_010_000_000)

    def delayed_priority(*args):
        priority = HeuristicPriority().propose(*args)
        monkeypatch.setattr("mec_server.engine.time.monotonic_ns", lambda: 5_091_000_000)
        return priority

    engine.priority.propose.side_effect = delayed_priority
    engine.decoded(frame, None, 5_010_000_000)

    engine.fail_frame.assert_called_once_with(video.vid, 0, "deadline_expired")
    engine.workers.submit.assert_not_called()


def test_collection_keeps_fixed_priority_even_after_reserved_deadline(monkeypatch):
    engine, video = engine_with_plans()
    configure_priority(engine)
    engine.cfg.mode = "collection"
    engine.cfg.priority_streams = (-3,)
    engine.scenario_error = None
    frame = descriptor(0, 1, 1_000)
    engine.receive_descriptor(frame, 1)
    engine.progress_event(frame, 1000, True, 5_000_000_000)
    monkeypatch.setattr("mec_server.engine.time.monotonic_ns", lambda: 5_200_000_000)

    engine.decoded(frame, None, 5_200_000_000)

    assert engine.frames[(video.vid, 0)].deadline_ns == 5_091_000_000
    assert engine.frames[(video.vid, 0)].priority == -3
    engine.priority.propose.assert_not_called()
    engine.fail_frame.assert_not_called()
    assert engine.workers.submit.call_args.args[1] == -3
