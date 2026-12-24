"""Tests for ChargeTracker, the per-charge demand accumulator."""

import logging
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.oec_tariff_au.charge_tracker import ChargeTracker

AEST = timezone(timedelta(hours=10))


def dt(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=AEST)


def make_tracker(method="30min_avg", peak_period="month", rate=0.5):
    charge = {
        "peak_period": peak_period,
        "measurement_method": method,
        "rate": rate,
    }
    return ChargeTracker(("month", None), charge)


def test_sample_in_window_buffers_reading():
    tracker = make_tracker()
    tracker.sample(dt(2026, 7, 22, 17, 0), 2.5, True)
    assert tracker.current_block_samples == [2.5]


def test_monthly_peak_updates_directly_without_blocking():
    tracker = make_tracker("monthly_peak")
    tracker.sample(dt(2026, 7, 22, 17, 0), 3.0, True)
    assert tracker.month_peak_kw == 3.0
    assert tracker.current_block_samples == []
    tracker.sample(dt(2026, 7, 22, 17, 5), 2.0, True)
    assert tracker.month_peak_kw == 3.0
    assert tracker.month_peak_recorded_at == dt(2026, 7, 22, 17, 0)


def test_boundary_crossing_flushes_average():
    tracker = make_tracker("30min_avg")
    tracker.sample(dt(2026, 7, 22, 17, 0), 4.0, True)
    tracker.sample(dt(2026, 7, 22, 17, 10), 6.0, True)
    assert tracker.month_peak_kw == 0.0
    assert tracker.current_block_samples == [4.0, 6.0]
    tracker.sample(dt(2026, 7, 22, 17, 31), 1.0, True)
    assert tracker.month_peak_kw == 5.0
    assert tracker.current_block_samples == [1.0]


def test_block_methods_record_block_start():
    tracker = make_tracker("30min_max")
    tracker.sample(dt(2026, 7, 22, 17, 12), 8.0, True)
    assert tracker.month_peak_recorded_at is None
    tracker.sample(dt(2026, 7, 22, 17, 31), 1.0, True)
    assert tracker.month_peak_kw == 8.0
    assert tracker.month_peak_recorded_at == dt(2026, 7, 22, 17, 0)


def test_out_of_window_sample_flushes_block_and_is_ignored():
    tracker = make_tracker("30min_avg")
    tracker.sample(dt(2026, 7, 22, 20, 50), 4.0, True)
    tracker.sample(dt(2026, 7, 22, 21, 0), 99.0, False)
    assert tracker.month_peak_kw == 4.0
    assert tracker.current_block_samples == []
    assert tracker.current_block_start is None


def test_out_of_window_sample_ignored_for_monthly_peak():
    tracker = make_tracker("monthly_peak")
    tracker.sample(dt(2026, 7, 22, 21, 0), 99.0, False)
    assert tracker.month_peak_kw == 0.0


def test_flush_processes_in_progress_block():
    tracker = make_tracker("30min_avg")
    tracker.sample(dt(2026, 7, 22, 17, 5), 25.0, True)
    assert tracker.month_peak_kw == 0.0
    tracker.flush()
    assert tracker.month_peak_kw == 25.0
    assert tracker.current_block_samples == []
    assert tracker.current_block_start is None

    restored = make_tracker("30min_avg")
    restored.restore_state(tracker.save_state())
    assert restored.month_peak_kw == 25.0


def test_flush_with_no_block_is_noop():
    tracker = make_tracker()
    tracker.flush()
    assert tracker.month_peak_kw == 0.0


def test_reset_billing_month():
    tracker = make_tracker("monthly_peak")
    peak_time = dt(2026, 7, 15, 18, 0)
    tracker.month_peak_kw = 12.0
    tracker.month_peak_recorded_at = peak_time
    now = dt(2026, 8, 1, 0, 0)
    tracker.reset_billing_month(now)
    assert tracker.previous_month_peak_kw == 12.0
    assert tracker.monthly_peaks_12 == [(12.0, peak_time)]
    assert tracker.month_peak_kw == 0.0
    assert tracker.month_peak_recorded_at is None
    assert tracker.last_reset == now


