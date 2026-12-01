"""Phased, resumable Coding RAG runs for the SIASUN question bank."""

import os
import re
from contextlib import AsyncExitStack
from dataclasses import asdict
from hashlib import sha256
from itertools import batched
from pathlib import Path
from time import perf_counter
from traceback import format_exception

import pandas as pd
from dotenv import load_dotenv
from filelock import FileLock
from ollama import AsyncClient
from ribosome.ollama_config import OLLAMA_TRUST_ENV
from ribosome.rag.generic import GenericRAGQueryResult, RAGEvidence
from treesitter4robotcode.dialects import normalize_dialect

from . import coding_rag
from .coding_rag import (
    coding_rag_config,
    controller_dialect,
    generate_coding_answer,
    load_coding_bank,
    manual_evidence,
    manual_path,
    ollama_coding_generator,
    open_coding_retriever,
)
from .generic_rag_batch import CORE_SHA256, SOURCES_SHA256, _OllamaPool, _batch_progress, _run_pending
from .object_rag_evaluation import atomic_json, atomic_text, digest, read_json

_FINISHED = {"complete", "needs_input", "host_only", "no_evidence", "invalid_answer"}


def _case_rows(requests, dialect):
    return {
        question_id: {
            "question_id": question_id,
            "title": request.title,
            "category": request.title.split("｜", 2)[1],
            "question": request.prompt,
            "dialect": controller_dialect(request, dialect),
            "host_only": request.host_only,
            "manual_title": request.source.title,
            "manual_target": request.source.target,
            "manual_line": request.source.line,
        }
        for question_id, request in requests.items()
    }


def load_cases(question_bank, *, dialect=None):
    """Read the question bank and resolve the dialect for preview."""
    override = normalize_dialect(dialect) if dialect is not None else None
    rows = _case_rows(load_coding_bank(Path(question_bank)), override)
    return pd.DataFrame(list(rows.values()))


def _select_questions(rows, question_ids):
    if question_ids is None:
        return list(rows)
    if isinstance(question_ids, str):
        question_ids = (question_ids,)
    requested = set()
    for value in question_ids:
        identifier = str(value).strip()
        if not re.fullmatch(r"[0-9]{1,4}", identifier):
            raise ValueError(f"Invalid question ID: {value!r}")
        requested.add(identifier.zfill(4))
    if not requested:
        raise ValueError("Provide at least one question ID or use None for the entire bank.")
    unknown = requested.difference(rows)
    if unknown:
        raise ValueError(f"Question IDs absent from the bank: {', '.join(sorted(unknown))}")
    return [identifier for identifier in rows if identifier in requested]


def _file_digest(path):
    return sha256(path.read_bytes()).hexdigest()


def _manual_digests(requests, question_bank):
    sources = {request.source.target: request.source for request in requests.values() if not request.host_only}
    paths = {target: manual_path(source, question_bank) for target, source in sources.items()}
    return {target: _file_digest(path) if path.is_file() else None for target, path in paths.items()}


def _connect(stack, host, headers):
    client = AsyncClient(host=host, headers=headers, timeout=300, trust_env=OLLAMA_TRUST_ENV)
    stack.push_async_callback(client.close)
    return client


def _retrieval_path(directory, question_id):
    return directory / "retrieval" / f"{question_id}.json"


def _answer_path(directory, question_id):
    return directory / "answers" / f"{question_id}.json"


def _query_snapshot(result):
    return {
        "evidence": {label: asdict(item) for label, item in result.citations.items()},
        "candidates": result.diagnostics,
        "context_chars": len(result.context),
    }


class _SavedQuery:
    """Supply retrieved evidence to the same answer pipeline used interactively."""

    def __init__(self, snapshot):
        evidence = snapshot["evidence"]
        self.result = GenericRAGQueryResult(
            snapshot["question"],
            tuple(RAGEvidence(**evidence[f"E{number}"]) for number in range(1, len(evidence) + 1)),
            tuple(snapshot["candidates"]),
        )

    async def query(self, prompt):
        if prompt != self.result.prompt:
            raise ValueError("The saved retrieval belongs to another question.")
        return self.result


