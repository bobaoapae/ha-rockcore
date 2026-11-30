"""Tests of the energy accumulator."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from _load import load

energy = load("energy")

TZ = ZoneInfo("America/Sao_Paulo")
ST = "56708"
INV = "71247"


def at(day: int, hour: int, minute: int = 0, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=TZ)


def cloud_anchored(now: datetime) -> energy.EnergyAccumulator:
    acc = energy.EnergyAccumulator()
    acc.anchor_plant_from_cloud(ST, now, acc=5_000_000, day=40_000, month=900_000, year=4_000_000)
    acc.anchor_inverter_from_cloud(
        ST, INV, now, acc=824_210, day=10_214, month=216_578, year=824_210
    )
    return acc


def test_cloud_anchor_sets_periods() -> None:
    now = at(29, 15)
    acc = cloud_anchored(now)
    assert acc.inverter_energy(INV, None, now) == 824_210
    assert acc.inverter_energy(INV, "day", now) == 10_214
    assert acc.inverter_energy(INV, "month", now) == 216_578
    assert acc.plant_energy(ST, "day", now) == 40_000
    assert acc.plant_energy(ST, None, now) == 5_000_000
    # Anchoring again is a no-op.
    assert not acc.anchor_inverter_from_cloud(ST, INV, now, acc=1)
    assert not acc.anchor_plant_from_cloud(ST, now, acc=1)


def test_first_reading_anchors_then_adds() -> None:
    now = at(29, 15)
    acc = cloud_anchored(now)
    first = acc.read_ac(ST, INV, 809_588, now)
    assert first.result == energy.RESULT_ANCHORED
    assert first.refine_due
    assert acc.inverter_energy(INV, None, now) == 824_210

    later = now + timedelta(minutes=10)
    second = acc.read_ac(ST, INV, 809_688, later)
    assert (second.result, second.delta) == (energy.RESULT_ADDED, 100)
    assert acc.inverter_energy(INV, None, later) == 824_310
    assert acc.inverter_energy(INV, "day", later) == 10_314
    assert acc.plant_energy(ST, None, later) == 5_000_100
    assert acc.plant_energy(ST, "day", later) == 40_100


def test_counter_going_back_reanchors() -> None:
    """The module reboots at dusk and p6 drops; nothing may be lost or added."""
    now = at(29, 17, 50)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.read_ac(ST, INV, 809_600, now + timedelta(minutes=10))
    dropped = acc.read_ac(ST, INV, 809_100, now + timedelta(minutes=11))
    assert (dropped.result, dropped.delta) == (energy.RESULT_WENT_BACK, 0)
    after = acc.read_ac(ST, INV, 809_130, now + timedelta(minutes=21))
    assert after.delta == 30
    assert acc.inverter_energy(INV, None, now) == 824_210 + 12 + 30
    assert acc.plant_energy(ST, None, now) == 5_000_000 + 12 + 30


def test_implausible_step_reanchors() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    # 10 min at 2500 W x 1.5 + 50 Wh = 675 Wh at most.
    jump = acc.read_ac(ST, INV, 809_588 + 700, now + timedelta(minutes=10))
    assert jump.result == energy.RESULT_IMPLAUSIBLE
    assert acc.inverter_energy(INV, None, now) == 824_210
    ok = acc.read_ac(ST, INV, 809_588 + 700 + 600, now + timedelta(minutes=20))
    assert ok.result == energy.RESULT_ADDED
    assert ok.delta == 600


def test_day_rollover() -> None:
    evening = at(29, 18)
    acc = cloud_anchored(evening)
    acc.read_ac(ST, INV, 809_588, evening)
    acc.read_ac(ST, INV, 809_688, evening + timedelta(minutes=5))
    assert acc.inverter_energy(INV, "day", evening) == 10_314

    midnight = at(30, 0, 1)
    # Before any reading of the new day, the day reads 0, the month keeps going.
    assert acc.inverter_energy(INV, "day", midnight) == 0
    assert acc.plant_energy(ST, "day", midnight) == 0
    assert acc.inverter_energy(INV, "month", midnight) == 216_678

    morning = at(30, 7)
    acc.read_ac(ST, INV, 809_738, morning)
    assert acc.inverter_energy(INV, "day", morning) == 50
    assert acc.plant_energy(ST, "day", morning) == 50
    assert acc.inverter_energy(INV, "month", morning) == 216_728


def test_month_and_year_rollover() -> None:
    last = datetime(2026, 12, 31, 18, 0, tzinfo=TZ)
    acc = cloud_anchored(last)
    acc.read_ac(ST, INV, 1_000, last)
    acc.read_ac(ST, INV, 1_100, last + timedelta(minutes=10))
    first = datetime(2027, 1, 1, 8, 0, tzinfo=TZ)
    acc.read_ac(ST, INV, 1_150, first)
    assert acc.inverter_energy(INV, "day", first) == 50
    assert acc.inverter_energy(INV, "month", first) == 50
    assert acc.inverter_energy(INV, "year", first) == 50
    assert acc.plant_energy(ST, "year", first) == 50


def test_rollover_uses_local_time() -> None:
    """23:30 in Sao Paulo is already the next day in UTC; the day must not roll."""
    late = at(29, 23, 30)
    acc = cloud_anchored(late)
    acc.read_ac(ST, INV, 1_000, late)
    acc.read_ac(ST, INV, 1_010, late + timedelta(minutes=10))
    assert acc.inverter_energy(INV, "day", late + timedelta(minutes=10)) == 10_224


def test_restart_in_the_middle_of_the_day() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.read_ac(ST, INV, 809_888, now + timedelta(minutes=10))
    for index, raw in enumerate((191_784, 235_612, 157_036, 225_156), start=1):
        acc.read_input(ST, INV, index, raw, now)
        acc.read_input(ST, INV, index, raw + 50, now + timedelta(minutes=10))

    restored = energy.EnergyAccumulator.from_dict(acc.to_dict())
    later = now + timedelta(minutes=20)
    for target in (acc, restored):
        result = target.read_ac(ST, INV, 809_988, later)
        assert result.delta == 100
        assert result.refine_due  # never refined in this test
        target.read_input(ST, INV, 2, 235_612 + 80, later)
    assert restored.to_dict() == acc.to_dict()
    assert restored.inverter_energy(INV, "day", later) == 10_214 + 400
    assert restored.plant_energy(ST, "day", later) == 40_400
    assert restored.input_energy(INV, 2) == 235_612 + 80
    assert restored.input_energy(INV, 1) == 191_834


def test_input_counter_anchors_and_reanchors() -> None:
    now = at(29, 12)
    acc = energy.EnergyAccumulator()
    acc.read_input(ST, INV, 1, 191_784, now)
    assert acc.input_energy(INV, 1) == 191_784
    acc.read_input(ST, INV, 1, 191_000, now + timedelta(minutes=1))  # reboot
    acc.read_input(ST, INV, 1, 191_040, now + timedelta(minutes=11))
    assert acc.input_energy(INV, 1) == 191_824
    # One input cannot do 300 Wh in 10 min (800 W x 1/6 h x 1.5 + 50 = 250).
    result = acc.read_input(ST, INV, 1, 191_340, now + timedelta(minutes=21))
    assert result.result == energy.RESULT_IMPLAUSIBLE
    assert acc.input_energy(INV, 1) == 191_824
    assert acc.input_energy(INV, 3) is None


def test_refine_due_until_refined_even_after_restart() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    assert acc.read_ac(ST, INV, 809_588, now).refine_due
    # Not refined yet (the cloud call failed): still due on the next reading,
    # even though prev is known now and after a restore.
    restored = energy.EnergyAccumulator.from_dict(acc.to_dict())
    assert restored.read_ac(ST, INV, 809_600, now + timedelta(minutes=10)).refine_due
    restored.give_up_refine(INV)
    assert not restored.read_ac(ST, INV, 809_610, now + timedelta(minutes=20)).refine_due


def test_refine_takes_cloud_lifetime_and_periods() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.refine(
        INV,
        now,
        {"acc": 824_260, "day": 10_264, "month": 216_628, "year": None},
        {"acc": 5_000_050, "day": 40_050, "month": None, "year": None},
    )
    assert acc.inverter_energy(INV, None, now) == 824_260
    assert acc.inverter_energy(INV, "day", now) == 10_264
    assert acc.inverter_energy(INV, "month", now) == 216_628
    assert acc.inverter_energy(INV, "year", now) == 824_210  # not reported: kept
    assert acc.plant_energy(ST, None, now) == 5_000_050
    assert acc.plant_energy(ST, "day", now) == 40_050
    assert not acc.refine_due(INV)
    # Once only.
    acc.refine(INV, now, {"acc": 900_000})
    assert acc.inverter_energy(INV, None, now) == 824_260


def test_refine_never_lowers_a_total() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.refine(INV, now, {"acc": 800_000, "day": 5_000}, {"acc": 1, "day": 2})
    assert acc.inverter_energy(INV, None, now) == 824_210
    # No jump of the total: the periods cannot move either way.
    assert acc.inverter_energy(INV, "day", now) == 10_214
    assert acc.plant_energy(ST, None, now) == 5_000_000
    assert acc.plant_energy(ST, "day", now) == 40_000


def test_refine_days_later_takes_today_from_cloud() -> None:
    """An inverter that reaches the proxy days after the anchor."""
    anchor_day = at(25, 12)
    acc = cloud_anchored(anchor_day)
    later = at(29, 9)
    assert acc.read_ac(ST, INV, 809_588, later).refine_due
    acc.refine(INV, later, {"acc": 860_000, "day": 1_200, "month": 252_368, "year": 860_000})
    assert acc.inverter_energy(INV, None, later) == 860_000
    assert acc.inverter_energy(INV, "day", later) == 1_200
    assert acc.inverter_energy(INV, "month", later) == 252_368


def test_reset_for_cloud_keeps_totals() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.refine(INV, now, {"acc": 824_210})
    acc.read_ac(ST, INV, 809_688, now + timedelta(minutes=10))
    acc.read_input(ST, INV, 1, 191_784, now)
    acc.read_input(ST, INV, 1, 191_884, now + timedelta(minutes=10))
    acc.reset_for_cloud()
    assert acc.inverter_energy(INV, None, now) == 824_310
    assert acc.inverter_energy(INV, "day", now) == 10_314
    assert acc.plant_energy(ST, None, now) == 5_000_100
    assert acc.input_energy(INV, 1) == 191_884
    assert acc.refine_due(INV)
    assert acc.plant_cloud_anchor[ST]

    # Back on local, cloud down: the first p6 (now lower) only anchors prev.
    later = now + timedelta(hours=2)
    result = acc.read_ac(ST, INV, 700_000, later)
    assert (result.result, result.delta, result.refine_due) == (energy.RESULT_ANCHORED, 0, True)
    assert acc.inverter_energy(INV, None, later) == 824_310
    acc.read_input(ST, INV, 1, 195_000, later)
    assert acc.input_energy(INV, 1) == 191_884
    # The cloud comes back with what it counted meanwhile.
    acc.refine(INV, later, {"acc": 826_000, "day": 12_004}, {"acc": 5_001_800, "day": 41_800})
    assert acc.inverter_energy(INV, None, later) == 826_000
    assert acc.inverter_energy(INV, "day", later) == 12_004
    assert acc.plant_energy(ST, None, later) == 5_001_800
    assert acc.plant_energy(ST, "day", later) == 41_800


def test_raw_anchor_is_refined_when_cloud_appears() -> None:
    now = at(29, 12)
    acc = energy.EnergyAccumulator()
    assert acc.read_ac(ST, INV, 809_588, now).refine_due
    acc.refine(INV, now, {"acc": 824_210, "day": 10_214}, {"acc": 824_210, "day": 10_214})
    assert acc.inverter_energy(INV, None, now) == 824_210
    # The day can grow by at most the jump of the total.
    assert acc.inverter_energy(INV, "day", now) == 10_214
    assert acc.plant_energy(ST, None, now) == 824_210


def test_realign_ignores_spurious_zeros() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.refine(INV, now, {"acc": 0, "day": 0, "month": 0, "year": None}, {"acc": 0, "day": 0})
    assert acc.inverter_energy(INV, None, now) == 824_210
    assert acc.inverter_energy(INV, "day", now) == 10_214
    assert acc.inverter_energy(INV, "month", now) == 216_578
    assert acc.plant_energy(ST, "day", now) == 40_000


def test_realign_stale_day_after_midnight() -> None:
    """At 06h the cloud still reports yesterday's dayEnergy: at most the jump counts."""
    evening = at(29, 18)
    acc = cloud_anchored(evening)
    morning = at(30, 6)
    acc.read_ac(ST, INV, 809_588, morning)
    acc.refine(
        INV,
        morning,
        {"acc": 824_230, "day": 10_214},
        {"acc": 5_000_020, "day": 40_000},  # plant day lagging too
    )
    assert acc.inverter_energy(INV, None, morning) == 824_230
    assert acc.inverter_energy(INV, "day", morning) == 20
    assert acc.plant_energy(ST, "day", morning) == 20


