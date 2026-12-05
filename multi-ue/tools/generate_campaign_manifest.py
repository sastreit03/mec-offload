#!/usr/bin/env python3
"""Expand an Aetheredge campaign definition into an immutable scenario list."""

import argparse
import hashlib
import json
import random
import string
from itertools import product
from pathlib import Path

import yaml


APPLICATIONS = ("detection", "tracking", "segmentation")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def file_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_yaml(path):
    value = yaml.safe_load(Path(path).read_text())
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a mapping")
    return value


def candidate_index(catalog):
    return {
        (item["application"], item["model"], int(item["bitrate_bps"])): item["id"]
        for item in catalog["configurations"]
    }


def channel_conditions(config):
    channels = config["channels"]
    if not channels.get("enabled", True):
        return [
            dict(
                condition_id="physical-rf",
                model="PHYSICAL_RF",
                sinr_db=None,
                delay_spread_ns=None,
                speed_mps=None,
                scope="observed_bidirectional",
                emulation_enabled=False,
            )
        ]
    scope = channels["scope"]
    if scope != "common_bidirectional":
        raise ValueError(
            "this campaign requires channels.scope=common_bidirectional"
        )
    # Pass-through pilots exercise the complete campaign control path while
    # leaving the loader in its initial noise-free direct mode.
    if channels.get("pass_through_only"):
        return [
            dict(
                condition_id="pass-through",
                model="PASS_THROUGH",
                sinr_db=None,
                delay_spread_ns=None,
                speed_mps=None,
                scope=scope,
            )
        ]
    conditions = []
    if channels.get("include_awgn"):
        for sinr in channels["sinr_db"]:
            conditions.append(
                dict(
                    condition_id=f"awgn-sinr{sinr}",
                    model="AWGN",
                    sinr_db=sinr,
                    delay_spread_ns=None,
                    speed_mps=None,
                    scope=scope,
                )
            )
    for model, sinr, delay, speed in product(
        channels["statistical_models"],
        channels["sinr_db"],
        channels["delay_spreads_ns"],
        channels["speeds_mps"],
    ):
        slug = model.lower()
        conditions.append(
            dict(
                condition_id=(
                    f"{slug}-sinr{sinr}-delay-spread{delay}-speed{speed}"
                ),
                model=model,
                sinr_db=sinr,
                delay_spread_ns=delay,
                speed_mps=speed,
                scope=scope,
            )
        )
    return conditions


def load_media(path, config):
    inventory = load_yaml(path)
    pools = inventory.get("pools", {})
    expected_videos = int(config["media"]["videos_per_ue"])
    frames_per_scenario = int(config["media"]["frames_per_scenario"])
    segments_per_video = int(config["media"]["segments_per_video"])
    for ue in config["ues"]:
        assets = pools.get(ue, [])
        if len(assets) != expected_videos:
            raise ValueError(
                f"media inventory requires {expected_videos} assets for {ue}; "
                f"found {len(assets)}"
            )
        for asset in assets:
            required = ("media_id", "path", "sha256", "source_frames")
            if not all(asset.get(field) for field in required):
                raise ValueError(f"incomplete media asset for {ue}")
            checksum = str(asset["sha256"]).lower()
            if len(checksum) != 64 or any(c not in string.hexdigits for c in checksum):
                raise ValueError(f"invalid SHA-256 for {ue}")
            required_frames = frames_per_scenario * segments_per_video
            if int(asset["source_frames"]) < required_frames:
                raise ValueError(
                    f"{ue}/{asset['media_id']} has fewer than {required_frames} frames"
                )
    return inventory


def media_assignments(config, inventory, conditions):
    """Assign clips shared by tier and UE-count ablations (legacy campaigns)."""
    frames = int(config["media"]["frames_per_scenario"])
    segments = int(config["media"]["segments_per_video"])
    blocks = [
        (condition["condition_id"], rotation)
        for condition in conditions
        for rotation in range(len(config["application_rotations"]))
    ]
    result = {}
    for ue in config["ues"]:
        slots = [
            (asset, segment * frames)
            for asset in inventory["pools"][ue]
            for segment in range(segments)
        ]
        if len(slots) < len(blocks):
            raise ValueError(f"media inventory has only {len(slots)} clips for {ue}")
        # A UE-specific permutation avoids synchronized identical source traffic.
        random.Random(int(digest([config["campaign_seed"], ue])[:16], 16)).shuffle(slots)
        for block, (asset, source_start_frame) in zip(blocks, slots):
            result[(*block, ue)] = dict(
                media_id=asset["media_id"],
                media_path=asset["path"],
                media_sha256=asset["sha256"],
                source_start_frame=source_start_frame,
                frame_count=frames,
            )
    return result


