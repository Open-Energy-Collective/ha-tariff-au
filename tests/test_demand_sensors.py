"""Tests for the demand sensors over a DemandManager: values, attributes and lifecycle."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from homeassistant.core import State
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components.oec_tariff_au.coordinator import DemandWindowsUnavailable
from custom_components.oec_tariff_au.demand_manager import DemandManager
from custom_components.oec_tariff_au.demand_sensors import (
    OecDemandSurchargePerKwhSensor,
    OecMonthlyDemandChargeSensor,
    OecMonthPeakDemandSensor,
    async_setup_demand_sensors,
)
from custom_components.oec_tariff_au.demand_windows import charge_key
from custom_components.oec_tariff_au.window_cache import DemandWindowCache

from .fixtures import EVO_023, LBAD, LBAD_0_12, N72, NASN12, windows_coordinator

POWER = "sensor.power"
ENTRY_ID = "test_entry"
MELBOURNE = ZoneInfo("Australia/Melbourne")


class FakeCoordinator:
    """Minimal stand-in for OecTariffCoordinator: only what the sensors read."""

    def __init__(self, demand_charges):
        self.dnsp = "test_dnsp"
        self.tariff = "test_tariff"
        self.tariff_detail = {"demand_charges": demand_charges}
        self.data = {"detail": self.tariff_detail, "rate": {}}
        self.dnsp_time_zone = MELBOURNE

    def async_add_listener(self, update_callback, context=None):
        """CoordinatorEntity.async_added_to_hass() needs this to register."""
        return lambda: None


class FakeEntry:
    entry_id = ENTRY_ID

    def __init__(self, data=None):
        self.data = data or {}


class FakeAddEntities:
    def __init__(self):
        self.added = []

    def __call__(self, entities):
        self.added.extend(entities)


async def _manager(hass, tariff, now=None, coordinator=None, charges=None, billing_day=1):
    """A manager on `tariff`; its cache is refreshed at `now` when one is given."""
    await hass.config.async_set_time_zone(tariff["timezone"])
    cache = DemandWindowCache(
        hass, coordinator or windows_coordinator(tariff), ENTRY_ID, billing_day
    )
    if now is not None:
        await cache.async_refresh(now)
    return DemandManager(hass, POWER, cache, charges or tariff["demand_charges"], 1)


def _set_peak(manager, charge, kw, recorded_at=None):
    tracker = manager.trackers[charge_key(charge)]
    tracker.month_peak_kw = kw
    tracker.month_peak_recorded_at = recorded_at
    return tracker


# --- Monthly Demand Charge --------------------------------------------------


async def test_monthly_charge_sums_charges(hass, freezer):
    freezer.move_to(datetime(2027, 1, 15, 12, 0, tzinfo=ZoneInfo("Australia/Sydney")))
    summer = N72["demand_charges"][0]  # rate 5.454, billed in its months 11 to 3
    off_peak = {**EVO_023["demand_charges"][2], "rate": 1.0}
    manager = await _manager(hass, N72, charges=[summer, off_peak])
    _set_peak(manager, summer, 4.0)
    _set_peak(manager, off_peak, 2.0)
    sensor = OecMonthlyDemandChargeSensor(FakeCoordinator([summer, off_peak]), FakeEntry(), manager)

    assert sensor.native_value == 23.82
    assert sensor.extra_state_attributes["charges"] == [
        {"period": "peak", "months": [1, 2, 3, 11, 12], "amount": 21.82},
        {"period": "off_peak", "months": None, "amount": 2.0},
    ]


async def test_monthly_charge_is_zero_with_no_peak(hass):
    manager = await _manager(hass, N72)
    coordinator = FakeCoordinator(N72["demand_charges"])
    sensor = OecMonthlyDemandChargeSensor(coordinator, FakeEntry(), manager)

    assert sensor.native_value == 0.0


async def test_lbad_monthly_charge_keeps_out_of_season_peak_across_reset(hass, freezer):
    adelaide = ZoneInfo("Australia/Adelaide")
    manager = await _manager(hass, LBAD_0_12, datetime(2027, 3, 31, 18, 0, tzinfo=adelaide))
    peak, anytime = LBAD_0_12["demand_charges"]
    _set_peak(manager, peak, 6.0)
    _set_peak(manager, anytime, 2.0)
    manager.cache.async_refresh = AsyncMock()
    sensor = OecMonthlyDemandChargeSensor(
        FakeCoordinator(LBAD_0_12["demand_charges"]), FakeEntry(), manager
    )

    reset_at = datetime(2027, 4, 1, 0, 0, 30, tzinfo=adelaide)
    freezer.move_to(reset_at)
    manager._async_sample(reset_at)
    await hass.async_block_till_done()

    # The peak charge is billed every month (billed_months), so both charges bill on the
    # last 12 months' peak: 6.0 * 10.224 + 2.0 * 1.89.
    assert sensor.native_value == 65.12
    assert sensor.extra_state_attributes["charges"] == [
        {"period": "peak", "months": [1, 2, 3, 11, 12], "amount": 61.34},
        {"period": "anytime", "months": None, "amount": 3.78},
    ]


# billed_months (#36): a charge bills only in its billed months; null means its months.

SUMMER_ROLLING = {
    **N72["demand_charges"][0],  # months 11 to 3, rate 5.454
    "peak_period": "rolling_12_months",
}


async def _billed_sensor(hass, freezer, charges, when):
    freezer.move_to(when)
    manager = await _manager(hass, N72, charges=charges)
    sensor = OecMonthlyDemandChargeSensor(FakeCoordinator(charges), FakeEntry(), manager)
    return manager, sensor


async def test_charge_without_billed_months_bills_only_in_its_months(hass, freezer):
    june = datetime(2027, 6, 10, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor(hass, freezer, [SUMMER_ROLLING], june)
    _set_peak(manager, SUMMER_ROLLING, 4.0)

    assert sensor.native_value == 0.0
    assert sensor.extra_state_attributes["charges"] == [
        {"period": "peak", "months": [1, 2, 3, 11, 12], "amount": 0.0},
    ]


async def test_null_billed_months_bills_in_its_months(hass, freezer):
    charge = {**SUMMER_ROLLING, "billed_months": None}
    january = datetime(2027, 1, 10, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor(hass, freezer, [charge], january)
    _set_peak(manager, charge, 4.0)

    assert sensor.native_value == 21.82


async def test_billed_months_bill_outside_the_measured_months(hass, freezer):
    charge = {**SUMMER_ROLLING, "billed_months": list(range(1, 13))}
    june = datetime(2027, 6, 10, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor(hass, freezer, [charge], june)
    _set_peak(manager, charge, 4.0)

    assert sensor.native_value == 21.82


async def test_billed_months_exclude_a_measured_month(hass, freezer):
    charge = {**SUMMER_ROLLING, "billed_months": [11, 12]}
    january = datetime(2027, 1, 10, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor(hass, freezer, [charge], january)
    _set_peak(manager, charge, 4.0)

    assert sensor.native_value == 0.0


async def _billed_sensor_on_billing_day(hass, freezer, charges, when, billing_day):
    freezer.move_to(when)
    await hass.config.async_set_time_zone(N72["timezone"])
    cache = DemandWindowCache(hass, windows_coordinator(N72), ENTRY_ID, billing_day)
    manager = DemandManager(hass, POWER, cache, charges, billing_day)
    sensor = OecMonthlyDemandChargeSensor(FakeCoordinator(charges), FakeEntry(), manager)
    return manager, sensor


async def test_billing_month_started_in_season_bills_after_the_calendar_month_ends(
    hass, freezer
):
    # Billing day 15: the month 15 March to 15 April holds March, so the summer charge
    # (months 11 to 3) is billed on 5 April for the peak measured in March.
    summer = N72["demand_charges"][0]  # rate 5.454
    april_5 = datetime(2027, 4, 5, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor_on_billing_day(hass, freezer, [summer], april_5, 15)
    _set_peak(manager, summer, 4.0, datetime(2027, 3, 20, 17, 0, tzinfo=ZoneInfo("Australia/Sydney")))

    assert sensor.native_value == 21.82
    assert sensor.extra_state_attributes["charges"][0]["amount"] == 21.82


async def test_billing_month_entirely_out_of_season_is_not_billed(hass, freezer):
    summer = N72["demand_charges"][0]
    may_5 = datetime(2027, 5, 5, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor_on_billing_day(hass, freezer, [summer], may_5, 15)
    _set_peak(manager, summer, 4.0)

    assert sensor.native_value == 0.0


async def test_billing_month_starting_before_the_season_bills_once_it_starts(hass, freezer):
    summer = N72["demand_charges"][0]
    sydney = ZoneInfo("Australia/Sydney")
    oct_20 = datetime(2026, 10, 20, 12, 0, tzinfo=sydney)
    manager, sensor = await _billed_sensor_on_billing_day(hass, freezer, [summer], oct_20, 15)
    _set_peak(manager, summer, 4.0)
    assert sensor.native_value == 0.0

    freezer.move_to(datetime(2026, 11, 2, 12, 0, tzinfo=sydney))
    assert sensor.native_value == 21.82


async def test_charge_with_no_months_bills_every_month(hass, freezer):
    anytime = {**EVO_023["demand_charges"][2], "rate": 1.0}
    june = datetime(2027, 6, 10, 12, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    manager, sensor = await _billed_sensor(hass, freezer, [anytime], june)
    _set_peak(manager, anytime, 2.0)

    assert sensor.native_value == 2.0


# --- Demand Surcharge -------------------------------------------------------

SURCHARGE_CHARGE = {
    "period": "peak",
    "rate": 10.0,
    "unit": "kW",
    "start": "16:00",
    "end": "20:00",
    "days": "all",
    "months": None,
    "measurement_method": "30min_max",
    "peak_period": "month",
}
SURCHARGE_TARIFF = {**NASN12, "demand_charges": [SURCHARGE_CHARGE]}


def _first_twenty_days(charge: dict, day: date):
    """Four hours on each of the month's first 20 days: 80 window hours."""
    return (charge["start"], charge["end"]) if day.day <= 20 else None


