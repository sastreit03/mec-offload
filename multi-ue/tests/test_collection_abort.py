import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from mec_server.config import load
from mec_server.engine import Engine, Video
from mec_ue.client import Client
from muApp_mec.runtime import Runtime


CONTEXT = dict(campaign_id="campaign", scenario_id="scenario", attempt_id="attempt")


def development_config(tmp_path):
    """Use catalog-compatible test settings without editing live YAML files."""
    root = Path(__file__).resolve().parents[1]
    settings = yaml.safe_load((root / "config/mec.development.yaml").read_text())
    catalog_path = root / "config/tasks.yaml"
    task_settings = yaml.safe_load(catalog_path.read_text())
    settings.update(catalog=str(catalog_path), profiles=str(root / "config/profiles.synthetic.yaml"),
                    fps=task_settings["fps"], gop_frames=task_settings["gop_frames"])
    config_path = tmp_path / "mec.test.yaml"
    config_path.write_text(yaml.safe_dump(settings))
    return load(config_path)


@pytest.fixture
def armed(tmp_path):
    cfg, catalog, profiles = development_config(tmp_path)
    cfg.mode = "collection"
    cfg.runs_dir = str(tmp_path)
    engine = Engine(cfg, catalog, profiles)
    sent = []
    ue, _ = engine.hello(None, "12.1.1.2", sent.append)
    ue.alias = "pixel1"
    engine.arm_scenario(CONTEXT)
    engine.scenario_assignments = {"pixel1": {}}
    engine.scenario_report_source = "edge-a"
    async def barrier(message, timeout):
        assert message["type"] == "association_probe_barrier"
        return dict(status="probe_barrier", **CONTEXT, source_generation="edge-a",
                    evidence_errors=0, telemetry_errors={}, association_losses={},
                    mappings_valid=True, probes_idle=True)
    engine.rpc.call = barrier
    yield engine, ue, sent
    engine.record.close()


def report(ue, **extra):
    return dict(
        source_generation="edge-a", window_end_unix_ns=time.time_ns(),
        association_losses={}, metric_age_s=0.01, evidence_errors=0, telemetry_errors={},
        ues={ue.uid: dict(association_valid=True, connection_id=ue.connection_id, scheduling_counters_valid=True)},
        **extra,
    )


def test_recovered_association_still_aborts_and_fences_restart(armed):
    async def exercise():
        engine, ue, sent = armed
        video = Video("v", ue.uid, "detection", 1, 0, state="ACTIVE")
        engine.videos["v"] = video
        ue.active_video = "v"
        r = report(ue)
        r["association_losses"] = {ue.uid: dict(reason="lease_expired")}
        engine.check_scenario_radio(r)
        assert engine.scenario_error["reason"] == "association_lost"
        assert video.input_closed and video.state == "DRAINING"
        assert any(m["type"] == "scenario_abort" for m in sent)
        first = dict(engine.scenario_error)
        engine.check_scenario_radio(report(ue))
        assert engine.scenario_error == first
        with pytest.raises(ValueError, match="scenario_invalid"):
            await engine.start_scenario(CONTEXT)
        response = await engine.start_video(ue, dict(client_seq=1))
        assert response["reason"] == "scenario_invalid"
        engine.send_scenario_context(ue)
        assert sent[-1]["type"] == "scenario_abort"
        engine.receive_descriptor(SimpleNamespace(), 0)
        engine.decoded(SimpleNamespace(), None, 0)
        # Physical GPU work must settle before the next attempt can arm.
        video.state = "FAILED"
        engine.inflight[("v", 0)] = {}
        assert not engine.idle()
        engine.inflight.clear()
        video.tracker_busy = True
        assert not engine.idle()
        video.tracker_busy = False
        engine.disarm_scenario(CONTEXT)
        engine.arm_scenario(dict(CONTEXT, attempt_id="retry"))
        assert engine.scenario_error is None
    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["source", "missing", "connection", "protocol", "timeout"])