def media_slots(config, inventory):
    """Return a deterministic shuffled cycle of every staged clip per UE."""
    frames = int(config["media"]["frames_per_scenario"])
    segments = int(config["media"]["segments_per_video"])
    result = {}
    for ue in config["ues"]:
        slots = [
            dict(
                media_id=asset["media_id"],
                media_path=asset["path"],
                media_sha256=asset["sha256"],
                source_start_frame=segment * frames,
                frame_count=frames,
            )
            for asset in inventory["pools"][ue]
            for segment in range(segments)
        ]
        random.Random(
            int(digest([config["campaign_seed"], "media-cycle", ue])[:16], 16)
        ).shuffle(slots)
        result[ue] = slots
    return result


def validate_config(config):
    if config.get("schema_version") != 1:
        raise ValueError("unsupported campaign schema_version")
    if int(config["duration_s"]) <= 0:
        raise ValueError("duration_s must be positive")
    if config["policies"].get("cuda_priority") != -3:
        raise ValueError("the fixed campaign CUDA priority must be -3")
    for name, members in config["ue_sets"].items():
        unknown = set(members) - set(config["ues"])
        if unknown:
            raise ValueError(f"{name} contains unknown UEs: {sorted(unknown)}")

    used_applications = set()
    for number, rotation in enumerate(config["application_rotations"]):
        if set(rotation) != set(config["ues"]):
            raise ValueError(f"rotation {number} must assign every UE")
        unknown = set(rotation.values()) - set(APPLICATIONS)
        if unknown:
            raise ValueError(
                f"rotation {number} has unsupported applications: {sorted(unknown)}"
            )

        used_applications.update(rotation.values())

    if not used_applications:
        raise ValueError("at least one application rotation is required")
    tiers = config["tiers"]
    if [item["tier"] for item in tiers] != list(range(len(tiers))):
        raise ValueError("tiers must be consecutively numbered from zero")
    for item in tiers:
        if not all(item.get(app) for app in used_applications):
            raise ValueError(f"tier {item.get('tier')} is incomplete")
    tier_assignment = config.get("tier_assignment", "shared")
    if tier_assignment not in {"shared", "per_ue"}:
        raise ValueError("tier_assignment must be shared or per_ue")
    radio = config.get("radio")
    if radio is not None:
        required = {
            "profile_id", "carrier_prbs", "nominal_bandwidth_mhz",
            "center_frequency_hz", "subcarrier_spacing_hz", "fft_size",
            "sample_rate_hz", "threequarter_sampling",
        }
        missing = required - set(radio)
        if missing:
            raise ValueError(f"radio profile is missing: {sorted(missing)}")
        expected_rate = int(radio["fft_size"]) * int(radio["subcarrier_spacing_hz"])
        if int(radio["sample_rate_hz"]) != expected_rate:
            raise ValueError("radio sample_rate_hz must equal fft_size * subcarrier_spacing_hz")


def assign_independent_segments(config, inventory, scenarios):
    """Use one shared subset once per UE, without same-scenario collisions."""
    aliases = list(config["ues"])
    if len(aliases) != 2 or any(
        {u["ue_alias"] for u in s["ues"]} != set(aliases) for s in scenarios
    ):
        raise ValueError("independent_segments_per_ue requires two UEs in every scenario")
    pools = {}
    for alias, slots in media_slots(config, inventory).items():
        # Content hashes identify a segment even when filenames differ between UEs.
        pools[alias] = {(s["media_sha256"], s["source_start_frame"]): s for s in slots}
        if len(pools[alias]) != len(slots):
            raise ValueError(f"duplicate media segments for {alias}")
    keys = sorted(pools[aliases[0]])
    if set(keys) != set(pools[aliases[1]]):
        raise ValueError("independent_segments_per_ue requires matching media pools")
    count = len(scenarios)
    if count < 2 or count > len(keys):
        raise ValueError(f"need at least two scenarios and {count} unique segments; available {len(keys)}")
    random.Random(int(digest([config["campaign_seed"], "shared-media-subset"])[:16], 16)).shuffle(keys)
    first = keys[:count]
    second = list(first)
    rng = random.Random(int(digest([config["campaign_seed"], "independent-media", aliases[1]])[:16], 16))
    # Sattolo's shuffle guarantees no element stays at its original position.
    # Both UEs use the same subset exactly once, but never the same segment together.
    for index in range(count - 1, 0, -1):
        other = rng.randrange(index)
        second[index], second[other] = second[other], second[index]
    for index, scenario in enumerate(scenarios):
        assignment = {aliases[0]: first[index], aliases[1]: second[index]}
        for ue in scenario["ues"]:
            ue.update(pools[ue["ue_alias"]][assignment[ue["ue_alias"]]])


