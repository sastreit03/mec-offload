import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
SPEC = importlib.util.spec_from_file_location(
    "run_campaign", ROOT / "tools/run_campaign.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_checkpoint_resumes_without_repeating_valid_scenario(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    scenario = {"scenario_id": "scenario-a", "execution_index": 0}
    state.register(scenario)
    state.start(scenario, "attempt-a")
    state.finish("scenario-a", "valid", evidence={"frames": 150})
    assert state.row("scenario-a") == ("valid", 1)

    reopened = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    assert reopened.row("scenario-a") == ("valid", 1)


def test_checkpoint_marks_only_running_attempt_interrupted(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    scenario = {"scenario_id": "scenario-a", "execution_index": 0}
    state.register(scenario)
    state.start(scenario, "attempt-a")
    reopened = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    assert reopened.row("scenario-a") == ("interrupted", 1)


def test_operator_stop_checkpoints_and_clears_armed_attempt(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    scenario = {"scenario_id": "scenario-a", "execution_index": 0}
    runner = MODULE.Runner(
        SimpleNamespace(output=str(tmp_path), max_attempts=3), [scenario], state
    )
    # Exercise interruption of a measured attempt after successful warm-up.
    runner.warmup_required = False
    runner.attempt = lambda *_: (_ for _ in ()).throw(
        MODULE.RunnerStopped("runner stopped")
    )
    runner.await_preflight = lambda *_: {}
    recovered = []
    runner.recover = lambda *args: recovered.append(args)

    runner.run()

    assert state.row("scenario-a") == ("interrupted", 1)
    assert len(recovered) == 1
    assert recovered[0][:2] == ("runner stopped", scenario)
    assert recovered[0][2].startswith("attempt-")


def test_completed_pilot_clears_final_assignment(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    scenario = {"scenario_id": "scenario-a", "execution_index": 0}
    runner = MODULE.Runner(
        SimpleNamespace(output=str(tmp_path), max_attempts=3), [scenario], state
    )
    runner.attempt = lambda *_: {"frames": 150}
    runner.await_preflight = lambda *_: {}
    disarmed = []
    runner.disarm = lambda *args: disarmed.append(args)
    recovered = []
    runner.recover = lambda *args: recovered.append(args)

    runner.run()

    assert state.row("scenario-a") == ("valid", 1)
    assert recovered == []
    assert len(disarmed) == 2
    assert disarmed[0][0]["purpose"] == "warmup"
    assert disarmed[1][0] == scenario
    assert disarmed[1][1].startswith("attempt-")


def test_warmup_before_first_pending_and_after_invalid_attempt(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest")
    scenarios = [dict(scenario_id=f"s{i}", execution_index=i, ues=[{"ue_alias": "linux1"}])
                 for i in range(3)]
    state.register(scenarios[0])
    state.start(scenarios[0], "previous")
    state.finish("s0", "valid")
    runner = MODULE.Runner(SimpleNamespace(output=str(tmp_path), max_attempts=3), scenarios, state)
    runner.await_preflight = lambda *_: {}
    calls = []
    disarmed = []
    runner.disarm = lambda s, a: disarmed.append(s["scenario_id"])
    failed = False
    def attempt(s, aid, before):
        nonlocal failed
        if s.get("purpose") == "warmup":
            assert s["ues"] == scenarios[1]["ues"]
            assert "execution_index" not in s
            assert s["stream_duration_s"] == 5
            assert state.row(s["scenario_id"]) is None
            calls.append("warmup")
        else:
            # Successful warm-up must have completed and disarmed first.
            assert disarmed[-1].startswith("warmup-")
            calls.append(s["scenario_id"])
            if not failed:
                failed = True
                raise RuntimeError("invalid radio")
        return {"drained": True}
    runner.attempt = attempt
    def retire(*_):
        runner.warmup_required = True
    runner.retire_failed_attempt = retire
    runner.run()
    assert calls == ["warmup", "s1", "warmup", "s1", "s2"]
    assert state.row("s0") == ("valid", 1)
    assert state.row("s1") == ("valid", 2)
    assert state.row("s2") == ("valid", 1)
    assert state.counts() == {"valid": 3}
    assert all("purpose" not in s for s in scenarios)


@pytest.mark.parametrize("stop", [False, True])
def test_unsuccessful_warmup_never_consumes_measurement_attempt(tmp_path, stop):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest")
    scenario = dict(scenario_id="s", execution_index=0)
    runner = MODULE.Runner(SimpleNamespace(output=str(tmp_path), max_attempts=2), [scenario], state)
    runner.await_preflight = lambda *_: {}
    calls = []
    cleaned = []
    runner.recover = lambda *args: cleaned.append(args)
    runner.retire_failed_attempt = lambda *args: cleaned.append(args)
    def attempt(s, *_):
        calls.append(s["scenario_id"])
        raise MODULE.RunnerStopped("stop") if stop else RuntimeError("drain failed")
    runner.attempt = attempt
    if stop:
        runner.run()
    else:
        with pytest.raises(SystemExit, match="warmup attempts exhausted"):
            runner.run()
    assert state.row("s") == ("pending", 0)
    assert len(calls) == (1 if stop else 2)
    assert len(set(calls)) == len(calls)
    assert len(cleaned) == len(calls)


def test_no_warmup_when_all_manifest_rows_are_valid(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest")
    scenario = dict(scenario_id="s", execution_index=0)
    state.register(scenario)
    state.start(scenario, "a")
    state.finish("s", "valid")
    runner = MODULE.Runner(SimpleNamespace(output=str(tmp_path), max_attempts=2), [scenario], state)
    runner.warmup = lambda *_: pytest.fail("no pending measurement")
    runner.disarm = lambda *_: None
    runner.run()


def test_recovery_between_warmup_and_measurement_requires_another_warmup(tmp_path):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest")
    runner = MODULE.Runner(SimpleNamespace(output=str(tmp_path), max_attempts=2),
                           [dict(scenario_id="s", execution_index=0)], state)
    order = []
    restarted = False
    def preflight(s):
        nonlocal restarted
        if not s.get("purpose") and not restarted:
            restarted = True
            runner.warmup_required = True  # Effect of recover() in await_preflight.
        return {}
    runner.await_preflight = preflight
    runner.attempt = lambda s, *_: order.append(s.get("purpose", "measurement")) or {}
    runner.disarm = lambda *_: None
    runner.run()
    assert order == ["warmup", "warmup", "measurement"]
    assert state.row("s") == ("valid", 1)


def test_association_failure_rejects_attempt_and_drains_without_restart(tmp_path, monkeypatch):
    context = dict(campaign_id="campaign", scenario_id="scenario", attempt_id="attempt")
    status = dict(scenario=context, scenario_error=dict(reason="association_lost"), scenario_idle=True)
    monkeypatch.setattr(MODULE, "http_json", lambda *_: status)
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest")
    runner = MODULE.Runner(SimpleNamespace(
        output=str(tmp_path), mec="http://mec", scenario_timeout=1, poll_interval=0,
    ), [], state)
    scenario = dict(campaign_id="campaign", scenario_id="scenario", ues=[])
    with pytest.raises(RuntimeError, match="collection scenario invalid") as error:
        runner.wait(scenario, "attempt")
    disarmed = []
    runner.disarm = lambda *args: disarmed.append(args)
    runner.recover = lambda *_: pytest.fail("healthy drained attempt must not restart services")
    runner.warmup_required = False
    runner.retire_failed_attempt(str(error.value), scenario, "attempt")
    assert disarmed == [(scenario, "attempt")]
    assert runner.warmup_required


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("purpose", ["measurement", "warmup"])
def test_attempt_requires_final_confirmation(tmp_path, monkeypatch, confirmed, purpose):
    context = dict(campaign_id="campaign", scenario_id="scenario", attempt_id="attempt")
    requests = []
    def http(_base, path, value):
        requests.append(path)
        if path.endswith("/arm"):
            assert value["purpose"] == purpose
            assert value["stream_duration_s"] == (5 if purpose == "warmup" else 8)
            return dict(status="armed")
        if path.endswith("/start"):
            assert "lead_s" not in value
            return dict(status="started", start_unix_ns=1, queue_loop_ns=1,
                        purpose=purpose, stream_duration_s=5 if purpose == "warmup" else 8)
        assert path.endswith("/finalize")
        return dict(context, status="finalized" if confirmed else "rejected")
    monkeypatch.setattr(MODULE, "http_json", http)
    runner = MODULE.Runner(SimpleNamespace(
        output=str(tmp_path), mec="http://mec",
    ), [], MODULE.State(tmp_path / "state.sqlite3", "manifest"))
    runner.select_channel = lambda _: None
    runner.await_assignment_ack = lambda *_: None
    runner.wait = lambda *_: dict(videos={})
    runner.recoveries_without_start = 3
    scenario = dict(campaign_id="campaign", scenario_id="scenario", ues=[], channel={}, purpose=purpose)
    if confirmed:
        result = runner.attempt(scenario, "attempt", dict(awareness_generation="mec"))
        assert result["confirmation"]["attempt_id"] == "attempt"
    else:
        with pytest.raises(RuntimeError, match="scenario finalization failed"):
            runner.attempt(scenario, "attempt", dict(awareness_generation="mec"))
    assert requests == ["/api/scenario/arm", "/api/scenario/start", "/api/scenario/finalize"]
    assert runner.recoveries_without_start == 0


def test_wait_fails_after_media_progress_stalls(tmp_path, monkeypatch):
    context = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "attempt_id": "attempt-a",
    }
    status = {
        "scenario": context,
        "ues": {
            "ue-a": {"alias": "pixel1", "connected": True},
        },
        "videos": {
            "video-a": {
                "ue_alias": "pixel1",
                "state": "ACTIVE",
                "counters": {"completed": 134, "dropped": 0, "failed": 0},
                "final_frame_id": None,
                "collection_error": None,
            }
        },
        "unresolved": 4,
    }
    monkeypatch.setattr(MODULE, "http_json", lambda *_: status)
    monkeypatch.setattr(MODULE.time, "sleep", lambda *_: None)
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path),
            mec="http://mec.test",
            scenario_timeout=1,
            stall_timeout=0.01,
            poll_interval=0,
        ),
        [],
        state,
    )
    scenario = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "ues": [
            {
                "ue_alias": "pixel1",
                "candidate_id": "candidate-a",
                "frame_count": 150,
            }
        ],
    }

    with pytest.raises(RuntimeError, match="scenario stalled"):
        runner.wait(scenario, "attempt-a")


def test_wait_detects_lost_gnb_channel_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(
        MODULE,
        "channel_request",
        lambda *_: (_ for _ in ()).throw(RuntimeError("controller unavailable")),
    )
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path),
            mec="http://mec.test",
            channel_endpoint="tcp://gnb.test:5560",
            scenario_timeout=10,
            stall_timeout=5,
            disconnect_grace=0,
            poll_interval=0,
        ),
        [],
        state,
    )
    scenario = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "ues": [],
    }

    with pytest.raises(RuntimeError, match="gNB channel controller unavailable"):
        runner.wait(scenario, "attempt-a", {"condition_id": "awgn-sinr20"})


