import asyncio
import json
from importlib import import_module
from io import StringIO
from types import SimpleNamespace

import pandas as pd
import pytest
from ribosome.rag.generic import GenericRAGQueryResult, RAGEvidence
from tqdm import tqdm

pytest.importorskip("treesitter4robotcode.dialects", reason="requires the optional SIASUN parser")
coding_rag = import_module("ribosome.rag_utils.coding_rag")
batch = import_module("ribosome.rag_utils.coding_rag_batch")

HOSTS = ("http://embed.example", "http://chat.example")
EMBED_MODEL = "test-embed:latest"
CHAT_MODEL = "test-chat:latest"
PROGRAM = "NOP\nSET I1 1\nEND"
CONTROLLER_CASES = ("0001", "0002", "0003")
HOST_CASE = "0004"


@pytest.fixture
def backend(tmp_path, monkeypatch):
    bank = tmp_path / "SIASUN" / "questions.md"
    manual = bank.parent / "code-docs.4.0" / "manual.md"
    manual.parent.mkdir(parents=True)
    manual.write_text("# Example\n\nUse SET I1 1 to set the register.\n", encoding="utf-8")
    categories = dict.fromkeys(CONTROLLER_CASES, "通用作业") | {HOST_CASE: "离线接口"}
    prompts = {key: f"Test case {key}" for key in categories}
    bank.write_text("".join(
        f"## {key} {category}｜测试\n\n{prompts[key]}\n\n"
        "资料依据 [Pinned manual](<../code-docs.4.0/manual.md#L3>)\n\n"
        for key, category in categories.items()
    ), encoding="utf-8")
    output = tmp_path / "runs"
    indexes = SimpleNamespace(
        embed_model=EMBED_MODEL,
        identity=lambda *, expanded: {"object": "test", "expanded": expanded},
    )
    state = SimpleNamespace(
        inventories={host: {EMBED_MODEL: "embed-digest", CHAT_MODEL: "chat-digest"} for host in HOSTS},
        calls=[], active=set(), closed=[], block=None, blocked=None, fail=None, contexts={},
    )

    class Client:
        def __init__(self, *, host, **kwargs):
            self.host = host

        async def list(self):
            models = [SimpleNamespace(model=model, digest=digest)
                      for model, digest in state.inventories[self.host].items()]
            return SimpleNamespace(models=models)

        async def close(self):
            assert self.host not in state.active
            state.closed.append(self.host)

        async def request(self, operation, prompt):
            assert self.host not in state.active
            state.active.add(self.host)
            state.calls.append((operation, prompt, self.host))
            try:
                if state.block == (operation, prompt):
                    state.blocked.set()
                    await asyncio.Future()
                await asyncio.sleep(0)
                if state.fail == (operation, prompt):
                    raise RuntimeError("temporary Ollama failure")
            finally:
                state.active.remove(self.host)

        async def embed(self, *, model, input, **kwargs):
            assert model == EMBED_MODEL
            prompt, = [input] if isinstance(input, str) else input
            await self.request("embed", prompt)
            return {"embeddings": [[1, 2]]}

        async def chat(self, *, model, messages, format, **kwargs):
            assert model == CHAT_MODEL
            assert format["properties"]["status"]["enum"] == ["complete", "needs_input", "host_only"]
            context, prompt = messages[-1]["content"].split("\n\n作业请求\n", 1)
            state.contexts[prompt] = context
            await self.request("chat", prompt)
            payload = {
                "status": "complete",
                "message": "",
                "prerequisites": "Configure the register [E1].",
                "source": PROGRAM,
                "parameters": "| Parameter | Value |\n| --- | --- |\n| I1 | 1 |",
                "io": "No I/O.",
                "flow": "Set the register.",
                "verification": "Read the register [E2].",
            }
            return {"message": {"content": json.dumps(payload)}}

    def query_result(prompt):
        excerpt = RAGEvidence("object", "Indexed context", "Index citation", {"line_start": 10})
        diagnostics = ({"selected_label": "E1", "score": 0.5},)
        return GenericRAGQueryResult(prompt, (excerpt,), diagnostics)

    def open_retriever(stack, selected, *, embedder):
        assert selected is indexes

        async def query(prompt):
            await embedder.embed(model=EMBED_MODEL, input=[prompt])
            return query_result(prompt)

        return SimpleNamespace(query=query)

    monkeypatch.setattr(batch, "coding_rag_config", lambda root: (indexes, *HOSTS, CHAT_MODEL))
    monkeypatch.setattr(batch, "AsyncClient", Client)
    monkeypatch.setattr(batch, "open_coding_retriever", open_retriever)
    return SimpleNamespace(root=tmp_path, bank=bank, output=output, prompts=prompts,
                           state=state, client=Client, query_result=query_result)


