import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from campaign_analyze import analyze, stats
from campaign_plot import ecdf


def jsonl(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(v)+'\n' for v in values))


@pytest.fixture
def campaign(tmp_path):
    scenarios=[];jobs=[];events={};states=[];sends=[]
    for index, aliases in enumerate([['pixel1'], ['pixel1','pixel2'], ['pixel1','linux1']]):
        sid=f's{index}';aid=f'a{index}'
        assignments=[dict(ue_alias=a,application='detection') for a in aliases]
        scenarios.append(dict(campaign_id='c',scenario_id=sid,ues=assignments))
        videos={}
        for alias in aliases:
            vid=f'{sid}-{alias}';videos[vid]=dict(ue_alias=alias,application='detection')
            for fid, offset in enumerate([1999999999,2000000000,6999999999,7000000000,None]):
                context=dict(campaign_id='c',scenario_id=sid,attempt_id=aid,run_id='run',video_id=vid,frame_id=fid, result_id=f'{sid}-{alias}-{fid}')
                sends.append(dict(context,type='send_attempt',message_type='frame_result',monotonic_ns=17*10**9))
                stage={} if offset is None else dict(first_packet_monotonic_ns=10**10+offset,decode_s=.002)
                outcome='failed' if fid==2 else 'completed'
                jobs.append(dict(context,type='frame_result',application='detection',outcome=outcome,stage_times=stage))
                events.setdefault(alias,[]).append(dict(context,type='transmitted',tx_mono_ns=10**9))
                if fid!=2:
                    events[alias].append(dict(context,type='result_receipt',receipt_mono_ns=1100000000,outcome=outcome))
                    if fid==1:  # A later replay must not replace the first receipt.
                        events[alias].append(dict(context,type='result_receipt',receipt_mono_ns=2000000000,outcome=outcome))
            # Invalid retry with same scenario/video/frame identity must be excluded.
            bad=dict(context,attempt_id='bad',frame_id=1)
            jobs.append(dict(bad,type='frame_result',application='detection',outcome='completed',stage_times={'first_packet_monotonic_ns':12000000000}))
            events[alias].append(dict(bad,type='transmitted',tx_mono_ns=1))
        ev=dict(release=dict(start_monotonic_ns=10**10),videos=videos,
                confirmation=dict(association_snapshot=dict(run_id='run')))
        states.append((sid,'valid',aid,json.dumps(ev)))
    scenarios.append(dict(campaign_id='c',scenario_id='pending',ues=[dict(ue_alias='absent',application='tracking')]))
    states.append(('pending','pending',None,'{}'))
    jsonl(tmp_path/'scenarios.jsonl',scenarios)
    (tmp_path/'manifest.lock.json').write_text(json.dumps(dict(scenarios_sha256=hashlib.sha256((tmp_path/'scenarios.jsonl').read_bytes()).hexdigest())))
    with sqlite3.connect(tmp_path/'state.sqlite3') as db:
        db.execute('CREATE TABLE scenarios (scenario_id TEXT, status TEXT, attempt_id TEXT, evidence_json TEXT)')
        db.executemany('INSERT INTO scenarios VALUES (?,?,?,?)',states)
    jsonl(tmp_path/'diagnostics/mec/jobs.jsonl',jobs)
    jsonl(tmp_path/'diagnostics/mec/events.jsonl',sends)
    for alias,records in events.items():
        family='orin' if alias=='linux1' else 'pixel'
        jsonl(tmp_path/f'diagnostics/{family}/{alias}/events.jsonl',records)
    return tmp_path


def test_valid_selection_window_membership_and_missing_receipts(campaign):
    result=analyze(campaign)
    assert result['selection_rule'] == 'mec-arrival-[2,7)-send-by-7-v1'
    assert len(result['groups'])==3  # Two distinct pairs are not collapsed.
    assert result['window_counts']==dict(selected=10,arrival_window=10,outside_window=10,unknown_window=5)
    assert result['duplicates_ignored']['result_receipt']==5
    assert len(result['attempts'])==3
    for group in result['groups'].values():
        st=group['overall'];n=group['ue_count']
        assert st['transmitted_frames']==2*n
        assert st['missing_results']==n
        assert st['slo_success_rate']==.5
        assert st['ue_latency_ms']==dict(samples=n,mean_ms=100,median_ms=100,p95_ms=100,p99_ms=100)
        assert st['mec_latency_breakdown_ms']['mec_decode']['samples']==2*n
        assert st['mec_latency_breakdown_ms']['mec_tracking']['samples']==0
    assert (campaign/'diagnostics/results/latency_summary.md').is_file()
    # Each Markdown table must have matching header, separator, and row widths.
    width = None
    for line in (campaign/'diagnostics/results/latency_summary.md').read_text().splitlines():
        if line.startswith('|'):
            if width is None:
                width = line.count('|')
            assert line.count('|') == width
        else:
            width = None