def test_monthly_peaks_12_caps_at_twelve():
    tracker = make_tracker("monthly_peak")
    tracker.monthly_peaks_12 = [(float(v), None) for v in range(12)]
    tracker.reset_billing_month(dt(2026, 8, 1, 0, 0))
    assert len(tracker.monthly_peaks_12) == 12
    assert tracker.monthly_peaks_12 == [(float(v), None) for v in range(1, 12)] + [(0.0, None)]


def test_rolling_12_months_follows_peak_period():
    tracker = make_tracker("30min_max", peak_period="rolling_12_months")
    tracker.month_peak_kw = 5.0
    tracker.reset_billing_month(dt(2026, 8, 1, 0, 0))
    tracker.month_peak_kw = 3.0
    tracker.reset_billing_month(dt(2026, 9, 1, 0, 0))
    tracker.month_peak_kw = 2.0
    assert tracker.chargeable_demand == 5.0


def test_rolling_method_with_month_peak_period_bills_month():
    tracker = make_tracker("rolling_12month_max", peak_period="month")
    tracker.monthly_peaks_12 = [(9.0, None)]
    tracker.month_peak_kw = 4.0
    assert tracker.chargeable_demand == 4.0


def test_rolling_method_reduces_block_as_max():
    tracker = make_tracker("rolling_12month_max", peak_period="rolling_12_months")
    tracker.sample(dt(2026, 7, 22, 17, 0), 2.0, True)
    tracker.sample(dt(2026, 7, 22, 17, 10), 6.0, True)
    tracker.flush()
    assert tracker.month_peak_kw == 6.0


def test_chargeable_recorded_at_rolling_picks_matching_month():
    tracker = make_tracker("30min_max", peak_period="rolling_12_months")
    historic = dt(2026, 3, 15, 18, 0)
    tracker.monthly_peaks_12 = [(3.0, dt(2026, 2, 1, 0, 0)), (7.0, historic), (2.0, None)]
    tracker.month_peak_kw = 5.0
    tracker.month_peak_recorded_at = dt(2026, 7, 20, 18, 0)
    assert tracker.chargeable_demand == 7.0
    assert tracker.chargeable_demand_recorded_at == historic


def test_chargeable_recorded_at_month_uses_current():
    tracker = make_tracker("30min_max")
    tracker.month_peak_kw = 4.0
    tracker.month_peak_recorded_at = dt(2026, 7, 22, 17, 0)
    assert tracker.chargeable_demand_recorded_at == dt(2026, 7, 22, 17, 0)


def test_update_charge_replaces_charge():
    tracker = make_tracker(rate=0.5)
    tracker.update_charge({"peak_period": "month", "measurement_method": "30min_max", "rate": 0.9})
    assert tracker.charge["rate"] == 0.9


def test_save_state_carries_rate():
    tracker = make_tracker(rate=0.77)
    assert tracker.save_state()["rate"] == 0.77


def test_round_trip():
    tracker = make_tracker()
    tracker.month_peak_kw = 6.75
    tracker.month_peak_recorded_at = dt(2026, 7, 20, 18, 0)
    tracker.previous_month_peak_kw = 5.5
    tracker.monthly_peaks_12 = [(5.5, dt(2026, 5, 1, 0, 0)), (6.0, None)]
    tracker.last_reset = dt(2026, 7, 1, 0, 0)

    restored = make_tracker()
    restored.restore_state(tracker.save_state())

    assert restored.month_peak_kw == 6.75
    assert restored.month_peak_recorded_at == dt(2026, 7, 20, 18, 0)
    assert restored.previous_month_peak_kw == 5.5
    assert restored.monthly_peaks_12 == [(5.5, dt(2026, 5, 1, 0, 0)), (6.0, None)]
    assert restored.last_reset == dt(2026, 7, 1, 0, 0)


def test_restore_does_not_overwrite_rate():
    tracker = make_tracker(rate=0.5)
    tracker.restore_state({"month_peak_kw": 1.0, "rate": 9.9})
    assert tracker.charge["rate"] == 0.5
    assert tracker.month_peak_kw == 1.0


