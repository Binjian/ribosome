"""Batch object-tree summarization for the operational notebook.

Importing this module does not import DOM modules or contact a model provider.
"""

import asyncio
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
import json
import math
import os
import tempfile
from pathlib import Path
from queue import SimpleQueue, Empty
from time import perf_counter
from unittest.mock import patch

from tqdm.auto import tqdm

from utils.summary.summary_asyncio import SummaryAsyncClient, SummaryCheckpoint, _document_id


_batch_active = False


async def _run_resume_work(function, *args, on_progress, interval):
    """Keep rendering while local resume work runs; await it on cancellation."""
    events = SimpleQueue()
    task = asyncio.create_task(asyncio.to_thread(function, *args, progress=lambda *event: events.put(event)))

    def drain():
        latest = None
        while True:
            try:
                latest = events.get_nowait()
            except Empty:
                break
        if latest is not None:
            on_progress(*latest)

    try:
        while True:
            done, _ = await asyncio.wait((task,), timeout=interval)
            drain()
            if done:
                return task.result()
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait((task,), timeout=interval)
                drain()
            except asyncio.CancelledError:
                continue
        if not task.cancelled():
            task.exception()
        raise



# Badges remain visible in both notebook widgets and terminal progress output.
_SERVER_STYLES = (
    ("🔵", "#2563eb"), ("🟠", "#ea580c"), ("🟢", "#16a34a"),
    ("🟣", "#9333ea"), ("🔴", "#dc2626"), ("🟡", "#ca8a04"),
)


def _server_progress(client, document=None):
    """Describe actual server activity; a document can use several servers."""
    labels, busiest, colour = [], 0, None
    for index, (host, metrics) in enumerate(zip(
            getattr(client, 'hosts', ()), getattr(client, 'server_metrics', ()))):
        badge, server_colour = _SERVER_STYLES[index % len(_SERVER_STYLES)]
        count = metrics.active if document is None else metrics.document_active.get(document, 0)
        if document is None or count:
            labels.append(f"{badge} S{index + 1} {host}: {count}")
        if count > busiest:
            busiest, colour = count, server_colour
    return " | ".join(labels), colour


def discover_markdown(input_dir):
    """Discover sorted Markdown paths recursively; reject missing/empty inputs."""
    input_dir = Path(input_dir).resolve()
    if not input_dir.is_dir():
        raise FileNotFoundError(f"Markdown input directory does not exist: {input_dir}")
    files = sorted(path for path in input_dir.rglob("*")
                   if path.is_file() and path.suffix.lower() == ".md")
    if not files:
        raise ValueError(f"No Markdown files found under: {input_dir}")
    return files


def _relocated_completion(file, checkpoint, sources):
    """Find a signed output for the same relative Markdown path before a move."""
    current_root = checkpoint.path.parent
    if not file.is_relative_to(current_root):
        return None
    relative = file.relative_to(current_root)
    output = file.with_name(f"{file.stem}_semantics.json")
    archive_relative = relative.with_name(output.name) if not output.exists() else None
    for source, previous_root in sources:
        previous_file = previous_root / relative
        saved_output = output if archive_relative is None else source.path.parent / archive_relative
        row = source.completed(file, previous_file=previous_file, output=saved_output)
        if row is not None:
            return row, saved_output, previous_root
    return None


def _relocate_tree_paths(tree, previous_root, current_root):
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for key in ("file_path", "source_file", "resolved_src"):
                value = node.get(key)
                if isinstance(value, str) and Path(value).is_relative_to(previous_root):
                    node[key] = str(current_root / Path(value).relative_to(previous_root))
            pending.extend(node.values())


async def check_model(client, model, host):
    """Verify the configured model is installed before starting a batch."""
    try:
        response = await client.list()
    except Exception as exc:
        raise RuntimeError(f"Cannot list Ollama models at {host}: {exc}") from exc
    available = {item.model for item in response.models}
    if model not in available:
        raise RuntimeError(f"Model {model!r} is unavailable at {host}; available: {sorted(available)}")
    return model