async def test_surcharge_uses_exact_window_hours(hass, freezer):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=MELBOURNE)
    coordinator = windows_coordinator(SURCHARGE_TARIFF, spans=_first_twenty_days)
    manager = await _manager(hass, SURCHARGE_TARIFF, now, coordinator)
    _set_peak(manager, SURCHARGE_CHARGE, 3.0)
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator([SURCHARGE_CHARGE]), FakeEntry(), manager
    )

    freezer.move_to(now)
    assert sensor.native_value == 0.125


async def test_surcharge_skips_charges_without_peak(hass, freezer):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=MELBOURNE)
    manager = await _manager(hass, NASN12, now)
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator(NASN12["demand_charges"]), FakeEntry(), manager
    )

    freezer.move_to(now)
    assert sensor.native_value == 0.0


async def test_surcharge_is_zero_without_cover(hass):
    manager = await _manager(hass, NASN12)
    _set_peak(manager, NASN12["demand_charges"][0], 3.0)
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator(NASN12["demand_charges"]), FakeEntry(), manager
    )

    assert sensor.native_value == 0.0


def _unseeded_after_june(tariff):
    """A coordinator that 404s any range past 1 July 2027, as before the next year is seeded."""
    coordinator = windows_coordinator(tariff)
    fetch = coordinator.async_fetch_demand_windows.side_effect
    first_july = datetime(2027, 7, 1, tzinfo=MELBOURNE)

    def unseeded(start, end):
        if end > first_july:
            raise DemandWindowsUnavailable("not found", 404)
        return fetch(start, end)

    coordinator.async_fetch_demand_windows.side_effect = unseeded
    return coordinator


