from eval.commerce.calibration_v2 import exchange_passes
from eval.commerce.parameters import load_parameters


def test_exchange_brackets_expect_opposite_choices_around_registered_value() -> None:
    prior = load_parameters()
    # One walking minute has the same utility as 885 JPY under this prior.
    assert exchange_passes(prior, "station_minutes", 1, 885 * 0.67, 15_000, better=True)
    assert exchange_passes(prior, "station_minutes", 1, 885 * 1.5, 15_000, better=False)
    assert not exchange_passes(prior, "station_minutes", 1, 885 * 0.67, 15_000, better=False)
    assert not exchange_passes(prior, "station_minutes", 1, 885 * 1.5, 15_000, better=True)
