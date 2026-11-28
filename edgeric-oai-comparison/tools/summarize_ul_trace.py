#!/usr/bin/env python3
"""Summarize v3 UL evidence, retaining absence and loss rather than inventing zeros."""
import argparse
import collections
import csv
import json
from pathlib import Path


def summarize(path, rnti=None, start=None, end=None):
    counts = collections.Counter()
    outcomes = collections.Counter()
    previous = {}
    missing = []
    clocks = []
    occasions = {}
    phy = collections.defaultdict(list)
    mac = collections.defaultdict(list)
    blocks = collections.defaultdict(list)
    sessions = set()
    drop_totals = {}
    with Path(path).open() as stream:
        for row in csv.DictReader(line for line in stream if not line.startswith('#')):
            if row.get('kind') == 'kind':  # repeated same-version session header
                continue
            def number(key):
                value = row.get(key)
                return int(value) if value not in ('', None) else None
            kind = number('kind')
            session = number('session_id')
            producer = number('producer_id')
            seq = number('producer_seq')
            stamp = number('time_ns')
            # Inspect every producer before filtering UE/window: those other records
            # legitimately consume sequence numbers too.
            key = (session, producer)
            if producer is not None and seq is not None:
                prior = previous.get(key)
                if prior and seq != prior[0] + 1:
                    missing.append(dict(session=session, producer=producer,
                                        previous_seq=prior[0], next_seq=seq,
                                        previous_time_ns=prior[1], next_time_ns=stamp))
                previous[key] = (seq, stamp)
            if kind == 4:
                if number('event_kind') is not None:
                    drop_totals[f'{session}:{number("event_kind")}'] = number('event_dropped')
                elif number('clock_mono_ns') is not None:
                    clocks.append({k: number(k) for k in ('session_id', 'clock_mono_ns', 'clock_real_ns',
                                  'clock_bracket_ns', 'clock_maxerror_ns', 'clock_esterror_ns', 'clock_synced')})
                continue
            if rnti is not None and number('rnti') != rnti:
                continue
            if (start is not None and stamp < start) or (end is not None and stamp >= end):
                continue
            if kind not in (5, 6, 7, 8, 9):
                continue
            sessions.add(session)
            counts[kind] += 1
            outcomes[(kind, number('subtype'), number('outcome'))] += 1
            occasion = (session, number('rnti'), number('target_ext_slot'))
            if kind == 5 and number('outcome') == 5:
                occasions[occasion] = row
            if kind == 6:
                phy[occasion].append(row)
            if kind == 7:
                mac[occasion].append(row)
            tb = number('tb_generation')
            if kind in (8, 9) and tb not in (None, 0):
                blocks[(session, number('ue_generation'), tb)].append(row)
    return dict(
        detail_observed=bool(counts),
        event_counts=dict(counts) if counts else None,
        outcomes=[dict(kind=k, subtype=s, outcome=o, count=n) for (k,s,o),n in outcomes.items()],
        producer_gaps=missing, final_dropped_by_kind=drop_totals,
        clock_samples=clocks,
        dispatched_sr_occasions=len(occasions) if counts else None,
        dispatched_without_observed_phy=sum(k not in phy for k in occasions) if counts else None,
        observed_phy_without_mac=sum(k not in mac for k in phy) if counts else None,
        transport_blocks=len(blocks) if counts else None,
        transport_blocks_without_rx=sum(not any(r['kind']=='9' and r['subtype']=='3' for r in rows)
                                        for rows in blocks.values()) if counts else None,
        limitations=[
            'Missing observations are not proof that a UE did not transmit; inspect loss and window boundaries.',
            'Clock samples describe the RAN host only; N3 alignment also requires capture-host clock uncertainty.',
            'BSR size fields retain encoded order; a partial truncated bitmap alone cannot assign sizes to every LCG.',
            'The last producer record can be lost without a subsequent sequence gap; also inspect cumulative drops.',
        ],
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv')
    parser.add_argument('--rnti', type=lambda x: int(x, 0))
    parser.add_argument('--start-mono-ns', type=int)
    parser.add_argument('--end-mono-ns', type=int)
    args = parser.parse_args()
    print(json.dumps(summarize(args.csv, args.rnti, args.start_mono_ns, args.end_mono_ns), indent=2))
