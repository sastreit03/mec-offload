import asyncio
import json
import time
from pathlib import Path

import pytest
import yaml

from mec_server.config import load
from mec_server.engine import Engine, Video
from mec_server.control import SendReceipt
from mec_server.recording import Recorder
from muApp_mec.runtime import Runtime
from muApp_mec.telemetry import Window
from test_collection_abort import development_config


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = {
    "campaign_id": "campaign-a",
    "scenario_id": "scenario-001",
    "attempt_id": "attempt-001",
}


@pytest.mark.parametrize("purpose", ["warmup", "measurement"])
@pytest.mark.parametrize("wrong_key", ["run_id", "campaign_id", "scenario_id", "attempt_id"])
def test_radio_reports_without_purpose_refresh_armed_watchdog(tmp_path, purpose, wrong_key):
    """Use the actual receive loop: checking radio health alone misses fencing bugs."""
    async def exercise():
        cfg, catalog, profiles = development_config(tmp_path)
        cfg.mode = "collection"
        cfg.runs_dir = str(tmp_path)
        engine = Engine(cfg, catalog, profiles)
        engine.arm_scenario(dict(CONTEXT, purpose=purpose))
        # A rejected report would leave this expired and invalidate the attempt.
        engine.scenario_report_at = time.monotonic() - 10
        stale_at = engine.scenario_report_at
        report = dict(CONTEXT, run_id=cfg.run_id, source_generation="edge-a",
                      sequence=1, association_losses={}, evidence_errors=0,
                      telemetry_errors={}, metric_age_s=0.0, ues={})

        async def stream(request):
            assert request["purpose"] == purpose
            yield dict(report, **{wrong_key: "wrong"})
            assert engine.last_report is None
            assert engine.scenario_report_at == stale_at
            # Match EdgeRIC's wire schema: no purpose field, but exact IDs.
            report["window_end_unix_ns"] = time.time_ns()
            yield report
            assert engine.last_report == report
            assert engine.scenario_report_at > stale_at
            engine.check_scenario_report_timeout()
            assert engine.scenario_error is None
            raise asyncio.CancelledError

        engine.rpc.stream = stream
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(engine.receive_reports(), timeout=1)
        finally:
            engine.record.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("sample_age,lease_left,valid", [
    (0.05, 30, True), (0.31, 30, False), (0.05, -1, True),
])
def test_attempt_change_preserves_real_radio_freshness(tmp_path, sample_age, lease_left, valid):
    async def exercise():
        config = yaml.safe_load((ROOT / "config/edgeric.shadow.yaml").read_text())
        config["runs_dir"] = str(tmp_path)
        runtime = Runtime(config)
        sync = dict(
            schema_version=1, type="sync", run_id="run-a",
            awareness_generation="mec-process-a", awareness_revision=1,
            associations=[dict(ue_id="u", connection_id="c", ip="12.1.1.2")],
            sessions=[], **CONTEXT,
        )
        await runtime.exchange(sync)
        now = 100.0
        binding = runtime.associations.bindings["u"]
        binding.rnti = 100
        binding.valid_until = now + lease_left
        runtime.metrics = {100: {}}
        runtime.latest_metric = now - sample_age
        runtime.window = Window(0, 100_000_000)
        runtime.latest_report = {"old_attempt": True}
        runtime.radio_counters[100] = {"old_attempt": True}
        await runtime.exchange(dict(sync, attempt_id="attempt-002", awareness_revision=2))
        assert runtime.latest_metric == now - sample_age
        assert runtime.window is None and runtime.latest_report is None
        assert runtime.radio_counters == {}
        # Exercise the interval before another gNB sample arrives.
        runtime.check_telemetry_freshness(now)
        runtime.associations.tick(
            now, set(runtime.metrics) if now - runtime.latest_metric < 0.3 else set()
        )
        assert bool(runtime.associations.valid("u", now)) is valid
        assert bool(runtime.association_losses) is (not valid)
        assert ("source" in runtime.telemetry_errors) is (sample_age >= 0.3)

    asyncio.run(exercise())


