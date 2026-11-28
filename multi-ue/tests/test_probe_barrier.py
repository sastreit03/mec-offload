"""Association traffic must drain before release and remain frozen through playback."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from muApp_mec.runtime import Runtime
from muApp_mec.association import Associations
from mec_server.app import create_app
from test_association import config, exercise
from test_collection_abort import armed, CONTEXT, report
from test_collection_start import prepare


def test_active_probe_cannot_also_be_pending_and_stale_success_is_discarded():
    a = Associations(config())
    a.register('u', 'old', 'ip', 1)
    cmd = a.next_probe(1)
    a.register('u', 'new', 'ip2', 2)
    a.invalidate('u', 'retry')
    a.enqueue('u')
    assert not a.pending and a.next_probe(20) is None
    assert not a.command_current(cmd)
    a.complete('u', cmd['probe_id'])
    a.tick(20, {100})
    assert a.pending == ['u'] and a.valid('u', 20) is None
    new = a.next_probe(21)
    assert new['connection_id'] == 'new'


def test_loss_during_playback_is_latched_and_probe_deferred():
    losses = []
    a = Associations(config(), on_loss=lambda *v: losses.append(v))
    a.register('u', 'c', 'ip')
    now = exercise(a, 1)
    a.frozen = True
    a.tick(now + 1, set())
    assert len(losses) == 1 and losses[0][1] == 'radio_context_unverifiable'
    a.tick(now + 2, {100})
    assert a.valid('u', now + 2) is None
    assert a.pending == ['u'] and a.next_probe(now + 2) is None
    a.frozen = False
    assert a.next_probe(now + 3)


@pytest.mark.parametrize('dispatched', [False, True])
def test_edgeric_barrier_cancels_queued_but_waits_for_dispatched_probe(tmp_path, dispatched):
    async def run():
        cfg = yaml.safe_load((Path(__file__).parents[1]/'config/edgeric.shadow.yaml').read_text())
        cfg['runs_dir'] = str(tmp_path)
        rt = Runtime(cfg)
        identity = dict(ue_id='u', connection_id='c', ip='ip', connection_generation=1)
        base = dict(schema_version=1, run_id='r', awareness_generation='m', **CONTEXT)
        await rt.exchange(dict(base, type='sync', awareness_revision=1, associations=[identity], sessions=[]))
        now = time.monotonic()
        rt.metrics = {100: {}}
        rt.latest_metric = now
        cmd = rt.associations.next_probe(now)
        rt.probe_commands.append(cmd)
        rt.associations.probe['dispatched'] = dispatched
        # Advancing beyond the nominal finish alone is not completion evidence.
        rt.associations.probe['finish'] = now - 1
        req = dict(base, type='association_probe_barrier', participants=[identity])
        response = await rt.exchange(req)
        assert response['probes_idle'] is (not dispatched)
        assert not response['mappings_valid']
        assert rt.associations.frozen and not rt.probe_commands
        assert rt.associations.next_probe(now + 100) is None
        if dispatched:
            # Completion also travels in the barrier if a unary update was lost.
            response = await rt.exchange(dict(req, probe_completions={cmd['probe_id']: 'u'}))
            assert response['probes_idle'] and not response['mappings_valid']
    asyncio.run(run())


@pytest.mark.parametrize('fresh', [True, False])
def test_brief_reconnect_requires_fresh_verified_radio_continuity(armed, fresh):
    engine, _, _ = armed
    u, hello = engine.hello(None, '12.1.1.9', lambda _: None)
    old = u.connection_id
    engine.last_report = report(u)
    engine.report_received = time.monotonic() - (0 if fresh else 1)
    engine.disconnect(u.uid, u.generation)
    resumed, _ = engine.hello(hello['resume_token'], '12.1.1.9', lambda _: None)
    assert (resumed.connection_id == old) is fresh


def test_release_waits_for_actual_probe_ack(armed):
    async def run():
        engine, u, sent = armed
        prepare(engine, u)
        engine.probes_outstanding['p'] = dict(ue_id=u.uid)
        task = asyncio.create_task(engine.freeze_association_probes(CONTEXT, [u], {u.uid:u.generation}))
        await asyncio.sleep(.01)
        assert not task.done() and engine.probes_frozen
        assert not any(m['type'] == 'scenario_start' for m in sent)
        await engine.command(u, dict(type='probe_report', probe_id='p', completed=True))
        await asyncio.wait_for(task, 1)
        assert not engine.probes_outstanding
    asyncio.run(run())


def test_release_rejects_missing_mapping(armed):
    async def run():
        engine,u,_=armed
        original=engine.rpc.call
        async def invalid(*args):
            return dict(await original(*args), mappings_valid=False)
        engine.rpc.call=invalid
        with pytest.raises(ValueError, match='mappings unavailable'):
            await engine.freeze_association_probes(CONTEXT,[u],{u.uid:u.generation})
        assert engine.scenario_start_unix_ns is None
    asyncio.run(run())


@pytest.mark.parametrize("change", ["freeze", "socket_generation", "binding_generation", "already_matched"])
def test_websocket_discards_obsolete_queued_probe(armed, change):
    async def run():
        engine,_,_=armed
        q=asyncio.Queue(); sent=[]
        class Socket:
            headers={};client=SimpleNamespace(host='12.1.1.4')
            async def accept(self):pass
            async def send_text(self,v):sent.append(json.loads(v))
            async def receive_text(self):return await q.get()
            async def close(self,**kwargs):pass
        endpoint=next(r.endpoint for r in create_app(engine).routes if r.path=='/ws/ue')
        task=asyncio.create_task(endpoint(Socket()))
        await asyncio.sleep(0)
        u=engine.ues[sent[0]['ue_id']]
        cmd=dict(type='association_probe',ue_id=u.uid,probe_id='p',connection_id=u.connection_id,connection_generation=u.generation,generation=1)
        engine.last_report=dict(ues={u.uid:dict(mapping_generation=1,association_valid=False)})
        engine.probes_outstanding['p']=cmd
        u.sender(cmd)
        if change == "freeze":
            engine.probes_frozen=True
        elif change == "socket_generation":
            u.generation += 1
        elif change == "binding_generation":
            engine.last_report['ues'][u.uid]['mapping_generation'] = 2
        else:
            engine.last_report['ues'][u.uid]['association_valid'] = True
        await asyncio.sleep(.05)
        assert not any(m['type']=='association_probe' for m in sent)
        assert not engine.probes_outstanding
        task.cancel();await asyncio.gather(task,return_exceptions=True)
    asyncio.run(run())


def test_success_discards_duplicate_pending_work():
    a = Associations(config())
    a.register('u', 'c', 'ip')
    now = exercise(a, 1)
    a.pending.extend(['u', 'u'])  # old queued work cannot renew a verified mapping
    assert a.next_probe(now + 100) is None and a.pending == []


def test_socket_generation_fences_undispatched_command():
    a = Associations(config())
    a.register('u', 'c', 'ip', 1)
    cmd = a.next_probe(1)
    a.register('u', 'c', 'ip', 2)
    assert not a.command_current(cmd)


def test_linux_probe_ack_follows_socket_close_even_on_cancellation(monkeypatch):
    import threading
    from mec_ue.client import Client
    import mec_ue.client as module
    async def run():
        entered, finish = threading.Event(), threading.Event()
        closed=[]; messages=[]
        class Socket:
            def __enter__(self):return self
            def __exit__(self,*args):closed.append(True)
            def bind(self,*args):pass
            def connect(self,*args):
                entered.set()
                assert finish.wait(2)
        monkeypatch.setattr(module.socket,'socket',lambda *a:Socket())
        c=Client.__new__(Client)
        c.connection='c';c.uid='u';c.args=SimpleNamespace(source_ip='ip')
        c.record=lambda *a,**k:None
        async def send(value):
            assert closed
            messages.append(value)
        c.send=send
        task=asyncio.create_task(c.probe(dict(probe_id='p',endpoint=dict(host='h',port=1),pattern=[])))
        for _ in range(100):
            if entered.is_set():break
            await asyncio.sleep(.001)
        assert entered.is_set()
        task.cancel()
        await asyncio.sleep(.01)
        assert not messages
        finish.set()
        await asyncio.gather(task,return_exceptions=True)
        assert messages==[dict(type='probe_report',probe_id='p',completed=True)]
    asyncio.run(run())