def test_missing_transmission_is_not_silently_excluded(campaign):
    p=campaign/'diagnostics/pixel/pixel1/events.jsonl'
    events=[json.loads(l) for l in p.read_text().splitlines()]
    jsonl(p,[e for e in events if not (e['type']=='transmitted' and e['scenario_id']=='s0' and e['frame_id']==1)])
    with pytest.raises(ValueError,match='missing UE transmission'):
        analyze(campaign)


def test_manifest_integrity(campaign):
    with (campaign/'scenarios.jsonl').open('a') as stream:stream.write('\n')
    with pytest.raises(ValueError,match='Manifest hash'):
        analyze(campaign)


def test_warmup_logs_do_not_change_dataset_or_slo(campaign):
    before = analyze(campaign)
    frames = (campaign / 'diagnostics/results/frames.csv').read_bytes()
    # Mix a complete warm-up's records into the same collected files. Its
    # arbitrarily large latency/failures must never enter plots or SLO counts.
    for path in (campaign / 'diagnostics').rglob('*.jsonl'):
        records = [json.loads(line) for line in path.read_text().splitlines()]
        warm = []
        for record in records:
            record.update(scenario_id='warmup-test', attempt_id='warmup-attempt', purpose='warmup')
            if record.get('type') == 'result_receipt':
                record.update(receipt_mono_ns=10**15, outcome='failed')
            warm.append(record)
        with path.open('a') as stream:
            stream.write(''.join(json.dumps(r) + '\n' for r in warm))
    after = analyze(campaign)
    assert after['groups'] == before['groups']
    assert after['window_counts'] == before['window_counts']
    assert (campaign / 'diagnostics/results/frames.csv').read_bytes() == frames


def test_statistics_and_ecdf():
    assert stats([None])==dict(samples=0,mean_ms=None,median_ms=None,p95_ms=None,p99_ms=None)
    s=stats([0,100]);assert s['median_ms']==50 and s['p95_ms']==95 and s['p99_ms']==99
    assert ecdf([3,1,1])==([1,1,1,3],[0,1/3,2/3,1])
    assert ecdf([])==([],[])


def test_send_cutoff_duplicates_context_and_late_receipt(campaign):
    p=campaign/'diagnostics/mec/events.jsonl'
    sends=[json.loads(l) for l in p.read_text().splitlines()]
    # s0 frame 1 is late; a different attempt's early send must not rescue it.
    for e in sends:
        if e['scenario_id']=='s0' and e['frame_id']==1:
            e['monotonic_ns']=17*10**9+1
            sends.append(dict(e,attempt_id='invalid',monotonic_ns=12*10**9))
            break
    # s1 pixel1 frame 1 has no send evidence; s1 pixel2 frame 1 has an
    # early send and a late replay. Preserve the early send regardless of order.
    sends=[e for e in sends if not (e['scenario_id']=='s1' and e['video_id']=='s1-pixel1' and e['frame_id']==1)]
    e=next(e for e in sends if e['scenario_id']=='s1' and e['video_id']=='s1-pixel2' and e['frame_id']==1)
    sends.insert(0,dict(e,monotonic_ns=20*10**9))
    jsonl(p,sends)
    # UE clock is independent: a receipt many seconds after its transmission is
    # still included if the corresponding MEC send met the cutoff.
    p=campaign/'diagnostics/pixel/pixel2/events.jsonl'
    events=[json.loads(l) for l in p.read_text().splitlines()]
    for e in events:
        if e['type']=='result_receipt': e['receipt_mono_ns']=30*10**9
    jsonl(p,events)
    result=analyze(campaign)
    assert result['window_counts']['selected']==8
    assert result['window_counts']['sent_after_cutoff']==1
    assert result['window_counts']['missing_send_evidence']==1
    group=next(g for g in result['groups'].values() if g['ue_aliases']==['pixel1','pixel2'])
    assert group['overall']['transmitted_frames']==3
    assert group['overall']['mec_latency_breakdown_ms']['mec_decode']['samples']==3
    assert group['per_ue']['pixel2']['ue_latency_ms']['mean_ms']==29000
    assert group['overall']['slo_success_rate']==0


