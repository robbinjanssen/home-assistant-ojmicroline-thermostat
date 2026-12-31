"""Tests for reading and modifying WD5-series weekly schedules."""

from datetime import time

import pytest

from custom_components.ojmicroline_thermostat.schedule import (
    WEEKDAYS,
    ScheduleError,
    schedule_attributes,
    set_days,
)

SCHEDULE = {
    "Days": [
        {
            "WeekDayGrpNo": number,
            "Events": [
                {
                    "ScheduleType": slot,
                    "Clock": "07:00:00",
                    "Temperature": 2000,
                    "Active": slot == 0,
                    "EventIsOnNextDay": False,
                }
                for slot in range(6)
            ],
        }
        for number in range(1, 8)
    ]
}


def test_events_after_midnight() -> None:
    """A second event after midnight is on the next day as well."""
    times = [time(6), time(8), time(17), time(22), time(0), time(1)]

    schedule = set_days(SCHEDULE, ["monday"], [(at, 20.0) for at in times])

    events = schedule_attributes(schedule)["monday"]
    assert [event["time"] for event in events] == [
        "06:00",
        "08:00",
        "17:00",
        "22:00",
        "00:00",
        "01:00",
    ]
    assert [event.get("next_day", False) for event in events] == [
        False,
        False,
        False,
        False,
        True,
        True,
    ]


def test_events_too_close_after_midnight() -> None:
    """Events after midnight need 15 minutes in between too."""
    times = [time(6), time(8), time(17), time(22), time(0), time(0)]

    with pytest.raises(ScheduleError, match="at least 15 minutes apart"):
        set_days(SCHEDULE, WEEKDAYS, [(at, 20.0) for at in times])
