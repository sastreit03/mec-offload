#!/usr/bin/env python3
"""Exercise the real writer/BSR decoder with loss, wrap, and a synthetic UL gap."""
from pathlib import Path
import csv
import importlib.util
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ER = ROOT / 'gnb-core/ext/openairinterface5g/executables/edgeric'
CODE = r'''
#include "scheduler_trace.cpp"
#include <cassert>
int main(int argc,char **argv) {
 assert(argc==2);
 // Disabled detail cannot emit an active scope.
 assert(!ric_trace_event(5,1,0,0,0,0).active);
 detail_enabled=true; enabled=true;
 ric_trace_radio_tick(1023,19,20);
 auto a=ric_trace_event(8,45213,1023,19,0,2);
 assert(a.decision_ext_slot==20479 && a.target_ext_slot==20482);
 ric_trace_radio_tick(0,0,20);
 auto b=ric_trace_event(9,45213,1023,18,0,2);
 assert(b.decision_ext_slot==20478 && b.target_ext_slot==20482);
 uint8_t short_bsr[]={uint8_t((1<<5)|0)};
 ric_trace_bsr(&b,short_bsr,1,true);
 assert(b.bsr_bitmap==2 && b.bsr_present_bitmap==2 && b.bsr_index0==0 && b.bsr_index1==INT64_MIN);
 // Indicated LCGs are not invented zero-sized fields. Input is exactly 2 bytes.
 auto partial=ric_trace_event(9,45213,0,0,0,0);
 uint8_t truncated[]={0x06,17};
 ric_trace_bsr(&partial,truncated,sizeof(truncated),false);
 assert(partial.bsr_bitmap==6 && partial.bsr_present_bitmap==INT64_MIN);
 assert(partial.bsr_size_count==1 && partial.bsr_index0==17 && partial.bsr_index1==INT64_MIN);
 auto zero=ric_trace_event(9,45213,0,0,0,0);
 uint8_t full[]={0x06,17,0}; ric_trace_bsr(&zero,full,sizeof(full),false);
 assert(zero.bsr_present_bitmap==6 && zero.bsr_index1==0);
 // Producer sequences advance before attempted enqueue, including dropped attempts.
 enqueue(a); gate.test_and_set(); enqueue(a); gate.clear(); enqueue(b);
 ric_trace_record first,last; assert(dequeue(first));assert(dequeue(last));assert(!dequeue(a));
 assert(first.producer_id==last.producer_id && last.producer_seq==first.producer_seq+2);
 assert(event_drops[8]==1);
 enabled=false;
 setenv("OAI_SCHED_TRACE_FILE",argv[1],1);setenv("OAI_SCHED_TRACE_DETAIL","1",1);
 ric_trace_start(); assert(ric_trace_detail_enabled());
 // A synthetic 150 ms episode; absent PHY is represented by absence, not SR=0.
 auto sr=ric_trace_event(5,45213,1,0,1,0);sr.ue_generation=7;sr.outcome=3;
 sr.existing_harq_bits=2;sr.entry_cleared=1;ric_trace_finish(&sr);
 auto decision=ric_trace_event(8,45213,16,2,16,8);decision.subtype=1;
 decision.estimated_before=1000;decision.outstanding_before=1200;decision.demand_bytes=0;
 decision.ue_generation=7;ric_trace_finish(&decision);
 auto grant=ric_trace_event(8,45213,16,3,16,9);grant.subtype=2;grant.harq_pid=4;
 grant.ue_generation=7;grant.tb_generation=99;grant.tbs=261;
 grant.outstanding_before=1200;grant.outstanding_after=1461;grant.byte_quantity=261;
 grant.sr_before=1;grant.sr_after=0;ric_trace_finish(&grant);
 auto rx=ric_trace_event(9,45213,16,9,16,9);rx.subtype=3;rx.harq_pid=4;rx.tb_generation=99;
 rx.ue_generation=7;rx.pdu_bytes=261;rx.outstanding_before=1461;rx.outstanding_after=1200;
 rx.crc_failed=0;rx.dtx=0;ric_trace_finish(&rx);
 partial.ue_generation=7;partial.tb_generation=99;partial.bsr_type=60;ric_trace_finish(&partial);
 ric_trace_stop(); assert(io_errors==0);
}
'''
with tempfile.TemporaryDirectory(prefix='ul-demand-trace-') as tmp:
    tmp = Path(tmp)
    (tmp / 'test.cpp').write_text(CODE)
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-pthread',
                    '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                    '-I'+str(ER), str(tmp/'test.cpp'), '-o', str(tmp/'test')], check=True)
    subprocess.run([str(tmp/'test'), str(tmp/'trace.csv')], check=True, timeout=30)
    rows=list(csv.DictReader(x for x in (tmp/'trace.csv').read_text().splitlines() if not x.startswith('#')))
    assert all(None not in row for row in rows)
    assert all(row['session_id'] for row in rows)
    sr=next(r for r in rows if r['kind']=='5')
    assert sr['entry_cleared']=='1' and sr['existing_harq_bits']=='2' and sr['ul_cqi']==''
    eligibility=next(r for r in rows if r['kind']=='8' and r['subtype']=='1')
    assert eligibility['demand_bytes']=='0' and eligibility['estimated_before']=='1000'
    assert int(eligibility['target_ext_slot'])-int(sr['target_ext_slot']) >= 300
    grant=next(r for r in rows if r['kind']=='8' and r['subtype']=='2')
    rx=next(r for r in rows if r['kind']=='9' and r['subtype']=='3')
    assert (grant['ue_generation'],grant['tb_generation'])==(rx['ue_generation'],rx['tb_generation'])
    bsr=next(r for r in rows if r['bsr_type']=='60')
    assert bsr['bsr_index1']=='' and bsr['bsr_bitmap']=='6' and bsr['bsr_size_count']=='1'
    clock=next(r for r in rows if r['kind']=='4')
    assert int(clock['clock_mono_ns'])>0 and int(clock['clock_real_ns'])>0
    assert int(clock['clock_bracket_ns'])>=0
    assert any(r['event_kind']=='8' and r['event_dropped']=='1' for r in rows)
    spec=importlib.util.spec_from_file_location('summary', ROOT/'edgeric-oai-comparison/tools/summarize_ul_trace.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    report=module.summarize(tmp/'trace.csv',45213)
    assert report['detail_observed'] and report['transport_blocks']==1
    assert report['transport_blocks_without_rx']==0
    (tmp/'old.csv').write_text('kind,time_ns,rnti\n3,100,45213\n')
    old=module.summarize(tmp/'old.csv',45213)
    assert old['detail_observed'] is False and old['dispatched_sr_occasions'] is None
print('UL trace: disabled mode, SFN wrap, partial BSR bounds, loss sequences, CSV nulls, clock mapping and synthetic gap joins: PASS')