def build(config, catalog, inventory):
    validate_config(config)
    candidates = candidate_index(catalog)
    conditions = channel_conditions(config)
    tier_assignment_mode = config.get("tier_assignment", "shared")
    independent_media = config["media"].get("selection") == "independent_segments_per_ue"
    if independent_media:
        media = slot_cycles = None
    elif tier_assignment_mode == "shared":
        media = media_assignments(config, inventory, conditions)
        slot_cycles = None
    else:
        media = None
        slot_cycles = media_slots(config, inventory)
    media_cursor = {ue: 0 for ue in config["ues"]}
    scenarios = []
    for condition, rotation_number, (ue_set, active_ues) in product(
        conditions,
        range(len(config["application_rotations"])),
        config["ue_sets"].items(),
    ):
        rotation = config["application_rotations"][rotation_number]
        if tier_assignment_mode == "shared":
            assignments = [
                {ue: tier for ue in active_ues}
                for tier in config["tiers"]
            ]
        else:
            assignments = [
                dict(zip(active_ues, selected))
                for selected in product(config["tiers"], repeat=len(active_ues))
            ]
        for assignment in assignments:
            channel = dict(condition)
            # All ablations of one controlled channel condition reuse its
            # realization. Physical RF has no synthetic realization seed.
            if condition.get("emulation_enabled", True):
                channel["realization_seed"] = int(
                    digest([
                        config["campaign_seed"], condition["condition_id"]
                    ])[:8], 16
                )
            ues = []
            tier_vector = {}
            for ue in active_ues:
                tier = assignment[ue]
                tier_vector[ue] = tier["tier"]
                app = rotation[ue]
                bitrate = int(tier["bitrate_bps"])
                key = (app, tier[app], bitrate)
                if key not in candidates:
                    raise ValueError(f"catalog has no candidate {key}")
                if independent_media:
                    asset = {}  # Assigned after scenario ordering is finalized below.
                elif slot_cycles is None:
                    asset = media[(condition["condition_id"], rotation_number, ue)]
                else:
                    slots = slot_cycles[ue]
                    asset = slots[media_cursor[ue] % len(slots)]
                    media_cursor[ue] += 1
                ues.append(
                    dict(
                        ue_alias=ue,
                        application=app,
                        tier=tier["tier"],
                        candidate_id=candidates[key],
                        bitrate_bps=bitrate,
                        **asset,
                    )
                )
            factors = dict(
                ue_set=ue_set,
                application_rotation=rotation_number,
                channel_condition_id=condition["condition_id"],
            )
            if tier_assignment_mode == "shared":
                factors["tier"] = next(iter(tier_vector.values()))
            else:
                factors["tier_assignment"] = tier_vector
            radio = config.get("radio")
            if radio is not None:
                # Make otherwise identical campaigns produce distinct scenario IDs.
                factors["radio_profile"] = radio["profile_id"]
            scenarios.append(
                dict(
                    schema_version=1,
                    campaign_id=config["campaign_name"],
                    scenario_id="scn-" + digest(factors)[:20],
                    factors=factors,
                    duration_s=config["duration_s"],
                    fps=config["fps"],
                    gop_frames=config["gop_frames"],
                    policies=config["policies"],
                    **({"radio": dict(radio)} if radio is not None else {}),
                    channel=channel,
                    ues=ues,
                )
            )
    if len({item["scenario_id"] for item in scenarios}) != len(scenarios):
        raise RuntimeError("scenario ID collision")
    expected = config["execution"].get("expected_scenarios")
    if expected is not None and len(scenarios) != int(expected):
        raise ValueError(f"generated {len(scenarios)} scenarios; expected {expected}")
    if config["execution"].get("randomize_order"):
        random.Random(config["campaign_seed"]).shuffle(scenarios)
    if independent_media:
        assign_independent_segments(config, inventory, scenarios)
    for index, scenario in enumerate(scenarios):
        scenario["execution_index"] = index
    return scenarios


def counts(scenarios, key):
    result = {}
    for scenario in scenarios:
        value = str(scenario["factors"][key])
        result[value] = result.get(value, 0) + 1
    return dict(sorted(result.items()))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--catalog", default="config/tasks.yaml")
    parser.add_argument("--media-inventory", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    config = load_yaml(args.campaign)
    catalog = load_yaml(args.catalog)
    inventory = load_media(args.media_inventory, config)
    scenarios = build(config, catalog, inventory)

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    manifest = output / "scenarios.jsonl"
    manifest.write_text("".join(canonical(item) + "\n" for item in scenarios))
    lock = {
        "schema_version": 1,
        "campaign_id": config["campaign_name"],
        "scenario_count": len(scenarios),
        "campaign_sha256": file_digest(args.campaign),
        "catalog_sha256": file_digest(args.catalog),
        "media_inventory_sha256": file_digest(args.media_inventory),
        "scenarios_sha256": file_digest(manifest),
        **({"radio": config["radio"]} if config.get("radio") is not None else {}),
        "counts": {
            "ue_set": counts(scenarios, "ue_set"),
            "application_rotation": counts(scenarios, "application_rotation"),
            "tier_assignment_mode": {
                config.get("tier_assignment", "shared"): len(scenarios)
            },
            **(
                {"tier": counts(scenarios, "tier")}
                if config.get("tier_assignment", "shared") == "shared"
                else {}
            ),
        },
    }
    (output / "manifest.lock.json").write_text(json.dumps(lock, indent=2) + "\n")
    print(f"wrote {len(scenarios)} scenarios to {manifest}")


if __name__ == "__main__":
    main()