def test_edgeric_retains_loss_across_reassociation_reports_and_sync(tmp_path):
    async def exercise():
        config = yaml.safe_load((ROOT / "config/edgeric.shadow.yaml").read_text())
        config["runs_dir"] = str(tmp_path)
        runtime = Runtime(config)
        runtime.record_association_loss("u", "outside_attempt", 1)
        assert runtime.association_losses == {}
        sync = dict(
            schema_version=1, type="sync", run_id="run-a",
            awareness_generation="mec-process-a", awareness_revision=1,
            associations=[dict(ue_id="u", connection_id="c", ip="12.1.1.2")],
            sessions=[], **CONTEXT,
        )
        await runtime.exchange(sync)
        binding = runtime.associations.bindings["u"]
        binding.rnti = 100
        binding.valid_until = 1000
        runtime.associations.invalidate("u", "context_missing_or_lease_expired")
        loss = dict(runtime.association_losses["u"])
        assert loss["reason"] == "context_missing_or_lease_expired"
        assert loss["detected_unix_ns"] > 0

        # Recovery before any report must not hide the invalidation.
        binding.rnti = 100
        binding.valid_until = 1000
        for _ in range(2):
            runtime.window = Window(0, 100_000_000)
            runtime.publish(10)
            assert runtime.latest_report["ues"]["u"]["association_valid"]
            assert runtime.latest_report["association_losses"] == {"u": loss}
        runtime.associations.invalidate("u", "another_loss")
        assert runtime.association_losses == {"u": loss}
        await runtime.exchange(dict(sync, awareness_revision=2))
        assert runtime.association_losses == {"u": loss}

        # Removed bindings and rejected old contexts cannot erase evidence.
        await runtime.exchange(dict(sync, awareness_revision=3, associations=[]))
        runtime.window = Window(0, 100_000_000)
        runtime.publish(10)
        old_report = runtime.latest_report
        assert old_report["ues"] == {}
        assert old_report["association_losses"] == {"u": loss}
        await runtime.exchange(dict(sync, attempt_id="stale", awareness_revision=2))
        assert runtime.association_losses == {"u": loss}

        await runtime.exchange(dict(sync, attempt_id="attempt-002", awareness_revision=4))
        assert runtime.association_losses == {}
        assert old_report["association_losses"] == {"u": loss}
        runtime.window = Window(0, 100_000_000)
        runtime.publish(10)
        assert runtime.latest_report["association_losses"] == {}

        # A recreated Associations instance must retain its notification callback.
        await runtime.exchange(dict(
            sync, attempt_id="attempt-002", awareness_generation="mec-process-b",
        ))
        runtime.associations.bindings["u"].rnti = 100
        runtime.associations.invalidate("u", "ran_source_generation")
        assert runtime.association_losses["u"]["reason"] == "ran_source_generation"

    asyncio.run(exercise())


def test_recorder_freezes_context_when_record_is_enqueued(tmp_path):
    context = dict(CONTEXT)
    recorder = Recorder(tmp_path, lambda: dict(context))
    recorder.event("first")
    context["attempt_id"] = "attempt-002"
    recorder.event("second")
    recorder.close()

    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
    ]
    assert events[0]["attempt_id"] == "attempt-001"
    assert events[1]["attempt_id"] == "attempt-002"


def test_probe_receipt_with_campaign_context_is_logged(tmp_path):
    async def exercise():
        config = yaml.safe_load((ROOT / "config/edgeric.shadow.yaml").read_text())
        config["runs_dir"] = str(tmp_path)
        runtime = Runtime(config)
        base = dict(schema_version=1, run_id="run-a",
                    awareness_generation="mec-a", **CONTEXT)
        await runtime.exchange(dict(base, type="sync", awareness_revision=1,
                                    associations=[], sessions=[]))
        result = await runtime.exchange(dict(
            base, type="probe_receipt", ue_id="u", probe_id="probe",
            interval_index=0, bytes=1000,
        ))
        assert result["status"] == "ok"
        events = []
        while not runtime.log_queue.empty():
            events.append(runtime.log_queue.get_nowait())
        receipt = next(e for e in events if e["type"] == "probe_receipt")
        assert all(receipt[k] == v for k, v in CONTEXT.items())
        assert receipt["bytes"] == 1000
        assert runtime.log_errors == 0
    asyncio.run(exercise())


def test_collection_lifecycle_requires_armed_exact_context(tmp_path):
    cfg, catalog, profiles = development_config(tmp_path)
    cfg.mode = "collection"
    cfg.runs_dir = str(tmp_path)
    engine = Engine(cfg, catalog, profiles)
    try:
        with pytest.raises(ValueError, match="scenario_not_armed"):
            engine.validate_message_context({})
        assert engine.arm_scenario(CONTEXT)["status"] == "armed"
        engine.validate_message_context(CONTEXT)
        with pytest.raises(ValueError, match="scenario_context_mismatch"):
            engine.validate_message_context(dict(CONTEXT, attempt_id="wrong"))
        _, hello = engine.hello(None, "12.1.1.2", lambda _: None)
        assert {key: hello[key] for key in CONTEXT} == CONTEXT
        assert engine.disarm_scenario(CONTEXT)["status"] == "disarmed"
        assert engine.scenario is None
        assert engine.disarm_scenario(CONTEXT)["status"] == "already_disarmed"
    finally:
        engine.record.close()


