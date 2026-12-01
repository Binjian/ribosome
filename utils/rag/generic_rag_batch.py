"""Resumable Generic RAG evaluation against the frozen full-batch baseline."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import re
import sqlite3
import traceback
import unicodedata
from collections import Counter
from contextlib import AsyncExitStack, closing, contextmanager
from contextvars import ContextVar
from hashlib import sha256
from itertools import batched
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import pandas as pd
from dotenv import load_dotenv
from ollama import AsyncClient
from ribosome.ollama_config import OLLAMA_EMBED_HOST, OLLAMA_RAG_HOST, OLLAMA_TRUST_ENV
from ribosome.rag.generic import (
    GenericRAG,
    GenericRAGQueryResult,
    RAGEvidence,
    ollama_answer_generator,
)
from tqdm.auto import tqdm

from . import generic_rag_sources
from .generic_rag_review import freeze_review, held_out_questions, prepare_review
from .object_rag_evaluation import (
    QueryEmbeddingCache,
    atomic_json,
    atomic_text,
    digest,
    read_json,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_BASELINE_PATH = Path("db/generic_rag_evaluation/af023f569467bb38/full.csv")
ROOT = PROJECT_ROOT
if not (ROOT / _BASELINE_PATH).is_file() and PROJECT_ROOT.parent.name == "vendors":
    # In the backend checkout, the shared db symlink points to the full Ribosome corpus.
    shared_db = PROJECT_ROOT.parents[1] / "db"
    if shared_db.is_symlink() and (shared_db.resolve().parent / _BASELINE_PATH).is_file():
        ROOT = shared_db.resolve().parent
OUTPUT = ROOT / "db/generic_rag_evaluation"
BASELINE = ROOT / _BASELINE_PATH
REVIEW_MANIFEST = OUTPUT / "grounded-review-20261126.json"
VARIANTS = {
    "baseline": (False, False),
    "expanded": (True, False),
    "joint": (True, True),
}
LABEL = re.compile(r"\[(E[0-9]+)\]")
PARENT_LINES = re.compile(r"^Parent table context, source lines (\d+)-(\d+):", re.M)
MEASURES = [
    "source_in_context", "location_in_context", "cited_expected_source",
    "reference_in_answer", "supported_literal_match",
]
STAGES = ["source_in_candidates", "location_in_candidates", "exact_task_in_candidates",
          "exact_task_in_context"]
TELEMETRY = ContextVar("generic_rag_telemetry", default=None)
CORE_SHA256 = sha256(Path(inspect.getfile(GenericRAGQueryResult)).read_bytes()).hexdigest()
SOURCES_SHA256 = sha256(Path(inspect.getfile(generic_rag_sources)).read_bytes()).hexdigest()


def load_cases():
    cases = pd.read_csv(BASELINE, dtype=str, keep_default_na=False)
    task_bank = pd.read_csv(ROOT / "db/task_rag_tests/question_with_tasks/sampled_questions.csv",
                           dtype=str, keep_default_na=False)
    tasks = task_bank.set_index("id")[["task_id", "task_object_id", "task_content_digest"]]
    cases = cases[["id", "bank", "question", "reference", "category", "kind", "corpus", "evidence_type",
                   "source_md", "line_start", "line_end", "document", "chunk", "page", "file"]].copy()
    cases = cases.join(tasks, on="id", validate="one_to_one").fillna("")
    cases["stratum"] = cases["bank"].map({"ocr": "ocr", "task": "manual_workflow",
                                        "object": "coding_object"})
    cases.loc[cases.evidence_type.eq("task"), "stratum"] = "saved_task"
    cases.loc[cases.corpus.eq("office.remaining"), "stratum"] = "office_object"
    return cases


def development_cases(cases, *, per_stratum=12, seed=20261126):
    if per_stratum < 1:
        raise ValueError("per_stratum must be positive")
    manifest = freeze_review(BASELINE, REVIEW_MANIFEST, root=ROOT)
    available = cases.loc[~cases.question.isin(held_out_questions(manifest))]
    shuffled = available.sample(frac=1, random_state=seed)
    # Prefer different manuals. A second pass fills strata with fewer distinct manuals.
    manuals = shuffled.source_md.mask(shuffled.source_md.eq(""), shuffled.file)
    first = ~shuffled.assign(manual=manuals).duplicated(["stratum", "manual"])
    ranked = pd.concat([shuffled[first], shuffled[~first]])
    return ranked.groupby("stratum", sort=False).head(per_stratum)


def _normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _contains_reference(text, reference):
    value = _normalize(reference)
    left = r"(?<![a-z0-9])" if re.match(r"[a-z0-9]", value) else ""
    right = r"(?![a-z0-9])" if re.search(r"[a-z0-9]$", value) else ""
    if value[:1].isdigit():
        left += r"(?<!\d\.)"
    if value[-1:].isdigit():
        right += r"(?!\.\d)"
    return bool(value and re.search(left + re.escape(value) + right, _normalize(text)))


def _source_hit(case, item):
    if case.bank == "ocr":
        return item["source"] == "ocr" and item.get("document_id") == case.document
    source = item.get("source_file")
    return bool(item["source"] != "ocr" and source
                and (ROOT / source).resolve() == (ROOT / case.source_md).resolve())


def _location_hit(case, item, gold_regions):
    if case.bank == "ocr":
        regions = gold_regions.get(case.chunk, set())
        return bool(regions and regions.issubset(item.get("region_ids", ())))
    spans = [(int(a), int(b)) for a, b in PARENT_LINES.findall(item.get("text", ""))]
    spans.extend(item.get("line_spans", ()))
    if item.get("line_start") is not None and item.get("line_end") is not None:
        spans.append((int(item["line_start"]), int(item["line_end"])))
    return any(start <= int(case.line_end) and int(case.line_start) <= end for start, end in spans)


def _task_hit(case, item):
    return (item["source"] == "task" and _source_hit(case, item)
            and bool(
                case.task_object_id and case.task_object_id == item.get("object_id")
                or case.task_id and str(item.get("task_source_id", "")) == case.task_id
                and case.task_content_digest and item.get("task_content_digest") == case.task_content_digest
            ))


def score_case(case, result, gold_regions):
    status = result.get("status", "pending")
    row = dict(case._asdict(), status=status, answer=result.get("answer"), error=result.get("error"))
    if status in {"pending", "error"}:
        return row
    evidence = result["evidence"]
    expected = {label: item for label, item in evidence.items() if _source_hit(case, item)}
    candidates = [{**entry["metadata"], "source": entry["source"]}
                  for entry in result.get("candidates", ())]
    matching = [item for item in candidates if _source_hit(case, item)]
    answer = result.get("answer") or ""
    cited = set(LABEL.findall(answer))
    reference_match = _contains_reference(LABEL.sub("", answer), case.reference)
    row.update(
        source_in_context=bool(expected),
        location_in_context=any(_location_hit(case, item, gold_regions) for item in expected.values()),
        source_in_candidates=bool(matching),
        location_in_candidates=any(_location_hit(case, item, gold_regions) for item in matching),
        exact_task_in_candidates=(any(_task_hit(case, item) for item in matching) if case.task_id else None),
        exact_task_in_context=(any(_task_hit(case, item) for item in expected.values()) if case.task_id else None),
        context_chars=result["context_chars"],
        **result.get("telemetry", {}),
    )
    if status != "retrieved":
        row.update(
            cited_expected_source=bool(cited.intersection(expected)),
            reference_in_answer=reference_match,
            supported_literal_match=reference_match and any(
                _contains_reference(expected[label]["text"], case.reference)
                for label in cited.intersection(expected)
            ),
            abstention_reason=result.get("abstention_reason"),
        )
    return row


def _evidence(result):
    fields = ("source_file", "line_start", "line_end", "line_spans", "object_id", "object_path",
              "document_id", "source_markdown_uri", "pages", "region_ids", "chunk_id",
              "revision", "profile", "generation_id", "task_source_id", "task_content_digest")
    return {label: {"source": item.source, "citation": item.citation, "text": item.text,
                    **{key: item.metadata[key] for key in fields if key in item.metadata}}
            for label, item in result.citations.items()}


def _connect(stack, host):
    key = os.getenv("OLLAMA_API_KEY")
    client = AsyncClient(host=host, headers={"Authorization": f"Bearer {key}"} if key else {},
                         timeout=600, trust_env=OLLAMA_TRUST_ENV)
    stack.push_async_callback(client.close)
    return client


def _inventory_digest(inventory, model):
    name = model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"
    for entry in inventory.models:
        if entry.model == name and entry.digest:
            return entry.digest
    raise ValueError(f"Configured Ollama model is missing from the endpoint: {model}")


async def _model_digest(client, model):
    return _inventory_digest(await client.list(), model)


class _OllamaPool:
    """Lease one inference slot per host to either stage of the batch."""

    def __init__(self, clients):
        self.clients = clients
        self.slots = asyncio.Queue()
        self.on_activity = None
        self._activity = dict.fromkeys(clients, "idle")
        self._counts = {host: Counter() for host in clients}
        for host in clients:
            self.slots.put_nowait(host)

    def activity_status(self):
        status = []
        for host, activity in self._activity.items():
            address = urlsplit(host if "://" in host else f"//{host}").netloc.rsplit("@", 1)[-1]
            counts = self._counts[host]
            status.append(f"{address} {activity} (embed={counts['embed']}, gen={counts['chat']}, "
                          f"errors={counts['failed']})")
        return " | ".join(status)

    async def check_models(self, *models):
        async def check(host, client):
            try:
                async with asyncio.timeout(30):
                    inventory = await client.list()
                return tuple(_inventory_digest(inventory, model) for model in models)
            except Exception as exc:
                detail = str(exc) or type(exc).__name__
                raise ValueError(f"Ollama preflight at {host} for {', '.join(models)}: {detail}") from exc

        results = await asyncio.gather(
            *(check(host, client) for host, client in self.clients.items()), return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        for model, digests in zip(models, zip(*results, strict=True), strict=True):
            if len(set(digests)) != 1:
                details = ", ".join(f"{host}={value}" for host, value in zip(self.clients, digests, strict=True))
                raise ValueError(f"Ollama model digest mismatch for {model}: {details}")
        return results[0]

    async def _request(self, operation, **kwargs):
        host = await self.slots.get()
        try:
            self._activity[host] = {"embed": "embedding", "chat": "generating"}[operation]
            if self.on_activity is not None:
                self.on_activity()
            response = await getattr(self.clients[host], operation)(**kwargs)
        except Exception as exc:
            self._counts[host]["failed"] += 1
            detail = str(exc) or type(exc).__name__
            raise RuntimeError(f"Ollama {operation} at {host}: {detail}") from exc
        else:
            self._counts[host][operation] += 1
            return response
        finally:
            self._activity[host] = "idle"
            self.slots.put_nowait(host)
            if self.on_activity is not None:
                self.on_activity()

    async def embed(self, **kwargs):
        return await self._request("embed", **kwargs)

    async def chat(self, **kwargs):
        return await self._request("chat", **kwargs)


class _EmbeddingClient:
    def __init__(self, client, indexes, model_digest, *, split_client=None):
        self.model = indexes.embed_model
        dimension = indexes.embedding_dimension
        directory = OUTPUT / "query_embeddings"
        config = {"model_digest": model_digest}
        self.split_cache = None
        if split_client is not None:
            self.split_cache = QueryEmbeddingCache(split_client, self.model, config, dimension, directory)
            config = dict(config, hosts=sorted(client.clients))
        self.cache = QueryEmbeddingCache(
            client, self.model, config, dimension, directory,
        )

    async def embed(self, *, model, input):
        if model != self.model:
            raise ValueError(f"Expected embedding model {self.model}, got {model}")
        question, = [input] if isinstance(input, str) else input
        vector = self.cache.load(question)
        if vector is None and self.split_cache is not None:
            vector = self.split_cache.load(question)
        if vector is None:
            metrics = TELEMETRY.get()
            if metrics is not None:
                metrics["embedding_calls"] += 1
            response = await self.cache.client.embed(model=model, input=question)
            vector = response["embeddings"][0]
            self.cache.save(question, vector)
        return {"embeddings": [vector]}

    async def __call__(self, question):
        return (await self.embed(model=self.model, input=question))["embeddings"][0]


def _checkpoint(directory, question):
    return directory / "prompts" / f"{digest(question)}.json"


def _retrieval_checkpoint(directory, question):
    return directory / "retrieval" / f"{digest(question)}.json"


class _RetrievedRAG(GenericRAG):
    """Run the standard answer validation against a saved query result."""

    def __init__(self, checkpoint, generator):
        super().__init__(object_rag=None, ocr_rag=None, generator=generator)
        self.checkpoint = checkpoint

    async def query(self, prompt):
        evidence = self.checkpoint["evidence"]
        excerpts = tuple(
            RAGEvidence(item["source"], item["text"], item["citation"], item)
            for item in (evidence[f"E{number}"] for number in range(1, len(evidence) + 1))
        )
        return GenericRAGQueryResult(prompt, excerpts, tuple(self.checkpoint["candidates"]))


async def _run_prompt(rag, question, retrieve_only):
    metrics = {"embedding_calls": 0, "generation_calls": 0}
    token = TELEMETRY.set(metrics)
    start = perf_counter()
    try:
        if retrieve_only:
            result = await rag.query(question)
            extra = {"status": "retrieved"}
        else:
            answer = await rag.answer(question)
            result = answer.query_result
            extra = {"status": "abstained" if answer.abstained else "answered",
                     "answer": answer.text, "abstention_reason": answer.abstention_reason}
        return dict(question=question, evidence=_evidence(result), candidates=result.diagnostics,
                    context_chars=len(result.context), telemetry=metrics, **extra)
    except Exception as exc:
        return dict(question=question, status="error", error="".join(traceback.format_exception(exc)),
                    telemetry=metrics)
    finally:
        metrics["latency_seconds"] = perf_counter() - start
        TELEMETRY.reset(token)


@contextmanager
def _batch_progress(total, *, reused, batch_count):
    with tqdm(total=total, initial=reused, desc="Overall questions", unit="question") as progress:
        batches = retryable = 0

        def render_status(*, refresh=True):
            progress.set_postfix(batches=f"{batches}/{batch_count}", reused=reused,
                                 retryable=retryable, refresh=refresh)

        def record_questions(status, count=1):
            nonlocal retryable
            if status in {"error", "manual_only"}:
                retryable += count
            render_status(refresh=False)
            progress.update(count)

        def finish_batch():
            nonlocal batches
            batches += 1
            render_status()

        render_status()
        yield record_questions, finish_batch


async def _run_pending(pending, prompts, workers, description, process, *, reused=None, pool=None,
                       on_result=None):
    queue = iter(pending)
    if reused is None:
        reused = len(prompts) - len(pending)
    with tqdm(total=len(pending) + reused, initial=reused, desc=description, unit="prompt") as progress:
        failed = 0

        def render_status(*, refresh=True):
            status = dict(reused=reused, failed_cases=failed)
            if pool is not None:
                status["ollama"] = pool.activity_status()
            progress.set_postfix(status, refresh=refresh)

        async def worker():
            nonlocal failed
            for question in queue:
                result = await process(question)
                status = result["status"]
                failed += prompts[question] if status == "error" else 0
                render_status(refresh=False)
                progress.update()
                if on_result is not None:
                    on_result(status)

        try:
            if pool is not None:
                pool.on_activity = render_status
                render_status()
            async with asyncio.TaskGroup() as group:
                for _ in range(min(workers, len(pending))):
                    group.create_task(worker())
        finally:
            if pool is not None:
                pool.on_activity = None


async def _run_phases(directory, pending, prompts, workers, open_rag, generate, *, phase_batch_size=None):
    batch_size = phase_batch_size or len(pending)
    batch_count = (len(pending) + batch_size - 1) // batch_size
    rag = None

    async def retrieve(question):
        result = await _run_prompt(rag, question, retrieve_only=True)
        path = (_retrieval_checkpoint(directory, question) if result["status"] == "retrieved"
                else _checkpoint(directory, question))
        atomic_json(path, result)
        return result

    async def answer(question):
        checkpoint = read_json(_retrieval_checkpoint(directory, question))
        result = await _run_prompt(_RetrievedRAG(checkpoint, generate), question, retrieve_only=False)
        for key, value in checkpoint["telemetry"].items():
            result["telemetry"][key] += value
        atomic_json(_checkpoint(directory, question), result)
        return result

    async with AsyncExitStack() as retrieval_stack:
        for number, questions in enumerate(batched(pending, batch_size), start=1):
            label = f" (batch {number}/{batch_count})" if phase_batch_size is not None else ""
            missing = [q for q in questions if not _retrieval_checkpoint(directory, q).is_file()]
            if missing:
                if rag is None:
                    # Joint ranking builds in-memory lexical indexes on open.
                    rag = open_rag(retrieval_stack)
                await _run_pending(missing, prompts, workers, f"Retrieval{label}", retrieve,
                                   reused=len(questions) - len(missing))

            if number == batch_count:
                await retrieval_stack.aclose()
            ready = [q for q in questions if _retrieval_checkpoint(directory, q).is_file()]
            if ready:
                await _run_pending(ready, prompts, workers, f"Generation{label}", answer, reused=0)


def _write_report(cases, directory, indexes, name):
    with closing(sqlite3.connect((indexes.ocr_index / "records.sqlite3").as_uri() + "?mode=ro",
                                 uri=True)) as catalog:
        gold_regions = {
            chunk: {row[0] for row in catalog.execute(
                "SELECT region_id FROM chunk_regions WHERE chunk_id = ?", (chunk,)
            )}
            for chunk in cases.loc[cases.bank.eq("ocr"), "chunk"].unique()
        }
    scores = []
    saved = {}
    for case in cases.itertuples(index=False):
        path = _checkpoint(directory, case.question)
        if case.question not in saved:
            saved[case.question] = read_json(path, {})
        scores.append(dict(score_case(case, saved[case.question], gold_regions),
                           checkpoint=str(path.relative_to(ROOT))))
    frame = pd.DataFrame(scores)
    report = directory / f"{name}.csv"
    atomic_text(report, frame.to_csv(index=False))
    return frame, report


def summarize(frame):
    counts = pd.crosstab(frame["stratum"], frame.status)
    measures = [column for column in STAGES + MEASURES if column in frame]
    complete = frame[frame.status.isin(["answered", "abstained", "retrieved"])]
    rates = complete.groupby("stratum")[measures].mean().mul(100).round(1)
    prompts = complete.drop_duplicates("question")
    stats = {}
    for key in ("latency_seconds", "context_chars"):
        if key in prompts:
            stats[key] = {"median": float(prompts[key].median()), "p95": float(prompts[key].quantile(.95))}
    for key in ("embedding_calls", "generation_calls"):
        if key in prompts:
            stats[key] = int(prompts[key].sum())
    return counts.join(rates), stats


def compare_baseline(frame):
    if not frame.status.isin(["answered", "abstained"]).any():
        return {}
    baseline = pd.read_csv(BASELINE)
    joined = frame.merge(baseline[["bank", "id", *MEASURES]], on=["bank", "id"],
                         validate="one_to_one", suffixes=("", "_baseline"))
    complete = joined[joined.status.isin(["answered", "abstained"])]
    deltas = {name: complete[name].astype(float) - complete[f"{name}_baseline"].astype(float)
              for name in MEASURES if name in complete}
    grouped = {}
    for group in ("bank", "stratum", "kind"):
        grouped[group] = pd.DataFrame(deltas).groupby(complete[group]).mean().mul(100).round(1)
    return grouped


async def evaluate(cases, *, variant="joint", retrieve_only=False, workers=4, name="full",
                   schedule="split", phase_batch_size=None):
    """Evaluate the selected cases, optionally alternating phases in batches of unique prompts."""
    if cases.empty or workers < 1:
        raise ValueError("Provide cases and at least one worker")
    if schedule not in {"split", "phased"} or (schedule == "phased" and retrieve_only):
        raise ValueError('Use schedule="split", or schedule="phased" for a full evaluation')
    if phase_batch_size is not None:
        if schedule != "phased":
            raise ValueError('phase_batch_size requires schedule="phased"')
        if type(phase_batch_size) is not int or phase_batch_size < 1:
            raise ValueError("phase_batch_size must be a positive integer")
    expanded, joint_ranking = VARIANTS[variant]
    load_dotenv(ROOT / ".env", override=False)
    embed_model = os.getenv("OLLAMA_EMBED_MODEL") or "qwen3-embedding:8b"
    chat_model = os.getenv("OLLAMA_RAG_MODEL") or os.getenv("OLLAMA_SUMMARY_MODEL") or "qwen3.8:27b"
    indexes = generic_rag_sources.GenericRAGIndexes.discover(
        ROOT, embed_model, object_index=os.getenv("OBJECT_RAG_INDEX") or None,
    )
    async with AsyncExitStack() as stack:
        primary_embedder = _connect(stack, OLLAMA_EMBED_HOST)
        split_client = None
        if schedule == "phased":
            clients = {OLLAMA_EMBED_HOST: primary_embedder, OLLAMA_RAG_HOST: _connect(stack, OLLAMA_RAG_HOST)}
            embedder = chat = _OllamaPool(clients)
            embed_digest, chat_digest = await embedder.check_models(embed_model, chat_model)
            split_client = primary_embedder
        else:
            embedder = primary_embedder
            embed_digest = await _model_digest(embedder, embed_model)
            chat = None if retrieve_only else _connect(stack, OLLAMA_RAG_HOST)
            chat_digest = await _model_digest(chat, chat_model) if chat is not None else None
        settings = dict(
            pipeline="generic-rag-batch-v2", variant=variant, expanded=expanded, joint_ranking=joint_ranking,
            candidate_limit=12, max_context_chars=24_000, retrieve_only=retrieve_only,
            embed_model=embed_model, embed_digest=embed_digest, embed_host=OLLAMA_EMBED_HOST,
            chat_model=chat_model if chat is not None else None, chat_digest=chat_digest,
            chat_host=OLLAMA_RAG_HOST if chat is not None else None, improved_reader=variant != "baseline",
            core_sha256=CORE_SHA256, sources_sha256=SOURCES_SHA256,
            indexes=indexes.identity(expanded=expanded),
        )
        if schedule == "phased":
            settings.update(schedule=schedule, embed_host=sorted(clients), chat_host=sorted(clients))
        directory = OUTPUT / digest(settings)[:16]
        atomic_json(directory / "settings.json", settings)
        print(f"Generic RAG {variant} checkpoints: {directory}", flush=True)
        prompts = Counter(cases.question)
        completed = {"retrieved"} if retrieve_only else {"answered", "abstained"}
        pending = [q for q in prompts if read_json(_checkpoint(directory, q), {}).get("status") not in completed]
        if pending:
            cache = _EmbeddingClient(embedder, indexes, embed_digest, split_client=split_client)
            reader = ollama_answer_generator(chat, chat_model, improved=variant != "baseline") if chat else None

            async def generate(result):
                TELEMETRY.get()["generation_calls"] += 1
                return await reader(result)

            def open_rag(scope, generator=None):
                return generic_rag_sources.open_generic_rag(
                    scope, indexes, embedder=cache, generator=generator,
                    expanded=expanded, joint_ranking=joint_ranking, query_embedder=cache,
                )

            if schedule == "phased":
                await _run_phases(directory, pending, prompts, workers, open_rag, generate,
                                  phase_batch_size=phase_batch_size)
            else:
                rag = open_rag(stack, generate if reader else None)

                async def process(question):
                    result = await _run_prompt(rag, question, retrieve_only)
                    atomic_json(_checkpoint(directory, question), result)
                    return result

                await _run_pending(pending, prompts, workers, variant, process)
    return _write_report(cases, directory, indexes, name)


async def replay_readers(report, *, per_stratum=2):
    report = Path(report)
    frame = pd.read_csv(report, dtype=str, keep_default_na=False)
    selected = frame[frame.status.eq("retrieved")].drop_duplicates("question").groupby("stratum").head(per_stratum)
    if selected.empty:
        raise ValueError("Reader replay needs successfully retrieved development contexts")
    load_dotenv(ROOT / ".env", override=False)
    model = os.getenv("OLLAMA_RAG_MODEL") or os.getenv("OLLAMA_SUMMARY_MODEL") or "qwen3.8:27b"
    async with AsyncExitStack() as stack:
        client = _connect(stack, OLLAMA_RAG_HOST)
        identity = {"model": model, "digest": await _model_digest(client, model),
                    "host": OLLAMA_RAG_HOST, "reader": sha256(
                        inspect.getsource(ollama_answer_generator).encode()
                    ).hexdigest()}
        readers = {name: ollama_answer_generator(client, model, improved=improved)
                   for name, improved in (("original", False), ("revised", True))}
        rows = []
        for case in tqdm(selected.itertuples(index=False), total=len(selected), desc="Replay readers"):
            checkpoint = read_json(ROOT / case.checkpoint)
            excerpts = tuple(
                RAGEvidence(item["source"], item["text"], item["citation"], item)
                for item in checkpoint["evidence"].values()
            )
            result = GenericRAGQueryResult(case.question, excerpts)
            cache_path = report.parent / "reader-replay" / f"{digest([identity, case.question, checkpoint['evidence']])}.json"
            responses = read_json(cache_path, {})
            for name, reader in readers.items():
                if name not in responses:
                    responses[name] = await reader(result)
                    atomic_json(cache_path, responses)
            rows.append(dict(bank=case.bank, id=case.id, question=case.question, reference=case.reference,
                             checkpoint=case.checkpoint, context_chars=len(result.context), **responses))
    output = report.with_name("reader-replay.csv")
    atomic_text(output, pd.DataFrame(rows).to_csv(index=False))
    return output


def _print_report(frame, report):
    summary, stats = summarize(frame)
    print(summary.to_string())
    print(stats, report, flush=True)


async def _full_run(cases, variant, workers):
    frame, report = await evaluate(cases, variant=variant, workers=workers)
    _print_report(frame, report)
    for group, delta in compare_baseline(frame).items():
        print(f"Percentage-point change by {group}")
        print(delta.to_string())
    if not frame.status.isin(["answered", "abstained"]).all():
        raise SystemExit("The full run has unresolved cases. Rerun to retry them.")
    review_dir = report.parent / "blinded-review"
    prepare_review(BASELINE, report, REVIEW_MANIFEST, review_dir, root=ROOT)
    print(f"Blinded review packets: {review_dir}")


async def _ablate(cases, variants, workers):
    reports = {}
    for variant in variants:
        frame, report = await evaluate(cases, variant=variant, retrieve_only=True,
                                       workers=workers, name="development")
        _print_report(frame, report)
        if not frame.status.eq("retrieved").all():
            raise SystemExit(f"Unresolved development cases for {variant}. Rerun to retry them.")
        reports[variant] = frame, report
    return reports


def _development_rank(frame):
    by_stratum = frame.groupby("stratum")[["location_in_context", "source_in_context"]].mean()
    return tuple(by_stratum.mean())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["full", "ablate", "replay", "validate"])
    parser.add_argument("--variant", choices=VARIANTS,
                        help="Full-run candidate (default joint), or limit ablation to one variant")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--per-stratum", type=int, default=12)
    parser.add_argument("--report", type=Path, help="Retrieve-only development CSV for reader replay")
    args = parser.parse_args()

    async def run():
        if args.mode == "replay":
            if not args.report:
                parser.error("replay requires --report")
            print(await replay_readers(args.report))
            return
        cases = load_cases()
        if args.mode == "full":
            freeze_review(BASELINE, REVIEW_MANIFEST, root=ROOT)
            await _full_run(cases, args.variant or "joint", args.workers)
            return
        development = development_cases(cases, per_stratum=args.per_stratum)
        variants = [args.variant] if args.mode == "ablate" and args.variant else VARIANTS
        reports = await _ablate(development, variants, args.workers)
        if args.mode == "validate":
            scores = {variant: _development_rank(frame) for variant, (frame, _) in reports.items()}
            # Prefer joint ranking on an exact tie between the two expanded variants.
            winner = max(("joint", "expanded"), key=scores.__getitem__)
            if scores[winner] <= scores["baseline"]:
                raise SystemExit(f"Development context recall did not improve: {scores}")
            print(f"Selected {winner} by development location and source recall: {scores}", flush=True)
            print("Paired reader outputs:", await replay_readers(reports[winner][1]), flush=True)
            await _full_run(cases, winner, args.workers)
    asyncio.run(run())


if __name__ == "__main__":
    main()