def test_pass_through_requires_direct_loader(tmp_path, monkeypatch):
    monkeypatch.setattr(
        MODULE,
        "channel_request",
        lambda *_: {
            "source": "direct",
            "condition_id": "pass-through",
            "trace_sha256": "",
            "generation": 0,
        },
    )
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path), channel_endpoint="tcp://gnb.test:5560",
            trace_bank=str(tmp_path),
        ),
        [],
        state,
    )

    status = runner.select_channel(
        {"channel": {"condition_id": "pass-through"}}
    )
    assert status["source"] == "direct"


def test_wait_detects_required_ue_disconnect(tmp_path, monkeypatch):
    context = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "attempt_id": "attempt-a",
    }
    monkeypatch.setattr(
        MODULE,
        "http_json",
        lambda *_: {
            "scenario": context,
            "ues": {},
            "videos": {},
            "unresolved": 0,
        },
    )
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path),
            mec="http://mec.test",
            scenario_timeout=10,
            stall_timeout=5,
            disconnect_grace=0,
            poll_interval=0,
        ),
        [],
        state,
    )
    scenario = {
        **context,
        "ues": [
            {
                "ue_alias": "linux1",
                "candidate_id": "candidate-a",
                "frame_count": 150,
            }
        ],
    }

    with pytest.raises(RuntimeError, match="linux1"):
        runner.wait(scenario, "attempt-a")