def _case_error(question_id, stage, exc):
    return {
        "question_id": question_id,
        "status": "error",
        "error_stage": stage,
        "error": "".join(format_exception(exc)),
    }


async def _retrieve_case(directory, question_id, request, question_bank, rag):
    started = perf_counter()
    try:
        pinned = manual_evidence(request.source, question_bank, prompt=request.prompt)
        retrieved = await rag.query(request.prompt)
        record = {
            "question_id": question_id,
            "question": request.prompt,
            "status": "retrieved",
            "pinned": [asdict(item) for item in pinned],
            "latency_seconds": perf_counter() - started,
            **_query_snapshot(retrieved),
        }
    except Exception as exc:
        record = _case_error(question_id, "retrieval", exc)
        atomic_json(_answer_path(directory, question_id), record)
    else:
        atomic_json(_retrieval_path(directory, question_id), record)
    return record


async def _answer_case(directory, question_id, request, dialect, pool, model):
    started = perf_counter()
    retrieval_seconds = 0
    try:
        if request.host_only:
            answer = await generate_coding_answer(request, None, None)
        else:
            snapshot = read_json(_retrieval_path(directory, question_id))
            retrieval_seconds = snapshot["latency_seconds"]
            answer = await generate_coding_answer(
                request,
                _SavedQuery(snapshot),
                ollama_coding_generator(pool, model, dialect),
                evidence=tuple(RAGEvidence(**item) for item in snapshot["pinned"]),
                dialect=dialect,
            )
        record = {
            "question_id": question_id,
            "status": answer.status,
            "markdown": answer.markdown,
            "source": answer.source,
            "validation": answer.validation,
            **(_query_snapshot(answer.retrieval) if answer.retrieval else {}),
        }
    except Exception as exc:
        record = _case_error(question_id, "generation", exc)
    record["latency_seconds"] = retrieval_seconds + perf_counter() - started
    atomic_json(_answer_path(directory, question_id), record)
    return record


async def _run_phases(directory, rows, requests, selected, question_bank, indexes, pool, model,
                      *, phase_batch_size, workers):
    pending = [
        identifier for identifier in selected
        if read_json(_answer_path(directory, identifier), {}).get("status") not in _FINISHED
    ]
    counts = dict.fromkeys(selected, 1)

    async def answer(identifier):
        return await _answer_case(
            directory, identifier, requests[identifier], rows[identifier]["dialect"], pool, model,
        )

    local = [identifier for identifier in pending if requests[identifier].host_only]
    remaining = [identifier for identifier in pending if not requests[identifier].host_only]
    batch_size = phase_batch_size or max(1, len(remaining))
    total_batches = (len(remaining) + batch_size - 1) // batch_size
    rag = None

    async def retrieve(identifier):
        return await _retrieve_case(directory, identifier, requests[identifier], question_bank, rag)

    with _batch_progress(len(selected), reused=len(selected) - len(pending),
                         batch_count=total_batches) as (record_questions, finish_batch):
        if local:
            await _run_pending(local, counts, workers, "Host interface", answer, reused=0, pool=pool,
                               on_result=record_questions)

        async with AsyncExitStack() as stack:
            for number, group in enumerate(batched(remaining, batch_size), 1):
                label = f"{number}/{total_batches}"
                missing = [identifier for identifier in group
                           if not _retrieval_path(directory, identifier).is_file()]
                if missing:
                    if rag is None:
                        rag = open_coding_retriever(stack, indexes, embedder=pool)
                    await _run_pending(missing, counts, workers, f"Retrieval {label}", retrieve,
                                       reused=len(group) - len(missing), pool=pool)
                if number == total_batches:
                    await stack.aclose()
                ready = [identifier for identifier in group if _retrieval_path(directory, identifier).is_file()]
                if failed_retrievals := len(group) - len(ready):
                    record_questions("error", failed_retrievals)
                if ready:
                    await _run_pending(ready, counts, workers, f"Generation {label}", answer, reused=0,
                                       pool=pool, on_result=record_questions)
                finish_batch()


