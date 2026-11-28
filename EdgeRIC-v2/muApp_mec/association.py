"""Serialized experimental traffic-signature association, with passive continuity checks."""

from dataclasses import dataclass
from math import sqrt
import secrets
import time


def correlation(a, b):
    if len(a) < 6 or len(a) != len(b):
        return -1.0
    ma = sum(a) / len(a)
    mb = sum(b) / len(b)
    aa = sum((v - ma) ** 2 for v in a)
    bb = sum((v - mb) ** 2 for v in b)
    if aa <= 0 or bb <= 0:
        return -1.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / sqrt(aa * bb)


@dataclass
class Binding:
    ue_id: str
    connection_id: str
    ip: str
    rnti: int | None = None
    generation: int = 0
    revalidate_at: float = 0.0
    valid_until: float = 0.0
    connection_generation: int = 0
    association_revision: int = 0


class Associations:
    def __init__(self, config, on_loss=None, on_change=None):
        self.config = config
        self.on_loss = on_loss
        self.on_change = on_change
        self.bindings = {}
        self.probe = None
        self.source_generation = None
        self.pending = []
        self.last_result = {}
        self.frozen = False

    def changed(self, b, associated, reason):
        if b.rnti is not None and self.on_change is not None:
            self.on_change(
                associated=associated, ue_id=b.ue_id, rnti=b.rnti,
                ip=b.ip, reason=reason,
            )

    def removed(self, uid, reason):
        b = self.bindings[uid]
        self.changed(b, False, reason)
        if b.rnti is not None and self.on_loss is not None:
            self.on_loss(uid, reason, b.generation + 1)

    # Connection generations and address revisions fence delayed identity updates.
    def register(
        self, uid, connection, ip, connection_generation=None, association_revision=0
    ):
        old = self.bindings.get(uid)
        if (
            old
            and connection_generation is not None
            and (
                connection_generation < old.connection_generation
                or connection_generation == old.connection_generation
                and old.connection_id != connection
            )
        ):
            return old
        if old and old.connection_id == connection and old.ip == ip:
            if connection_generation is not None:
                old.connection_generation = connection_generation
            old.association_revision = max(
                old.association_revision, association_revision
            )
            return old
        if (
            old
            and connection == old.connection_id
            and association_revision < old.association_revision
        ):
            return old
        if old:
            self.changed(old, False, "connection_or_ip_changed")
        generation = old.generation + 1 if old else 1
        if old and old.rnti is not None and self.on_loss is not None:
            self.on_loss(uid, "connection_or_ip_changed", generation)
        self.bindings[uid] = Binding(uid, connection, ip, generation=generation)
        self.bindings[uid].connection_generation = (
            connection_generation
            if connection_generation is not None
            else (old.connection_generation + 1 if old else 1)
        )
        self.bindings[uid].association_revision = association_revision
        self.enqueue(uid)
        return self.bindings[uid]

    def enqueue(self, uid):
        if uid not in self.pending and not (self.probe and self.probe["ue_id"] == uid):
            self.pending.append(uid)

    def invalidate(self, uid, reason):
        b = self.bindings[uid]
        self.changed(b, False, reason)
        had_mapping = b.rnti is not None
        b.rnti = None
        b.revalidate_at = 0
        b.valid_until = 0
        b.generation += 1
        self.last_result[uid] = {"reason": reason, "valid": False}
        self.enqueue(uid)

        if had_mapping and self.on_loss is not None:
            self.on_loss(uid, reason, b.generation)

    def tick(self, now, rntis):
        for uid, b in self.bindings.items():
            if b.rnti is not None and (b.rnti not in rntis):
                self.invalidate(uid, "radio_context_unverifiable")
        p = self.probe
        if p and now >= p["finish"] and p.get("completed", False):
            b = self.bindings.get(p["ue_id"])
            if (b is None or b.generation != p["generation"]
                    or b.connection_id != p["connection_id"]
                    or b.connection_generation != p["connection_generation"]):
                self.probe = None
                if b is not None and b.rnti is None:
                    self.enqueue(b.ue_id)
                return
            measured = {}
            for rnti, bins in p["samples"].items():
                means = [sum(x) / len(x) if x else None for x in bins]
                # Missing is not zero. Require every signature interval to be observed.
                if None not in means:
                    measured[rnti] = correlation(p["pattern"], means)
            ranked = sorted(measured.items(), key=lambda x: (-x[1], x[0]))
            uid = p["ue_id"]
            best = ranked[0] if ranked else (None, -1)
            gap = best[1] - (ranked[1][1] if len(ranked) > 1 else 0)
            conflict = any(
                b.rnti == best[0] and u != uid for u, b in self.bindings.items()
            )
            b = self.bindings[uid]
            received_bytes = sum(p["received"].values())
            receipt = received_bytes >= self.config.get("min_received_bytes", 20000)
            valid = (
                receipt
                and best[0] in rntis
                and best[1] >= self.config["min_correlation"]
                and gap >= self.config["min_margin"]
                and not conflict
                and b.generation == p["generation"]
            )
            if valid:
                mapping_changed = b.rnti != best[0]
                if mapping_changed:
                    self.changed(b, False, "rnti_changed")
                b.rnti = best[0]
                if mapping_changed:
                    self.changed(b, True, "matched")
                self.pending = [u for u in self.pending if u != uid]
                b.revalidate_at = b.valid_until = 0.0  # legacy fields, no timer semantics
            if not receipt:
                reason = "probe_receipt_missing"
            elif not ranked:
                reason = "ran_samples_incomplete"
            elif best[1] < self.config["min_correlation"]:
                reason = "correlation_below_threshold"
            elif gap < self.config["min_margin"]:
                reason = "margin_below_threshold"
            elif conflict:
                reason = "rnti_conflict"
            elif best[0] not in rntis:
                reason = "radio_context_unverifiable"
            elif b.generation != p["generation"]:
                reason = "binding_generation_changed"
            else:
                reason = "matched"
            self.last_result[uid] = {
                "valid": valid,
                "scores": measured,
                "generation": b.generation,
                "reason": reason,
                "received_bytes": received_bytes,
                "best_rnti": best[0],
                "best_correlation": best[1],
                "margin": gap,
            }
            self.probe = None
            if not valid and b.rnti is None:
                self.enqueue(uid)

    def command_current(self, command):
        b = self.bindings.get(command["ue_id"])
        return bool(b and b.rnti is None
                    and b.connection_id == command["connection_id"]
                    and b.generation == command["generation"]
                    and b.connection_generation == command["connection_generation"]
                    and self.probe and self.probe["probe_id"] == command["probe_id"])

    def complete(self, uid, probe_id):
        if self.probe and self.probe["ue_id"] == uid and self.probe["probe_id"] == probe_id:
            self.probe["completed"] = True

    # Serialize traffic signatures so simultaneous probes do not compete for a match.
    def next_probe(self, now):
        self.pending = list(dict.fromkeys(u for u in self.pending
                                          if u in self.bindings and self.bindings[u].rnti is None))
        if self.frozen or self.probe or not self.pending:
            return None
        uid = self.pending.pop(0)
        b = self.bindings[uid]
        pattern = [1, 0, 1, 1, 0, 0, 1, 0, 0, 1, 0, 1]
        if secrets.randbits(1):
            pattern = pattern[::-1]
        start = now + self.config["lead_s"]
        interval = self.config["interval_s"]
        self.probe = dict(
            probe_id=secrets.token_hex(8),
            ue_id=uid,
            generation=b.generation,
            connection_id=b.connection_id,
            connection_generation=b.connection_generation,
            dispatched=False,
            completed=False,
            pattern=pattern,
            start=start,
            finish=start + len(pattern) * interval + self.config["settle_s"],
            samples={},
            received={},
        )
        return dict(
            ue_id=uid,
            connection_id=b.connection_id,
            connection_generation=b.connection_generation,
            probe_id=self.probe["probe_id"],
            pattern=pattern,
            start_unix_ns=int((time.time() + start - now) * 1e9),
            interval_s=interval,
            rate_bps=self.config["rate_bps"],
            generation=b.generation,
        )

    # Throughput samples identify a traffic pattern; they are not unique-byte evidence.
    def sample(self, now, metrics):
        p = self.probe
        if not p:
            return
        i = int((now - p["start"]) / self.config["interval_s"])
        if now < p["start"] or not 0 <= i < len(p["pattern"]):
            return
        for rnti, m in metrics.items():
            p["samples"].setdefault(rnti, [[] for _ in p["pattern"]])[i].append(
                float(m["rx_bytes"])
            )

    def receipt(self, uid, probe, index, size):
        p = self.probe
        if p and p["ue_id"] == uid and p["probe_id"] == probe:
            p["received"][index] = p["received"].get(index, 0) + size

    def valid(self, uid, now):
        b = self.bindings.get(uid)
        return b if b and b.rnti is not None else None
