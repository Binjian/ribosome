import ast
import asyncio
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import nbformat
import pandas as pd
import pytest

from ribosome.rag.generic import GenericRAG, GenericRAGQueryResult, RAGEvidence
from utils.rag import generic_rag_batch as batch


EMBED_MODEL = "qwen3-embedding:8b"
CHAT_MODEL = "qwen3.8:27b"
HOSTS = (batch.OLLAMA_EMBED_HOST, batch.OLLAMA_RAG_HOST)


@pytest.fixture
def backend(tmp_path, monkeypatch):
    output = tmp_path / "runs"
    with closing(sqlite3.connect(tmp_path / "records.sqlite3")):
        pass
    indexes = SimpleNamespace(
        embed_model=EMBED_MODEL, embedding_dimension=2, ocr_index=tmp_path,
        identity=lambda **kwargs: {"test_index": True},
    )
    state = SimpleNamespace(
        inventories={host: {EMBED_MODEL: "embed-digest", CHAT_MODEL: "chat-digest"} for host in HOSTS},
        calls=[], active=set(), retrieval_open=False, retrieval_opens=0, queries=[], closed=[],
        chat_with_open_retrieval=[],
        block=None, blocked=None, fail=None,
    )

    class Client:
        def __init__(self, *, host, **kwargs):
            assert kwargs["trust_env"] is False
            self.host = host
            self._client = SimpleNamespace(base_url=host)

        async def list(self):
            return SimpleNamespace(models=[
                SimpleNamespace(model=model, digest=digest)
                for model, digest in state.inventories[self.host].items()
            ])

        async def close(self):
            assert self.host not in state.active
            state.closed.append(self.host)

        async def request(self, operation, question):
            if state.phased:
                assert self.host not in state.active
                if operation == "embed":
                    assert state.retrieval_open
                elif state.retrieval_open:
                    state.chat_with_open_retrieval.append(question)
            state.calls.append((operation, self.host, question))
            state.active.add(self.host)
            try:
                if state.block == (operation, question):
                    state.blocked.set()
                    await asyncio.Future()
                await asyncio.sleep(0)
                if state.fail == (operation, question):
                    raise RuntimeError("temporary failure")
            finally:
                state.active.discard(self.host)

        async def embed(self, *, model, input):
            assert model == EMBED_MODEL
            await self.request("embed", input)
            return {"embeddings": [[1, 2]]}

        async def chat(self, *, model, messages, options):
            assert model == CHAT_MODEL
            assert options["num_ctx"] == 32768
            question, context = messages[-1]["content"].removeprefix("Prompt\n").split("\n\nSource excerpts\n")
            assert context.index("[E2]") < context.index("[E10]")
            assert "Reference\nSecond line" in context
            await self.request("chat", question)
            return {"message": {"content": "Reference [E1]" if question != "invalid" else "Wrong [E99]"}}

    class RAG(GenericRAG):
        async def query(self, question):
            state.queries.append(question)
            await self.query_embedder(question)
            evidence = tuple(
                RAGEvidence("object", "Reference\nSecond line", f"Source {n}",
                            {"source_file": "manual.md", "line_start": 1, "line_end": 2})
                for n in range(1, 11)
            )
            return GenericRAGQueryResult(question, () if question == "empty" else evidence)

    def open_rag(stack, selected, *, generator, query_embedder, **kwargs):
        assert selected is indexes
        assert not state.retrieval_open
        state.retrieval_open = True
        state.retrieval_opens += 1
        stack.callback(setattr, state, "retrieval_open", False)
        return RAG(object_rag=None, ocr_rag=None, generator=generator, query_embedder=query_embedder)

    def cases(*questions):
        return pd.DataFrame([
            dict(id=index, question=question, bank="object", source_md="manual.md", reference=(
                "Other reference" if index == 1 else "Reference"
            ), line_start="1", line_end="2", task_id="", chunk="")
            for index, question in enumerate(questions)
        ])

    for key in ("OLLAMA_EMBED_MODEL", "OLLAMA_RAG_MODEL", "OLLAMA_SUMMARY_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(batch, "ROOT", tmp_path)
    monkeypatch.setattr(batch, "OUTPUT", output)
    monkeypatch.setattr(batch, "AsyncClient", Client)
    monkeypatch.setattr(batch.generic_rag_sources.GenericRAGIndexes, "discover", lambda *a, **k: indexes)
    monkeypatch.setattr(batch.generic_rag_sources, "open_generic_rag", open_rag)
    state.phased = True
    return state, indexes, cases


def test_phases_route_both_models_and_reuse_cache(backend):
    state, indexes, cases = backend
    client = batch.AsyncClient(host=HOSTS[0], trust_env=False)
    split_cache = batch._EmbeddingClient(client, indexes, "embed-digest").cache
    split_cache.save("warm", [1, 2])
    frame, report = asyncio.run(batch.evaluate(
        cases("warm", "warm", "empty", "invalid", "cold"), schedule="phased",
    ))
    assert frame.status.tolist() == ["answered", "answered", "abstained", "abstained", "answered"]
    assert frame.status.count() == 5
    assert frame.supported_literal_match.tolist()[:2] == [True, False]
    assert frame.abstention_reason.tolist()[2:4] == ["no_evidence", "invalid_citations"]
    assert frame.embedding_calls.tolist() == [0, 0, 1, 1, 1]
    assert frame.generation_calls.tolist() == [1, 1, 0, 1, 1]
    assert frame.checkpoint[0] == frame.checkpoint[1]
    assert Counter(state.queries) == {"warm": 1, "empty": 1, "invalid": 1, "cold": 1}
    assert split_cache.load("cold") is None
    assert {(kind, host) for kind, host, _ in state.calls} == {
        (kind, host) for kind in ("embed", "chat") for host in HOSTS
    }
    kinds = [kind for kind, _, _ in state.calls]
    assert kinds == ["embed"] * 3 + ["chat"] * 3
    assert not state.chat_with_open_retrieval
    before = len(state.calls)
    _, resumed = asyncio.run(batch.evaluate(
        cases("warm", "warm", "empty", "invalid", "cold"), schedule="phased",
    ))
    assert resumed == report
    assert len(state.calls) == before


def test_phase_progress_shows_both_hosts_while_requests_are_in_flight(monkeypatch):
    displays = {}

    def capture_progress(*, desc, **kwargs):
        bar = displays[desc] = MagicMock()
        bar.__enter__.return_value = bar
        return bar

    monkeypatch.setattr(batch, "tqdm", capture_progress)

    async def embed():
        await asyncio.sleep(0)

    async def chat(*, question):
        await asyncio.sleep(0)
        if question == "second":
            raise ConnectionError("test error")

    async def run():
        pool = batch._OllamaPool({host: SimpleNamespace(embed=embed, chat=chat) for host in HOSTS})
        counts = dict.fromkeys(("first", "second"), 1)

        async def retrieve(_question):
            await pool.embed()
            return {"status": "retrieved"}

        async def answer(question):
            try:
                await pool.chat(question=question)
            except RuntimeError:
                return {"status": "error"}
            return {"status": "answered"}

        await batch._run_pending(list(counts), counts, 2, "Retrieval", retrieve, pool=pool)
        await batch._run_pending(list(counts), counts, 2, "Generation", answer, pool=pool)
        assert pool.on_activity is None

    asyncio.run(run())

    def live_statuses(phase):
        return [call.args[0]["ollama"] for call in displays[phase].set_postfix.call_args_list
                if call.kwargs["refresh"]]

    first, second = [host.removeprefix("http://") for host in HOSTS]
    retrieval = live_statuses("Retrieval")
    assert retrieval[0].count(" idle ") == 2
    assert any(f"{first} embedding" in status and f"{second} embedding" in status for status in retrieval)
    generation = live_statuses("Generation")
    assert any(f"{first} generating" in status and f"{second} generating" in status for status in generation)
    assert generation[-1] == (
        f"{first} idle (embed=1, gen=1, errors=0) | {second} idle (embed=1, gen=0, errors=1)"
    )


def test_phased_batches_retrieve_and_generate_unique_prompts_in_case_order(backend):
    state, _, cases = backend
    rows = cases("first", "second", "third", "first", "fourth", "fifth")
    frame, report = asyncio.run(batch.evaluate(rows, schedule="phased", phase_batch_size=2))

    assert frame.status.tolist() == ["answered"] * len(rows)
    assert frame.checkpoint[0] == frame.checkpoint[3]
    assert [(kind, question) for kind, _, question in state.calls] == [
        ("embed", "first"), ("embed", "second"), ("chat", "first"), ("chat", "second"),
        ("embed", "third"), ("embed", "fourth"), ("chat", "third"), ("chat", "fourth"),
        ("embed", "fifth"), ("chat", "fifth"),
    ]
    assert state.queries == ["first", "second", "third", "fourth", "fifth"]
    assert state.retrieval_opens == 1
    assert state.chat_with_open_retrieval == ["first", "second", "third", "fourth"]
    assert not state.retrieval_open

    state.calls.clear()
    _, resumed = asyncio.run(batch.evaluate(rows, schedule="phased"))
    assert resumed == report
    assert not state.calls


def test_phased_batches_resume_interrupted_generation_with_different_batch_size(backend):
    state, _, cases = backend
    rows = cases("first", "second", "third", "fourth", "fifth")

    async def run():
        state.block = ("chat", "fourth")
        state.blocked = asyncio.Event()
        interrupted = asyncio.create_task(batch.evaluate(
            rows, schedule="phased", workers=1, phase_batch_size=2,
        ))
        await asyncio.wait_for(state.blocked.wait(), timeout=2)
        interrupted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await interrupted
        assert not state.retrieval_open and not state.active
        directory = next(batch.OUTPUT.glob("*/settings.json")).parent
        assert batch._retrieval_checkpoint(directory, "fourth").is_file()
        assert not batch._retrieval_checkpoint(directory, "fifth").exists()

        state.block = None
        state.calls.clear()
        frame, report = await batch.evaluate(rows, schedule="phased", workers=1, phase_batch_size=1)
        assert frame.status.tolist() == ["answered"] * len(rows)
        assert report.parent == directory
        assert [(kind, question) for kind, _, question in state.calls] == [
            ("chat", "fourth"), ("embed", "fifth"), ("chat", "fifth"),
        ]

    asyncio.run(run())


@pytest.mark.parametrize(("schedule", "size"), [("phased", 0), ("phased", True), ("split", 2)])
def test_invalid_phase_batch_sizes_are_rejected_before_inference(backend, schedule, size):
    state, _, cases = backend
    with pytest.raises(ValueError, match="phase_batch_size"):
        asyncio.run(batch.evaluate(cases("question"), schedule=schedule, phase_batch_size=size))
    assert not state.calls and not batch.OUTPUT.exists()


@pytest.mark.parametrize("phase", ["embed", "chat"])
def test_phase_cancellation_resumes_saved_work(backend, phase):
    state, _, cases = backend
    rows = cases("first", "second")

    async def run():
        state.block = (phase, "second")
        state.blocked = asyncio.Event()
        task = asyncio.create_task(batch.evaluate(rows, schedule="phased", workers=1))
        await asyncio.wait_for(state.blocked.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not state.active and not state.retrieval_open
        assert set(state.closed) == set(HOSTS)
        state.block = None
        state.calls.clear()
        state.queries.clear()
        report, _ = await batch.evaluate(rows, schedule="phased", workers=1)
        assert report.status.tolist() == ["answered", "answered"]
        return [(kind, question) for kind, _, question in state.calls]

    resumed = asyncio.run(run())
    if phase == "embed":
        assert state.queries == ["second"]
        assert resumed == [("embed", "second"), ("chat", "first"), ("chat", "second")]
    else:
        assert state.queries == []
        assert resumed == [("chat", "second")]


@pytest.mark.parametrize("phase", ["embed", "chat"])
def test_failed_prompt_retries_without_redoing_completed_work(backend, phase):
    state, _, cases = backend
    rows = cases("first", "second")
    state.fail = (phase, "second")
    frame, checkpoint = asyncio.run(batch.evaluate(rows, schedule="phased", workers=1))
    assert frame.status.tolist() == ["answered", "error"]
    assert batch._retrieval_checkpoint(checkpoint.parent, "second").exists() == (phase == "chat")
    assert HOSTS[1] in frame.error[1] or HOSTS[0] in frame.error[1]
    state.fail = None
    state.calls.clear()
    frame, resumed = asyncio.run(batch.evaluate(rows, schedule="phased", workers=1))
    assert resumed == checkpoint
    assert frame.status.tolist() == ["answered", "answered"]
    expected = [("embed", "second")] if phase == "embed" else []
    assert [(kind, question) for kind, _, question in state.calls] == expected + [("chat", "second")]


@pytest.mark.parametrize("reason", ["missing", "mismatch"])
def test_preflight_rejects_incompatible_host_before_inference(backend, reason):
    state, _, cases = backend
    if reason == "missing":
        del state.inventories[HOSTS[1]][CHAT_MODEL]
    else:
        state.inventories[HOSTS[1]][CHAT_MODEL] = "wrong-digest"
    with pytest.raises(ValueError, match=reason) as error:
        asyncio.run(batch.evaluate(cases("question"), schedule="phased"))
    assert CHAT_MODEL in str(error.value) and HOSTS[1] in str(error.value)
    assert not state.calls and not batch.OUTPUT.exists()


def test_split_fingerprint_and_notebook_defaults(backend):
    state, indexes, cases = backend
    state.phased = False
    _, report = asyncio.run(batch.evaluate(cases("question"), workers=1))
    settings = dict(
        pipeline="generic-rag-batch-v2", variant="joint", expanded=True, joint_ranking=True,
        candidate_limit=12, max_context_chars=24_000, retrieve_only=False,
        embed_model=EMBED_MODEL, embed_digest="embed-digest", embed_host=HOSTS[0],
        chat_model=CHAT_MODEL, chat_digest="chat-digest", chat_host=HOSTS[1], improved_reader=True,
        core_sha256=batch.CORE_SHA256, sources_sha256=batch.SOURCES_SHA256,
        indexes=indexes.identity(expanded=True),
    )
    assert report.parent.name == batch.digest(settings)[:16]
    assert state.calls == [("embed", HOSTS[0], "question"), ("chat", HOSTS[1], "question")]

    path = Path("nbs/05.application.rag.generic.ipynb")
    notebook = nbformat.read(path, as_version=4)
    nbformat.validate(notebook)
    for cell in notebook.cells:
        if cell.cell_type == "code":
            compile(cell.source, str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    assert 'OLLAMA_SCHEDULE = "phased"' in notebook.cells[2].source
    assert "PHASE_BATCH_SIZE = " in notebook.cells[2].source
    assert "schedule=OLLAMA_SCHEDULE" in notebook.cells[6].source
    assert "phase_batch_size=PHASE_BATCH_SIZE" in notebook.cells[6].source
