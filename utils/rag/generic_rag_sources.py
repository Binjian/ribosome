"""Open the published Generic RAG indexes and expose candidates before packing."""

from __future__ import annotations

import html
import json
import math
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from chromadb import PersistentClient
from ribosome.ollama_config import OLLAMA_EMBED_HOST, OLLAMA_RAG_HOST
from ribosome.rag.generic import GenericRAG, RAGEvidence
from ribosome.rag.object import ObjectRAG, canonical, load_mapping
from ribosome.rag.ocr import ocr_index_directory, open_ocr_rag
from ribosome.retrieval.layout_rag import (
    CitationAssembler,
    Evidence,
    OllamaEmbeddingProvider,
)

from .object_rag_evaluation import cache_readonly_snapshots, digest
from .task_rag import TaskRAG

_PASSAGE_TYPES = ("table", "table_row", "list", "list_item", "prose")
_TABLE_EXCERPT_LIMIT = 3_500
_OCR_EXCERPT_LIMIT = 4_000
_COMMAND = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]*(?![A-Za-z0-9_])")
_TITLE_REVISION = re.compile(r"(?<![a-z0-9])(?:v\d+(?:\.\d+)+|[a-z][/_-]\d+)(?![a-z0-9])", re.I)
_LEXICAL_TERM = re.compile(r"[\u3400-\u9fff]+|[a-z0-9_]+")
_MARKUP = re.compile(r"</?[a-z][a-z0-9]*(?:\s[^<>]*)?/?>", re.IGNORECASE)
_ACTIVE_DOCUMENTS = """
    SELECT a.generation_id, a.document_id, g.source,
           json_extract(o.record, '$.attributes.title'),
           json_extract(o.record, '$.source_file')
    FROM active_documents a
    JOIN generations g ON g.id = a.generation_id
    JOIN objects o ON o.generation_id = a.generation_id AND o.id = a.document_id
    ORDER BY a.document_id
"""


def _readonly(path):
    if not path.is_file():
        raise FileNotFoundError(f"Missing published index: {path}")
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def _published(directory, catalog):
    for path in (directory / catalog, directory / "chroma/chroma.sqlite3"):
        if not path.is_file():
            raise FileNotFoundError(f"Missing published index: {path}")


def _host_suffix(hosts):
    return "--".join(urlsplit(host).netloc.replace(":", "-") for host in hosts)


def _default_directory(base, model_directory, host_groups, fallback=None):
    possible = [base / f"{model_directory}-{_host_suffix(hosts)}" for hosts in host_groups]
    return next(
        (path for path in possible if (path / "catalog.sqlite3").is_file()
         and (path / "chroma/chroma.sqlite3").is_file()),
        fallback or possible[0],
    )