def test_wait_allows_transient_ue_reconnect(tmp_path, monkeypatch):
    context = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "attempt_id": "attempt-a",
    }
    statuses = iter([
        {"scenario": context, "ues": {}, "videos": {}, "unresolved": 0},
        {
            "scenario": context,
            "ues": {"ue-a": {"alias": "pixel1", "connected": True}},
            "videos": {"video-a": {
                "ue_alias": "pixel1", "state": "COMPLETED",
                "candidate_id": "candidate-a", "final_frame_id": 0,
                "frame_counts_validated": True,
                "counters": {"completed": 1, "dropped": 0, "failed": 0},
                "collection_error": None,
            }},
            "unresolved": 0,
        },
    ])
    monkeypatch.setattr(MODULE, "http_json", lambda *_: next(statuses))
    monkeypatch.setattr(MODULE.time, "sleep", lambda *_: None)
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path), mec="http://mec.test", scenario_timeout=10,
            stall_timeout=5, disconnect_grace=10, poll_interval=0,
        ),
        [], state,
    )
    scenario = {
        **context,
        "ues": [{
            "ue_alias": "pixel1", "candidate_id": "candidate-a",
            "frame_count": 1,
        }],
    }

    result = runner.wait(scenario, "attempt-a")
    assert result["videos"]["video-a"]["state"] == "COMPLETED"