def test_ue_acknowledges_exact_scenario_assignment(tmp_path):
    cfg, catalog, profiles = development_config(tmp_path)
    cfg.mode = "collection"
    cfg.runs_dir = str(tmp_path)
    engine = Engine(cfg, catalog, profiles)
    sent = []
    try:
        user, _ = engine.hello(None, "12.1.1.2", sent.append)
        asyncio.run(
            engine.command(
                user,
                {
                    "type": "association_update",
                    "ue_alias": "pixel1",
                    "ue_ip": "12.1.1.2",
                },
            )
        )
        candidate_id, candidate = next(iter(engine.candidates.items()))
        armed = dict(
            CONTEXT,
            ues=[
                {
                    "ue_alias": "pixel1",
                    "application": candidate["application"],
                    "candidate_id": candidate_id,
                    "bitrate_bps": candidate["bitrate_bps"],
                    "frame_count": 150,
                    "source_start_frame": 0,
                }
            ],
        )
        engine.arm_scenario(armed)
        assert user.scenario_ack is None
        engine.videos["prepared"] = Video("prepared", user.uid, "detection", 1, 0, state="AWAITING_DELIVERY")
        engine.scenario_videos[user.alias] = "prepared"
        response = asyncio.run(
            engine.command(user, {"type": "scenario_context_ack", "video_id": "prepared", **CONTEXT})
        )
        assert response["type"] == "scenario_context_acknowledged"
        assert user.scenario_ack == (CONTEXT["attempt_id"], user.generation, "pixel1")
        def sender(message):
            sent.append(message)
            if message["type"] == "scenario_start":
                receipt = SendReceipt()
                receipt.finish()
                return receipt
        user.sender = sender
        engine.scenario_report_source = "edge-test"
        async def barrier(message, timeout):
            assert message["type"] == "association_probe_barrier"
            return dict(status="probe_barrier", **CONTEXT, source_generation="edge-test",
                        evidence_errors=0, telemetry_errors={}, association_losses={},
                        probes_idle=True, mappings_valid=True)
        engine.rpc.call = barrier
        started = asyncio.run(engine.start_scenario(CONTEXT))
        assert started["status"] == "started"
        assert started["start_unix_ns"] > 0
        assert started["queue_loop_ns"] >= 0
        start_message = next(
            message for message in sent if message["type"] == "scenario_start"
        )
        assert "release_delay_ns" not in start_message
    finally:
        engine.record.close()


def test_edgeric_sync_stamps_events_with_context(tmp_path):
    async def exercise():
        config = yaml.safe_load((ROOT / "config/edgeric.shadow.yaml").read_text())
        config["runs_dir"] = str(tmp_path)
        runtime = Runtime(config)
        response = await runtime.exchange(
            dict(
                schema_version=1,
                type="sync",
                run_id="run-a",
                awareness_generation="mec-process-a",
                awareness_revision=1,
                associations=[],
                sessions=[],
                **CONTEXT,
            )
        )
        assert response["status"] == "synced"
        event = runtime.log_queue.get_nowait()
        assert {key: event[key] for key in CONTEXT} == CONTEXT
        stale = await runtime.exchange(
            dict(
                schema_version=1,
                type="sync",
                run_id="run-a",
                awareness_generation="mec-process-a",
                awareness_revision=0,
                associations=[],
                sessions=[],
                **dict(CONTEXT, attempt_id="stale-attempt"),
            )
        )
        assert stale["status"] == "stale"
        assert runtime.attempt_id == CONTEXT["attempt_id"]

    asyncio.run(exercise())


def test_edgeric_accepts_revision_reset_from_restarted_mec(tmp_path):
    async def exercise():
        config = yaml.safe_load((ROOT / "config/edgeric.shadow.yaml").read_text())
        config["runs_dir"] = str(tmp_path)
        runtime = Runtime(config)
        common = dict(
            schema_version=1,
            type="sync",
            run_id="fixed-run-id",
            sessions=[],
            **CONTEXT,
        )
        await runtime.exchange(
            dict(
                common,
                awareness_generation="old-process",
                awareness_revision=99,
                associations=[dict(ue_id="old", connection_id="a", ip="12.1.1.2")],
            )
        )
        response = await runtime.exchange(
            dict(
                common,
                awareness_generation="new-process",
                awareness_revision=0,
                associations=[dict(ue_id="new", connection_id="b", ip="12.1.1.3")],
            )
        )
        assert response["status"] == "synced"
        assert set(runtime.associations.bindings) == {"new"}
        assert runtime.sync_revision == 0
        runtime.associations.bindings["new"].rnti = 1234
        runtime.associations.bindings["new"].valid_until = 999999999.0
        await runtime.exchange(
            dict(
                common,
                awareness_generation="new-process",
                awareness_revision=1,
                associations=[
                    dict(ue_id="new", connection_id="b", ip="12.1.1.3")
                ],
            )
        )
        assert runtime.associations.bindings["new"].rnti == 1234
        delayed = await runtime.exchange(
            dict(
                common,
                awareness_generation="old-process",
                awareness_revision=100,
                associations=[],
            )
        )
        assert delayed["status"] == "stale_generation"
        assert set(runtime.associations.bindings) == {"new"}

    asyncio.run(exercise())
