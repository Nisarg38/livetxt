"""Bind a review to durable facts without persisting a temporary tool handle."""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")


def _canonical(value):
    raw = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    if json.loads(raw) != value:
        raise ValueError("Use JSON values with string keys for reviewed facts")
    return raw


@dataclass(frozen=True)
class Selection:
    """Keep in typed session userdata. Only the application can establish consent."""

    review: str

    @classmethod
    def capture(cls, *, scope: str, facts: dict):
        if (
            not isinstance(scope, str)
            or not scope.strip()
            or not isinstance(facts, dict)
            or not facts
        ):
            raise ValueError("Expected an account scope and non-empty reviewed facts")
        return cls(_canonical([scope, facts]))

    def resolve(
        self, candidates: Iterable[T], *, scope: str, facts: Callable[[T], dict]
    ) -> T | None:
        """Return the one fresh matching row or None. No I/O or automatic writes."""
        matches = (
            row
            for row in candidates
            if self == Selection.capture(scope=scope, facts=facts(row))
        )
        missing = object()
        first = next(matches, missing)
        if first is missing or next(matches, missing) is not missing:
            return None
        return first