def test_restore_accepts_1_2_x_blob():
    blob = {
        "month_peak_kw": 4.2,
        "month_peak_recorded_at": "2026-07-20T18:00:00+10:00",
        "previous_month_peak_kw": 3.1,
        "monthly_peaks_12": [5.5, [6.0, "2026-05-01T00:00:00+10:00"]],
        "last_reset": "2026-07-01T00:00:00+10:00",
    }
    tracker = make_tracker()
    tracker.restore_state(blob)
    assert tracker.month_peak_kw == 4.2
    assert tracker.monthly_peaks_12 == [(5.5, None), (6.0, dt(2026, 5, 1, 0, 0))]
    assert tracker.last_reset == dt(2026, 7, 1, 0, 0)


def test_restore_defaults_when_empty():
    tracker = make_tracker()
    tracker.restore_state({})
    assert tracker.month_peak_kw == 0.0
    assert tracker.month_peak_recorded_at is None
    assert tracker.monthly_peaks_12 == []
    assert tracker.last_reset is None


def test_block_peak_is_rounded_to_3_decimals():
    tracker = make_tracker()
    tracker.sample(dt(2027, 1, 15, 15, 0), 4.12345, True)
    tracker.sample(dt(2027, 1, 15, 15, 1), 4.12345, True)
    tracker.flush()
    assert tracker.month_peak_kw == 4.123


# daily_window_avg (#35): each day's average over the window; the peak is the highest day.


def test_daily_window_avg_averages_the_day_across_blocks():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 2.0, True)
    tracker.sample(dt(2027, 1, 15, 18, 40), 4.0, True)
    tracker.sample(dt(2027, 1, 15, 20, 59), 9.0, True)
    assert tracker.month_peak_kw == 0.0
    tracker.flush()
    assert tracker.month_peak_kw == 5.0
    assert tracker.month_peak_recorded_at == dt(2027, 1, 15, 0, 0)


def test_daily_window_avg_keeps_the_day_open_out_of_window():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 8.0, True)
    tracker.sample(dt(2027, 1, 15, 21, 0), 99.0, False)
    tracker.sample(dt(2027, 1, 15, 22, 0), 2.0, True)
    assert tracker.month_peak_kw == 0.0
    tracker.flush()
    assert tracker.month_peak_kw == 5.0


def test_daily_window_avg_closes_the_day_at_the_first_reading_of_the_next_day():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 6.0, True)
    tracker.sample(dt(2027, 1, 15, 23, 59), 99.0, False)
    assert tracker.month_peak_kw == 0.0
    tracker.sample(dt(2027, 1, 16, 0, 0), 99.0, False)
    assert tracker.month_peak_kw == 6.0
    assert tracker.month_peak_recorded_at == dt(2027, 1, 15, 0, 0)


def test_daily_window_avg_peak_is_the_highest_day():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 6.0, True)
    tracker.sample(dt(2027, 1, 16, 17, 0), 3.0, True)
    tracker.sample(dt(2027, 1, 17, 17, 0), 7.0, True)
    tracker.sample(dt(2027, 1, 18, 17, 0), 1.0, True)
    assert tracker.month_peak_kw == 7.0
    assert tracker.month_peak_recorded_at == dt(2027, 1, 17, 0, 0)


def test_daily_window_avg_interrupt_keeps_the_day():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 9.0, True)
    tracker.interrupt()
    tracker.sample(dt(2027, 1, 15, 19, 0), 1.0, True)
    tracker.flush()
    assert tracker.month_peak_kw == 5.0


def test_interrupt_closes_a_30_minute_block():
    tracker = make_tracker("30min_avg")
    tracker.sample(dt(2027, 1, 15, 17, 5), 4.0, True)
    tracker.interrupt()
    assert tracker.month_peak_kw == 4.0
    assert tracker.current_block_samples == []


def test_daily_window_avg_day_survives_a_restart():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 9.0, True)
    tracker.interrupt()

    restored = make_tracker("daily_window_avg")
    restored.restore_state(tracker.save_state())
    restored.sample(dt(2027, 1, 15, 19, 0), 1.0, True)
    restored.sample(dt(2027, 1, 16, 0, 0), 0.0, False)
    assert restored.month_peak_kw == 5.0
    assert restored.month_peak_recorded_at == dt(2027, 1, 15, 0, 0)


def test_daily_window_avg_pending_samples_counts_the_day():
    tracker = make_tracker("daily_window_avg")
    tracker.sample(dt(2027, 1, 15, 17, 0), 2.0, True)
    tracker.sample(dt(2027, 1, 15, 17, 40), 2.0, True)
    assert tracker.pending_samples == 2