def test_wait_classifies_zero_frame_expiration_as_media_not_started(
    tmp_path, monkeypatch
):
    context = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "attempt_id": "attempt-a",
    }
    monkeypatch.setattr(
        MODULE,
        "http_json",
        lambda *_: {
            "scenario": context,
            "ues": {
                "ue-a": {"alias": "pixel1", "connected": True},
            },
            "videos": {
                "video-a": {
                    "ue_alias": "pixel1",
                    "state": "EXPIRED",
                    "candidate_id": "candidate-a",
                    "final_frame_id": None,
                    "counters": {"completed": 0, "dropped": 0, "failed": 0},
                    "collection_error": None,
                }
            },
            "unresolved": 0,
        },
    )
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path), mec="http://mec.test", scenario_timeout=10,
            stall_timeout=5, disconnect_grace=10, poll_interval=0,
        ),
        [], state,
    )
    scenario = {
        **context,
        "ues": [{
            "ue_alias": "pixel1", "candidate_id": "candidate-a",
            "frame_count": 150,
        }],
    }

    with pytest.raises(RuntimeError, match="pixel1: media never started"):
        runner.wait(scenario, "attempt-a")


def test_failed_attempt_cleanup_reason_requests_mec_reset(tmp_path, monkeypatch):
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(output=str(tmp_path), retry_delay=0, mec="http://mec", scenario_timeout=1), [], state
    )
    runner.disarm = lambda *_: (_ for _ in ()).throw(
        RuntimeError("POST /api/scenario/disarm failed (409): MEC must be idle")
    )
    recovered = []
    runner.recover = lambda *args: recovered.append(args)
    scenario = {"campaign_id": "campaign-a", "scenario_id": "scenario-a"}
    def http(_base, endpoint, payload=None):
        if endpoint.endswith("abort"):
            return {"status": "aborted"}
        return {"scenario": dict(campaign_id="campaign-a", scenario_id="scenario-a", attempt_id="attempt-a"),
                "scenario_idle": True}
    monkeypatch.setattr(MODULE, "http_json", http)
    runner.retire_failed_attempt("UE disconnected", scenario, "attempt-a")

    assert len(recovered) == 1
    assert "MEC must be idle" in recovered[0][0]