@dataclass(frozen=True)
class GenericRAGIndexes:
    root: Path
    embed_model: str
    object_index: Path
    office_index: Path
    task_index: Path
    ocr_index: Path
    mapping_dir: Path
    host_groups: tuple[tuple[str, ...], ...]

    @classmethod
    def discover(cls, root, embed_model, *, object_index=None, office_index=None,
                 task_index=None, ocr_index=None, mapping_dir=None,
                 embed_host=OLLAMA_EMBED_HOST, rag_host=OLLAMA_RAG_HOST, historical_hosts=()):
        """Locate the existing paired-server or compatible single-server indexes."""
        root = Path(root).resolve()
        host_groups = [
            tuple(sorted({embed_host, rag_host})), (embed_host,), (rag_host,),
        ]
        if historical_hosts:
            host_groups.append(tuple(sorted(set(historical_hosts))))
        groups = tuple(dict.fromkeys(host_groups))
        model_dir = embed_model.replace("/", "_").replace(":", "-")
        object_root = root / "db/object_embeddings"
        coding = root / Path(object_index).expanduser() if object_index else _default_directory(
            object_root, model_dir, groups,
        )
        office = root / Path(office_index).expanduser() if office_index else _default_directory(
            object_root / "office.remaining", model_dir, groups,
            object_root / "office.remaining" / coding.name,
        )
        task = root / Path(task_index).expanduser() if task_index else _default_directory(
            root / "db/task_embeddings", model_dir, groups,
        )
        ocr = root / Path(ocr_index).expanduser() if ocr_index else ocr_index_directory(
            root, root / "assets/pdf.remaining/.md_unlimited_v2", embed_model,
        )
        mapping = root / Path(mapping_dir).expanduser() if mapping_dir else root / "proj_config/coding_categories"
        return cls(root, embed_model, coding, office, task, ocr, mapping, groups)

    @property
    def embedding_dimension(self):
        with _readonly(self.object_index / "catalog.sqlite3") as catalog:
            dimension, = catalog.execute("SELECT value FROM settings WHERE key = 'dimension'").fetchone()
        return json.loads(dimension)

    def identity(self, *, expanded=True):
        """Read index identity and active contents without opening Chroma or a model client."""
        sources = {"object": self.object_index}
        if expanded:
            sources.update(office=self.office_index, task=self.task_index)
        identity = {}
        for source, directory in sources.items():
            _published(directory, "catalog.sqlite3")
            with _readonly(directory / "catalog.sqlite3") as catalog:
                identity[source] = {
                    "path": str(directory),
                    "settings": dict(catalog.execute("SELECT key, value FROM settings")),
                    "active_documents": digest(catalog.execute(
                        "SELECT document_id, generation_id FROM active_documents ORDER BY document_id"
                    ).fetchall()),
                }
        _published(self.ocr_index, "records.sqlite3")
        with _readonly(self.ocr_index / "records.sqlite3") as catalog:
            identity["ocr"] = {
                "path": str(self.ocr_index),
                "documents": digest(catalog.execute(
                    "SELECT document_id, pipeline_version, artifact_hashes_json FROM documents ORDER BY 1, 2"
                ).fetchall()),
            }
        identity["mapping"] = {
            name: sha256((self.mapping_dir / name).read_bytes()).hexdigest()
            for name in ("category_names.csv", "coding_manuals_markdown.all.xlsx")
        }
        return identity


def _office_mapping(directory):
    with _readonly(directory / "catalog.sqlite3") as catalog:
        rows = catalog.execute(_ACTIVE_DOCUMENTS).fetchall()
    labels = {}
    entries = []
    for _, _, semantics_file, title, _ in rows:
        key, profile = canonical(semantics_file)
        # The first folder below .md carries the document family.
        parts = PurePosixPath(key).parts
        category = parts[parts.index(".md") + 1] if ".md" in parts[:-1] else "office"
        labels[category] = category
        revision = " / ".join(
            match.upper().replace("_", "-").replace("/", "-")
            for match in _TITLE_REVISION.findall(unicodedata.normalize("NFKC", title or parts[-1]))
        )
        entries.append(dict(key=key, profile=profile, category=category, revision=revision))
    return labels, entries


def _embedding_config(collection, indexes):
    actual = (collection.metadata or {}).get("object_index_config")
    for hosts in indexes.host_groups:
        config = dict(provider="ollama-pool", hosts=list(hosts))
        if digest(dict(schema=1, model=indexes.embed_model, config=config)) == actual:
            return config
    raise ValueError(f"Index fingerprint does not match {indexes.embed_model} for {collection.name}")


def _lexical_tokens(value):
    # CJK bigrams preserve exact field names without relying on a dictionary.
    value = unicodedata.normalize("NFKC", html.unescape(_MARKUP.sub(" ", value))).casefold()
    for term in _LEXICAL_TERM.findall(value):
        if "\u3400" <= term[0] <= "\u9fff" and len(term) > 1:
            yield from (term[i:i + 2] for i in range(len(term) - 1))
        else:
            yield term