async def test_surcharge_is_unknown_while_the_month_is_cut_at_an_unseeded_1_july(hass, freezer):
    """#26: a month cached only to 1 July has too few window hours; no rate is divided by them."""
    now = datetime(2027, 6, 20, 12, 0, tzinfo=MELBOURNE)
    manager = await _manager(
        hass, SURCHARGE_TARIFF, now, _unseeded_after_june(SURCHARGE_TARIFF), billing_day=15
    )
    _set_peak(manager, SURCHARGE_CHARGE, 3.0)
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator([SURCHARGE_CHARGE]), FakeEntry(), manager
    )

    freezer.move_to(now)
    assert manager.cache.covers(now)
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["partial_month"] is True


async def test_surcharge_is_exact_once_the_cut_month_is_fully_cached(hass, freezer):
    now = datetime(2027, 6, 20, 12, 0, tzinfo=MELBOURNE)
    coordinator = _unseeded_after_june(SURCHARGE_TARIFF)
    manager = await _manager(hass, SURCHARGE_TARIFF, now, coordinator, billing_day=15)
    _set_peak(manager, SURCHARGE_CHARGE, 3.0)
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator([SURCHARGE_CHARGE]), FakeEntry(), manager
    )
    # The next year is seeded: the month holding `now` is refetched over its full range.
    coordinator.async_fetch_demand_windows.side_effect = windows_coordinator(
        SURCHARGE_TARIFF
    ).async_fetch_demand_windows.side_effect
    later = now + timedelta(days=1, minutes=1)
    await manager.cache.async_refresh(later)

    freezer.move_to(later)
    assert sensor.native_value is not None and sensor.native_value > 0
    assert sensor.extra_state_attributes["partial_month"] is False


