"""Local evaluation runner: latency measurement and run provenance."""

from __future__ import annotations

import asyncio

from evals.run_local_evaluation import evaluate_example
from evals.runtime import get_git_sha


async def test_eval_runner_01_latency_excludes_waiting_for_a_slot():
    """With --max-concurrency 1 the second example waits for the first; that
    queueing must not be reported as the second example's latency."""

    async def target(_inputs):
        await asyncio.sleep(0.2)
        return {}

    semaphore = asyncio.Semaphore(1)
    examples = [{"inputs": {}, "outputs": {}} for _ in range(2)]
    results = await asyncio.gather(
        *(
            evaluate_example(index, example, target, [], semaphore)
            for index, example in enumerate(examples, start=1)
        )
    )

    assert all(result["status"] == "completed" for result in results)
    assert all(result["latency_seconds"] < 0.35 for result in results)


def test_eval_runner_02_git_sha_override(monkeypatch):
    """The backend container has no git, so the commit is passed explicitly."""
    monkeypatch.setenv("EVAL_GIT_SHA", "abc1234")
    assert get_git_sha() == "abc1234"
