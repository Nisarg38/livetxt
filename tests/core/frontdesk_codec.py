"""Only for the pinned synthetic front desk. No remote calendars or bookings."""

from datetime import datetime
from calendar_api import AvailableSlot, FakeCalendar


def calendar(data):
    cal = data.cal
    if (
        type(cal) is not FakeCalendar
        or cal.scheduled_appointments
        or cal._now is not None
    ):
        raise ValueError("Expected an unbooked, local FakeCalendar")
    return cal


def dump(data):
    cal = calendar(data)
    return {
        "zone": cal.tz.key,
        "slots": [[s.start_time.isoformat(), s.duration_min] for s in cal._slots],
        "unavailable": data.slot_unavailable_count,
    }


def restore(data, saved):
    cal = calendar(data)
    if cal.tz.key != saved["zone"]:
        raise ValueError("Calendar timezone changed")
    cal._slots[:] = [
        AvailableSlot(datetime.fromisoformat(start).astimezone(cal.tz), duration)
        for start, duration in saved["slots"]
    ]
    data.slot_unavailable_count = saved["unavailable"]


def dump_agent(agent, data):
    slots = {s.unique_hash: s for s in calendar(data)._slots}
    for key, slot in agent._slots_map.items():
        if slots[key] is not slot:
            raise ValueError("Detached offer")
    return list(agent._slots_map)


def restore_agent(agent, data, saved):
    slots = {s.unique_hash: s for s in calendar(data)._slots}
    agent._slots_map.clear()
    agent._slots_map.update((key, slots[key]) for key in saved)