def test_missing_mec_events_file_fails(campaign):
    (campaign/'diagnostics/mec/events.jsonl').unlink()
    with pytest.raises(FileNotFoundError): analyze(campaign)


def test_late_timings_join_first_send_and_missing_stays_missing(campaign):
    path = campaign/'diagnostics/mec/events.jsonl'
    events = [json.loads(line) for line in path.read_text().splitlines()]
    for event in events:
        event['stage_times'] = {'websocket_send_s': .002}
    first = events[1]
    events.append(dict(first, monotonic_ns=first['monotonic_ns']+100,
                       stage_times={'websocket_send_s': .999}))
    events.append(dict(first, type='result_persisted', stage_times={'replay_write_s': .003}))
    jsonl(path, events)
    result = analyze(campaign)
    for group in result['groups'].values():
        timing = group['overall']['mec_latency_breakdown_ms']
        assert timing['mec_websocket_send']['mean_ms'] == 2
        assert timing['mec_rle']['samples'] == 0

    replay = [g['overall']['mec_latency_breakdown_ms']['mec_replay_write'] for g in result['groups'].values()]
    assert sum(v['samples'] for v in replay) == 1
    assert next(v['mean_ms'] for v in replay if v['samples']) == 3


@pytest.mark.parametrize('stage', [
    {'queue_wait_s': .004},
    {'worker_process_transfer_s': .004},
    {'queue_wait_s': .999, 'worker_process_transfer_s': .004},
    {'queue_wait_s': .999, 'worker_process_transfer_s': None},
    {},
])
def test_transfer_rename_legacy_and_missing(campaign, stage):
    path = campaign/'diagnostics/mec/jobs.jsonl'
    jobs = [json.loads(line) for line in path.read_text().splitlines()]
    for job in jobs:
        job.setdefault('stage_times', {}).update(stage)
    jsonl(path, jobs)
    result = analyze(campaign)
    expected = stage.get('worker_process_transfer_s', stage.get('queue_wait_s'))
    for group in result['groups'].values():
        stages = group['overall']['mec_latency_breakdown_ms']
        assert 'mec_queue_wait' not in stages
        metric = stages['mec_worker_process_transfer']
        if expected is None:
            assert metric['samples'] == 0
        else:
            assert metric['mean_ms'] == 4
        assert stages['mec_cuda_submit_to_preprocess_marker_upper']['samples'] == 0



@pytest.mark.parametrize('estimate', [.003, -.000001, None])
def test_stream_wait_estimate_reporting(campaign, estimate):
    path = campaign/'diagnostics/mec/jobs.jsonl'
    jobs = [json.loads(line) for line in path.read_text().splitlines()]
    for job in jobs:
        if estimate is not None:
            job.setdefault('stage_times', {})['stream_waiting_est_s'] = estimate
    jsonl(path, jobs)
    result = analyze(campaign)
    for group in result['groups'].values():
        metric = group['overall']['mec_latency_breakdown_ms']['mec_stream_waiting_est']
        if estimate is None:
            assert metric['samples'] == 0
        else:
            assert metric['mean_ms'] == pytest.approx(estimate*1000)


def test_negative_duration_is_still_rejected():
    from campaign_analyze import stats
    with pytest.raises(ValueError):
        stats([-.001])