def _table_headers(table, children):
    rows = table["attributes"].get("headers") or ()
    headers = [
        str(cell.get("text") or cell.get("content") or "") if isinstance(cell, dict) else str(cell)
        for row in rows for cell in (row if isinstance(row, list) else [row])
    ]
    if headers:
        return tuple(dict.fromkeys(filter(None, headers)))
    return tuple(child["content"].strip() for child in children if child["attributes"].get("is_header"))


def _source_file(record, manual):
    # Task catalogs may retain the pre-move Markdown alias.
    task_path = manual["semantics_file"]
    if task_path.endswith("_tasks.json") and canonical(record["source_file"]) == canonical(task_path):
        return task_path.removesuffix("_tasks.json") + ".md"
    return record.get("source_file") or manual["source_file"]


class ObjectCandidates:
    """Query active object records through the published vector collection and an in-memory FTS index."""

    def __init__(self, app, source, *, lexical=True):
        self.app = app
        self.source = source
        entries = {(entry["key"], entry["profile"]): entry for entry in app.mapping}
        self.manuals = {}
        for generation, document_id, semantics_file, title, source_file in app.connection.execute(
            _ACTIVE_DOCUMENTS
        ):
            if source == "task" and not semantics_file.endswith("_tasks.json"):
                continue
            key, profile = canonical(semantics_file)
            mapping = entries.get((key, profile)) or entries.get((key, ""))
            if mapping:
                self.manuals[generation, document_id] = dict(
                    mapping, profile=profile, title=title or PurePosixPath(key).name,
                    source_file=source_file, semantics_file=semantics_file,
                )

        types = ("task",) if source == "task" else (*_PASSAGE_TYPES, "table_row_group")
        self.records = {}
        generation_ids = sorted({key[0] for key in self.manuals})
        if generation_ids:
            generations = ",".join("?" for _ in generation_ids)
            kinds = ",".join("?" for _ in types)
            for generation, identifier, content, vector in app.connection.execute(
                "SELECT generation_id, id, record, vector_id FROM objects "
                f"WHERE generation_id IN ({generations}) AND json_extract(record, '$.type') IN ({kinds}) "
                "ORDER BY generation_id, id",
                (*generation_ids, *types),
            ):
                self.records[generation, identifier] = json.loads(content), vector

        self.keys = []
        self.vectors = {}
        self.definitions = defaultdict(list)
        self.rows = defaultdict(list)
        for key, (record, vector) in self.records.items():
            if record["type"] == "table_row":
                parent = self._table_parent(key[0], record)
                if parent:
                    self.rows[key[0], parent["id"]].append(record)
                eligible = parent is not None
            else:
                eligible = app._eligible_record(record, key[0], self.records)
            if eligible and record.get("content", "").strip():
                self.keys.append(key)
                if vector:
                    self.vectors[vector] = key
                if command := app._definition_command(record):
                    self.definitions[command].append(key)
        self.vector_generations = sorted({key[0] for key in self.vectors.values()})
        self.vector_types = sorted({self.records[key][0]["type"] for key in self.vectors.values()})
        self.lexical = sqlite3.connect(":memory:") if lexical else None
        if self.lexical is not None:
            try:
                self.lexical.execute(
                    "CREATE VIRTUAL TABLE passages USING fts5(title, heading, content, generation UNINDEXED, "
                    "tokenize = 'unicode61')"
                )
                self.lexical.executemany(
                    "INSERT INTO passages(rowid, title, heading, content, generation) VALUES (?, ?, ?, ?, ?)",
                    self._lexical_rows(),
                )
            except BaseException:
                self.lexical.close()
                raise

    def close(self):
        if self.lexical is not None:
            self.lexical.close()

    def _table_parent(self, generation, record):
        parent = self.records.get((generation, record["parent_id"]))
        while parent and parent[0]["type"] == "table_row_group":
            parent = self.records.get((generation, parent[0]["parent_id"]))
        return parent[0] if parent and parent[0]["type"] == "table" else None

    def _inherited_cells(self, generation, record):
        children = record.get("children_ids", ())
        if record["type"] != "table_row" or not children:
            return ()
        placeholders = ",".join("?" for _ in children)
        rows = self.app.connection.execute(
            "SELECT json_extract(record, '$.attributes') FROM objects "
            f"WHERE generation_id = ? AND id IN ({placeholders}) "
            "AND json_extract(record, '$.attributes.inherited') = 1",
            (generation, *children),
        )
        return sorted((json.loads(raw) for raw, in rows), key=lambda cell: cell.get("column") or 0)

    def _lexical_rows(self):
        for position, key in enumerate(self.keys, 1):
            record = self.records[key][0]
            manual = self.manuals[key[0], record["document_id"]]
            title = " ".join((manual["title"], manual["profile"], manual["revision"]))
            heading = " ".join(record.get("section_headings", ()))
            content = record["content"]
            if record["type"] == "table" and len(content) > _TABLE_EXCERPT_LIMIT and self.rows[key]:
                content = record.get("summary") or content[:_TABLE_EXCERPT_LIMIT]
            yield (position, *(" ".join(_lexical_tokens(text)) for text in (title, heading, content)), key[0])

    def _lexical(self, prompt, limit, generations=None):
        if self.lexical is None:
            return []
        terms = tuple(dict.fromkeys(_lexical_tokens(prompt[:2048])))[:128]
        if not terms:
            return []
        scope = f" AND generation IN ({','.join('?' for _ in generations)})" if generations else ""
        rows = self.lexical.execute(
            "SELECT rowid FROM passages WHERE passages MATCH ?" + scope
            + " ORDER BY bm25(passages, 3.0, 2.0, 1.0), rowid LIMIT ?",
            (" OR ".join(f'"{term}"' for term in terms), *(generations or ()), limit),
        )
        return [self.keys[position - 1] for position, in rows]

    def _dense(self, vector, limit, generations=None):
        if not self.vectors:
            return []
        if len(vector) != self.app.dimension or not all(map(math.isfinite, vector)) or not any(vector):
            raise ValueError("Invalid query vector")
        matches = []
        generations = self.vector_generations if generations is None else generations
        for start in range(0, len(generations), 100):
            batch = generations[start:start + 100]
            # Filter inactive records at the store and discard ineligible nested rows.
            where = {"$and": [
                {"generation_id": {"$in": batch}}, {"object_type": {"$in": self.vector_types}},
            ]}
            requested = min(limit * 4, len(self.vectors))
            while True:
                result = self.app.collection.query(
                    query_embeddings=[vector], where=where, n_results=requested, include=["distances"],
                )
                identifiers, distances = result["ids"][0], result["distances"][0]
                ranked = [(distance, self.vectors[identifier]) for identifier, distance in
                          zip(identifiers, distances, strict=True) if identifier in self.vectors]
                if len(ranked) >= limit or len(identifiers) < requested or requested >= len(self.vectors):
                    matches.extend(ranked)
                    break
                requested = min(requested * 2, len(self.vectors))
        return [key for _, key in sorted(matches)[:limit]]

    def _exact(self, prompt, dense, lexical, limit, allowed_generations=None):
        commands = tuple(dict.fromkeys(_COMMAND.findall(prompt)))
        candidates = list(dict.fromkeys(
            key for command in commands for key in self.definitions[command]
            if allowed_generations is None or key[0] in allowed_generations
        ))
        if not candidates:
            return []
        # Explicit definitions survive candidate collection and keep real revision ties.
        ranks = {key: rank for rank, key in enumerate(dict.fromkeys([*dense, *lexical]))}
        candidates.sort(key=lambda key: (ranks.get(key, math.inf), key))
        generations = {key[0] for key in candidates[:limit]}
        notes = [key for key in dict.fromkeys([*dense, *lexical])
                 if key[0] in generations and self.app._instruction_note(self.records[key][0], commands)]
        return list(dict.fromkeys([*candidates[:max(1, limit - 2)], *notes]))[:limit]

    def _evidence(self, key, prompt, ranks):
        generation, _ = key
        record = self.records[key][0]
        manual = self.manuals[generation, record["document_id"]]
        parent = self._table_parent(generation, record)
        if record["type"] == "table" and len(record["content"]) > _TABLE_EXCERPT_LIMIT and self.rows[key]:
            # Cite the actual selected row when the full table is impractical.
            terms = set(_lexical_tokens(prompt))
            parent = record
            record = max(self.rows[key], key=lambda row: (
                len(terms.intersection(_lexical_tokens(row["content"]))),
                not row["attributes"].get("is_header", False),
                -(row["attributes"].get("line_start") or 0),
            ))
        attrs = record["attributes"]
        headers = _table_headers(parent, self.rows[generation, parent["id"]]) if parent else ()
        section = record.get("section_headings", ())
        parts = []
        if section:
            parts.append("Source section headings — " + " > ".join(section))
        caption = (parent or record)["attributes"].get("caption")
        if caption:
            parts.append(str(caption))
        if headers:
            parts.append("Table headers — " + " | ".join(headers))
        inherited = tuple(cell for cell in self._inherited_cells(generation, record) if cell.get("text"))
        if inherited:
            parts.append("Inherited table cells — " + " | ".join(cell["text"] for cell in inherited))
        parts.append(record["content"])
        source_file = _source_file(record, manual)
        start, end = attrs.get("line_start"), attrs.get("line_end")
        location = f"lines {start}-{end}" if start is not None and end is not None else (
            f"source AST {record['object_path']}"
        )
        revision = " ".join(filter(None, (manual["profile"], manual["revision"])))
        citation = " | ".join(filter(None, (manual["title"], revision, source_file, location, record["id"])))
        metadata = dict(
            ranks=ranks, source_file=source_file, document_id=record["document_id"],
            object_id=record["id"], object_path=record["object_path"], generation_id=generation,
            line_start=start, line_end=end, manual_key=manual["key"], profile=manual["profile"],
            revision=manual["revision"], title=manual["title"], record_type=record["type"],
            section_headings=section, headers=headers, category=manual["category"],
        )
        if parent:
            metadata["parent_object_id"] = parent["id"]
        if inherited:
            metadata["line_spans"] = tuple(dict.fromkeys(
                (cell["line_start"], cell["line_end"]) for cell in inherited
                if cell.get("line_start") is not None and cell.get("line_end") is not None
            ))
        if self.source == "task":
            metadata.update(task_object_id=record["id"], task_source_id=str(record["source_id"]),
                            task_content_digest=digest(record["content"]))
        return RAGEvidence(self.source, "\n".join(parts), citation, metadata)

    async def candidates(self, prompt, *, limit, query_embedding=None, category=None, profile=None):
        generations = None
        if category is not None or profile is not None:
            generations = sorted({
                generation for (generation, _), manual in self.manuals.items()
                if (category is None or manual["category"] == category)
                and (profile is None or manual["profile"] == profile)
            })
            if not generations:
                return ()
        if query_embedding is None and self.vectors:
            response = await self.app.embedder.embed(model=self.app.embed_model, input=prompt)
            query_embedding = response["embeddings"][0]
        by_channel = {
            "dense": self._dense(query_embedding, limit, generations),
            "lexical": self._lexical(prompt, limit, generations),
        }
        by_channel["exact"] = self._exact(
            prompt, by_channel["dense"], by_channel["lexical"], limit,
            set(generations) if generations is not None else None,
        )
        ranked = defaultdict(dict)
        for channel, keys in by_channel.items():
            for rank, key in enumerate(keys, 1):
                ranked[key][channel] = rank
        # Interleave signal types before the cross-source ranker and keep exact definitions.
        keys = sorted(ranked, key=lambda key: (
            "exact" not in ranked[key],
            -sum(1.0 / (60 + rank) for rank in ranked[key].values()),
            min(ranked[key].values()), key,
        ))
        return tuple(self._evidence(key, prompt, ranked[key]) for key in keys[:limit])