def test_assignment_ack_requires_every_expected_ue(tmp_path, monkeypatch):
    context = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "attempt_id": "attempt-a",
    }
    monkeypatch.setattr(
        MODULE,
        "http_json",
        lambda *_: {
            "scenario": context,
            "ues": {
                "ue-a": {
                    "alias": "pixel1",
                    "connected": True,
                    "scenario_acknowledged": True,
                },
                "ue-b": {
                    "alias": "linux1",
                    "connected": True,
                    "scenario_acknowledged": False,
                },
            },
        },
    )
    state = MODULE.State(tmp_path / "state.sqlite3", "manifest-a")
    runner = MODULE.Runner(
        SimpleNamespace(
            output=str(tmp_path),
            mec="http://mec.test",
            assignment_timeout=-1,
            poll_interval=0,
        ),
        [],
        state,
    )
    scenario = {
        "campaign_id": "campaign-a",
        "scenario_id": "scenario-a",
        "ues": [{"ue_alias": "pixel1"}, {"ue_alias": "linux1"}],
    }

    with pytest.raises(RuntimeError, match="linux1"):
        runner.await_assignment_ack(scenario, "attempt-a")


def test_failed_recovery_blocks_preflight_until_success(tmp_path, monkeypatch):
    import subprocess
    args = SimpleNamespace(output=str(tmp_path), recovery_hook=["recover"], recovery_timeout=1, retry_delay=0)
    runner = MODULE.Runner(args, [], MODULE.State(tmp_path / "state.sqlite3", "manifest"))
    def fail(*a, **k):
        raise subprocess.CalledProcessError(1, "recover")
    monkeypatch.setattr(MODULE.subprocess, "run", fail)
    runner.recover("gNB channel controller unavailable", {"scenario_id": "s"}, "a")
    with pytest.raises(RuntimeError, match="recovery incomplete"):
        runner.preflight({})
    monkeypatch.setattr(MODULE.subprocess, "run", lambda *a, **k: None)
    runner.recover("gNB channel controller unavailable", {"scenario_id": "s"}, "a")
    assert runner.recovery_error is None


@pytest.mark.parametrize("hook_fails", [False, True])
def test_preflight_aborts_after_three_recoveries(tmp_path, monkeypatch, hook_fails):
    import json
    import subprocess
    args = SimpleNamespace(output=str(tmp_path), recovery_hook=["recover"],
                           recovery_timeout=1, retry_delay=0,
                           preflight_timeout=0, poll_interval=0, max_attempts=3)
    scenario = {"scenario_id": "s", "execution_index": 0}
    runner = MODULE.Runner(args, [scenario], MODULE.State(tmp_path / "state.sqlite3", "manifest"))
    calls = []
    def hook(*a, **k):
        calls.append(a)
        if hook_fails:
            raise subprocess.CalledProcessError(1, "recover")
    monkeypatch.setattr(MODULE.subprocess, "run", hook)
    def unavailable(_):
        raise RuntimeError("UE aliases unavailable")
    runner.preflight = unavailable
    with pytest.raises(SystemExit, match="three recoveries"):
        runner.run()
    assert len(calls) == 3
    assert runner.state.row("s") == ("pending", 0)
    events = [json.loads(line) for line in runner.events.read_text().splitlines()]
    assert events[-1]["type"] == "campaign_aborted"


def test_failed_start_does_not_reset_recovery_count(tmp_path, monkeypatch):
    runner = MODULE.Runner(SimpleNamespace(output=str(tmp_path), mec="http://mec"), [],
                           MODULE.State(tmp_path / "state.sqlite3", "manifest"))
    runner.recoveries_without_start = 3
    runner.select_channel = lambda _: None
    runner.await_assignment_ack = lambda *_: None
    monkeypatch.setattr(MODULE, "http_json", lambda _base, path, value:
                        {"status": "armed" if path.endswith("/arm") else "failed"})
    scenario = dict(campaign_id="campaign", scenario_id="scenario", ues=[])
    with pytest.raises(RuntimeError, match="scenario start failed"):
        runner.attempt(scenario, "attempt", {})
    assert runner.recoveries_without_start == 3