async def test_surcharge_is_zero_in_a_cut_month_with_no_peak(hass, freezer):
    """No charge has a peak, so no rate is divided: 0 is exact whatever the window hours."""
    now = datetime(2027, 6, 20, 12, 0, tzinfo=MELBOURNE)
    manager = await _manager(
        hass, SURCHARGE_TARIFF, now, _unseeded_after_june(SURCHARGE_TARIFF), billing_day=15
    )
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator([SURCHARGE_CHARGE]), FakeEntry(), manager
    )

    freezer.move_to(now)
    assert sensor.native_value == 0.0
    assert sensor.extra_state_attributes["partial_month"] is True


async def test_surcharge_full_month_reports_partial_month_false(hass, freezer):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=MELBOURNE)
    manager = await _manager(hass, SURCHARGE_TARIFF, now)
    sensor = OecDemandSurchargePerKwhSensor(
        FakeCoordinator([SURCHARGE_CHARGE]), FakeEntry(), manager
    )

    freezer.move_to(now)
    assert sensor.extra_state_attributes["partial_month"] is False


# --- Month Peak Demand ------------------------------------------------------


async def test_month_peak_is_highest_chargeable_peak(hass):
    manager = await _manager(hass, N72)
    summer, winter = N72["demand_charges"]
    _set_peak(manager, summer, 3.25, datetime(2027, 1, 12, 17, 0, tzinfo=MELBOURNE))
    _set_peak(manager, winter, 1.5)
    sensor = OecMonthPeakDemandSensor(FakeCoordinator(N72["demand_charges"]), FakeEntry(), manager)

    assert sensor.native_value == 3.25
    attributes = sensor.extra_state_attributes
    assert attributes["demand_recorded_at"] == "2027-01-12T17:00:00+11:00"
    assert attributes["charges"] == [
        {
            "period": "peak",
            "months": [1, 2, 3, 11, 12],
            "unit": "kW",
            "measurement_method": "30min_max",
            "peak_period": "month",
            "peak": 3.25,
            "demand_recorded_at": "2027-01-12T17:00:00+11:00",
        },
        {
            "period": "peak",
            "months": [4, 5, 6, 7, 8, 9, 10],
            "unit": "kW",
            "measurement_method": "30min_max",
            "peak_period": "month",
            "peak": 1.5,
            "demand_recorded_at": None,
        },
    ]
    assert attributes["billing_day"] == 1
    assert attributes["power_entity"] == POWER
    assert attributes["last_reset"] is None
    for dropped in ("demand_window", "demand_days", "season_months", "measurement_method"):
        assert dropped not in attributes


async def test_kva_charge_marked_measured_as_kw(hass):
    manager = await _manager(hass, LBAD)
    sensor = OecMonthPeakDemandSensor(FakeCoordinator(LBAD["demand_charges"]), FakeEntry(), manager)

    charges = sensor.extra_state_attributes["charges"]
    assert [c["unit"] for c in charges] == ["kVA", "kVA"]
    assert all(c["measured_as"] == "kW" for c in charges)