def test_restore_without_a_day_starts_none():
    tracker = make_tracker("daily_window_avg")
    tracker.restore_state({"month_peak_kw": 1.0})
    tracker.sample(dt(2027, 1, 15, 17, 0), 3.0, True)
    tracker.flush()
    assert tracker.month_peak_kw == 3.0


# Saved values that cannot be read as an ISO time with a UTC offset (#46).
DAMAGED_TIMES = ["not-a-time", "2026-13-45T99:00:00+10:00", "2026-07-20T18:00:00", 20260720, ["x"]]
# Saved values that cannot be read as a finite number of at least 0 (#46).
DAMAGED_NUMBERS = ["abc", None, True, float("nan"), float("inf"), -1.0, [4.2]]


@pytest.mark.parametrize("damaged", DAMAGED_TIMES)
def test_restore_damaged_peak_time_keeps_the_peak_without_a_time(damaged):
    tracker = make_tracker()
    tracker.restore_state({"month_peak_kw": 4.2, "month_peak_recorded_at": damaged})
    assert tracker.month_peak_kw == 4.2
    assert tracker.month_peak_recorded_at is None


@pytest.mark.parametrize("damaged", DAMAGED_TIMES)
def test_restore_damaged_last_reset_counts_as_not_saved(damaged):
    tracker = make_tracker()
    tracker.restore_state({"month_peak_kw": 4.2, "last_reset": damaged})
    assert tracker.month_peak_kw == 4.2
    assert tracker.last_reset is None


@pytest.mark.parametrize("damaged", DAMAGED_TIMES)
def test_restore_damaged_history_time_keeps_the_month_without_a_time(damaged):
    tracker = make_tracker()
    tracker.restore_state(
        {"monthly_peaks_12": [[5.5, damaged], [6.0, "2026-05-01T00:00:00+10:00"]]}
    )
    assert tracker.monthly_peaks_12 == [(5.5, None), (6.0, dt(2026, 5, 1, 0, 0))]


# [4.2] is left out: as a history entry it is a readable `[kW]`.
@pytest.mark.parametrize("damaged", [n for n in DAMAGED_NUMBERS if not isinstance(n, list)])
def test_restore_damaged_history_peak_drops_the_month(damaged):
    tracker = make_tracker(peak_period="rolling_12_months")
    tracker.restore_state({"monthly_peaks_12": [damaged, [damaged, None], [], 6.0]})
    assert tracker.monthly_peaks_12 == [(6.0, None)]
    assert tracker.chargeable_demand == 6.0


@pytest.mark.parametrize("damaged", ["abc", 7, {"a": 1}, None])
def test_restore_history_that_is_not_a_list_counts_as_not_saved(damaged):
    tracker = make_tracker()
    tracker.restore_state({"month_peak_kw": 4.2, "monthly_peaks_12": damaged})
    assert tracker.monthly_peaks_12 == []
    assert tracker.month_peak_kw == 4.2


@pytest.mark.parametrize("damaged", DAMAGED_NUMBERS)
def test_restore_damaged_peaks_start_at_zero_and_measure(damaged):
    tracker = make_tracker()
    tracker.restore_state({"month_peak_kw": damaged, "previous_month_peak_kw": damaged})
    assert tracker.month_peak_kw == 0.0
    assert tracker.previous_month_peak_kw == 0.0
    tracker.sample(dt(2026, 7, 22, 17, 0), 2.5, True)
    tracker.flush()
    assert tracker.month_peak_kw == 2.5


@pytest.mark.parametrize("damaged", DAMAGED_TIMES)
def test_restore_damaged_day_start_restores_no_open_day(damaged):
    tracker = make_tracker("daily_window_avg")
    tracker.restore_state({"day_start": damaged, "day_sum": 9.0, "day_count": 1})
    assert (tracker.day_start, tracker.day_sum, tracker.day_count) == (None, 0.0, 0)
    tracker.sample(dt(2027, 1, 15, 17, 0), 3.0, True)
    tracker.flush()
    assert tracker.month_peak_kw == 3.0