def test_realign_plant_day_lagging_behind() -> None:
    now = at(29, 12)
    acc = cloud_anchored(now)
    acc.read_ac(ST, INV, 809_588, now)
    acc.read_ac(ST, INV, 809_688, now + timedelta(minutes=10))
    # The cloud's plant day has not caught up with ours: ours is kept.
    acc.refine(INV, now, {"acc": 824_310}, {"acc": 5_000_100, "day": 39_000})
    assert acc.plant_energy(ST, "day", now) == 40_100


def test_inverter_arriving_three_days_later() -> None:
    anchor_day = at(26, 12)
    acc = cloud_anchored(anchor_day)
    later = at(29, 10)
    acc.read_ac(ST, INV, 809_588, later)
    acc.refine(INV, later, {"acc": 850_000, "day": 3_000, "month": 242_368})
    assert acc.inverter_energy(INV, None, later) == 850_000
    assert acc.inverter_energy(INV, "day", later) == 3_000
    assert acc.inverter_energy(INV, "month", later) == 242_368


def test_last_seen_is_persisted() -> None:
    acc = energy.EnergyAccumulator()
    acc.last_seen[INV] = 1795988803.5
    assert energy.EnergyAccumulator.from_dict(acc.to_dict()).last_seen == {INV: 1795988803.5}


