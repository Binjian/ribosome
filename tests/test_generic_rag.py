import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from layout_bundle_factory import build_synthetic_bundle
from ribosome.application.layout_rag import LayoutRAGApplication
from ribosome.preprocessing.ocr.layout_bundle import ingest_layout_bundle
from ribosome.rag.generic import GenericRAG, RAGEvidence, ollama_answer_generator
from ribosome.retrieval.layout_rag import SQLiteRetrievalRecordStore


def object_excerpt(text, citation="controller.md | lines 2–4"):
    return {
        "text": text,
        "citation": citation,
        "source_file": "controller.md",
        "line_start": 2,
        "line_end": 4,
        "object_id": "motion",
        "profile": "5.0",
        "revision": "B",
    }


def object_backend(*excerpts):
    return SimpleNamespace(retrieve=AsyncMock(return_value={"evidence": excerpts}))


def ocr_backend(*excerpts):
    return SimpleNamespace(query=AsyncMock(return_value=SimpleNamespace(citations=excerpts)))


@pytest.mark.parametrize("include_objects", [False, True], ids=["ocr-only", "mixed"])
def test_query_preserves_real_ocr_and_object_evidence(tmp_path, include_objects):
    bundle = build_synthetic_bundle(tmp_path / "bundle", with_pdf=False)
    ingestion = ingest_layout_bundle(bundle["layout"], reconcile_native_text=False)
    prompt = "MOVS P<参数 1> OUT_T IO"
    object_item = object_excerpt("OUT_T sets the output parameter.")
    objects = object_backend(*((object_item,) if include_objects else ()))

    with SQLiteRetrievalRecordStore() as store:
        store.replace(ingestion)
        ocr = LayoutRAGApplication(store)
        expected_ocr = asyncio.run(ocr.query(prompt, limit=1)).citations[0]
        rag = GenericRAG(object_rag=objects, ocr_rag=ocr, per_source_limit=1)
        result = asyncio.run(rag.query(prompt))

    objects.retrieve.assert_awaited_once_with(prompt, top_k=1)
    assert result.prompt == prompt
    ocr_label = "E2" if include_objects else "E1"
    ocr_item = result.citations[ocr_label]
    assert ocr_item.source == "ocr"
    assert ocr_item.text == expected_ocr["exact_text"]
    assert ocr_item.metadata == expected_ocr
    assert ocr_item.metadata["pages"]
    assert ocr_item.metadata["region_ids"]
    assert ocr_item.metadata["bboxes"]
    assert ocr_item.metadata["source_layout_uri"].endswith(".layout.json")
    if include_objects:
        object_evidence = result.citations["E1"]
        assert object_evidence.source == "object"
        assert object_evidence.text == object_item["text"]
        assert object_evidence.metadata["object_id"] == "motion"
        assert object_evidence.metadata["revision"] == "B"
        assert object_evidence.metadata["line_start"] == 2


def test_combined_budget_reserves_both_sources_and_labels_only_selected_blocks():
    prompt = "Explain the command and give its page"
    expected_context = "[E1] OCR location\nOCR text\n\n[E2] Object location\nObject text"
    limit = len(expected_context)
    objects = object_backend(
        object_excerpt("x" * limit, "Oversized"),
        object_excerpt("x" * (limit - len("[E1] First fit\n")), "First fit"),
        object_excerpt("Object text", "Object location"),
    )
    ocr = ocr_backend({"citation": "OCR location", "exact_text": "OCR text"})
    client = SimpleNamespace(chat=AsyncMock(return_value={
        "message": {"content": "Syntax [E2]. Page [E1]."},
    }))
    rag = GenericRAG(
        object_rag=objects,
        ocr_rag=ocr,
        max_context_chars=limit,
        generator=ollama_answer_generator(client, "stub-model"),
    )

    answer = asyncio.run(rag.answer(prompt))

    assert answer.text == "Syntax [E2]. Page [E1]."
    assert not answer.abstained
    assert {label: item.source for label, item in answer.query_result.citations.items()} == {
        "E1": "ocr",
        "E2": "object",
    }
    assert answer.query_result.context == expected_context
    client.chat.assert_awaited_once()
    messages = client.chat.await_args.kwargs["messages"]
    assert messages[1]["content"] == f"Prompt\n{prompt}\n\nSource excerpts\n{expected_context}"
    objects.retrieve.assert_awaited_once_with(prompt, top_k=4)
    ocr.query.assert_awaited_once_with(prompt, limit=4)


@pytest.mark.parametrize("model_output", [
    "INSUFFICIENT_EVIDENCE",
    "INSUFFICIENT_EVIDENCE\nExcerpt [E1] only gives the motion command.",
    "Unsupported claim without citations.",
    "Valid label [E1] and unknown label [E2].",
])
def test_abstention_keeps_object_only_evidence(model_output):
    generator = AsyncMock(return_value=model_output)
    rag = GenericRAG(
        object_rag=object_backend(object_excerpt("Exact source")),
        ocr_rag=ocr_backend(),
        generator=generator,
    )

    answer = asyncio.run(rag.answer("Unrelated question"))

    generator.assert_awaited_once_with(answer.query_result)
    assert answer.abstained
    assert answer.query_result.citations["E1"].text == "Exact source"
    if model_output.startswith("INSUFFICIENT_EVIDENCE"):
        assert answer.abstention_reason == "insufficient_evidence"


