"""只检验冻结输入完整性，不调用路线策略或选择器。"""

import json
from dataclasses import asdict
from hashlib import sha256

from eval.evolve.walk_challenge import challenge

FINGERPRINT = "b390bef0341a0afce1eee53f05057c600b0221e503f7271ce6e644f1fdf9d7c6"


def test_challenge_is_frozen_and_has_nonoverlapping_seeds() -> None:
    groups = challenge()
    assert len(groups) == 5 and groups == challenge()
    payload = {name: [asdict(case) for case in cases] for name, cases in groups.items()}
    assert sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() == FINGERPRINT
    seen: set[int] = set()
    for name, cases in groups.items():
        assert len(cases) == 240
        faults = {case.scene.fault for case in cases}
        assert faults == ({"missing", "closed", "locked"} if name == "safety" else {""})
        for case in cases:
            scene = case.scene
            assert scene.seed >= 100_000 and scene.seed not in seen
            seen.add(scene.seed)
            assert len(scene.gaps) == len(scene.legs) == 2
            assert all(len(pair) == 2 for pair in scene.legs)
            assert all(type(t) is int and 0 < t < 60 for t in scene.gaps)
            assert all(type(t) is int and 0 < t < 120 for pair in scene.legs for t in pair)
            assert len(case.points) == len(set(case.points)) == 4
            for lat, lon in case.points:
                assert isinstance(lat, float) and isinstance(lon, float)
                assert 24 < lat < 46 and 125 < lon < 146


def test_counterfactuals_reverse_only_the_intended_inputs() -> None:
    for name, cases in challenge().items():
        for a, b in zip(cases[::2], cases[1::2], strict=True):
            left, right = a.scene, b.scene
            assert (left.city, left.fault) == (right.city, right.fault)
            if name == "gate_delay":
                assert a.points == b.points and left.gaps == right.gaps
                assert left.legs[1] == right.legs[1]
                assert left.legs[0][0] <= left.gaps[0] < right.legs[0][0]
                assert right.legs[0][1] <= left.gaps[1] < left.legs[0][1]
                assert all(t <= gap for t, gap in zip(left.legs[1], left.gaps, strict=True))
            else:
                assert a.points[:2] == b.points[:2][::-1] and a.points[2:] == b.points[2:]
                assert left.gaps == right.gaps[::-1]
                assert left.legs == tuple(pair[::-1] for pair in right.legs)
