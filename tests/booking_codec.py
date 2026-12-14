"""Test-only snapshots for the two upstream synthetic booking applications."""

import json
from datetime import date, datetime, time


def dump(data):
    if hasattr(data, "cal"):
        from calendar_api import FakeCalendar

        cal = data.cal
        if type(cal) is not FakeCalendar or cal._now is not None:
            raise ValueError("Only synthetic calendars are supported")

        def slot(s):
            return [s.start_time.isoformat(), s.duration_min]

        return dict(
            zone=cal.tz.key,
            available=[slot(s) for s in cal._slots],
            booked=[
                [slot(a.slot), a.attendee_email] for a in cal.scheduled_appointments
            ],
            unavailable=data.slot_unavailable_count,
        )
    db = data.database
    profile = None
    if data.profile is not None:
        profile = next(i for i, p in enumerate(db.patient_records) if p is data.profile)
    return json.loads(
        json.dumps(
            dict(
                patients=db.patient_records, doctors=db.doctor_records, profile=profile
            ),
            default=lambda v: v.isoformat(),
        )
    )


def restore(data, saved):
    if hasattr(data, "cal"):
        from calendar_api import AvailableSlot, BookedAppointment

        cal = data.cal

        def slot(row):
            return AvailableSlot(
                datetime.fromisoformat(row[0]).astimezone(cal.tz), row[1]
            )

        cal._slots[:] = map(slot, saved["available"])
        cal.scheduled_appointments[:] = [
            BookedAppointment(slot=slot(row), attendee_email=email)
            for row, email in saved["booked"]
        ]
        data.slot_unavailable_count = saved["unavailable"]
        return
    db = data.database
    for patient in saved["patients"]:
        patient["date_of_birth"] = date.fromisoformat(patient["date_of_birth"])
        for appt in patient.get("appointments", []):
            appt["appointment_time"] = datetime.fromisoformat(appt["appointment_time"])
    for doctor in saved["doctors"]:
        for s in doctor["availability"]:
            s.update(
                date=date.fromisoformat(s["date"]), time=time.fromisoformat(s["time"])
            )
    for rows, key in ((db.patient_records, "patients"), (db.doctor_records, "doctors")):
        for live, prior in zip(rows, saved[key], strict=True):
            live.clear()
            live.update(prior)
    if saved["profile"] is not None:
        data.profile = db.patient_records[saved["profile"]]


def catalog(cal):
    return {
        s.unique_hash: s
        for s in [*cal._slots, *(a.slot for a in cal.scheduled_appointments)]
    }


def dump_agent(agent, data):
    if hasattr(data, "cal"):
        slots = catalog(data.cal)
        if any(slots[key] is not slot for key, slot in agent._slots_map.items()):
            raise ValueError("Detached slot")
        return list(agent._slots_map)
    return agent._pending_name


def restore_agent(agent, data, saved):
    if hasattr(data, "cal"):
        slots = catalog(data.cal)
        agent._slots_map.clear()
        agent._slots_map.update((key, slots[key]) for key in saved)
    else:
        agent._pending_name = saved


def build_tool(agent, tool_id):
    if tool_id == "update_record":
        from __main__ import build_update_record

        return build_update_record()
    raise ValueError("Unexpected tool")
