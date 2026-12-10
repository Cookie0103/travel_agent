"""离线验证政策排序与前沿观测值，夹具不需要私有快照。"""

from collections import Counter

import pytest

from eval.commerce.parameters import load_parameters
from eval.commerce.policy_v2 import (
    GRID,
    Axes,
    Display,
    Point,
    Setting,
    approval,
    bootstrap,
    choose_grid,
    display_terms,
    group_vectors,
    pareto,
    policy_neutral,
    setting_for,
)
from eval.commerce.score import Candidate, score


def test_display_axes_exclude_partner_value_and_trust_discount() -> None:
    registry = load_parameters()
    hotels = (
        Candidate(
            id="partner",
            price_jpy=22000,
            booking_total_jpy=44000,
            rating=3.9,
            reviews=280,
            station_minutes=15,
            breakfast=False,
            partner=True,
            commission=0.15,
        ),
        Candidate(
            id="regular",
            price_jpy=14200,
            rating=4.5,
            reviews=1010,
            station_minutes=4,
            breakfast=True,
            partner=False,
            commission=0.10,
        ),
    )
    neutral = policy_neutral(registry)
    changed = neutral.model_copy(
        update={"policy": neutral.policy.model_copy(update={"partner_value": 0.5, "gamma": 0.5})}
    )
    first = display_terms(hotels, 15000, "couple", neutral)
    second = display_terms(hotels, 15000, "couple", changed)
    original = score(hotels, 15000, "couple", neutral)
    uplift = score(hotels, 15000, "couple", changed)
    assert original.expected_revenue_jpy != uplift.expected_revenue_jpy
    assert uplift.trust_discount == 0.5
    assert first.axes == second.axes
    assert first.axes.booking_probability == pytest.approx(original.booking_probability)
    assert first.axes.commission_jpy == pytest.approx(
        original.hotels[0].probability * 44000 * 0.15
        + original.hotels[1].probability * 14200 * 0.10
    )
    assert first.objective(0.5, 0.5) == pytest.approx(uplift.total_jpy)


def test_all_policy_cells_match_independent_constraint_search() -> None:
    listings = (
        Display(Axes(0, 0), 0, 0, 0, 1),
        Display(Axes(0.6, 4), 0, 0.5, 0, 1),
        Display(Axes(0.5, 5), 3, 1, 1 / 3, 0.8),
        Display(Axes(0.75, 2), 20, 0.3, 1 / 2, 0.9),
        Display(Axes(0.9, 6), 30, 0, 1, 0.65),
    )
    measured = choose_grid(listings)
    assert len(measured) == 480
    for setting, result in zip(GRID, measured, strict=True):
        expected = max(
            (
                row
                for row in listings
                if row.partner_share <= setting.max_partner_share
                and row.partner_relevance >= setting.min_partner_relevance
            ),
            key=lambda row: (
                row.objective(setting.partner_value, setting.gamma),
                row.axes.booking_probability,
            ),
        )
        assert result == expected.axes


def test_bootstrap_draws_groups_with_replacement_and_is_reproducible() -> None:
    settings = GRID[:3]
    rows = [
        (Axes(0.9, 1), Axes(0.88, 3.5), Axes(0.6, 5)),
        (Axes(0.9, 1), Axes(0.63, 1.8), Axes(0.6, 5)),
        (Axes(0.9, 1), Axes(0.86, 3.2), Axes(0.6, 5)),
    ]
    prior = setting_for(load_parameters().policy)
    vectors = group_vectors(rows, settings, prior)
    found = bootstrap(vectors, 3, prior, draws=100, seed=20261130)
    assert found == bootstrap(vectors, 3, prior, draws=100, seed=20261130)
    assert found.total() == 100 and found[settings[1]] > 0 and found[None] > 0


def test_frontier_tie_prefers_prior_and_acceptance_is_adjacent_per_axis() -> None:
    prior = Setting(0.1, 0.5, 2 / 3, 0.7)
    near = Setting(0.2, 1.0, 1 / 2, 0.8)
    far = Setting(0.3, 1.0, 1 / 2, 0.8)
    tied = Axes(0.5, 3)
    assert pareto([Point(far, tied), Point(near, tied), Point(prior, tied)], prior) == [
        Point(prior, tied)
    ]
    tuning: Counter[Setting | None] = Counter({prior: 500, None: 500})
    assert approval(tuning, Counter({near: 600, None: 400}), prior) == (prior, near, True)
    assert approval(tuning, Counter({far: 600, None: 400}), prior) == (prior, far, False)
    tuning.update([None])
    assert approval(tuning, Counter({near: 600}), prior) == (prior, near, False)
