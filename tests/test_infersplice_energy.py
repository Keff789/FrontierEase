import pytest

from infersplice.energy import EnergyIntegration, PowerSample, integrate_power


def test_integrates_only_valid_adjacent_power_samples():
    samples = (
        PowerSample(0, 100),
        PowerSample(2, 200),
        PowerSample(3, None),
        PowerSample(4, 400),
        PowerSample(5, 50, reset=True),
        PowerSample(6, 70),
        PowerSample(6, 0),
        PowerSample(20, 10),
        PowerSample(22, 30),
    )
    result = integrate_power(iter(samples), max_gap_seconds=3)
    assert result == EnergyIntegration(400, 5, 3, 1, 1, 1, 1, 9)


def test_no_interval_stays_unknown_and_real_zero_remains_zero():
    assert integrate_power([], max_gap_seconds=1).energy_joules is None
    samples = [PowerSample(0, 0), PowerSample(1, 0)]
    assert integrate_power(samples, max_gap_seconds=1).energy_joules == 0


@pytest.mark.parametrize("value", [True, float("inf"), float("nan"), 10**400, "1"])
def test_invalid_samples_and_interval_limits_are_rejected(value):
    with pytest.raises(ValueError):
        PowerSample(value, 100)
    with pytest.raises(ValueError):
        PowerSample(0, value)
    with pytest.raises(ValueError):
        integrate_power([], max_gap_seconds=value)


def test_arithmetic_overflow_is_rejected():
    with pytest.raises(ValueError, match="overflow"):
        integrate_power([PowerSample(0, 1e308), PowerSample(10, 1e308)], max_gap_seconds=10)