class OCRCandidates:
    def __init__(self, app):
        self.app = app

    async def candidates(self, prompt, *, limit, query_embedding=None, document_ids=None):
        scope = {"document_ids": document_ids} if document_ids is not None else {}
        result = await self.app.query(prompt, query_embedding=query_embedding, limit=limit, **scope)
        candidates = []
        for rank, (item, payload) in enumerate(zip(result.evidence, result.citations, strict=True), 1):
            record = item.hit.record
            metadata = dict(
                payload, ranks={"hybrid": rank}, channel_ranks=item.hit.channel_ranks,
                chunk_id=record.chunk_id, title=record.document_title,
                section_headings=tuple(record.section_path.split(" > ")), record_type=record.content_type,
            )
            if len(item.records) == 1:
                candidates.append(RAGEvidence("ocr", item.exact_text, item.citation, metadata))
                continue
            citation = CitationAssembler.format_records((record,))
            compact = Evidence(item.hit, item.parent, (record,), citation)
            compact_metadata = dict(metadata, **CitationAssembler.citation_payload(compact))
            compact_evidence = RAGEvidence("ocr", compact.exact_text, citation, compact_metadata)
            if len(item.exact_text) > _OCR_EXCERPT_LIMIT:
                candidates.append(compact_evidence)
            else:
                metadata["passage_variants"] = (compact_evidence,)
                candidates.append(RAGEvidence("ocr", item.exact_text, item.citation, metadata))
        return tuple(candidates)


