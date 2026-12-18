"""验证新样本的独立种子、输入契约与复现指纹。"""

import json
from dataclasses import asdict
from hashlib import sha256

from eval.evolve.walk_validation import validation

FINGERPRINT = "ac05be538d388eebeb461bbaf517fda14ff6856d79aa6b39b6b78b502731ca22"


def test_validation_is_frozen_and_independently_seeded() -> None:
    groups = validation()
    assert groups == validation()
    rows = {name: [asdict(case) for case in cases] for name, cases in groups.items()}
    assert sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest() == FINGERPRINT
    cases = [case for group in groups.values() for case in group]
    seeds = {case.scene.seed for case in cases}
    assert min(seeds) >= 300_000
    assert len(cases) == len(seeds) == len({case.points for case in cases}) == 1_280


def test_validation_uses_two_venues_and_well_formed_walks() -> None:
    groups = validation()
    assert 3 <= len(groups) <= 5 and any(name.startswith("corrupt_") for name in groups)
    for cases in groups.values():
        assert {case.scene.fault for case in cases} == {"", "closed", "locked", "missing"}
        assert {10, 15, 20, 30, 45, 60} <= {t for case in cases for t in case.scene.gaps}
        for case in cases:
            scene = case.scene
            assert len(case.points) == len(set(case.points)) == 4
            for lat, lon in case.points:
                assert isinstance(lat, float) and isinstance(lon, float)
                assert 24 < lat < 46 and 125 < lon < 146
            assert len(scene.legs) == len(scene.gaps) == 2
            assert all(type(t) is int and t > 0 for t in scene.gaps)
            for leg in scene.legs:
                assert len(leg) == 2 and all(type(t) is int and 0 < t < 120 for t in leg)
