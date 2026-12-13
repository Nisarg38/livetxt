"""Access the caller's request identity from a tool running in LiveTxt."""

import os


def request_id() -> str:
    return os.environ["LIVETXT_REQUEST_ID"]
