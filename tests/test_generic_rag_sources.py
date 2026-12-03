import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

from layout_bundle_factory import build_synthetic_bundle
from ribosome.application.layout_rag import LayoutRAGApplication
from ribosome.preprocessing.ocr.layout_bundle import ingest_layout_bundle
from ribosome.rag.object import ObjectRAG, canonical
from ribosome.retrieval.layout_rag import SQLiteRetrievalRecordStore
from utils.rag.generic_rag_sources import (
    GenericRAGIndexes,
    ObjectCandidates,
    OCRCandidates,
    _office_mapping,
)
from utils.rag.object_rag_evaluation import digest
from utils.rag.task_rag import TaskRAG


def test_discovery_finds_indexes_published_by_historical_hosts(tmp_path):
    suffix = "qwen-test-first-11434--second-11434"
    directories = [tmp_path / "db" / base / suffix for base in (
        "object_embeddings", "object_embeddings/office.remaining", "task_embeddings",
    )]
    for directory in directories:
        (directory / "chroma").mkdir(parents=True)
        (directory / "catalog.sqlite3").touch()
        (directory / "chroma/chroma.sqlite3").touch()
    options = dict(embed_host="http://local:11434", rag_host="http://local:11434")
    assert GenericRAGIndexes.discover(tmp_path, "qwen:test", **options).object_index != directories[0]
    historical = ("http://second:11434", "http://first:11434")
    indexes = GenericRAGIndexes.discover(tmp_path, "qwen:test", historical_hosts=historical, **options)
    assert (indexes.object_index, indexes.office_index, indexes.task_index) == tuple(directories)
    assert tuple(sorted(historical)) in indexes.host_groups


def _catalog(db, manual, records):
    db.executescript("""
        CREATE TABLE active_documents (document_id TEXT, generation_id TEXT);
        CREATE TABLE generations (id TEXT, source TEXT);
        CREATE TABLE objects (generation_id TEXT, id TEXT, record TEXT, vector_id TEXT);
    """)
    db.execute("INSERT INTO active_documents VALUES ('doc', 'current')")
    db.execute("INSERT INTO generations VALUES ('current', ?)", (manual,))
    for record in (dict(id="doc", attributes={"title": "控制器手册"}), *records):
        db.execute("INSERT INTO objects VALUES ('current', ?, ?, ?)", (
            record["id"], json.dumps(record), record.get("vector_id"),
        ))


def _record(identifier, kind, content, *, source_file="manual.md", parent_id="doc", **attributes):
    return dict(id=identifier, type=kind, content=content, source_file=source_file,
                parent_id=parent_id, document_id="doc", object_path=f"$/{identifier}",
                section_headings=["规格"], attributes=attributes, vector_id=f"vector-{identifier}")


def _app(connection, mapping, result, app_type=ObjectRAG):
    app = app_type.__new__(app_type)
    app.connection = connection
    app.mapping = mapping
    app.dimension = 2
    app.collection = Mock()
    app.collection.query.return_value = result
    return app


def test_office_mapping_and_large_table_preserve_relevant_row_and_headers(tmp_path):
    manual = "/assets/SIASUN/office.remaining/.md/05 技术规格/controller_semantics.json"
    table = _record("table", "table", "<table>" + ("规格 " * 2000) + "</table>",
                    headers=[[{"text": "规格"}, {"text": "额定值"}]])
    distractor = _record("voltage", "table_row", "额定电压 | 400 V", parent_id="table", line_start=12, line_end=12)
    answer = _record("input-power", "table_row", "额定输入功率 | 8 kW", parent_id="table", line_start=13, line_end=13)
    units = _record("cell", "table_cell", "适用于交流电源", inherited=True, text="适用于交流电源",
                    parent_id="input-power", line_start=11, line_end=11)
    answer["children_ids"] = ["cell"]
    nested = _record("nested", "table_row", "nested", parent_id="table-cell")
    with closing(sqlite3.connect(tmp_path / "catalog.sqlite3")) as db:
        _catalog(db, manual, (table, distractor, answer, nested, units))
        db.execute("INSERT INTO generations VALUES ('stale', '/deleted_semantics.json')")
        db.commit()
        labels, mapping = _office_mapping(tmp_path)
        assert labels == {"05 技术规格": "05 技术规格"}
        assert len(mapping) == 1 and mapping[0]["key"] == canonical(manual)[0]

        result = {"ids": [["vector-table", "vector-nested"]], "distances": [[0.1, 0.2]]}
        app = _app(db, mapping, result)
        with closing(ObjectCandidates(app, "office")) as source:
            passages = asyncio.run(source.candidates("额定输入功率是多少？", limit=4, query_embedding=[1, 0]))
            assert all(passage.metadata["object_id"] != "nested" for passage in passages)
            row = next(passage for passage in passages if "dense" in passage.metadata["ranks"])
            assert row.source == "office"
            assert row.metadata["object_id"] == "input-power"
            assert row.metadata["line_start"] == row.metadata["line_end"] == 13
            assert "lines 13-13" in row.citation
            assert "规格 | 额定值" in row.text and "额定输入功率 | 8 kW" in row.text
            assert "适用于交流电源" in row.text and row.metadata["line_spans"] == ((11, 11),)
            assert "400 V" not in row.text
            assert any(
                passage.metadata["object_id"] == "input-power" and "lexical" in passage.metadata["ranks"]
                for passage in passages
            )