def calls_for(state, operation):
    return [prompt for kind, prompt, _ in state.calls if kind == operation]


def test_overall_progress_counts_questions_and_scheduled_batches_on_resume(backend, monkeypatch):
    bars = []

    def capture_progress(**kwargs):
        progress = tqdm(**kwargs, file=StringIO())
        if kwargs["desc"] == "Overall questions":
            bars.append(progress)
        return progress

    shared_batch = import_module("ribosome.rag_utils.generic_rag_batch")
    monkeypatch.setattr(shared_batch, "tqdm", capture_progress)

    def run():
        return asyncio.run(batch.evaluate(backend.root, backend.bank, backend.output, phase_batch_size=2))

    backend.state.fail = ("embed", backend.prompts["0002"])
    frame, _ = run()
    assert frame.status.tolist() == ["complete", "error", "complete", "host_only"]

    backend.state.fail = None
    frame, _ = run()
    assert frame.status.tolist() == ["complete", "complete", "complete", "host_only"]
    run()

    assert [(bar.initial, bar.n, bar.total) for bar in bars] == [(0, 4, 4), (3, 4, 4), (4, 4, 4)]
    assert [dict(label.split("=", 1) for label in bar.postfix.split(", ")) for bar in bars] == [
        {"batches": "2/2", "reused": "0", "retryable": "1"},
        {"batches": "1/1", "reused": "3", "retryable": "0"},
        {"batches": "0/0", "reused": "4", "retryable": "0"},
    ]


def test_coding_phases_use_both_hosts_and_preserve_single_question_answer(backend):
    state = backend.state
    cases = batch.load_cases(backend.bank)
    assert cases.question_id.tolist() == [*CONTROLLER_CASES, HOST_CASE]
    assert cases.host_only.tolist() == [False, False, False, True]

    frame, report = asyncio.run(batch.evaluate(
        backend.root, backend.bank, backend.output, phase_batch_size=2,
    ))
    assert frame.status.tolist() == ["complete", "complete", "complete", "host_only"]
    assert frame.loc[frame.status.eq("complete"), "syntax_valid"].tolist() == [True] * 3
    assert report.is_file()
    assert pd.read_csv(report, dtype={"question_id": str}).question_id.tolist() == cases.question_id.tolist()
    assert [kind for kind, _, _ in state.calls] == ["embed", "embed", "chat", "chat", "embed", "chat"]
    assert {(kind, host) for kind, _, host in state.calls} == {
        (kind, host) for kind in ("embed", "chat") for host in HOSTS
    }
    assert set(calls_for(state, "embed")) == set(calls_for(state, "chat")) == {
        backend.prompts[key] for key in CONTROLLER_CASES
    }

    checkpoint = json.loads((report.parent / "answers/0001.json").read_text(encoding="utf-8"))
    saved_retrieval = json.loads((report.parent / "retrieval/0001.json").read_text(encoding="utf-8"))
    assert saved_retrieval["candidates"][0]["selected_label"] == "E1"
    assert checkpoint["candidates"][0]["selected_label"] == "E2"
    context = state.contexts[backend.prompts["0001"]]
    assert "\nRC4\n" in context
    assert context.index("[E1] Pinned manual") < context.index("[E2] Index citation")

    async def direct_answer():
        request = coding_rag.load_coding_request("", "0001", backend.bank)
        evidence = coding_rag.manual_evidence(request.source, backend.bank, prompt=request.prompt)
        dialect = coding_rag.controller_dialect(request)

        async def query(prompt):
            return backend.query_result(prompt)

        generate = coding_rag.ollama_coding_generator(backend.client(host=HOSTS[0]), CHAT_MODEL, dialect)
        return await coding_rag.generate_coding_answer(request, SimpleNamespace(query=query), generate,
                                                       evidence=evidence, dialect=dialect)

    expected = asyncio.run(direct_answer())
    assert checkpoint["markdown"] == expected.markdown
    assert checkpoint["source"] == expected.source == PROGRAM
    assert checkpoint["validation"] == expected.validation