def test_association_coverage_failures_abort(armed, failure):
    engine, ue, _ = armed
    r = report(ue)
    if failure == "source":
        r["source_generation"] = "edge-b"
    elif failure == "missing":
        r["ues"] = {}
    elif failure == "connection":
        r["ues"][ue.uid]["connection_id"] = "old"
    elif failure == "protocol":
        del r["association_losses"]
    else:
        engine.scenario_report_at = time.monotonic() - 100
        engine.check_scenario_report_timeout()
    engine.check_scenario_radio(r)
    assert engine.scenario_error is not None


def test_unassigned_loss_does_not_abort(armed):
    engine, ue, _ = armed
    r = report(ue)
    r["association_losses"] = {"other": dict(reason="missing")}
    engine.check_scenario_radio(r)
    assert engine.scenario_error is None


def test_abort_notice_sent_once_per_connection_and_only_to_participants(armed):
    engine, ue, sent = armed
    engine.invalidate_scenario("association_lost")
    count = lambda: sum(m["type"] == "scenario_abort" for m in sent)
    assert count() == 1
    for _ in range(3):
        engine.send_scenario_context(ue)
    assert count() == 1

    # A reconnect must receive the abort even though the old socket did.
    ue.generation += 1
    ue.connected = False
    engine.send_scenario_context(ue)
    assert count() == 1
    ue.connected = True
    engine.send_scenario_context(ue)
    assert count() == 2
    ue.alias = "not-in-this-scenario"
    engine.send_scenario_context(ue)
    assert count() == 2


def test_linux_abort_stops_media_without_disconnecting_control():
    client = Client.__new__(Client)
    client.collection_mode = True
    for key, value in CONTEXT.items():
        setattr(client, key, value)
    stopped = []
    client.streamer = SimpleNamespace(stop=lambda: stopped.append(True))
    client.record = lambda *args, **kwargs: None
    client.abort_collection(dict(CONTEXT, attempt_id="old"))
    assert not stopped
    client.abort_collection(CONTEXT)
    assert stopped == [True]
    assert client.streamer is None and client.assignment is None
    assert client.aborted_attempt_id == CONTEXT["attempt_id"]


@pytest.mark.parametrize("failure", [None, "loss", "timeout", "source", "context", "stale", "during_rpc", "evidence"])
def test_finalization_confirms_retained_history_before_accepting(armed, tmp_path, failure):
    async def exercise():
        engine, ue, _ = armed
        engine.scenario_start_unix_ns = time.time_ns() - 1_000_000_000
        engine.scenario_videos = {ue.alias: "v"}
        engine.scenario_stop_sent = True
        engine.videos["v"] = Video("v", ue.uid, "detection", 1, 0, state="COMPLETED", frame_counts_validated=True)
        root = Path(__file__).resolve().parents[1]
        cfg = yaml.safe_load((root / "config/edgeric.shadow.yaml").read_text())
        cfg["runs_dir"] = str(tmp_path / "edge")
        edge = Runtime(cfg)
        sync = dict(
            schema_version=1, type="sync", run_id=engine.cfg.run_id,
            awareness_generation=engine.awareness_generation, awareness_revision=1,
            associations=[dict(ue_id=ue.uid, connection_id=ue.connection_id, ip=ue.ip)],
            sessions=[], **CONTEXT,
        )
        await edge.exchange(sync)
        engine.scenario_report_source = edge.source
        b = edge.associations.bindings[ue.uid]
        b.rnti = 100
        b.revalidate_at = b.valid_until = time.monotonic() + 100
        edge.metrics = {100: {"scheduling_counters_valid": True}}
        written = []
        original_append = edge._append
        def append(data):
            if failure == "evidence":
                raise OSError("disk full")
            original_append(data)
            written.append(data["type"])
        edge._append = append
        writer = asyncio.create_task(edge.writer())
        edge.latest_metric = time.monotonic()
        if failure == "loss":
            # Loss and recovery both occur before the next periodic report.
            edge.associations.invalidate(ue.uid, "brief_loss")
            b.rnti = 100
            b.revalidate_at = b.valid_until = time.monotonic() + 100
        elif failure == "source":
            engine.scenario_report_source = "retired-source"
        elif failure == "stale":
            edge.latest_metric -= 10
        calls = []

        async def call(message, timeout):
            calls.append(message)
            if failure == "timeout":
                raise TimeoutError("RPC timeout")
            result = await edge.exchange(message)
            if failure == "context":
                return dict(result, attempt_id="wrong")
            if failure == "during_rpc":
                engine.invalidate_scenario("association_lost")
            return result

        engine.rpc = SimpleNamespace(call=call)
        if failure:
            with pytest.raises(ValueError, match="scenario finalization failed"):
                await engine.finalize_scenario(CONTEXT)
            assert engine.scenario_error
            assert engine.scenario_finalization is None
        else:
            result = await engine.finalize_scenario(CONTEXT)
            assert result["status"] == "finalized"
            assert "association_finalized" in written
            assert edge.log_queue.empty()
            assert result["association_snapshot"]["association_losses"] == {}
            # Repeated calls are cheap and do not move the completion boundary.
            assert await engine.finalize_scenario(CONTEXT) == result
            assert len(calls) == 1
            edge.associations.invalidate(ue.uid, "after_completion")
            assert await edge.exchange(calls[0]) == result["association_snapshot"]
            engine.check_scenario_radio(dict(report(ue), association_losses={ue.uid: {}}))
            assert engine.scenario_error is None
            await edge.exchange(dict(sync, attempt_id="retry", awareness_revision=2))
            assert edge.association_finalization is None
            with pytest.raises(ValueError, match="scenario context mismatch"):
                await edge.exchange(calls[0])
    asyncio.run(exercise())


