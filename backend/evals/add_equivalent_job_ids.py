"""Add dedup-equivalent job ids to the job_search_retrieval qrels.

The search service collapses postings that share a deduplication key
(normalized title | company | location) and keeps only one of them, e.g. the
fresher copy of a re-crawled posting. When the judged job is the copy that was
dropped, the user still sees the same posting, yet strict id matching counts a
miss. For every judged job (``relevance_by_job_id`` / ``relevant_job_ids``)
this script stores the other job ids in the database with the same key:

    outputs.equivalent_job_ids = {judged_job_id: [equivalent_job_id, ...]}

The judgments themselves are not changed; the ``*_dedup`` evaluators use the
mapping, the strict evaluators ignore it. Re-run it after re-crawling, since
new copies may appear.

Usage (inside the backend container, from /app):
    python -m evals.add_equivalent_job_ids            # rewrite the dataset
    python -m evals.add_equivalent_job_ids --dry-run  # only print counts
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text

from app.api.dependencies import get_job_database_engine
from app.utils.job_deduplication import build_deduplication_key_from_parts

DATASET = Path(__file__).resolve().parent / "datasets" / "job_search_retrieval.jsonl"


async def load_keys() -> tuple[dict[str, str], dict[str, list[str]]]:
    async with get_job_database_engine().connect() as connection:
        rows = (
            await connection.execute(
                text("select job_id, title, company, location from jobs")
            )
        ).all()

    key_by_id: dict[str, str] = {}
    ids_by_key: dict[str, list[str]] = defaultdict(list)
    for job_id, title, company, location in rows:
        key = build_deduplication_key_from_parts(
            title=title, company=company, location=location
        )
        key_by_id[job_id] = key
        ids_by_key[key].append(job_id)
    return key_by_id, ids_by_key


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    key_by_id, ids_by_key = await load_keys()
    lines = DATASET.read_text(encoding="utf-8").splitlines()
    computed_at = datetime.now(UTC).isoformat(timespec="seconds")

    out_lines: list[str] = []
    examples_with_twins = 0
    judged_with_twins = 0
    missing: list[str] = []

    for line in lines:
        if not line.strip():
            continue
        example = json.loads(line)
        outputs = example["outputs"]
        judged = dict.fromkeys(
            [
                *outputs.get("relevance_by_job_id", {}),
                *outputs.get("relevant_job_ids", []),
            ]
        )

        equivalents: dict[str, list[str]] = {}
        for job_id in judged:
            key = key_by_id.get(job_id)
            if key is None:
                missing.append(job_id)
                continue
            twins = sorted(other for other in ids_by_key[key] if other != job_id)
            if twins:
                equivalents[job_id] = twins

        outputs.pop("equivalent_job_ids", None)
        metadata = example.setdefault("metadata", {})
        metadata.pop("equivalents_computed_at", None)
        if equivalents:
            outputs["equivalent_job_ids"] = equivalents
            metadata["equivalents_computed_at"] = computed_at
            examples_with_twins += 1
            judged_with_twins += len(equivalents)
        out_lines.append(json.dumps(example, ensure_ascii=False, separators=(",", ":")))

    print(
        f"examples={len(out_lines)} with_equivalents={examples_with_twins} "
        f"judged_jobs_with_equivalents={judged_with_twins} "
        f"judged_missing_in_db={len(missing)}"
    )
    if not args.dry_run:
        DATASET.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        print(f"Wrote {DATASET}")


if __name__ == "__main__":
    asyncio.run(main())