def test_analyzer_exporter_and_evaluator_select_the_same_frames(campaign):
    import csv
    import export_campaign_dataset as export
    from evaluate_ue import evaluate

    path = campaign / 'diagnostics/mec/events.jsonl'
    sends = [json.loads(line) for line in path.read_text().splitlines()]
    extra = []
    for event in sends:
        if event['result_id'] == 's1-pixel1-1':
            event['monotonic_ns'] = 17_000_000_001  # One ns too late.
        elif event['result_id'] == 's1-pixel2-1':
            # Neither a different campaign nor a rejected attempt can rescue it.
            extra.append(dict(event, attempt_id='bad'))
            event['campaign_id'] = 'other'
        elif event['result_id'] == 's2-linux1-1':
            extra.append(dict(event))  # Earliest successful send appears last.
            event['monotonic_ns'] = 18_000_000_000
    jsonl(path, sends + extra)
    job_path = campaign / 'diagnostics/mec/jobs.jsonl'
    jobs = [json.loads(line) for line in job_path.read_text().splitlines()]
    for job in jobs:
        if job['frame_id'] == 1:
            # Being ready before the cutoff must not rescue a missing/late send.
            job['stage_times']['result_ready_monotonic_ns'] = 16_500_000_000
    eligible = next(j for j in jobs if j['scenario_id'] == 's0' and
                    j['frame_id'] == 1 and j['attempt_id'] == 'a0')
    jobs.extend([dict(eligible, campaign_id='other'),
                 dict(eligible, scenario_id='pending', attempt_id='unaccepted')])
    jsonl(job_path, jobs)
    ue_path = campaign / 'diagnostics/pixel/pixel1/events.jsonl'
    ue = [json.loads(line) for line in ue_path.read_text().splitlines()]
    for event in ue:
        if event['scenario_id'] == 's0' and event['frame_id'] == 1:
            if event['type'] == 'transmitted':
                event['tx_mono_ns'] = 17_000_000_000
            elif event['type'] == 'result_receipt':
                event['receipt_mono_ns'] += 16_000_000_000
    jsonl(ue_path, reversed(ue))  # Late UE receipt and reversed replay order.

    raw = {p: p.read_bytes() for p in (campaign / 'diagnostics').rglob('*.jsonl')}
    analyzed = analyze(campaign)
    assert analyzed['window_counts']['selected'] == 8
    assert analyzed['window_counts']['sent_after_cutoff'] == 1
    assert analyzed['window_counts']['missing_send_evidence'] == 1
    with (campaign / 'diagnostics/results/frames.csv').open() as stream:
        rows = list(csv.DictReader(stream))
    expected = {(r['scenario_id'], r['attempt_id'], r['video_id'], int(r['frame_id'])) for r in rows}

    scenarios = {s['scenario_id']: dict(s, execution_index=i) for i, s in enumerate(
        json.loads(line) for line in (campaign / 'scenarios.jsonl').read_text().splitlines())}
    with sqlite3.connect(campaign / 'state.sqlite3') as checkpoint:
        states = {sid: (status, 1, aid, None, None, None, ev)
                  for sid, status, aid, ev in checkpoint.execute('SELECT * FROM scenarios')}
    db = export.create_database(campaign / 'dataset.sqlite3')
    export.ingest_mec_events(db, [path], export.selected_attempts(states))
    export.ingest_jobs(db, [campaign / 'diagnostics/mec/jobs.jsonl'], scenarios, states, {}, {})
    window = export.select_export_window(db, states)
    actual = set(db.execute('SELECT scenario_id,attempt_id,video_id,frame_id FROM frames'))
    assert actual == expected
    assert window['exported'] == len(expected)
    for reason in ('arrival_window', 'outside_window', 'unknown_window',
                   'missing_send_evidence', 'sent_after_cutoff'):
        assert window[reason] == analyzed['window_counts'].get(reason, 0)
    assert db.execute('SELECT count(*) FROM result_sends').fetchone()[0] == len(expected)
    db.close()

    for alias in ('pixel1', 'pixel2', 'linux1'):
        family = 'orin' if alias == 'linux1' else 'pixel'
        result = evaluate(campaign / f'diagnostics/{family}/{alias}/events.jsonl')
        subset = [r for r in rows if r['ue_alias'] == alias]
        assert result['selection_rule'] == analyzed['selection_rule']
        assert result['transmitted_frames'] == len(subset)
        assert result['missing_results'] == sum(r['result_received'] == 'False' for r in subset)
        assert result['slo_success_frames'] == sum(r['slo_success'] == 'True' for r in subset)
        if result['received_results']:
            assert result['received_latency_ms']['p50'] == 100
    assert all(p.read_bytes() == original for p, original in raw.items())


def test_evaluator_requires_campaign_evidence_and_selected_transmissions(campaign, tmp_path):
    from evaluate_ue import evaluate
    original = campaign / 'diagnostics/pixel/pixel1/events.jsonl'
    records = [json.loads(line) for line in original.read_text().splitlines()]
    # Explicit campaign paths work for logs copied outside the campaign layout.
    # Use a sibling outside the fixture's auto-discovery tree.
    detached = tmp_path.parent / f'{tmp_path.name}-detached.jsonl'
    try:
        jsonl(detached, records)
        with pytest.raises(ValueError, match='supply --campaign-dir'):
            evaluate(detached)
        assert evaluate(detached, campaign)['transmitted_frames'] == 6
    finally:
        detached.unlink()
    jsonl(original, [r for r in records if not (r['scenario_id'] == 's0' and
                                               r['frame_id'] == 1 and r['type'] == 'transmitted')])
    with pytest.raises(ValueError, match='missing UE transmission'):
        evaluate(original)
    (campaign / 'diagnostics/mec/events.jsonl').unlink()
    with pytest.raises(FileNotFoundError):
        evaluate(original)
