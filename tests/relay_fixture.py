"""Controlled inputs and independent state observations for upstream test apps."""

import json
import runpy
from pathlib import Path
from types import SimpleNamespace as NS


def codec(session):
    name = type(session.current_agent).__name__
    if name in ("FrontDeskAgent", "HealthcareAgent"):
        stem = "frontdesk" if name == "FrontDeskAgent" else "healthcare"
        return runpy.run_path(
            str(Path(__file__).parent / "core" / (stem + "_codec.py"))
        )
    return None


def dump(session):
    adapter = codec(session)
    if adapter:
        return adapter["dump"](session.userdata)


def restore(session, saved):
    adapter = codec(session)
    if adapter:
        adapter["restore"](session.userdata, saved)


def setup(session, ctx):
    ctx.tagger = NS(add=lambda *args, **kw: None)
    import os

    if type(session.current_agent).__name__ == "IntroTask" and not os.getenv(
        "UNADAPTED"
    ):
        survey_summary_view()


def output_file(session, path):
    if type(session.current_agent).__name__ == "IntroTask":
        session.userdata.filename = path
        return True
    return False


def project(session):
    try:
        d = session.userdata
    except ValueError:
        return None
    if hasattr(d, "cal"):
        return dict(
            available=[s.unique_hash for s in d.cal._slots],
            booked=[
                [a.slot.unique_hash, a.attendee_email]
                for a in d.cal.scheduled_appointments
            ],
        )
    if hasattr(d, "database"):
        db = d.database
        return json.loads(
            json.dumps(
                dict(
                    profile=d.profile,
                    patients=db.patient_records,
                    doctors=db.doctor_records,
                ),
                default=lambda x: x.isoformat(),
            )
        )
    if hasattr(d, "candidate_name"):
        import csv

        results = []
        if Path(d.filename).is_file():
            with open(d.filename, newline="") as f:
                results = list(csv.DictReader(f))
        return dict(name=d.candidate_name, rows=results)
    return None


def survey_summary_view():
    # The archived worker expects the summary to be the last item. Both SDKs
    # append config updates when resuming the parent. Only adapt this example.
    from livekit.agents import Agent, llm

    (cls,) = (a for a in Agent.__subclasses__() if a.__name__ == "SurveyAgent")
    original = cls.chat_ctx.fget

    def view(agent):
        context = original(agent)
        items = context.items[:]
        while items and items[-1].type == "agent_config_update":
            items.pop()
        if items and getattr(items[-1], "extra", {}).get("is_summary"):
            return llm.ChatContext(items)
        return context

    cls.chat_ctx = property(view)