def restore(run_directory):
    """Read saved cases and answer checkpoints, including an interrupted run."""
    directory = Path(run_directory)
    cases = read_json(directory / "cases.json")
    if cases is None:
        raise FileNotFoundError(f"No saved coding RAG cases in {directory}")
    rows = []
    for case in cases:
        path = _answer_path(directory, case["question_id"])
        answer = read_json(path, {})
        retrieval_saved = _retrieval_path(directory, case["question_id"]).is_file()
        fallback_status = "retrieved" if retrieval_saved else "pending"
        validation = answer.get("validation") or {}
        rows.append({
            **case,
            "status": answer.get("status", fallback_status),
            "syntax_valid": validation.get("valid"),
            "syntax_diagnostics": len(validation.get("diagnostics", ())),
            "context_chars": answer.get("context_chars"),
            "latency_seconds": answer.get("latency_seconds"),
            "error_stage": answer.get("error_stage"),
            "error": answer.get("error"),
            "checkpoint": str(path.relative_to(directory)) if answer else None,
        })
    return pd.DataFrame(rows), directory / "results.csv"


def summarize(frame):
    """Count coding outcomes and syntax checks by bank category."""
    outcomes = pd.crosstab(frame["category"], frame["status"])
    syntax = frame.assign(
        syntax_passed=frame["syntax_valid"].eq(True),
        syntax_failed=frame["syntax_valid"].eq(False),
    ).groupby("category")[["syntax_passed", "syntax_failed"]].sum()
    return outcomes.join(syntax)


async def evaluate(root, question_bank, output, *, question_ids=None, phase_batch_size=32, workers=4,
                   dialect=None):
    """Run or resume the selected questions against both configured Ollama hosts."""
    if type(workers) is not int or workers < 1:
        raise ValueError("workers must be a positive integer")
    if phase_batch_size is not None and (type(phase_batch_size) is not int or phase_batch_size < 1):
        raise ValueError("phase_batch_size must be a positive integer or None")
    override = normalize_dialect(dialect) if dialect is not None else None
    root, question_bank, output = Path(root), Path(question_bank), Path(output)
    bank_sha256 = _file_digest(question_bank)
    requests = load_coding_bank(question_bank)
    rows = _case_rows(requests, override)
    selected = _select_questions(rows, question_ids)
    load_dotenv(root / ".env", override=False)
    load_dotenv(root / "vendors/ribosome/.env", override=False)
    indexes, embed_host, rag_host, model = coding_rag_config(root)
    if embed_host == rag_host:
        raise ValueError("Phased coding RAG requires two distinct Ollama hosts.")

    key = os.getenv("OLLAMA_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with AsyncExitStack() as stack:
        clients = {host: _connect(stack, host, headers) for host in (embed_host, rag_host)}
        pool = _OllamaPool(clients)
        embed_digest, chat_digest = await pool.check_models(indexes.embed_model, model)
        settings = {
            "pipeline": "siasun-coding-rag-phased-v1",
            "bank_sha256": bank_sha256,
            "manuals_sha256": _manual_digests(requests, question_bank),
            "coding_sha256": _file_digest(Path(coding_rag.__file__)),
            "rag_sha256": CORE_SHA256,
            "sources_sha256": SOURCES_SHA256,
            "ollama_hosts": sorted(clients),
            "embed_model": indexes.embed_model,
            "embed_digest": embed_digest,
            "chat_model": model,
            "chat_digest": chat_digest,
            "indexes": indexes.identity(expanded=False),
            "dialect": override,
        }
        directory = output / digest(settings)[:16]
        directory.mkdir(parents=True, exist_ok=True)
        with FileLock(directory / ".writer.lock", timeout=0):
            atomic_json(directory / "settings.json", settings)
            atomic_json(directory / "cases.json", list(rows.values()))
            print(f"Coding RAG checkpoints: {directory}", flush=True)
            await _run_phases(directory, rows, requests, selected, question_bank, indexes, pool, model,
                              phase_batch_size=phase_batch_size, workers=workers)
            frame, report = restore(directory)
            atomic_text(report, frame.to_csv(index=False))
    return frame, report