async def test_current_block_samples_counts_an_open_daily_window_avg_day(hass):
    adelaide = ZoneInfo("Australia/Adelaide")
    now = datetime(2027, 1, 15, 18, 0, tzinfo=adelaide)
    manager = await _manager(hass, LBAD_0_12, now)
    manager.last_reset = datetime(2027, 1, 1, tzinfo=adelaide)
    hass.states.async_set(POWER, "3000", {"unit_of_measurement": "W"})
    for minutes in (0, 31, 62):
        manager._async_sample(now + timedelta(minutes=minutes))
    sensor = OecMonthPeakDemandSensor(
        FakeCoordinator(LBAD_0_12["demand_charges"]), FakeEntry(), manager
    )

    assert sensor.extra_state_attributes["current_block_samples"] == 3


async def test_kw_charge_has_no_measured_as(hass):
    manager = await _manager(hass, N72)
    sensor = OecMonthPeakDemandSensor(FakeCoordinator(N72["demand_charges"]), FakeEntry(), manager)

    assert all("measured_as" not in c for c in sensor.extra_state_attributes["charges"])


async def _added_month_peak(hass, manager):
    sensor = OecMonthPeakDemandSensor(
        FakeCoordinator(N72["demand_charges"]), FakeEntry(), manager
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.month_peak_demand"
    await sensor.async_added_to_hass()
    return sensor


async def test_month_peak_sensor_starts_manager_with_no_prior_state(hass):
    manager = await _manager(hass, N72)
    sensor = await _added_month_peak(hass, manager)
    try:
        assert sensor.native_value == 0.0
        assert manager._unsub_timer is not None
    finally:
        await sensor.async_will_remove_from_hass()


async def test_month_peak_sensor_restores_a_1_2_blob_onto_the_first_charge(hass):
    saved_data = {
        "month_peak_kw": 6.75,
        "previous_month_peak_kw": 5.5,
        "monthly_peaks_12": [5.5, 6.0],
        "last_reset": "2027-01-01T00:00:00+11:00",
    }
    mock_restore_cache_with_extra_data(
        hass, [(State("sensor.month_peak_demand", "6.75"), saved_data)]
    )
    manager = await _manager(hass, N72)
    sensor = await _added_month_peak(hass, manager)
    try:
        first, second = (manager.trackers[charge_key(c)] for c in N72["demand_charges"])
        assert first.month_peak_kw == 6.75
        assert first.monthly_peaks_12 == [(5.5, None), (6.0, None)]
        assert second.month_peak_kw == 0.0
        assert manager.last_reset == datetime.fromisoformat("2027-01-01T00:00:00+11:00")
    finally:
        await sensor.async_will_remove_from_hass()


async def test_month_peak_sensor_starts_measuring_after_a_damaged_restore(hass):
    """#46: unreadable saved times are dropped and the manager starts."""
    summer = N72["demand_charges"][0]
    state = {
        "month_peak_kw": 6.75,
        "month_peak_recorded_at": "not-a-time",
        "monthly_peaks_12": [[5.5, "not-a-time"]],
        "last_reset": "not-a-time",
        "day_start": "not-a-time",
    }
    saved_data = {
        "version": 2,
        "last_reset": "not-a-time",
        "trackers": [{"period": summer["period"], "months": summer["months"], "state": state}],
    }
    mock_restore_cache_with_extra_data(
        hass, [(State("sensor.month_peak_demand", "6.75"), saved_data)]
    )
    manager = await _manager(hass, N72)
    sensor = await _added_month_peak(hass, manager)
    try:
        assert manager._unsub_timer is not None
        tracker = manager.trackers[charge_key(summer)]
        assert tracker.month_peak_kw == 6.75
        assert tracker.month_peak_recorded_at is None
        assert manager.last_reset is None
    finally:
        await sensor.async_will_remove_from_hass()


async def test_month_peak_sensor_starts_when_the_restore_raises(hass, caplog):
    """#46: a restore failure is logged and measurement starts."""
    order = []
    manager = await _manager(hass, N72)

    def _raise(data):
        raise ValueError("unreadable")

    manager.restore_state = _raise
    manager.start = lambda: order.append("start")
    manager.stop = lambda: None
    mock_restore_cache_with_extra_data(
        hass, [(State("sensor.month_peak_demand", "1.0"), {"month_peak_kw": 1.0})]
    )

    sensor = await _added_month_peak(hass, manager)
    await sensor.async_will_remove_from_hass()

    assert order == ["start"]
    assert "Demand restore data could not be read" in caplog.text


async def test_month_peak_sensor_restores_before_starting(hass):
    order = []
    manager = await _manager(hass, N72)
    manager.restore_state = lambda data: order.append("restore")
    manager.start = lambda: order.append("start")
    manager.stop = lambda: None
    mock_restore_cache_with_extra_data(
        hass, [(State("sensor.month_peak_demand", "1.0"), {"month_peak_kw": 1.0})]
    )

    sensor = await _added_month_peak(hass, manager)
    await sensor.async_will_remove_from_hass()

    assert order == ["restore", "start"]


async def test_month_peak_sensor_stops_manager_on_removal(hass):
    manager = await _manager(hass, N72)
    sensor = await _added_month_peak(hass, manager)
    assert manager._unsub_timer is not None

    await sensor.async_will_remove_from_hass()
    assert manager._unsub_timer is None


async def test_month_peak_extra_restore_state_data_is_manager_state(hass):
    manager = await _manager(hass, N72)
    _set_peak(manager, N72["demand_charges"][0], 2.0)
    sensor = OecMonthPeakDemandSensor(FakeCoordinator(N72["demand_charges"]), FakeEntry(), manager)

    assert sensor.extra_restore_state_data.as_dict() == manager.save_state()


# --- async_setup_demand_sensors ---------------------------------------------


def _cache(hass):
    return DemandWindowCache(hass, windows_coordinator(N72), ENTRY_ID, 1)


async def test_setup_skips_without_power_entity(hass):
    add_entities = FakeAddEntities()

    manager = await async_setup_demand_sensors(
        hass, FakeEntry({}), FakeCoordinator(N72["demand_charges"]), _cache(hass), add_entities
    )

    assert manager is None
    assert add_entities.added == []


async def test_setup_skips_without_demand_charges(hass):
    add_entities = FakeAddEntities()

    manager = await async_setup_demand_sensors(
        hass,
        FakeEntry({"power_entity": POWER}),
        FakeCoordinator([]),
        _cache(hass),
        add_entities,
    )

    assert manager is None
    assert add_entities.added == []


async def test_setup_builds_manager_and_three_entities(hass):
    add_entities = FakeAddEntities()
    cache = _cache(hass)

    manager = await async_setup_demand_sensors(
        hass,
        FakeEntry({"power_entity": POWER, "billing_day": 5}),
        FakeCoordinator(N72["demand_charges"]),
        cache,
        add_entities,
    )

    assert isinstance(manager, DemandManager)
    assert manager.power_entity_id == POWER
    assert manager.billing_day == 5
    assert manager.cache is cache
    assert list(manager.trackers) == [charge_key(c) for c in N72["demand_charges"]]
    assert [type(e) for e in add_entities.added] == [
        OecMonthPeakDemandSensor,
        OecMonthlyDemandChargeSensor,
        OecDemandSurchargePerKwhSensor,
    ]


async def test_setup_defaults_billing_day_when_unset(hass):
    manager = await async_setup_demand_sensors(
        hass,
        FakeEntry({"power_entity": POWER}),
        FakeCoordinator(N72["demand_charges"]),
        _cache(hass),
        FakeAddEntities(),
    )

    assert manager.billing_day == 1


async def test_setup_manager_reads_the_latest_tariff_detail(hass):
    coordinator = FakeCoordinator(N72["demand_charges"])
    manager = await async_setup_demand_sensors(
        hass, FakeEntry({"power_entity": POWER}), coordinator, _cache(hass), FakeAddEntities()
    )

    coordinator.tariff_detail = {"demand_charges": N72["demand_charges"][:1]}

    assert manager.detail_charges() == N72["demand_charges"][:1]
