"""Ablation of the agentic job search (JobSearchAgent) on the
job_search_retrieval dataset: with the agent versus without it.

* ``baseline`` - one hybrid search, what the chat returns with
                 JOB_SEARCH_AGENT_ENABLED=false;
* ``agent``    - JobSearchAgent: the same first search, then the LLM may search
                 again and chooses which attempt the user sees.

The agent's first attempt *is* the baseline search (same code path, same
request), so the baseline is read from attempt 1 instead of being run twice.
Attempt 1 uses the LLM plan cached by ``evals.fusion_ablation``, so it is the
same for every run and every difference comes from the agent's decisions.
Searches the agent adds are planned live by JobSearchQueryAnalyzer.

Reported:

* quality of the top-10 the user sees, agent vs baseline, paired sign-flip
  permutation test (as in fusion_ablation);
* behaviour: how often the agent searched again or switched results, stop
  reasons, LLM calls;
* selection: on cases with several attempts, the best attempt by nDCG (oracle)
  and whether the agent picked it;
* judged coverage: the dataset's judgment pool is partial (about two judged
  jobs per query), so unjudged jobs count as irrelevant. Jobs found by a new
  query are mostly unjudged, so on switched cases the agent's scores are a
  LOWER BOUND. Unjudged job ids of switched cases are exported for labelling;
* latency: baseline (attempt 1) vs the whole agent run. Attempt 1 reads a
  cached plan, so both absolute numbers leave out the one planning call the
  live system makes; the overhead (agent - baseline) is representative.

* empty results and, on datasets whose metadata names the filters a case may
  relax (``relaxable_filters``, as in job_search_hard), which filters the
  agent changed in the attempt it chose: the expected ones or others.

Usage (inside the backend container, from /app):
    python -m evals.search_agent_ablation
    python -m evals.search_agent_ablation --limit 5            # smoke test
    python -m evals.search_agent_ablation --max-searches 2
    python -m evals.search_agent_ablation --dataset job_search_hard.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any

os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING_V2"] = "false"

import numpy as np  # noqa: E402

from app.agents.job_search_agent import JobSearchAgent  # noqa: E402
from app.api.dependencies import get_chat_model  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.schemas.job_search import (  # noqa: E402
    JobSearchPlan,
    JobSearchRequest,
    JobSearchResult,
)
from app.schemas.job_search_context import JobSearchContext  # noqa: E402
from app.services.job_search import HybridJobSearchService  # noqa: E402
from evals.fusion_ablation import (  # noqa: E402
    DATASET,
    PAGE_SIZE,
    PLANS_CACHE,
    TEST_METRICS,
    build_context,
    build_request,
    case_id,
    load_or_create_plans,
    paired_permutation_p,
    score,
)
from evals.run_local_evaluation import load_jsonl  # noqa: E402
from evals.runtime import (  # noqa: E402
    eval_metadata,
    get_job_search_query_analyzer,
    get_job_search_service,
)

EVALS_DIR = Path(__file__).resolve().parent
REPORTS_DIR = EVALS_DIR / "report"

# Metrics kept per attempt (the full set is kept for baseline/agent/oracle).
ATTEMPT_METRICS = ("ndcg_at_k", "recall_at_k", "hit_at_k", "mrr_at_k")
SELECTION_METRIC = "ndcg_at_k"

_case_plan: contextvars.ContextVar[tuple[str, JobSearchPlan]] = contextvars.ContextVar(
    "case_plan"
)
_attempts: contextvars.ContextVar[list[dict[str, Any]]] = contextvars.ContextVar(
    "attempts"
)


def request_key(request: JobSearchRequest) -> str:
    return json.dumps(
        [request.query.casefold(), request.filters.model_dump(mode="json")],
        sort_keys=True,
        ensure_ascii=False,
    )


class CachedFirstPlanAnalyzer:
    """The cached plan for the case's own request; live planning for rewrites."""

    def __init__(self, live: Any) -> None:
        self._live = live

    async def analyze(
        self, request: JobSearchRequest, *, context: JobSearchContext | None = None
    ) -> JobSearchPlan:
        key, plan = _case_plan.get()
        if request_key(request) == key:
            return plan
        return await self._live.analyze(request, context=context)


class RecordingSearch:
    """Records every search the agent runs, aligned with trace.attempts."""

    def __init__(self, service: HybridJobSearchService) -> None:
        self._service = service

    async def search(
        self, request: JobSearchRequest, *, context: JobSearchContext | None = None
    ) -> JobSearchResult:
        started = perf_counter()
        try:
            result = await self._service.search(request, context=context)
        except Exception:
            _attempts.get().append(
                {"result": None, "latency": perf_counter() - started}
            )
            raise
        _attempts.get().append({"result": result, "latency": perf_counter() - started})
        return result