def _prepare_incremental_tree(file, tree, dom_summary, *, progress=None):
    """Reconcile current object children with saved records without rebuilding the DOM.

    Identity includes source content so a summary is never moved to a different
    item. Record and wrapper summaries both supply reusable text; annotations,
    original Pandoc subtrees, and existing ancestor summaries are retained.
    """
    if not isinstance(tree, dict) or not isinstance(tree.get("blocks"), list):
        raise ValueError(f"Invalid saved object tree: {file}")
    has_summary = dom_summary.object_utils._has_object_summary

    def key(record):
        return record["type"], str(record["id"]), record["content"]

    if progress:
        progress('resume: parsing source objects', 0, 0, 'objects')
    expected = {key(record): record for record in dom_summary.extract_markdown_objects(file)}
    roots = list(dom_summary._object_nodes(tree))
    if len(roots) != len(expected) or {key(node["object"]) for node in roots} != set(expected):
        raise ValueError(f"Saved object locations do not match current Markdown: {file}")
    work, missing, changed = [], 0, False
    if progress:
        progress('resume: checking saved objects', 0, len(roots), 'objects')
    for position, root in enumerate(roots, 1):
        records, wrappers = {}, {}

        def remember_record(record):
            identity = key(record)
            saved = records.setdefault(identity, dict(record))
            if not has_summary(saved) and has_summary(record):
                saved.update({k: record[k] for k in ("summary", "summary_skipped", "summary_ignored") if k in record})
            for child in record.get("children", []):
                remember_record(child)

        def remember_wrapper(node):
            record = node["object"]
            remember_record(record)
            identity = key(record)
            wrappers.setdefault(identity, node)
            if not has_summary(records[identity]) and isinstance(node.get("s"), str) and node["s"].strip():
                records[identity]["summary"] = node["s"]
            if not has_summary(records[identity]) and node.get("summary_skipped") is True and node.get("s") == "":
                records[identity].update(summary="", summary_skipped=True)
            for child in node.get("subnodes", []):
                remember_wrapper(child)

        remember_wrapper(root)
        used = set()
        root_missing = 0

        def merge(record):
            nonlocal root_missing
            identity = key(record)
            used.add(identity)
            merged = {**record, **records.get(identity, {})}
            if "children" in record:
                merged["children"] = [merge(child) for child in record["children"]]
            if not has_summary(merged):
                root_missing += 1
            return merged

        def wrap(record):
            node = dict(wrappers.get(key(record), {"t": "Div", "c": [["", [], []], []]}))
            node.update(object=record, s=record.get("summary", ""))
            node.pop("summary_skipped", None)
            if record.get("summary_skipped"):
                node["summary_skipped"] = True
            if "children" in record:
                node["subnodes"] = [wrap(child) for child in record["children"]]
            return node

        merged = merge(expected[key(root["object"])])
        if any(has_summary(record) for identity, record in records.items() if identity not in used):
            raise ValueError(f"Saved object descendants cannot be preserved for {file}: {root['object']['id']}")
        updated = wrap(merged)
        changed = changed or updated != root
        root.clear()
        root.update(updated)
        if root_missing:
            work.append(root)
            missing += root_missing
        if progress:
            progress('resume: checking saved objects', position, len(roots), 'objects')
    return work, missing, changed


def _sync_object_summaries(node):
    """Refresh mirrored s fields after missing object summaries have been filled."""
    node["s"] = node["object"]["summary"]
    node.pop("summary_skipped", None)
    if node["object"].get("summary_skipped"):
        node["summary_skipped"] = True
    for child in node.get("subnodes", []):
        _sync_object_summaries(child)


def _section_count(tree):
    """Count semantic sections, excluding retained source ASTs inside objects."""
    def count(node):
        if isinstance(node, list):
            return sum(count(child) for child in node)
        if not isinstance(node, dict) or 'object' in node:
            return 0
        return int(node.get('t') == 'Section') + sum(
            count(node.get(key, [])) for key in ('blocks', 'c', 'subnodes'))
    return count(tree)


def _complete_object(record, dom_summary):
    return (dom_summary.object_utils._has_object_summary(record)
            and all(_complete_object(child, dom_summary) for child in record.get('children', [])))


def _partial_path(file):
    return file.with_name(f"{file.stem}_summary-progress.json")


