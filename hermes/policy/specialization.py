"""Conservative, evidence-based worker preference for explicitly tagged tasks."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SkillScore:
    attempts: int
    verified: int
    elapsed_seconds: float

    @property
    def quality(self) -> float:
        # Beta(1,1) prior prevents one lucky success from dominating.
        return (self.verified + 1) / (self.attempts + 2)


def skill_name(value: str) -> str:
    value = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", value):
        raise ValueError("Specialty must be a short lowercase task category")
    return value


def choose_worker(eligible: list[str], scores: dict[str, SkillScore]) -> str | None:
    """Learn only among eligible implementers; explore under-sampled workers."""
    if not eligible:
        return None
    zero = SkillScore(0, 0, 0)
    by_name = {name: scores.get(name, zero) for name in eligible}
    # Cold start: collect at least three attempts per available worker.
    under = [name for name in eligible if by_name[name].attempts < 3]
    if under:
        return min(under, key=lambda n: by_name[n].attempts)
    # One in five completed attempts is reserved for continuing exploration.
    if sum(s.attempts for s in by_name.values()) % 5 == 0:
        return min(eligible, key=lambda n: by_name[n].attempts)
    return max(eligible, key=lambda n: (by_name[n].quality,
        -by_name[n].elapsed_seconds / by_name[n].attempts))
