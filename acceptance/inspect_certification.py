"""Optional Inspect AI task: controlled regression rounds, no inference calls.

Run only in a separately controlled evaluator checkout; see certification docs.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Target, accuracy, scorer
from inspect_ai.solver import Generate, TaskState, solver

from acceptance.certification import ROUNDS, run_round


@solver
def execute_controlled_round(repo: str, candidate: str, trusted: str):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        # No generate() call: evidence comes from the trusted subprocess.
        result = await asyncio.to_thread(
            run_round, Path(repo).resolve(), candidate, trusted, int(state.metadata["round"])
        )
        state.metadata["hermes_evidence"] = result
        return state
    return solve


@scorer(metrics=[accuracy()])
def controlled_round_score():
    async def score(state: TaskState, target: Target):
        row = state.metadata.get("hermes_evidence") or {}
        passed = row.get("kind") == "controlled_fixture" and row.get("passed") is True
        return Score(value=CORRECT if passed else INCORRECT,
                     explanation=row.get("status", "missing evidence"), metadata=row)
    return score


@task
def hermes_controlled(repo: str, candidate: str, trusted: str):
    return Task(
        dataset=[Sample(id=f"controlled-{i}", input="Run protected Hermes acceptance fixture",
                        target=CORRECT, metadata={"round": i}) for i in range(1, ROUNDS + 1)],
        solver=execute_controlled_round(repo, candidate, trusted), scorer=controlled_round_score(),
    )