def test_empty_retrieval_skips_generation():
    generator = AsyncMock()
    rag = GenericRAG(object_rag=object_backend(), ocr_rag=ocr_backend(), generator=generator)

    answer = asyncio.run(rag.answer("Question with no sources"))

    assert answer.abstained
    assert answer.query_result.evidence == ()
    assert answer.query_result.citations == {}
    generator.assert_not_called()


def test_blank_prompt_skips_retrieval():
    objects = object_backend()
    ocr = ocr_backend()
    rag = GenericRAG(object_rag=objects, ocr_rag=ocr)

    with pytest.raises(ValueError, match="prompt must be nonempty"):
        asyncio.run(rag.query(" \n "))

    objects.retrieve.assert_not_called()
    ocr.query.assert_not_called()


def test_backend_failure_cancels_and_drains_the_other_query():
    async def run():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def object_query(prompt, *, top_k):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def ocr_query(prompt, *, limit):
            await started.wait()
            raise RuntimeError("OCR is unavailable")

        rag = GenericRAG(
            object_rag=SimpleNamespace(retrieve=object_query),
            ocr_rag=SimpleNamespace(query=ocr_query),
        )
        with pytest.raises(ExceptionGroup) as caught:
            await rag.query("Question")
        assert str(caught.value.exceptions[0]) == "OCR is unavailable"
        assert stopped.is_set()

    asyncio.run(run())


def candidate_backend(*items):
    return SimpleNamespace(candidates=AsyncMock(return_value=items))


def test_enhanced_query_shares_embedding_and_reranks_across_sources():
    prompt = "《控制柜手册》的“额定电流”是什么？"
    vector = [0.125, 0.25]
    embed = AsyncMock(return_value=vector)
    objects = candidate_backend(RAGEvidence(
        "object", "旧控制柜的电流范围", "Old cabinet",
        {"object_id": "old", "ranks": {"dense": 1}},
    ))
    office_item = RAGEvidence(
        "office", "额定电流：10 A", "Cabinet table line 15",
        {"document_id": "cabinet", "title": "《控制柜手册》 A-1", "line_start": 15,
         "line_end": 15, "ranks": {"lexical": 2}},
    )
    office = candidate_backend(
        office_item, replace(office_item, metadata=dict(office_item.metadata, ranks={"dense": 5})),
    )
    task = candidate_backend(RAGEvidence(
        "task", "Wait for signal and program end.", "Program",
        {"task_object_id": "workflow-id", "ranks": {"dense": 1}},
    ))
    ocr = candidate_backend(RAGEvidence(
        "ocr", "额定电压：220 V", "Other OCR page",
        {"document_id": "other", "region_ids": ["p1-r1"], "ranks": {"hybrid": 1}},
    ))
    rag = GenericRAG(
        object_rag=objects, office_rag=office, task_rag=task, ocr_rag=ocr, query_embedder=embed,
    )

    result = asyncio.run(rag.query(prompt))

    embed.assert_awaited_once_with(prompt)
    for backend in (objects, office, task, ocr):
        backend.candidates.assert_awaited_once_with(prompt, limit=12, query_embedding=vector)
    assert result.citations["E1"] == office_item
    assert len(result.evidence) == 4
    trace = result.diagnostics[0]
    assert trace["ranks"] == {"office:lexical": 2, "office:dense": 5}
    assert trace["metadata"]["line_start"] == 15
    assert trace["selected_label"] == "E1"
    assert trace["selection"] == "full"
    assert rag.candidate_limit == 12

    rag.joint_ranking = False
    unranked = asyncio.run(rag.query(prompt))
    assert [item.source for item in unranked.evidence] == ["object", "office", "task", "ocr"]


def test_context_fits_independently_cited_rows_from_competing_revisions():
    prompt = "操作手册中“行程”限制是多少？"
    row_a = RAGEvidence(
        "object", "行程 10 mm", "A-1 line 2",
        {"document_id": "a", "title": "操作手册", "revision": "A-1", "line_start": 2},
    )
    row_b = RAGEvidence(
        "object", "行程 20 mm", "B-1 line 2",
        {"document_id": "b", "title": "操作手册", "revision": "B-1", "line_start": 2},
    )
    table = replace(
        row_a, text="行程 10 mm\n" + "x" * 32, citation="A-1 table",
        metadata=dict(row_a.metadata, passage_variants=(row_a,)),
    )
    rag = GenericRAG(
        object_rag=candidate_backend(table, row_b), ocr_rag=candidate_backend(),
        enhanced=True, max_context_chars=60,
    )

    both = asyncio.run(rag.query(prompt))
    assert list(both.citations.values()) == [row_a, row_b]
    assert both.diagnostics[0]["selection"] == "compact"
    assert len(both.context) <= 60

    specified = asyncio.run(rag.query(prompt + "请依据 B-1。"))
    assert specified.citations["E1"] == row_b


def test_legacy_diagnostics_distinguish_source_trimming_from_selection():
    kept = object_excerpt("A short passage")
    objects = object_backend(kept)
    objects.retrieve.return_value["hits"] = (
        {"record": {"id": "excluded", "source_file": "controller.md",
                    "attributes": {"line_start": 18, "line_end": 30}}},
        {"record": {"id": kept["object_id"]}},
    )
    rag = GenericRAG(object_rag=objects, ocr_rag=ocr_backend())

    result = asyncio.run(rag.query("Controller"))

    trimmed, selected = result.diagnostics
    assert trimmed["selection"] == "source_trimmed" and trimmed["selected_label"] is None
    assert trimmed["metadata"]["line_start"] == 18
    assert selected["selected_label"] == "E1" and selected["selection"] == "full"