def open_generic_rag(stack, indexes, *, embedder, generator=None, candidate_limit=12,
                     max_context_chars=24_000, expanded=True, joint_ranking=True, query_embedder=None,
                     object_collection="object_summaries"):
    """Open read-only retrieval sources with caller-owned embedding and generation clients."""
    coding_mapping = load_mapping(indexes.mapping_dir)

    def open_object(directory, collection_name, *, task=False, mapping=coding_mapping):
        _published(directory, "catalog.sqlite3")
        client = stack.enter_context(closing(PersistentClient(path=str(directory / "chroma"))))
        collection = client.get_collection(collection_name, embedding_function=None)
        cls = TaskRAG if task else ObjectRAG
        app = cls(
            directory, collection, embedder, mapping_dir=indexes.mapping_dir,
            mapping_loader=lambda _: mapping, embed_model=indexes.embed_model,
            embedding_config=_embedding_config(collection, indexes), max_context_chars=max_context_chars,
        )
        stack.callback(app.close)
        return app

    coding = open_object(indexes.object_index, object_collection)
    provider = OllamaEmbeddingProvider(embedder, indexes.embed_model)
    ocr = stack.enter_context(open_ocr_rag(indexes.ocr_index, embed_model=indexes.embed_model, embedder=provider))
    enhanced = expanded or joint_ranking
    if enhanced:
        def adapter(app, name):
            if app.dimension != coding.dimension:
                raise ValueError(f"Incompatible {name} embedding dimension")
            source = ObjectCandidates(app, name, lexical=joint_ranking)
            stack.callback(source.close)
            return source

        object_rag = adapter(coding, "object")
        ocr_rag = OCRCandidates(ocr)
    else:
        cache_readonly_snapshots(coding)
        object_rag, ocr_rag = coding, ocr

    office_rag = task_rag = None
    if expanded:
        office = open_object(indexes.office_index, "object_summaries", mapping=_office_mapping(indexes.office_index))
        tasks = open_object(indexes.task_index, "task_embeddings", task=True)
        office_rag, task_rag = adapter(office, "office"), adapter(tasks, "task")

    async def embed(prompt):
        vectors = await provider([prompt])
        return vectors[0]

    return GenericRAG(
        object_rag=object_rag, ocr_rag=ocr_rag, office_rag=office_rag, task_rag=task_rag,
        generator=generator, query_embedder=(query_embedder or embed) if enhanced else None,
        candidate_limit=candidate_limit, enhanced=enhanced, joint_ranking=joint_ranking,
        max_context_chars=max_context_chars,
    )