def _save_partial(file, checkpoint, tree):
    """Keep unpublished work separate from the completed semantics/checkpoint."""
    path = _partial_path(file)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(dict(config=checkpoint.config, signature=checkpoint.signature(file),
                           tree=tree), stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_partial(file, checkpoint, *, progress=None):
    path = _partial_path(file)
    if not path.exists():
        return None
    size = path.stat().st_size
    chunks, loaded = [], 0
    if progress:
        progress('resume: reading partial progress', 0, size, 'bytes')
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            chunks.append(chunk)
            loaded += len(chunk)
            if progress:
                progress('resume: reading partial progress', loaded, size, 'bytes')
    if progress:
        progress('resume: decoding partial JSON', 0, 0, 'objects')
    saved = json.loads(b''.join(chunks))
    if progress:
        progress('resume: verifying signatures/settings', 0, 0, 'objects')
    def compatible(config):
        config = dict(config)
        config.pop('host', None)
        config['settings'] = {k: v for k, v in config.get('settings', {}).items()
                              if k != 'object_schema_version'}
        return config
    if (compatible(saved['config']) == compatible(checkpoint.config)
            and saved['signature'] == checkpoint.signature(file)):
        return saved['tree']
    return None


async def summarize_object_documents(
    files, client, model, *, corpus="", concurrency=4, progress_interval=0.25,
    checkpoint_path=None, resume=True, checkpoint_host=None, lang="zh",
    leaf_min_len=100, min_len=None, progress_factory=tqdm, completed_callback=None,
    resume_from=(),
):
    """Summarize Markdown directly into atomic, recursively structured outputs.

    Results follow input order. A document is published only after its full tree
    succeeds. Failures are reported independently; cancellation awaits outstanding
    requests and saves completed-document checkpoints. Unpublished per-file progress
    retains completed objects, descendants, prose and sections on interruption.
    AST caches are not written.
    Reuse completed documents across additive summarizer features and schema
    versions. Completed outputs are checked for missing object descendants and
    summaries; fill only those gaps while retaining existing summaries, including
    parent/prose/document text. Publish upgrades atomically and checkpoint them;
    failures retain the previous completed output and checkpoint for retry.
    ``resume_from`` supplies (checkpoint path, previous corpus root) pairs for
    relocated corpora with the same relative Markdown paths. Keep the active
    checkpoint in the current corpus root.
    Set resume=False only when intentionally rebuilding every document.
    """
    from ribosome.core.dom.summary import object as dom_summary

    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")
    if isinstance(progress_interval, bool) or not isinstance(progress_interval, (int, float)) \
            or not math.isfinite(progress_interval) or progress_interval <= 0:
        raise ValueError("progress_interval must be finite and positive")
    global _batch_active
    if _batch_active:
        raise RuntimeError("An object summarization batch is already running; await it before starting another")
    files = [Path(file).resolve() for file in files]
    if not files:
        return []
    document_progress = ContextVar("object_document_progress", default=None)
    extract_tree = dom_summary.extract_markdown_object_tree
    summarize_object = dom_summary._summarize_markdown_object_async
    get_semaphore = dom_summary._get_summary_semaphore
    record_progress = dom_summary._record_summary_progress
    active = {}
    checkpoint = None
    image_token = None
    _batch_active = True
    try:
        snapshot = await dom_summary._prepare_ignored_images()
        image_token = dom_summary._ignored_images.set(snapshot)
        settings = {"summarizer": "object", "object_schema_version": 5, "lang": lang,
                    "leaf_min_len": leaf_min_len, "min_len": min_len,
                    "ignored_images_signature": snapshot.signature,
                    "generation": ({"think": client.think, "max_tokens": client.max_tokens}
                                   if isinstance(client, SummaryAsyncClient) else None)}

        def load_checkpoint(path):
            return SummaryCheckpoint(path, model, checkpoint_host, resume, ignore_host=True,
                                     ignore_settings=("object_schema_version",), settings=settings)

        if checkpoint_path is not None:
            checkpoint = load_checkpoint(Path(checkpoint_path).resolve())
        sources = []
        if checkpoint is not None and resume:
            source_checkpoints = {checkpoint.path: checkpoint}
            for path, previous_root in resume_from:
                path = Path(path).resolve()
                if path not in source_checkpoints:
                    source_checkpoints[path] = load_checkpoint(path)
                sources.append((source_checkpoints[path], Path(previous_root).resolve()))
        completions = []
        for file in files:
            row = checkpoint.completed(file) if checkpoint else None
            completion = (row, None, None) if row is not None else None
            if row is None and sources and str(file) not in checkpoint.entries:
                completion = _relocated_completion(file, checkpoint, sources)
            completions.append(completion)
        results = [None] * len(files)
        pending = iter(enumerate(files))
        durations = []
        resumed_count = 0
        request_offset = len(client.metrics.records) if isinstance(client, SummaryAsyncClient) else 0
        totals = {"objects": 0, "done_objects": 0,
                  "documents": 0, "status": "starting"}
        with progress_factory(total=len(files), desc="Documents", unit="doc", position=0,
                              bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}{postfix}]") as documents, \
             progress_factory(total=0, desc="Objects (active documents)", unit="object", position=1,
                              bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}{postfix}]") as objects, ExitStack() as file_displays:
            file_bars = [file_displays.enter_context(progress_factory(
                total=0, desc=f"File slot {slot + 1}", unit="object", position=slot + 2,
                bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} {postfix}", leave=False,
            )) for slot in range(min(concurrency, len(files)))]

            def render():
                documents.n = totals["documents"]
                status = dict(status=totals["status"], active=len(active), resumed=resumed_count,
                              sections=f"{sum(state['sections_done'] for state in active.values())}/"
                                       f"{sum(state['sections_total'] for state in active.values())}")
                if durations:
                    status.update(last_doc=f"{durations[-1]:.1f}s", mean_doc=f"{sum(durations) / len(durations):.1f}s")
                if isinstance(client, SummaryAsyncClient):
                    status.update(requests=len(client.metrics.records) - request_offset,
                                  in_flight=len(client.active_requests))
                    if callable(getattr(client, "server_status", None)):
                        status["servers"] = _server_progress(client)[0] or client.server_status()
                    if client.active_requests:
                        oldest = min(started for _, started in client.active_requests.values())
                        status["oldest_request"] = f"{perf_counter() - oldest:.1f}s"
                documents.set_postfix(**status, refresh=False)
                objects.total = totals["objects"]
                objects.n = totals["done_objects"]
                objects.set_postfix_str(" | ".join(
                    f"{state['name']}: objects {state['done']}/{state['total']}, "
                    f"{state['phase']}, sections {state['sections_done']}/{state['sections_total']}, queued={state['queued']}, running={state['running']} "
                    f"({perf_counter() - state['started']:.0f}s)" for state in active.values()),
                    refresh=False)
                for slot, bar in enumerate(file_bars):
                    state = next((state for state in active.values() if state['slot'] == slot), None)
                    resume_progress = state.get('resume_progress') if state else None
                    bar.total = resume_progress[1] if resume_progress else state['total'] if state else 0
                    bar.n = resume_progress[0] if resume_progress else state['done'] if state else 0
                    status_text = (
                        f"{state['name']}: objects {state['done']}/{state['total']}, "
                        f"{state['phase']}, sections {state['sections_done']}/{state['sections_total']}, queued={state['queued']}, running={state['running']} "
                        f"({perf_counter() - state['started']:.0f}s)"
                        if state else 'Idle')
                    if resume_progress:
                        done, total, unit = resume_progress
                        if unit == 'bytes':
                            status_text += f' | resume {done / 1048576:.1f}/{total / 1048576:.1f} MiB'
                        elif total:
                            status_text += f' | resume {done}/{total} {unit}'
                    server_text, server_colour = _server_progress(
                        client, state['name']) if state else ('', None)
                    bar.colour = server_colour
                    if server_text:
                        status_text += f" | {server_text}"
                    bar.set_postfix_str(status_text, refresh=False)
                    bar.refresh()
                objects.refresh()
                documents.refresh()
                if completed_callback is not None:
                    completed = {
                        file: dict(entry['row'], file=file)
                        for file, entry in (checkpoint.entries.items() if checkpoint else ())
                        if entry.get('row', {}).get('status') == 'completed'}
                    for row in results:
                        if row is not None and row['status'] == 'completed':
                            completed[row['file']] = row
                    completed_callback(list(completed.values()))

            async def renderer():
                while True:
                    await asyncio.sleep(progress_interval)
                    render()

            @asynccontextmanager
            async def semaphore_with_progress():
                # Observe the existing shared limit without changing scheduling.
                state = document_progress.get()
                if state is None:
                    async with get_semaphore():
                        yield
                    return
                if dom_summary._summary_stage.get() == 'final document summary':
                    state['phase'] = 'final document summary'
                state['queued'] += 1
                try:
                    await get_semaphore().acquire()
                finally:
                    state['queued'] -= 1
                state['running'] += 1
                try:
                    yield
                finally:
                    state['running'] -= 1
                    get_semaphore().release()

            def extract_with_progress(file):
                state = document_progress.get()
                tree = state.get('partial') if state is not None else None
                if tree is None:
                    tree = extract_tree(file)
                if state is not None:
                    state["total"] = sum(1 for _ in dom_summary._object_nodes(tree))
                    totals["objects"] += state["total"]
                    state['tree'] = tree
                    state['sections_total'] = _section_count(tree)
                    roots = list(dom_summary._object_nodes(tree))
                    state['reused_ids'] = {
                        str(node['object']['id']) for node in roots
                        if _complete_object(node['object'], dom_summary)}
                    state['known_ids'] = {str(node['object']['id']) for node in roots}
                    state['done_ids'] = set(state['reused_ids'])
                    state['done'] = len(state['done_ids'])
                    totals['done_objects'] += state['done']
                    state["phase"] = "summarizing tree"
                return tree

            def record_with_progress(node_type, path, file_path, table_count, section_count):
                state = document_progress.get()
                if node_type == 'Section' and state is not None:
                    section_count['count'] += 1
                    if path not in state['section_paths']:
                        state['section_paths'].add(path)
                        state['sections_done'] += 1
                else:
                    record_progress(node_type, path, file_path, table_count, section_count)

            async def summarize_with_progress(*args, **kwargs):
                state = document_progress.get()
                reused = False
                if state is not None:
                    obj = args[0] if args else kwargs['obj']
                    identity = str(obj['id'])
                    # Nested cell/list/image calls are discovered during traversal.
                    # Reserve their work before awaiting, so n never exceeds total.
                    if identity not in state['known_ids']:
                        state['known_ids'].add(identity)
                        state['total'] += 1
                        totals['objects'] += 1
                    if checkpoint is not None:
                        kwargs['reuse_existing'] = True
                        # Reconciled partial trees already include current descendants.
                        # Skip a complete subtree, including its checkpoint rewrite.
                        reused = _complete_object(obj, dom_summary)
                if reused:
                    result = obj
                    state['reused_checked'] = state.get('reused_checked', 0) + 1
                    state['phase'] = f"reusing saved objects: {state['reused_checked']} checked"
                else:
                    result = await summarize_object(*args, **kwargs)
                if state is not None:
                    if identity not in state['done_ids']:
                        state['done_ids'].add(identity)
                        state["done"] += 1
                        totals["done_objects"] += 1
                    if not reused and checkpoint is not None and state.get('tree') is not None:
                        _save_partial(Path(state['name']), checkpoint, state['tree'])
                    if not reused and state["done"] == state["total"]:
                        state["phase"] = "objects done; prose/parents pending"
                    # Reused summaries may complete without any provider awaits.
                    # Let the renderer and cancellation run during long traversals.
                    await asyncio.sleep(0)
                return result

            async def process_document(index, file, slot):
                nonlocal resumed_count
                started = perf_counter()
                output = file.with_name(f"{file.stem}_semantics.json")
                row = {"corpus": str(corpus), "file": str(file), "status": "failed",
                       "output": str(output), "error": "", "resumed": False,
                       "incremental": False, "filled_summaries": 0}
                state = {"slot": slot, "name": str(file), "total": 0, "done": 0, "started": started,
                         "phase": "parsing", "queued": 0, "running": 0,
                         "known_ids": set(), "done_ids": set(),
                         "sections_total": 0, "sections_done": 0, "section_paths": set()}
                active[index] = state
                token = document_progress.set(state)
                metrics_token = _document_id.set(str(file))

                def resume_progress(phase, done, total, unit):
                    state['phase'] = phase
                    state['resume_progress'] = (done, total, unit)
                    render()

                try:
                    completion = completions[index]
                    if (checkpoint is not None and resume and completion is None
                            and _partial_path(file).is_file()):
                        resume_progress('resume: locating partial progress', 0, 0, 'objects')
                        state['partial'] = await _run_resume_work(
                            _load_partial, file, checkpoint, on_progress=resume_progress,
                            interval=progress_interval)
                        if state['partial'] is not None:
                            await _run_resume_work(
                                _prepare_incremental_tree, file, state['partial'], dom_summary,
                                on_progress=resume_progress, interval=progress_interval)
                            row['resumed'] = True
                        state.pop('resume_progress', None)
                    if completion is not None:
                        state["phase"] = "checking saved summaries"
                        saved_row, saved_output, previous_root = completion
                        tree = json.loads((saved_output or output).read_text(encoding="utf-8"))
                        if previous_root is not None:
                            _relocate_tree_paths(tree, previous_root, checkpoint.path.parent)
                        work, missing, changed = _prepare_incremental_tree(file, tree, dom_summary)
                        state['sections_total'] = state['sections_done'] = _section_count(tree)
                        if not work and not changed and previous_root is None:
                            results[index] = dict(saved_row, corpus=str(corpus),
                                                  incremental=False, filled_summaries=0)
                            resumed_count += 1
                            totals["documents"] += 1
                            totals["status"] = "resumed"
                            return
                        row["incremental"] = True
                        row["resumed"] = previous_root is not None
                        state['known_ids'] = {str(node['object']['id']) for node in work}
                        state["total"] = len(state['known_ids'])
                        totals["objects"] += state["total"]
                        state["phase"] = "filling missing summaries"

                        async def fill_object(position, node):
                            await summarize_with_progress(
                                node["object"], client, model, lang,
                                require_summary=True, reuse_existing=True)
                            _sync_object_summaries(node)

                        await dom_summary._ordered_summary_map(fill_object, work)
                        state["phase"] = "missing summaries filled; publishing"
                    else:
                        tree = await dom_summary.summarize_markdown_object_tree_async(
                            file, client, model, lang=lang, show_progress=False,
                            leaf_min_len=leaf_min_len, min_len=min_len,
                            reuse_existing=state.get('partial') is not None)
                    if not tree.get("blocks"):
                        raise ValueError("Empty Markdown document: no blocks to summarize")
                    summary = tree.get("summary")
                    if not (isinstance(summary, str) and (summary.strip() or (tree.get("summary_skipped") is True and summary == ""))):
                        raise ValueError("Summarization returned no document summary")
                    dom_summary._write_semantics_tree(output, tree)
                    row["status"] = "completed"
                    if row["incremental"]:
                        row["filled_summaries"] = missing
                except asyncio.CancelledError:
                    progress_factory.write(f"Cancelled while processing: {file}")
                    raise
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    progress_factory.write(f"FAILED {file}: {row['error']}")
                finally:
                    if checkpoint is not None and state.get('tree') is not None and row['status'] != 'completed':
                        try:
                            _save_partial(file, checkpoint, state['tree'])
                        except Exception as exc:
                            progress_factory.write(f"Could not save partial progress for {file}: {exc}")
                    _document_id.reset(metrics_token)
                    document_progress.reset(token)
                    active.pop(index)
                    totals["objects"] -= state["total"]
                    totals["done_objects"] -= state["done"]
                row.update(elapsed_seconds=round(perf_counter() - started, 3),
                           object_count=state["total"], completed_objects=state["done"],
                           section_count=state["sections_total"], completed_sections=state["sections_done"])
                durations.append(row["elapsed_seconds"])
                if isinstance(client, SummaryAsyncClient):
                    row.update(client.metrics.snapshot(document=str(file)))
                # A failed upgrade must retain the reusable completed entry;
                # otherwise its next rerun would regenerate the whole document.
                if checkpoint and (completions[index] is None or row["status"] == "completed"):
                    checkpoint.record(file, row)
                if checkpoint is not None and row['status'] == 'completed':
                    _partial_path(file).unlink(missing_ok=True)
                results[index] = row
                totals["documents"] += 1
                totals["status"] = row["status"]
                if row["status"] == "completed":
                    progress_factory.write(f"COMPLETED {file} ({row['elapsed_seconds']:.1f}s)")

            async def worker(slot):
                for index, file in pending:
                    await process_document(index, file, slot)

            # Scope the instrumentation to this batch, just as the natural-text
            # runner does. Context variables keep concurrent documents separate.
            with patch.object(dom_summary, "extract_markdown_object_tree", extract_with_progress), \
                 patch.object(dom_summary, "_summarize_markdown_object_async", summarize_with_progress), \
                 patch.object(dom_summary, "_get_summary_semaphore", semaphore_with_progress), \
                 patch.object(dom_summary, "_record_summary_progress", record_with_progress):
                tasks = []
                display_task = asyncio.create_task(renderer())
                try:
                    render()
                    tasks = [asyncio.create_task(worker(slot)) for slot in range(min(concurrency, len(files)))]
                    await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    display_task.cancel()
                    await asyncio.gather(display_task, return_exceptions=True)
                    render()
    finally:
        if image_token is not None:
            dom_summary._ignored_images.reset(image_token)
        _batch_active = False
        if checkpoint:
            checkpoint.save()
    return results