def test_without_cloud_plant_is_sum_of_inverters() -> None:
    now = at(29, 12)
    acc = energy.EnergyAccumulator()
    acc.read_ac(ST, "a", 1_000, now)
    acc.read_ac(ST, "b", 2_000, now)
    assert acc.plant_energy(ST, None, now) == 3_000
    assert acc.plant_energy(ST, "day", now) == 0
    # Raw anchors still ask for one cloud refinement.
    assert acc.read_ac(ST, "a", 1_010, now).refine_due
    acc.read_ac(ST, "a", 1_100, now + timedelta(minutes=10))
    acc.read_ac(ST, "b", 2_050, now + timedelta(minutes=10))
    assert acc.plant_energy(ST, None, now) == 3_150
    assert acc.plant_energy(ST, "day", now) == 150
    assert acc.inverter_energy("a", "day", now) == 100


def test_cloud_inverters_without_cloud_plant() -> None:
    now = at(29, 12)
    acc = energy.EnergyAccumulator()
    acc.anchor_inverter_from_cloud(ST, "a", now, acc=1_000, day=100)
    acc.anchor_inverter_from_cloud(ST, "b", now, acc=2_000, day=200)
    assert acc.plant_energy(ST, None, now) == 3_000
    assert acc.plant_energy(ST, "day", now) == 0


def test_from_dict_tolerates_garbage() -> None:
    acc = energy.EnergyAccumulator.from_dict(None)
    assert acc.inverters == {}
    acc = energy.EnergyAccumulator.from_dict({"plants": {"1": {"starts": {"day": "bad"}}}})
    assert acc.plants["1"].starts == {}


@pytest.mark.parametrize("period", ["day", "month", "year"])
def test_unanchored_values_are_none(period: str) -> None:
    acc = energy.EnergyAccumulator()
    assert acc.inverter_energy(INV, period, at(29, 12)) is None
    assert acc.plant_energy(ST, period, at(29, 12)) is None
