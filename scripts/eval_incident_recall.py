"""Compare incident recall on a standalone SQLite backup, without printing memory text."""

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

WRAPPER = re.compile(r"^\s*Q:\s*(?:\[FINAL LINE\b|## Task Capsule\b)", re.I)
ANSWER = re.compile(r"^A:[ 	]*", re.M)


def body(content: str) -> str:
    answer = ANSWER.search(content) if WRAPPER.match(content) else None
    return (
        content[answer.end() :]
        if answer and content[answer.end() :].strip()
        else content
    )


def clues(text: str) -> set:
    words = re.findall(r"[a-z0-9_.]+|[가-힣]+", text.casefold())
    return {
        part
        for w in words
        for part in ([w] if w.isascii() else [w[i : i + 2] for i in range(len(w) - 1)])
        if len(part) > 1
    }


def experiment(query, candidates):
    if re.fullmatch(r"[A-Za-z0-9_.-]+", query):
        return list(candidates)
    terms = clues(query)
    scored = []
    for rank, row in enumerate(candidates, 1):
        overlap = len(terms & clues(body(row.content))) / max(1, len(terms))
        scored.append((1 / rank + overlap, row))
    return [row for _, row in sorted(scored, key=lambda item: -item[0])]


def measure(rows, gold):
    ids = [row.id for row in rows]
    rank = ids.index(gold) + 1 if gold in ids else None
    return {
        "target_rank": rank,
        "returned": len(ids),
        "top5_ids": ids[:5],
        "answerable_alternative": "unjudged",
        "unsupported_return": "unjudged",
    }


def combine_heading_ids(primary: list, headings: list) -> list:
    scores = {}
    for ids in (primary, headings):
        for rank, mid in enumerate(ids, 1):
            scores[mid] = scores.get(mid, 0.0) + 1 / rank
    return sorted(scores, key=scores.get, reverse=True)


def load_cases(path: Path) -> list:
    cases = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(cases, list)
        or not cases
        or not all(
            isinstance(row, list)
            and len(row) == 4
            and all(isinstance(v, str) and v.strip() for v in row)
            for row in cases
        )
    ):
        raise ValueError(
            "expected rows of [project, target_id, natural_query, specific_query]"
        )
    return cases


async def evaluate(
    path: Path, limit: int, cases: list, heading_trial: bool = False
) -> dict:
    from app.core.config import get_settings
    from app.core.database.base import Database
    from app.core.embeddings.service import EmbeddingService
    from app.core.services.unified_search import UnifiedSearchService

    settings = get_settings()
    db = Database(str(path), embedding_dim=settings.embedding_dim)
    await db.connect()
    try:
        model = await db.get_embedding_metadata("embedding_model")
        if not model:
            raise ValueError("snapshot lacks embedding_model metadata")
        embeddings = EmbeddingService(model_name=model, preload=True)
        service = UnifiedSearchService(
            db=db,
            embedding_service=embeddings,
            enable_quality_features=settings.enable_quality_features,
            enable_korean_optimization=settings.enable_korean_optimization,
            enable_noise_filter=settings.enable_noise_filter,
            enable_score_normalization=settings.enable_score_normalization,
            score_normalization_method=settings.score_normalization_method,
        )
        report = []
        build_ms = None
        if heading_trial:
            started = time.perf_counter()
            await db.execute(
                "CREATE VIRTUAL TABLE temp.trial_headings USING fts5(heading, project, id UNINDEXED)"
            )
            await db.execute(
                "INSERT INTO temp.trial_headings SELECT substr(content,1,min(240,instr(content||char(10),char(10))-1)),project_id,id FROM memories WHERE coalesce(status,'canonical')='canonical'"
            )
            build_ms = (time.perf_counter() - started) * 1000
        for project, gold, natural, concrete in cases:
            if not await db.fetchall(
                "SELECT id FROM memories WHERE id=? AND project_id=?", (gold, project)
            ):
                raise ValueError(f"snapshot lacks expected target for {project}")
            for kind, query in (
                ("natural", natural),
                ("specific", concrete),
                ("negative", "연보라색 풍차의 조류 관측 장비 교체 비용"),
            ):
                response = await service.search(
                    query=query, project_id=project, limit=limit, record_access=False
                )
                rows = response.results
                report.append(
                    {
                        "project": project,
                        "kind": kind,
                        "query": query,
                        "baseline": measure(rows, gold),
                        "experiment": measure(experiment(query, rows), gold),
                    }
                )
                if heading_trial:
                    words = list(
                        dict.fromkeys(
                            w[:2] for w in re.findall(r"[가-힣]+", query) if len(w) >= 2
                        )
                    )[:16]
                    ids = []
                    started = time.perf_counter()
                    if len(words) >= 3:
                        expression = (
                            'project:"'
                            + project.replace('"', '""')
                            + '" AND heading:('
                            + " OR ".join(f'"{word}"*' for word in words)
                            + ")"
                        )
                        # The temporary index belongs to the writer, not the read pool.
                        async with db.transaction():
                            matches = await db.fetchall(
                                "SELECT id FROM temp.trial_headings WHERE trial_headings MATCH ? AND project=? ORDER BY rank LIMIT 100",
                                (expression, project),
                            )
                        ids = [item[0] for item in matches]
                    merged = combine_heading_ids([row.id for row in rows], ids)[:limit]
                    report[-1]["heading_trial"] = {
                        "heading_rank": ids.index(gold) + 1 if gold in ids else None,
                        "combined_rank": (
                            merged.index(gold) + 1 if gold in merged else None
                        ),
                        "additional_ms": (time.perf_counter() - started) * 1000,
                        "top5_ids": merged[:5],
                    }
        return {
            "model": model,
            "candidate_limit": limit,
            "mode": "smart",
            "heading_index_build_ms": build_ms,
            "cases": report,
        }
    finally:
        await db.close()


def copy_snapshot(source: Path, dest: Path) -> None:
    if not source.is_file() or any(
        Path(str(source) + suffix).exists() for suffix in ("-wal", "-journal")
    ):
        raise ValueError("provide a standalone, inactive SQLite backup")
    shutil.copyfile(source, dest)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument(
        "--cases",
        required=True,
        type=Path,
        help="Private JSON file: [[project, target_id, natural_query, specific_query], ...]",
    )
    parser.add_argument(
        "--heading-trial",
        action="store_true",
        help="Compare temporary first-line FTS candidates on the backup",
    )
    parser.add_argument(
        "--limit", type=int, default=25, choices=range(1, 51), metavar="1..50"
    )
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    logging.disable(logging.CRITICAL)
    with TemporaryDirectory(prefix="incident-recall-") as work:
        path = Path(work) / "evaluation.db"
        copy_snapshot(args.snapshot.resolve(strict=True), path)
        with redirect_stdout(sys.stderr):
            report = asyncio.run(
                evaluate(path, args.limit, load_cases(args.cases), args.heading_trial)
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