def test_task_candidate_preserves_program_and_relocated_source():
    manual = "/assets/SIASUN/code-docs.4.0/.md/controller_tasks.json"
    raw_program = "BEGIN\n" + "OUT DO[9] 1\n" * 400 + "END"
    task = dict(_record("task", "task", raw_program, source_file="/assets/code-docs.4.0/.md/controller.md",
                        line_start=8, line_end=410), source_id=91)
    mapping = [dict(key=canonical(manual)[0], profile="4.0", revision="A-1", category="controller")]
    with closing(sqlite3.connect(":memory:")) as db:
        _catalog(db, manual, (task,))
        result = {"ids": [["vector-task"]], "distances": [[0.1]]}
        app = _app(db, mapping, result, TaskRAG)
        with closing(ObjectCandidates(app, "task", lexical=False)) as source:
            candidate, = asyncio.run(source.candidates("OUT DO[9]", limit=4, query_embedding=[1, 0]))
    assert candidate.text.endswith(raw_program)
    assert candidate.metadata["source_file"] == manual.removesuffix("_tasks.json") + ".md"
    assert candidate.metadata["task_object_id"] == "task"
    assert candidate.metadata["task_content_digest"] == digest(raw_program)
    assert candidate.metadata["task_source_id"] == "91"


def test_expanded_candidate_filters_dense_lexical_and_exact_sources():
    vision = "/assets/code-docs.4.0/.md/vision_semantics.json"
    operation = "/assets/code-docs.5.0/.md/operation_semantics.json"
    table = "<table><tr><td>MOVS</td><td>功能</td><td>格式</td></tr></table>"
    mapping = [
        dict(key=canonical(path)[0], profile=canonical(path)[1], revision="A-1", category=category)
        for path, category in ((vision, "vision"), (operation, "general_operation"))
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        _catalog(db, vision, (_record("vision", "table", table),))
        db.execute("INSERT INTO active_documents VALUES ('doc-2', 'other')")
        db.execute("INSERT INTO generations VALUES ('other', ?)", (operation,))
        records = (dict(id="doc-2", attributes={"title": "操作手册"}),
                   dict(_record("operation", "table", table), document_id="doc-2"))
        for record in records:
            db.execute("INSERT INTO objects VALUES ('other', ?, ?, ?)", (
                record["id"], json.dumps(record), record.get("vector_id"),
            ))
        result = {"ids": [["vector-vision"]], "distances": [[0.1]]}
        app = _app(db, mapping, result)
        with closing(ObjectCandidates(app, "object")) as source:
            selected, = asyncio.run(source.candidates(
                "MOVS", limit=4, query_embedding=[1, 0], category="vision", profile="4.0",
            ))
            assert selected.metadata["category"] == "vision"
            assert selected.metadata["profile"] == "4.0"
            assert set(selected.metadata["ranks"]) == {"dense", "lexical", "exact"}
            assert app.collection.query.call_args.kwargs["where"]["$and"][0] == {
                "generation_id": {"$in": ["current"]},
            }
            assert not asyncio.run(source.candidates(
                "MOVS", limit=4, query_embedding=[1, 0], category="vision", profile="5.0",
            ))


def test_ocr_candidate_rebuilds_compact_citation_from_its_actual_regions(tmp_path):
    bundle = build_synthetic_bundle(tmp_path / "bundle", with_pdf=False)
    ingestion = ingest_layout_bundle(bundle["layout"], reconcile_native_text=False)
    prompt = "MOVS P<参数 1> OUT_T IO"
    with SQLiteRetrievalRecordStore() as store:
        store.replace(ingestion)
        app = LayoutRAGApplication(store)
        original = asyncio.run(app.query(prompt, limit=1))
        candidate, = asyncio.run(OCRCandidates(app).candidates(prompt, limit=1))
    assert candidate.metadata["ranks"] == {"hybrid": 1}
    assert candidate.metadata["chunk_id"] == original.evidence[0].hit.record.chunk_id
    variant, = candidate.metadata["passage_variants"]
    record = original.evidence[0].hit.record
    assert variant.text == record.exact_text
    assert variant.metadata["region_ids"] == list(record.region_ids)
    assert set(variant.metadata["region_ids"]) < set(candidate.metadata["region_ids"])