def test_finalize_requires_drained_work_and_matching_attempt(armed):
    async def exercise():
        engine, _, _ = armed
        with pytest.raises(ValueError, match="started and drained"):
            await engine.finalize_scenario(CONTEXT)
        with pytest.raises(ValueError, match="scenario_context_mismatch"):
            await engine.finalize_scenario(dict(CONTEXT, attempt_id="old"))
    asyncio.run(exercise())


def test_finalize_api_returns_conflict_for_unfinished_attempt(armed):
    from fastapi.testclient import TestClient
    from mec_server.app import create_app

    engine, _, _ = armed
    # No lifespan: exercise HTTP validation without starting GPU/UDP services.
    client = TestClient(create_app(engine))
    response = client.post("/api/scenario/finalize", json=CONTEXT)
    assert response.status_code == 409
    assert "started and drained" in response.json()["error"]
    client.close()


@pytest.mark.parametrize("failure", ["evidence", "stale", "counters", "history", "timestamp"])
def test_collection_integrity_failure_aborts(armed, failure):
    engine, ue, _ = armed
    r = report(ue)
    if failure == "evidence":
        r["evidence_errors"] = 1
    elif failure == "stale":
        r["metric_age_s"] = 0.3
    elif failure == "counters":
        r["ues"][ue.uid]["scheduling_counters_valid"] = False
    elif failure == "history":
        r["telemetry_errors"] = {ue.uid: "scheduling_counters_regressed"}
    else:
        r["window_end_unix_ns"] -= 1_000_000_000
    engine.check_scenario_radio(r)
    assert engine.scenario_error


@pytest.mark.parametrize("age_ns", [400_000_000, -400_000_000, 300_000_000])
def test_report_timestamp_failure_records_signed_age(armed, monkeypatch, age_ns):
    engine, ue, _ = armed
    checked = 1_800_000_000_000_000_000
    received = checked - 10_000_000
    r = dict(report(ue), sequence=42, window_end_unix_ns=checked - age_ns)
    monkeypatch.setattr("mec_server.engine.time.time_ns", lambda: checked)
    engine.check_scenario_radio(r, received_unix_ns=received)
    if age_ns == 300_000_000:
        assert engine.scenario_error is None  # Preserve the existing boundary.
        return
    error = engine.scenario_error
    assert error["reason"] == "gnb_telemetry_invalid"
    assert error["report_sequence"] == 42
    assert error["report_source_generation"] == "edge-a"
    assert error["report_window_end_unix_ns"] == checked - age_ns
    assert error["report_received_unix_ns"] == received
    assert error["report_checked_unix_ns"] == checked
    assert error["report_age_s"] == age_ns / 1e9
    assert error["report_age_at_receipt_s"] == (age_ns - 10_000_000) / 1e9
    assert error["stale_limit_s"] == 0.3