@pytest.mark.parametrize(
    ("day_sum", "day_count"),
    [("abc", 1), (9.0, "abc"), (9.0, 1.5), (9.0, -1), (9.0, True), (float("nan"), 1), (None, 1)],
)
def test_restore_damaged_day_totals_restore_no_open_day(day_sum, day_count):
    tracker = make_tracker("daily_window_avg")
    tracker.restore_state(
        {"day_start": "2027-01-15T00:00:00+10:00", "day_sum": day_sum, "day_count": day_count}
    )
    assert (tracker.day_start, tracker.day_sum, tracker.day_count) == (None, 0.0, 0)


@pytest.mark.parametrize("damaged", ["abc", 7, ["x"], None])
def test_restore_state_that_is_not_an_object_restores_nothing(damaged):
    tracker = make_tracker()
    tracker.restore_state(damaged)
    assert tracker.month_peak_kw == 0.0
    assert tracker.monthly_peaks_12 == []


def _method_warnings(caplog):
    return [r for r in caplog.records if "measurement method" in r.getMessage()]


def test_unknown_method_is_warned_once_and_measured_as_30min_avg(caplog):
    """#45: the warning names the method and the charge; measurement goes on."""
    caplog.set_level(logging.WARNING)
    tracker = ChargeTracker(("peak", (1, 2, 12)), {"measurement_method": "weekly_median"})

    tracker.sample(dt(2026, 7, 22, 17, 0), 4.0, True)
    tracker.sample(dt(2026, 7, 22, 17, 10), 6.0, True)
    tracker.flush()
    tracker.update_charge({"measurement_method": "weekly_median", "rate": 0.6})

    assert tracker.month_peak_kw == 5.0
    (record,) = _method_warnings(caplog)
    assert record.levelno == logging.WARNING
    assert "weekly_median" in record.getMessage()
    assert "peak" in record.getMessage()
    assert "30min_avg" in record.getMessage()


@pytest.mark.parametrize(
    "charge",
    [
        {},
        {"measurement_method": None},
        {"measurement_method": "30min_avg"},
        {"measurement_method": "30min_max"},
        {"measurement_method": "rolling_12month_max"},
        {"measurement_method": "monthly_peak"},
        {"measurement_method": "daily_window_avg"},
    ],
)
def test_known_or_absent_method_is_not_warned(caplog, charge):
    caplog.set_level(logging.WARNING)
    tracker = ChargeTracker(("peak", None), charge)
    tracker.sample(dt(2026, 7, 22, 17, 0), 4.0, True)
    tracker.flush()
    assert _method_warnings(caplog) == []
    assert tracker.month_peak_kw == 4.0


def test_method_changing_to_unknown_is_warned_at_the_change(caplog):
    caplog.set_level(logging.WARNING)
    tracker = make_tracker("30min_max")
    assert _method_warnings(caplog) == []
    tracker.update_charge({"measurement_method": "weekly_median"})
    tracker.update_charge({"measurement_method": "weekly_median"})
    tracker.update_charge({"measurement_method": "yearly_mode"})
    assert [("weekly_median" in r.getMessage(), "yearly_mode" in r.getMessage())
            for r in _method_warnings(caplog)] == [(True, False), (False, True)]


def test_method_that_is_not_text_is_warned_not_raised(caplog):
    caplog.set_level(logging.WARNING)
    tracker = ChargeTracker(("peak", None), {"measurement_method": ["30min_max"]})
    tracker.sample(dt(2026, 7, 22, 17, 0), 4.0, True)
    tracker.flush()
    assert len(_method_warnings(caplog)) == 1
    assert tracker.month_peak_kw == 4.0


def test_unknown_method_seen_before_is_not_warned_again(caplog):
    """Rule 3.12: one warning per tracker per unknown method, also for A, B, A."""
    caplog.set_level(logging.WARNING)
    tracker = make_tracker("30min_max")
    for method in ("weekly_median", "yearly_mode", "weekly_median", ["x"], ["x"]):
        tracker.update_charge({"measurement_method": method})
    assert len(_method_warnings(caplog)) == 3


def test_method_turning_null_after_an_unknown_one_is_not_warned(caplog):
    caplog.set_level(logging.WARNING)
    tracker = make_tracker("weekly_median")
    tracker.update_charge({"measurement_method": None})
    tracker.update_charge({})
    assert len(_method_warnings(caplog)) == 1