def judged_ids(reference: dict[str, Any]) -> set[str]:
    judged = set(reference.get("relevance_by_job_id", {}))
    judged.update(reference.get("relevant_job_ids", []))
    judged.update(reference.get("forbidden_job_ids", []))
    for equivalents in reference.get("equivalent_job_ids", {}).values():
        judged.update(equivalents)
    return judged


def judged_coverage(job_ids: list[str], judged: set[str]) -> float:
    if not job_ids:
        return 0.0
    return sum(job_id in judged for job_id in job_ids) / len(job_ids)


def result_ids(result: JobSearchResult) -> list[str]:
    return [hit.job.job_id for hit in result.items]


def active_filters(request_filters: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in request_filters.items() if value}


def changed_filters(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Names of the filters whose value differs between two attempts."""
    return sorted(
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    )


def resolve_dataset(value: str | None) -> Path:
    if value is None:
        return DATASET
    path = Path(value)
    if path.exists():
        return path
    return EVALS_DIR / "datasets" / value


async def run_case(
    *,
    index: int,
    example: dict[str, Any],
    plans: dict[str, dict[str, Any]],
    agent: JobSearchAgent,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    cid = case_id(example, index)
    inputs, reference = example["inputs"], example["outputs"]
    request = build_request(inputs)
    plan = JobSearchPlan.model_validate(plans[cid]["plan"])
    _case_plan.set((request_key(request), plan))
    attempts: list[dict[str, Any]] = []
    _attempts.set(attempts)
    metadata = example.get("metadata", {})
    row: dict[str, Any] = {
        "case_id": cid,
        "language_style": metadata.get("language_style"),
        "category": metadata.get("category"),
    }

    async with semaphore:
        started = perf_counter()
        try:
            outcome = await agent.run(request, context=build_context(inputs))
        except Exception as exc:  # the first search failed: no baseline either
            row["error"] = f"{type(exc).__name__}: {exc}"[:300]
            print(f"[{cid}] ERROR {row['error']}")
            return row
        agent_latency = perf_counter() - started

    trace = outcome.trace
    judged = judged_ids(reference)
    baseline = attempts[0]["result"]
    baseline_ids = result_ids(baseline)
    agent_ids = result_ids(outcome.result)

    attempt_rows = []
    for record, recorded in zip(trace.attempts, attempts, strict=True):
        result = recorded["result"]
        scores = (
            score(result.model_dump(mode="json"), reference, inputs)
            if result is not None
            else None
        )
        attempt_rows.append(
            {
                "attempt": record.attempt,
                "query": record.query,
                "filters": active_filters(record.filters.model_dump(mode="json")),
                "rationale": record.rationale,
                "total": record.total,
                "error": record.error,
                "latency_seconds": round(recorded["latency"], 4),
                "scores": (
                    {metric: scores[metric] for metric in ATTEMPT_METRICS}
                    if scores
                    else None
                ),
                "all_scores": scores,
            }
        )

    scored = [a for a in attempt_rows if a["all_scores"] is not None]
    oracle = max(scored, key=lambda a: a["all_scores"][SELECTION_METRIC])

    selected = next(a for a in trace.attempts if a.attempt == trace.selected_attempt)
    changed = changed_filters(
        trace.attempts[0].filters.model_dump(mode="json"),
        selected.filters.model_dump(mode="json"),
    )
    relaxable = metadata.get("relaxable_filters")
    relaxation = {
        "changed_filters": changed,
        "query_rewritten": selected.query.casefold() != request.query.casefold(),
    }
    if relaxable is not None:
        relaxation["relaxed_expected"] = bool(set(changed) & set(relaxable))
        relaxation["changed_other"] = sorted(set(changed) - set(relaxable))

    row.update(
        {
            "baseline": {
                "job_ids": baseline_ids,
                "empty": not baseline_ids,
                "scores": attempt_rows[0]["all_scores"],
                "judged_coverage": round(judged_coverage(baseline_ids, judged), 4),
                "latency_seconds": attempt_rows[0]["latency_seconds"],
            },
            "agent": {
                "job_ids": agent_ids,
                "empty": not agent_ids,
                "relaxation": relaxation,
                "scores": score(
                    outcome.result.model_dump(mode="json"), reference, inputs
                ),
                "judged_coverage": round(judged_coverage(agent_ids, judged), 4),
                "latency_seconds": round(agent_latency, 4),
                "selected_attempt": trace.selected_attempt,
                "stop_reason": trace.stop_reason.value,
                "llm_calls": trace.llm_calls,
                "decision_reason": trace.decision_reason,
                "unjudged_job_ids": (
                    [job_id for job_id in agent_ids if job_id not in judged]
                    if trace.refined
                    else []
                ),
            },
            "oracle": {"attempt": oracle["attempt"], "scores": oracle["all_scores"]},
            "attempts": [
                {key: value for key, value in a.items() if key != "all_scores"}
                for a in attempt_rows
            ],
        }
    )
    marker = f"switched to {trace.selected_attempt}" if trace.refined else "kept 1"
    print(
        f"[{cid}] attempts={len(trace.attempts)} {marker} "
        f"({trace.stop_reason.value}) nDCG {row['baseline']['scores']['ndcg_at_k']:.3f}"
        f" -> {row['agent']['scores']['ndcg_at_k']:.3f}"
    )
    return row


def _values(rows: list[dict[str, Any]], variant: str, metric: str) -> np.ndarray:
    return np.array([row[variant]["scores"][metric] for row in rows], dtype=float)


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0}
    return {
        "p50": round(float(np.percentile(values, 50)), 3),
        "p95": round(float(np.percentile(values, 95)), 3),
    }


def _mean_coverage(rows: list[dict[str, Any]], variant: str) -> float | None:
    if not rows:
        return None
    return round(float(np.mean([row[variant]["judged_coverage"] for row in rows])), 4)


def _breakdown(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups = sorted({row[key] or "?" for row in rows})
    breakdown: dict[str, Any] = {}
    for group in groups:
        members = [row for row in rows if (row[key] or "?") == group]
        entry: dict[str, Any] = {"cases": len(members)}
        for variant in ("baseline", "agent"):
            for metric in (SELECTION_METRIC, "hit_at_k"):
                entry[f"{variant}_{metric}"] = round(
                    float(np.mean([row[variant]["scores"][metric] for row in members])),
                    4,
                )
        entry["switched_rate"] = round(
            sum(row["agent"]["selected_attempt"] > 1 for row in members) / len(members),
            4,
        )
        breakdown[group] = entry
    return breakdown


def _relaxation_summary(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    graded = [row for row in rows if "relaxed_expected" in row["agent"]["relaxation"]]
    if not graded:
        return None
    switched = [row for row in graded if row["agent"]["selected_attempt"] > 1]
    changed = Counter(
        name
        for row in switched
        for name in row["agent"]["relaxation"]["changed_filters"]
    )

    def rate(predicate: Any) -> float | None:
        if not switched:
            return None
        return round(sum(map(predicate, switched)) / len(switched), 4)

    return {
        "cases": len(graded),
        "switched": len(switched),
        "relaxed_expected_rate": rate(
            lambda row: row["agent"]["relaxation"]["relaxed_expected"]
        ),
        "changed_other_rate": rate(
            lambda row: bool(row["agent"]["relaxation"]["changed_other"])
        ),
        "query_only_rate": rate(
            lambda row: not row["agent"]["relaxation"]["changed_filters"]
        ),
        "changed_filters": dict(changed.most_common()),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [row for row in rows if "error" not in row]
    if not ok:
        return {"examples": len(rows), "errors": len(rows)}

    metrics = list(ok[0]["baseline"]["scores"])
    quality = {
        variant: {
            metric: round(float(_values(ok, variant, metric).mean()), 4)
            for metric in metrics
        }
        for variant in ("baseline", "agent", "oracle")
    }

    comparison: dict[str, Any] = {}
    for metric in TEST_METRICS:
        a, b = _values(ok, "agent", metric), _values(ok, "baseline", metric)
        comparison[metric] = {
            "delta": round(float((a - b).mean()), 4),
            "wins": int(np.sum(a > b)),
            "losses": int(np.sum(a < b)),
            "ties": int(np.sum(a == b)),
            "p_value": round(paired_permutation_p(a, b), 4),
        }

    switched = [row for row in ok if row["agent"]["selected_attempt"] > 1]
    switched_delta = [
        row["agent"]["scores"][SELECTION_METRIC]
        - row["baseline"]["scores"][SELECTION_METRIC]
        for row in switched
    ]
    multi = [row for row in ok if len(row["attempts"]) > 1]
    regret = [
        row["oracle"]["scores"][SELECTION_METRIC]
        - row["agent"]["scores"][SELECTION_METRIC]
        for row in multi
    ]

    baseline_latency = [row["baseline"]["latency_seconds"] for row in ok]
    agent_latency = [row["agent"]["latency_seconds"] for row in ok]

    summary: dict[str, Any] = {
        "examples": len(rows),
        "errors": len(rows) - len(ok),
        "quality": quality,
        "agent_vs_baseline": comparison,
        "empty_results_rate": {
            variant: round(sum(row[variant]["empty"] for row in ok) / len(ok), 4)
            for variant in ("baseline", "agent")
        },
        "behaviour": {
            "searched_again_rate": round(len(multi) / len(ok), 4),
            "switched_rate": round(len(switched) / len(ok), 4),
            "mean_attempts": round(float(np.mean([len(r["attempts"]) for r in ok])), 3),
            "mean_llm_calls": round(
                float(np.mean([r["agent"]["llm_calls"] for r in ok])), 3
            ),
            "stop_reasons": dict(Counter(r["agent"]["stop_reason"] for r in ok)),
        },
        "switched_cases": {
            "count": len(switched),
            f"{SELECTION_METRIC}_delta_mean": (
                round(float(np.mean(switched_delta)), 4) if switched_delta else 0.0
            ),
            "improved": sum(delta > 0 for delta in switched_delta),
            "worsened": sum(delta < 0 for delta in switched_delta),
            "unchanged": sum(delta == 0 for delta in switched_delta),
            "judged_coverage_baseline": _mean_coverage(switched, "baseline"),
            "judged_coverage_agent": _mean_coverage(switched, "agent"),
        },
        "selection": {
            "multi_attempt_cases": len(multi),
            "picked_best_rate": (
                round(sum(value <= 0 for value in regret) / len(multi), 4)
                if multi
                else None
            ),
            f"{SELECTION_METRIC}_regret_mean": (
                round(float(np.mean(regret)), 4) if regret else 0.0
            ),
        },
        "latency_seconds": {
            "baseline": _percentiles(baseline_latency),
            "agent": _percentiles(agent_latency),
            "overhead": _percentiles(
                [a - b for a, b in zip(agent_latency, baseline_latency, strict=True)]
            ),
        },
        "by_language_style": _breakdown(ok, "language_style"),
    }
    if any(row["category"] for row in ok):
        summary["by_category"] = _breakdown(ok, "category")
    relaxation = _relaxation_summary(ok)
    if relaxation is not None:
        summary["relaxation"] = relaxation
    return summary


def print_report(summary: dict[str, Any]) -> None:
    if "quality" not in summary:
        print(f"\nAll {summary['errors']} cases failed.")
        return

    quality = summary["quality"]
    print(f"\n### Retrieval quality (top-{PAGE_SIZE})\n")
    print(
        "| variant | nDCG | MRR | Recall | Hit | Prec | nDCG dedup | forbidden-free |"
    )
    print("|---|---|---|---|---|---|---|---|")
    for variant in ("baseline", "agent", "oracle"):
        m = quality[variant]
        print(
            f"| {variant} | {m['ndcg_at_k']:.4f} | {m['mrr_at_k']:.4f} | "
            f"{m['recall_at_k']:.4f} | {m['hit_at_k']:.4f} | "
            f"{m['precision_at_k']:.4f} | {m['ndcg_at_k_dedup']:.4f} | "
            f"{m['forbidden_jobs_absent']:.4f} |"
        )

    print("\n### Agent vs baseline (paired, sign-flip permutation)\n")
    print("| metric | delta | wins | losses | ties | p |")
    print("|---|---|---|---|---|---|")
    for metric, entry in summary["agent_vs_baseline"].items():
        print(
            f"| {metric} | {entry['delta']:+.4f} | {entry['wins']} | "
            f"{entry['losses']} | {entry['ties']} | {entry['p_value']:.3f} |"
        )

    behaviour, switched = summary["behaviour"], summary["switched_cases"]
    selection, latency = summary["selection"], summary["latency_seconds"]
    print("\n### Agent behaviour\n")
    print(f"- searched again: {behaviour['searched_again_rate']:.1%} of cases")
    print(f"- switched results: {behaviour['switched_rate']:.1%} of cases")
    print(
        f"- mean attempts {behaviour['mean_attempts']}, "
        f"mean LLM decisions {behaviour['mean_llm_calls']}"
    )
    print(f"- stop reasons: {behaviour['stop_reasons']}")
    print(
        f"- switched cases: {switched['count']} "
        f"(improved {switched['improved']}, worsened {switched['worsened']}, "
        f"unchanged {switched['unchanged']}); judged coverage of the top-"
        f"{PAGE_SIZE} {switched['judged_coverage_baseline']} -> "
        f"{switched['judged_coverage_agent']} (scores there are a lower bound)"
    )
    print(
        f"- selection: picked the best attempt in {selection['picked_best_rate']} "
        f"of {selection['multi_attempt_cases']} multi-attempt cases"
    )
    print(
        f"- latency p50/p95 s: baseline {latency['baseline']['p50']}/"
        f"{latency['baseline']['p95']}, agent {latency['agent']['p50']}/"
        f"{latency['agent']['p95']}"
    )
    empty = summary["empty_results_rate"]
    print(
        f"- empty result lists: baseline {empty['baseline']:.1%}, "
        f"agent {empty['agent']:.1%}"
    )

    relaxation = summary.get("relaxation")
    if relaxation:
        print("\n### Relaxation (switched cases)\n")
        print(
            f"- switched {relaxation['switched']} of {relaxation['cases']}; "
            f"relaxed an expected filter {relaxation['relaxed_expected_rate']}, "
            f"changed another filter {relaxation['changed_other_rate']}, "
            f"query only {relaxation['query_only_rate']}"
        )
        print(f"- filters changed: {relaxation['changed_filters']}")

    for key in ("by_category", "by_language_style"):
        if key not in summary:
            continue
        print(f"\n### {key.replace('_', ' ')}\n")
        print(
            "| group | cases | nDCG base | nDCG agent | Hit base | Hit agent "
            "| switched |"
        )
        print("|---|---|---|---|---|---|---|")
        for group, entry in summary[key].items():
            print(
                f"| {group} | {entry['cases']} | "
                f"{entry[f'baseline_{SELECTION_METRIC}']:.4f} | "
                f"{entry[f'agent_{SELECTION_METRIC}']:.4f} | "
                f"{entry['baseline_hit_at_k']:.4f} | {entry['agent_hit_at_k']:.4f} | "
                f"{entry['switched_rate']:.1%} |"
            )


async def async_main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dataset",
        help=f"Dataset file, or a name under evals/datasets (default: {DATASET.name}).",
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--max-concurrency", type=int, default=2)
    parser.add_argument("--refresh-plans", action="store_true")
    parser.add_argument(
        "--max-searches",
        type=int,
        default=get_settings().job_search_agent_max_searches,
    )
    args = parser.parse_args()

    dataset = resolve_dataset(args.dataset)
    examples = load_jsonl(dataset, args.limit)
    plans = await load_or_create_plans(
        examples, refresh=args.refresh_plans, max_concurrency=args.max_concurrency
    )

    base_service = get_job_search_service()
    service = HybridJobSearchService(
        query_analyzer=CachedFirstPlanAnalyzer(  # type: ignore[arg-type]
            get_job_search_query_analyzer()
        ),
        repository=base_service._repository,
        vector_index=base_service._vector_index,
        candidate_limit=base_service._candidate_limit,
    )
    agent = JobSearchAgent(
        llm=get_chat_model(),
        search_service=RecordingSearch(service),
        max_searches=args.max_searches,
    )

    # Warm-up: load the embedding model and open connections before timing.
    await service._vector_index.search_jobs(query="warm up", limit=1)

    started_at = datetime.now(UTC)
    semaphore = asyncio.Semaphore(args.max_concurrency)
    rows = await asyncio.gather(
        *(
            run_case(
                index=index,
                example=example,
                plans=plans,
                agent=agent,
                semaphore=semaphore,
            )
            for index, example in enumerate(examples, start=1)
        )
    )
    summary = summarize(rows)

    suffix = "" if dataset == DATASET else f"-{dataset.stem}"
    run_id = f"search-agent-ablation{suffix}-{started_at.strftime('%Y%m%dT%H%M%S%fZ')}"
    report = {
        "schema_version": 1,
        "run_id": run_id,
        "dataset": dataset.name,
        "examples": len(examples),
        "started_at": started_at.isoformat(),
        "completed_at": datetime.now(UTC).isoformat(),
        "configuration": {
            "page_size": PAGE_SIZE,
            "max_searches": args.max_searches,
            "max_concurrency": args.max_concurrency,
            "selection_metric": SELECTION_METRIC,
            "plans_cache": str(PLANS_CACHE),
            "collection": getattr(service._vector_index, "_collection_name", None),
        },
        "environment": eval_metadata(),
        "summary": summary,
        "rows": rows,
    }
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"{run_id}.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print_report(summary)
    print(f"\nReport: {report_path}")


if __name__ == "__main__":
    asyncio.run(async_main())
