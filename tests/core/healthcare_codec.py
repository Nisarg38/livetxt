"""Test-only codec for the public synthetic lookup. Never use with real records."""

from datetime import date, time


def dump(data):
    if data.profile is not None:
        raise ValueError("Only unauthenticated lookup is covered")
    return dict(
        profile=None,
        database=dict(
            patients=[
                dict(p, date_of_birth=p["date_of_birth"].isoformat())
                for p in data.database.patient_records
            ],
            doctors=[
                dict(
                    d,
                    availability=[
                        dict(date=a["date"].isoformat(), time=a["time"].isoformat())
                        for a in d["availability"]
                    ],
                )
                for d in data.database.doctor_records
            ],
        ),
    )


def restore(data, saved):
    database = saved["database"]
    for patient in database["patients"]:
        patient["date_of_birth"] = date.fromisoformat(patient["date_of_birth"])
    for doctor in database["doctors"]:
        for slot in doctor["availability"]:
            slot["date"] = date.fromisoformat(slot["date"])
            slot["time"] = time.fromisoformat(slot["time"])
    # The tool interpolates dictionaries into model instructions. Keep the
    # constructor's field order even after a caller has sorted the JSON keys.
    for initial, saved_rows in (
        (data.database.patient_records, database["patients"]),
        (data.database.doctor_records, database["doctors"]),
    ):
        for record, values in zip(initial, saved_rows, strict=True):
            record.update(values)
