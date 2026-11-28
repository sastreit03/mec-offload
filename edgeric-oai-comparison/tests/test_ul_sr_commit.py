#!/usr/bin/env python3
"""Execute the production commit prefix through HARQ selection and SR handling.
The radio/allocation tail is excluded; list operations are deterministic stubs.
"""
import csv
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OAI = ROOT / 'gnb-core/ext/openairinterface5g'
ER = OAI / 'executables/edgeric'
source = Path(os.environ.get('UL_SR_SOURCE', OAI / 'openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c')).read_text()
start = source.index('void post_process_ulsch(')
end = source.index('  DevAssert(!cur_harq->is_waiting);', start)
prefix = source[start:end]
pre = r'''
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include "scheduler_trace.h"
typedef int frame_t;
typedef int slot_t;
typedef struct { int unused; } NR_ServingCellConfigCommon_t;
typedef struct { int unused; } NR_UE_UL_BWP_t;
typedef struct { int frame, slot; } post_process_pusch_t;
typedef struct { int ul_harq_pid, tb_size, frame, slot; } NR_sched_pusch_t;
typedef struct { int head, removals; } test_list;
typedef struct { int round, ndi; uint64_t trace_tb_generation; } NR_UE_ul_harq_t;
typedef struct { bool SR; test_list available_ul_harq, retrans_ul_harq;
                 NR_UE_ul_harq_t ul_harq_processes[16]; } NR_UE_sched_ctrl_t;
typedef struct { int rnti; NR_UE_sched_ctrl_t UE_sched_ctrl; NR_UE_UL_BWP_t current_UL_BWP; } NR_UE_info_t;
typedef struct { struct {NR_ServingCellConfigCommon_t *ServingCellConfigCommon;} common_channels[1]; } gNB_MAC_INST;
#define AssertFatal(c,...) assert(c)
#define UL_TRACE(name,ue,kind,sub,f,s,pid) \
  ric_trace_record name = ric_trace_event(kind,(ue)->rnti,f,s,f,s)
static void remove_front_nr_list(test_list *l) {l->removals++;}
static void remove_nr_list(test_list *l,int id) {(void)id;l->removals++;}
static ric_trace_record observed;
'''
tail = r'''
  observed=committed;
  ric_trace_finish(&committed);
}
int main(int argc,char **argv) {
  assert(argc==3); bool tracing=atoi(argv[1]);
  if(tracing) {setenv("OAI_SCHED_TRACE_FILE",argv[2],1);setenv("OAI_SCHED_TRACE_DETAIL","1",1);ric_trace_start();}
  gNB_MAC_INST mac={0}; post_process_pusch_t p={.frame=12,.slot=3};
  for(int sr=0;sr<=1;sr++) for(int round=0;round<=3;round++) {
    // A retransmission has a selected HARQ PID. New transmissions can either
    // use a preselected PID or allocate one from the available list.
    for(int automatic=0;automatic<=(round==0);automatic++) {
      NR_UE_info_t ue={.rnti=45213};ue.UE_sched_ctrl.SR=sr;
      ue.UE_sched_ctrl.available_ul_harq.head=2;
      ue.UE_sched_ctrl.ul_harq_processes[2].round=round;
      ue.UE_sched_ctrl.ul_harq_processes[2].trace_tb_generation=123;
      NR_sched_pusch_t grant={.ul_harq_pid=automatic?-1:2,.tb_size=341,.frame=12,.slot=9};
      post_process_ulsch(&mac,&p,&ue,&grant);
      assert(ue.UE_sched_ctrl.SR==(round ? sr : false));
      assert(grant.ul_harq_pid==2);
      assert(ue.UE_sched_ctrl.available_ul_harq.removals==(round==0));
      assert(ue.UE_sched_ctrl.retrans_ul_harq.removals==(round!=0));
      assert(ue.UE_sched_ctrl.ul_harq_processes[2].round==round);
      if(tracing) {
        assert(observed.sr_before==sr && observed.sr_after==(round ? sr : 0));
        assert((observed.sr_update_ns!=INT64_MIN)==(round==0));
        assert(observed.retransmission==(round!=0));
        if(round) assert(observed.tb_generation==123);
      }
    }
  }
  // Specific regression: accepted SR -> retransmission -> new grant, with no
  // second SR required to keep the flag pending between the two commits.
  NR_UE_info_t ue={.rnti=45213};ue.UE_sched_ctrl.SR=true;
  ue.UE_sched_ctrl.ul_harq_processes[2].round=1;
  NR_sched_pusch_t grant={.ul_harq_pid=2,.tb_size=341,.frame=12,.slot=9};
  post_process_ulsch(&mac,&p,&ue,&grant);assert(ue.UE_sched_ctrl.SR);
  ue.UE_sched_ctrl.ul_harq_processes[2].round=0;
  post_process_ulsch(&mac,&p,&ue,&grant);assert(!ue.UE_sched_ctrl.SR);
  ric_trace_stop();
}
'''
with tempfile.TemporaryDirectory(prefix='ul-sr-commit-') as directory:
    tmp=Path(directory);(tmp/'test.c').write_text(pre+prefix+tail)
    flags=['-Wall','-Wextra','-Werror','-fsanitize=undefined','-fno-sanitize-recover=all']
    subprocess.run(['cc','-std=gnu11',*flags,'-Wno-unused-variable','-I'+str(ER),'-c',str(tmp/'test.c'),'-o',str(tmp/'test.o')],check=True)
    subprocess.run(['c++','-std=c++17',*flags,'-pthread',str(tmp/'test.o'),str(ER/'scheduler_trace.cpp'),'-o',str(tmp/'test')],check=True)
    for mode in (0,1):
        path=tmp/f'{mode}.csv'
        subprocess.run([str(tmp/'test'),str(mode),str(path)],check=True,timeout=30)
        if not mode:
            assert not path.exists()
            continue
        rows=list(csv.DictReader(l for l in path.read_text().splitlines() if not l.startswith('#')))
        grants=[r for r in rows if r['kind']=='8']
        assert len(grants)==12
        for r in grants:
            if r['retransmission']=='1':
                assert r['sr_after']==r['sr_before'] and r['sr_update_ns']==''
            else:
                assert r['sr_after']=='0' and r['sr_update_ns']!=''
print('Production UL commit SR regression: new/retx, pending/clear, automatic/selected PID, trace off/on and UBSan: PASS')