@pytest.mark.parametrize("phase", ["embed", "chat"])
def test_interrupted_phase_resumes_with_new_batch_size_and_selection(backend, phase):
    state = backend.state
    first, second, third = (backend.prompts[key] for key in CONTROLLER_CASES)

    async def run():
        state.blocked = asyncio.Event()
        state.block = phase, second
        task = asyncio.create_task(batch.evaluate(
            backend.root, backend.bank, backend.output, question_ids=("0001", "0002"),
            phase_batch_size=2, workers=1,
        ))
        try:
            await asyncio.wait_for(state.blocked.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not state.active and set(state.closed) == set(HOSTS)
        directory, = backend.output.glob("*/settings.json")
        directory = directory.parent
        assert (directory / "retrieval/0001.json").is_file()
        assert (directory / "retrieval/0002.json").is_file() == (phase == "chat")
        assert (directory / "answers/0001.json").is_file() == (phase == "chat")

        state.block = None
        state.calls.clear()
        frame, report = await batch.evaluate(
            backend.root, backend.bank, backend.output, phase_batch_size=1, workers=1,
        )
        assert report.parent == directory
        assert frame.status.tolist() == ["complete", "complete", "complete", "host_only"]
        assert calls_for(state, "embed") == ([second, third] if phase == "embed" else [third])
        assert calls_for(state, "chat") == ([first, second, third] if phase == "embed" else [second, third])

    asyncio.run(run())


def test_generation_failure_reuses_retrieval_on_retry(backend):
    state = backend.state
    first, second = (backend.prompts[key] for key in CONTROLLER_CASES[:2])
    state.fail = "chat", second
    frame, report = asyncio.run(batch.evaluate(
        backend.root, backend.bank, backend.output, question_ids=["0001", "0002"],
    ))
    assert frame.status.tolist() == ["complete", "error", "pending", "pending"]
    assert "temporary Ollama failure" in frame.loc[frame.question_id.eq("0002"), "error"].item()
    assert calls_for(state, "chat") == [first, second]
    assert (report.parent / "retrieval/0002.json").is_file()

    state.fail = None
    state.calls.clear()
    frame, resumed = asyncio.run(batch.evaluate(
        backend.root, backend.bank, backend.output, question_ids=["0001", "0002"],
    ))
    assert report == resumed
    assert frame.status.tolist() == ["complete", "complete", "pending", "pending"]
    assert [(kind, prompt) for kind, prompt, _ in state.calls] == [("chat", second)]


@pytest.mark.parametrize("reason", ["missing", "mismatch"])
def test_preflight_rejects_incompatible_ollama_hosts(backend, reason):
    state = backend.state
    inventory = state.inventories[HOSTS[1]]
    if reason == "missing":
        del inventory[CHAT_MODEL]
    else:
        inventory[CHAT_MODEL] = "different-digest"
    with pytest.raises(ValueError, match=reason) as error:
        asyncio.run(batch.evaluate(backend.root, backend.bank, backend.output))
    assert HOSTS[1] in str(error.value) and CHAT_MODEL in str(error.value)
    assert not state.calls and not backend.output.exists()


def test_restore_reads_saved_results_without_ollama_or_the_question_bank(backend, monkeypatch):
    expected, report = asyncio.run(batch.evaluate(
        backend.root, backend.bank, backend.output, question_ids=["0001", HOST_CASE],
    ))
    assert expected.status.tolist() == ["complete", "pending", "pending", "host_only"]
    backend.bank.unlink()

    def forbidden(*args, **kwargs):
        pytest.fail("Restore contacted Ollama or opened indexes.")

    monkeypatch.setattr(batch, "coding_rag_config", forbidden)
    monkeypatch.setattr(batch, "AsyncClient", forbidden)
    restored, restored_report = batch.restore(report.parent)
    assert report == restored_report
    pd.testing.assert_frame_equal(restored, expected)
