"""The rotation of the backups (flaskspark.core.backup.keep / prune): per kind the newest backup of every hour for a
day, of every day for a week, of every ISO week for a month, of every month for a year and of every year forever."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from flaskspark.core import backup


def series(start: datetime, end: datetime, step: timedelta) -> list[datetime]:
    out, t = [], start
    while t <= end:
        out.append(t)
        t += step
    return out


def test_one_run_per_hour_for_two_years_keeps_each_tier_once():
    now = datetime(2027, 6, 15, 12, 0)
    times = series(datetime(2025, 6, 1, 0, 30), now, timedelta(hours=1))
    kept = backup.keep(times, now)
    # hourly: the last 24 h (each run is the last of its hour)
    assert {t for t in times if t >= now - timedelta(days=1)} <= kept
    # daily: the last of each day of the last week
    for d in range(1, 8):
        day = (now - timedelta(days=d)).date()
        assert datetime.combine(day, datetime.min.time()).replace(hour=23, minute=30) in kept
    # monthly: the last of each month of the last year, e.g. 31 Dec 2026 23:30 and 30 Nov 2026 23:30
    assert datetime(2026, 12, 31, 23, 30) in kept and datetime(2026, 11, 30, 23, 30) in kept
    # yearly: the last of 2025 and of 2026 (also older than a year)
    assert datetime(2025, 12, 31, 23, 30) in kept
    # an ordinary hour of last autumn is gone
    assert datetime(2026, 10, 14, 15, 30) not in kept
    # a bounded count: 24-25 hourly + 7-8 daily + 4-5 weekly + 12-13 monthly + 2-3 yearly, overlaps once
    assert len(kept) <= 25 + 8 + 5 + 13 + 3


def test_several_backups_per_hour_keep_the_last_of_the_hour():
    now = datetime(2026, 12, 3, 20, 20)
    times = series(datetime(2026, 12, 3, 17, 0), datetime(2026, 12, 3, 20, 15), timedelta(minutes=15))
    kept = backup.keep(times, now)
    assert kept == {datetime(2026, 12, 3, 17, 45), datetime(2026, 12, 3, 18, 45), datetime(2026, 12, 3, 19, 45),
                    datetime(2026, 12, 3, 20, 15)}


def test_hourly_tier_lasts_one_day():
    now = datetime(2026, 12, 3, 12, 0)
    times = [datetime(2026, 12, 2, 10, 45), datetime(2026, 12, 2, 11, 45), datetime(2026, 12, 2, 12, 45),
             datetime(2026, 12, 3, 11, 45)]
    kept = backup.keep(times, now)
    # 10:45 and 11:45 of yesterday are older than a day and not the last of their day
    assert kept == {datetime(2026, 12, 2, 12, 45), datetime(2026, 12, 3, 11, 45)}


def test_daily_tier_keeps_the_last_of_the_day_for_a_week():
    now = datetime(2026, 12, 10, 12, 0)
    times = []
    for day in range(1, 11):
        times += [datetime(2026, 12, day, 8, 0), datetime(2026, 12, day, 23, 45)]
    kept = backup.keep(times, now)
    for day in range(3, 10):  # the last week
        assert datetime(2026, 12, day, 23, 45) in kept
        assert datetime(2026, 12, day, 8, 0) not in kept
    assert datetime(2026, 12, 10, 8, 0) in kept  # today: hourly
    # 1 and 2 Dec only as the last of their week (Mon 30 Nov - Sun 6 Dec): 6 Dec is kept, so both go
    assert datetime(2026, 12, 1, 23, 45) not in kept and datetime(2026, 12, 2, 23, 45) not in kept


def test_week_change_sunday_to_monday():
    now = datetime(2026, 12, 15, 12, 0)
    times = [datetime(2026, 11, 20, 23, 45), datetime(2026, 11, 22, 23, 45), datetime(2026, 11, 23, 0, 15),
             datetime(2026, 11, 24, 9, 0), datetime(2026, 12, 15, 11, 0)]
    kept = backup.keep(times, now)
    assert datetime(2026, 11, 22, 23, 45) in kept  # Sunday: the last of week 47
    assert datetime(2026, 11, 20, 23, 45) not in kept  # the same week, earlier
    assert datetime(2026, 11, 24, 9, 0) in kept  # the last of week 48 (and of November)
    assert datetime(2026, 11, 23, 0, 15) not in kept  # Monday of week 48, not its last


def test_weekly_tier_lasts_one_month():
    now = datetime(2026, 12, 31, 12, 0)
    sundays = [datetime(2026, 10, 25, 23, 0) + timedelta(weeks=w) for w in range(10)]  # 25 Oct .. 27 Dec
    kept = backup.keep(sundays, now)
    # weekly back to 30 Nov (one month): 6, 13, 20, 27 Dec; monthly: the last of Oct (25 Oct) and of Nov (29 Nov)
    assert kept == {datetime(2026, 12, d, 23, 0) for d in (6, 13, 20, 27)} | {datetime(2026, 10, 25, 23, 0),
                                                                              datetime(2026, 11, 29, 23, 0)}


def test_month_end_window_of_one_month_from_the_31st():
    # one month before 31 March is 28 February (there is no 31 Feb); Sun 21 Feb ends its week before that
    now = datetime(2027, 3, 31, 12, 0)
    times = [datetime(2027, 2, 20, 12, 0), datetime(2027, 2, 21, 12, 0), datetime(2027, 2, 27, 12, 0),
             datetime(2027, 3, 31, 11, 0)]
    assert backup.keep(times, now) == {datetime(2027, 2, 27, 12, 0), datetime(2027, 3, 31, 11, 0)}
    # one year before 29 Feb 2028 is 28 Feb 2027: February 2027 is in the monthly tier, January 2027 not
    now = datetime(2028, 2, 29, 12, 0)
    times = [datetime(2027, 1, 31, 23, 0), datetime(2027, 2, 28, 23, 0), datetime(2027, 3, 31, 23, 0),
             datetime(2027, 12, 31, 23, 0), datetime(2028, 2, 29, 11, 0)]
    assert backup.keep(times, now) == set(times) - {datetime(2027, 1, 31, 23, 0)}


def test_month_end_keeps_the_last_of_each_month():
    now = datetime(2027, 6, 1, 0, 30)
    times = [datetime(2027, 1, 31, 23, 45), datetime(2027, 2, 1, 0, 0), datetime(2027, 2, 28, 23, 45),
             datetime(2027, 3, 1, 0, 0), datetime(2027, 3, 31, 23, 59), datetime(2027, 4, 1, 0, 0),
             datetime(2027, 4, 30, 23, 45), datetime(2027, 6, 1, 0, 15)]
    kept = backup.keep(times, now)
    assert {datetime(2027, 1, 31, 23, 45), datetime(2027, 2, 28, 23, 45), datetime(2027, 3, 31, 23, 59),
            datetime(2027, 4, 30, 23, 45)} <= kept
    assert not {datetime(2027, 2, 1, 0, 0), datetime(2027, 3, 1, 0, 0), datetime(2027, 4, 1, 0, 0)} & kept


def test_year_change_iso_week_spans_two_years():
    # Thu 31 Dec 2026 and Fri 1 Jan 2027 lie in the same ISO week (2026-W53), but in different years
    now = datetime(2029, 3, 1, 12, 0)
    times = [datetime(2026, 12, 31, 23, 45), datetime(2027, 1, 1, 0, 15), datetime(2027, 12, 31, 23, 45),
             datetime(2029, 3, 1, 11, 0)]
    kept = backup.keep(times, now)
    # yearly: the last of 2026 and the last of 2027; the first of 2027 is neither
    assert kept == {datetime(2026, 12, 31, 23, 45), datetime(2027, 12, 31, 23, 45), datetime(2029, 3, 1, 11, 0)}


def test_year_change_within_the_week_tier():
    now = datetime(2027, 1, 5, 12, 0)
    times = [datetime(2026, 12, 30, 23, 45), datetime(2026, 12, 31, 23, 45), datetime(2027, 1, 1, 0, 15),
             datetime(2027, 1, 3, 23, 45), datetime(2027, 1, 5, 11, 45)]
    kept = backup.keep(times, now)
    # daily (back to 29 Dec): 30 Dec, 31 Dec, 1 Jan, 3 Jan; 31 Dec is also the last of 2026 and of December
    assert kept == set(times)
    now = datetime(2027, 1, 20, 12, 0)
    kept = backup.keep(times, now)
    # weekly: 2026-W53 (28 Dec - 3 Jan) keeps only 3 Jan; monthly/yearly keep 31 Dec 2026
    assert datetime(2027, 1, 3, 23, 45) in kept and datetime(2026, 12, 31, 23, 45) in kept
    assert datetime(2027, 1, 1, 0, 15) not in kept and datetime(2026, 12, 30, 23, 45) not in kept


def test_gaps_keep_what_is_there():
    # no backups for three months: the old ones only by month and year, the newest always
    now = datetime(2027, 3, 10, 12, 0)
    times = [datetime(2026, 11, 2, 23, 45), datetime(2026, 11, 3, 23, 45), datetime(2026, 11, 30, 10, 0),
             datetime(2026, 12, 1, 23, 45)]
    kept = backup.keep(times, now)
    assert kept == {datetime(2026, 11, 30, 10, 0), datetime(2026, 12, 1, 23, 45)}


def test_the_newest_is_kept_even_with_every_tier_off():
    now = datetime(2027, 3, 10, 12, 0)
    times = [datetime(2020, 1, 1), datetime(2020, 1, 2)]
    off = {"hourly": 0, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0}
    assert backup.keep(times, now, off) == {datetime(2020, 1, 2)}


def test_backups_in_the_future_stay():
    now = datetime(2026, 12, 3, 12, 0)
    times = [datetime(2026, 12, 3, 11, 0), datetime(2026, 12, 3, 11, 30), datetime(2026, 12, 4, 9, 0)]
    kept = backup.keep(times, now)
    assert kept == {datetime(2026, 12, 3, 11, 30), datetime(2026, 12, 4, 9, 0)}


def test_empty():
    assert backup.keep([], datetime(2026, 12, 3)) == set()


def test_custom_retention_and_periods():
    now = datetime(2026, 12, 3, 12, 0)
    times = series(datetime(2026, 12, 1, 0, 0), now, timedelta(hours=1))
    kept = backup.keep(times, now, {"hourly": "6h", "daily": "off", "weekly": 0, "monthly": 0, "yearly": 0})
    assert kept == {t for t in times if t >= now - timedelta(hours=6)}


@pytest.mark.parametrize("value", ["5", "1x", "-1d", "d", [1], 3])
def test_invalid_periods_are_refused(value):
    with pytest.raises(ValueError):
        backup.keep([datetime(2026, 1, 1)], datetime(2026, 1, 2), {"hourly": value})


def test_unknown_tier_is_refused():
    with pytest.raises(ValueError):
        backup.keep([datetime(2026, 1, 1)], datetime(2026, 1, 2), {"minutely": "1d"})


def test_prune_rotates_each_kind_on_its_own(tmp_path):
    now = datetime(2026, 12, 3, 20, 20)
    times = series(datetime(2026, 11, 1, 0, 0), datetime(2026, 12, 3, 20, 15), timedelta(minutes=15))
    for t in times:
        (tmp_path / f"db-{t:%Y%m%d-%H%M%S}.db.gz").write_bytes(b"x")
    # the state archives a few seconds later and only every hour
    for t in times[::4]:
        (tmp_path / f"state-{t + timedelta(seconds=10):%Y%m%d-%H%M%S}.tar.gz").write_bytes(b"x")
    (tmp_path / "unrelated.txt").write_text("stays")
    (tmp_path / "state-20261101-000000.tar.part").write_text("stays")
    removed = backup.prune(tmp_path, now=now.timestamp())
    left = {p.name for p in tmp_path.iterdir()}
    db = {datetime.strptime(n[3:18], backup.STAMP) for n in left if n.startswith("db-")}
    st = {datetime.strptime(n[6:21], backup.STAMP) for n in left if n.startswith("state-") and n.endswith(".tar.gz")}
    assert db == backup.keep(times, now)
    assert st == backup.keep([t + timedelta(seconds=10) for t in times[::4]], now)
    assert "unrelated.txt" in left and "state-20261101-000000.tar.part" in left
    assert len(removed) == len(times) + len(times[::4]) - len(db) - len(st)
    assert backup.latest(tmp_path).name == "db-20261203-201500.db.gz"


def test_settings_retention_defaults_and_override(caplog):
    class Cfg:
        def __init__(self, section):
            self._s = section

        def section(self, name):
            return self._s

    s = backup.settings(Cfg({}))
    assert s["retention"] == {"hourly": "1d", "daily": "7d", "weekly": "1m", "monthly": "1y", "yearly": "forever"}
    s = backup.settings(Cfg({"retention": {"monthly": "2y"}, "keep_hours": 48}))
    assert s["retention"]["monthly"] == "2y" and s["retention"]["hourly"] == "1d"
    assert "keep_hours" in caplog.text  # no longer read: a warning
