"""Offline checks for the operational object-embedding notebook."""
import ast
import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import chromadb
import pytest
from nbformat import read, validate

from ribosome.core.dom.embedding.object import IndexingResult, ObjectEmbeddingIndex
from test_object_embedding import Provider, ordered_prose_tree, record


NOTEBOOK = Path('nbs/05.application.embedding.object.ipynb')


def code_with(marker):
    return next(cell.source for cell in read(NOTEBOOK, as_version=4).cells
                if cell.cell_type == 'code' and marker in cell.source)


def async_cell(marker):
    return compile(code_with(marker), str(NOTEBOOK), 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def helpers():
    namespace = {}
    exec(compile(code_with('def discover_semantics'), str(NOTEBOOK), 'exec'), namespace)
    return namespace


def semantics(folder, name, summary='Document', *, suffix='_semantics.json'):
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f'{name}{suffix}'
    file.write_text(json.dumps({'summary': summary, 'objects': [record(1, 'figure', 'Object')]}))
    return file


def test_notebook_is_valid_offline_and_all_cells_compile():
    nb = read(NOTEBOOK, as_version=4)
    validate(nb)
    for cell in nb.cells:
        if cell.cell_type != 'code':
            continue
        compile(cell.source, str(NOTEBOOK), 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        # Saved outputs, including the index comparison, are valid notebook content.
        if 'def discover_semantics' not in cell.source:
            assert '# | notest' in cell.source


@pytest.mark.parametrize('mode', ['object', 'task', 'remaining', 'all'])
@pytest.mark.parametrize('server_mode,expected_hosts,host_directory', [
    ('16', ['http://172.27.74.16:11434'], '172.27.74.16-11434'),
    ('49', ['http://172.27.74.49:11434'], '172.27.74.49-11434'),
    ('both', ['http://172.27.74.16:11434', 'http://172.27.74.49:11434'],
     '172.27.74.16-11434--172.27.74.49-11434'),
])
def test_configuration_reads_env_with_overrides_without_opening_clients(
        tmp_path, monkeypatch, mode, server_mode, expected_hosts, host_directory):
    (tmp_path / 'pyproject.toml').write_text('')
    (tmp_path / '.env').write_text('OLLAMA_EMBED_HOSTS=http://172.27.74.49:11434,http://from-file:11434\nOLLAMA_EMBED_MODEL=file-model\nOLLAMA_API_KEY=fake-secret\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    from utils.embedding import embedding_ollama_pool
    monkeypatch.setattr(embedding_ollama_pool, 'AsyncClient',
                        lambda **kw: pytest.fail('Configuration opened a provider client'))
    monkeypatch.setattr(chromadb, 'PersistentClient', lambda **kw: pytest.fail('Configuration opened an index'))
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path), 'OLLAMA_EMBED_MODEL': 'override-model'}, clear=True):
        namespace = {}
        source = code_with('PROJ_ROOT = resolve_project_root()').replace('EMBEDDING_MODE = "all"', f'EMBEDDING_MODE = "{mode}"')
        source = source.replace('OLLAMA_SERVER_MODE = "both"', f'OLLAMA_SERVER_MODE = "{server_mode}"')
        exec(compile(source, str(NOTEBOOK), 'exec'), namespace)
        assert namespace['EMBED_MODEL'] == 'override-model'
        assert namespace['OLLAMA_SERVER_MODE'] == server_mode
        assert namespace['OLLAMA_HOSTS'] == expected_hosts
        assert namespace['EMBEDDING_CONCURRENCY'] == 4 * len(expected_hosts)
        assert namespace['headers'] == {'Authorization': 'Bearer fake-secret'}
        assert namespace['EMBEDDING_CONFIG'] == {'provider': 'ollama-pool', 'hosts': expected_hosts}
        siasun = tmp_path / 'assets/SIASUN'
        assert namespace['EMBEDDING_MODE'] == mode
        expected_modes = ('remaining', 'object', 'task') if mode == 'all' else (mode,)
        assert tuple(namespace['BATCH_CONFIGS']) == expected_modes
        for batch_mode, batch in namespace['BATCH_CONFIGS'].items():
            use_tasks = batch_mode == 'task'
            root = tmp_path / 'db' / ('task_embeddings' if use_tasks else 'object_embeddings')
            dirs = (siasun / 'code-docs.4.0/.md', siasun / 'code-docs.5.0/.md')
            if batch_mode == 'remaining':
                dirs = (siasun / 'office.remaining',)
                root /= 'office.remaining'
            assert batch == dict(input_dirs=dirs,
                                 input_pattern='*_tasks.json' if use_tasks else '*_semantics.json',
                                 collection_name='task_embeddings' if use_tasks else 'object_summaries',
                                 index_dir=root / f'override-model-{host_directory}')
            assert not batch['index_dir'].exists()


def test_discovery_includes_nested_files_in_root_order_and_deduplicates(tmp_path):
    discover = helpers()['discover_semantics']
    second = tmp_path / 'second'
    first = tmp_path / 'first'
    a = semantics(first, 'a')
    b = semantics(first / 'nested', 'b')
    c = semantics(second, 'c')
    (first / 'ignored_summary-progress.json').write_text('{}')
    corpora = discover([second, first, first / 'nested', second])
    assert corpora == [(second, [c]), (first, [a, b]), (first / 'nested', []), (second, [])]


def test_task_discovery_selects_only_task_outputs_and_deduplicates(tmp_path):
    discover = helpers()['discover_semantics']
    first = semantics(tmp_path, 'a', suffix='_tasks.json')
    second = semantics(tmp_path / 'nested', 'b', suffix='_tasks.json')
    semantics(tmp_path, 'a')
    (tmp_path / 'ignored_summary-progress.json').write_text('{}')
    assert discover([tmp_path, tmp_path / 'nested'], pattern='*_tasks.json') == [
        (tmp_path, [first, second]), (tmp_path / 'nested', []),
    ]


def test_task_discovery_does_not_fall_back_to_semantics(tmp_path):
    semantics(tmp_path, 'a')
    with pytest.raises(ValueError, match=r'No \*_tasks\.json'):
        helpers()['discover_semantics'](tmp_path, pattern='*_tasks.json')


@pytest.mark.parametrize('mode', ['missing', 'empty', 'no-folders'])
def test_discovery_rejects_invalid_inputs(tmp_path, mode):
    discover = helpers()['discover_semantics']
    if mode == 'empty':
        with pytest.raises(ValueError, match='No .*semantics'):
            discover([tmp_path])
    elif mode == 'no-folders':
        with pytest.raises(ValueError, match='at least one'):
            discover([])
    else:
        with pytest.raises(FileNotFoundError, match='does not exist'):
            discover([tmp_path / 'missing'])


def test_batch_indexes_all_valid_files_reports_failures_and_resumes(tmp_path):
    namespace = helpers()
    folder = tmp_path / 'corpus'
    first = semantics(folder, 'a')
    second = semantics(folder / 'nested', 'b')
    invalid = folder / 'broken_semantics.json'
    invalid.write_text('{bad')
    before = {file: file.read_bytes() for file in (first, second, invalid)}
    corpora = namespace['discover_semantics']([folder, folder / 'nested'])
    client = chromadb.EphemeralClient()
    collection = client.create_collection('application-offline', metadata={'hnsw:space': 'cosine'}, embedding_function=None)
    provider = Provider()
    try:
        with ObjectEmbeddingIndex(tmp_path / 'catalog.sqlite3', collection=collection, llm_client=provider) as index:
            rows = []
            asyncio.run(namespace['embed_corpora'](corpora, index, rows, progress=False, progress_interval=0.01))
            assert [row['status'] for row in rows] == ['indexed', 'failed', 'indexed']
            assert len(rows) == 3
            assert all(row['corpus'] == str(folder) for row in rows)
            assert all(row['elapsed_seconds'] >= 0 for row in rows)
            assert 'JSONDecodeError' in rows[1]['error']
            request_count = len(provider.calls)
            repeated = []
            asyncio.run(namespace['embed_corpora'](corpora, index, repeated, progress=False))
            assert [row['status'] for row in repeated] == ['unchanged', 'failed', 'unchanged']
            assert len(provider.calls) == request_count
            preview_code = code_with('def catalog_preview').split('\nfor mode, rows in results_by_mode.items():', 1)[0]
            exec(compile(preview_code, str(NOTEBOOK), 'exec'), namespace)
            preview = namespace['catalog_preview'](index, rows[0]['document_id'])
            assert [row['type'] for row in preview] == ['document', 'figure']
            assert preview[1]['parent_id'] == preview[0]['id']
        assert {file: file.read_bytes() for file in before} == before
    finally:
        client.delete_collection(collection.name)


def test_batch_indexes_legacy_ordered_lists_and_reuses_completed_vectors(tmp_path):
    namespace = helpers()
    source = tmp_path / 'legacy_semantics.json'
    source.write_text(json.dumps(ordered_prose_tree('21'), ensure_ascii=False))
    before = source.read_bytes()
    corpora = namespace['discover_semantics']([tmp_path])
    client = chromadb.EphemeralClient()
    collection = client.create_collection('application-legacy-ordered-list',
        metadata={'hnsw:space': 'cosine'}, embedding_function=None)
    provider = Provider()
    try:
        with ObjectEmbeddingIndex(tmp_path / 'catalog.sqlite3', collection=collection,
                                  llm_client=provider) as index:
            rows = []
            asyncio.run(namespace['embed_corpora'](corpora, index, rows, progress=False))
            assert [row['status'] for row in rows] == ['indexed']
            requested = [summary for _, summary in provider.calls]
            assert any('21. First raw' in summary and '22. Second raw' in summary for summary in requested)
            generation = rows[0]['generation_id']
            count = len(provider.calls)
            repeated = []
            asyncio.run(namespace['embed_corpora'](corpora, index, repeated, progress=False))
            assert [row['status'] for row in repeated] == ['unchanged']
            assert repeated[0]['generation_id'] == generation
            assert len(provider.calls) == count
            assert source.read_bytes() == before
    finally:
        client.delete_collection(collection.name)


def test_cancellation_awaits_active_file_and_retains_completed_reports(tmp_path):
    namespace = helpers()
    first, second = tmp_path / 'a_semantics.json', tmp_path / 'b_semantics.json'
    started = asyncio.Event()
    cancelled = []

    class SlowIndex:
        async def index_file(self, file):
            if file == first:
                return IndexingResult(str(file), 'indexed', document_id='a')
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.append(file)

    rows = []

    async def check():
        task = asyncio.create_task(namespace['embed_corpora']([(tmp_path, [first, second])], SlowIndex(), rows,
                                   progress=False, progress_interval=0.01))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(check())
    assert cancelled == [second]
    assert [row['semantics_file'] for row in rows] == [str(first)]


@pytest.mark.parametrize('failure', [False, True])
def test_preflight_checks_pool_and_closes_on_error(tmp_path, failure):
    namespace = helpers()
    semantics(tmp_path, 'a', suffix='_tasks.json')
    calls = []

    class Pool:
        def __init__(self, **kwargs):
            self.hosts = kwargs['hosts']
            calls.append(('setup', kwargs))

        async def check_models(self, model, *, require_all=False):
            calls.append(('check_models', (model, require_all)))
            if failure:
                raise RuntimeError('remote model missing')
            return model

        def server_snapshots(self):
            return [dict(host=host, health='healthy') for host in self.hosts]

        async def aclose(self):
            calls.append(('close', None))

    hosts = ['http://172.27.74.49:11434', 'http://172.27.74.16:11434']
    namespace.update(BATCH_CONFIGS={'task': dict(input_dirs=(tmp_path,), input_pattern='*_tasks.json')},
                     OllamaEmbeddingPool=Pool,
                     OLLAMA_HOSTS=hosts, SERVER_CONCURRENCY=1, headers={},
                     REQUEST_TIMEOUT=300, REQUEST_RETRIES=2, QUARANTINE_SECONDS=30,
                     HEALTH_TIMEOUT=60, EMBED_MODEL='qwen3-embedding:8b')
    code = async_cell('await ollama_client.check_models')
    if failure:
        with pytest.raises(RuntimeError, match='remote model missing'):
            asyncio.run(eval(code, namespace))
        assert calls[-1] == ('close', None)
        assert namespace['discovered_batches'] == {}
    else:
        asyncio.run(eval(code, namespace))
        assert calls[-1] == ('check_models', ('qwen3-embedding:8b', True))
    assert calls[0] == ('setup', {'hosts': hosts, 'concurrency_per_server': 1, 'headers': {}, 'request_timeout': 300,
                                'request_retries': 2, 'quarantine_seconds': 30, 'health_timeout': 60})
    assert not (tmp_path / 'db').exists()


def test_dotenv_hosts_do_not_change_default_all_configuration(tmp_path, monkeypatch):
    (tmp_path / 'pyproject.toml').write_text('')
    (tmp_path / '.env').write_text('OLLAMA_EMBED_HOSTS=http://172.27.74.49:11434,http://172.27.74.16:11434\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path)}, clear=True):
        app = {}
        exec(compile(code_with('PROJ_ROOT = resolve_project_root()'), str(NOTEBOOK), 'exec'), app)
        assert app['EMBED_MODEL'] == 'qwen3-embedding:8b'
        assert app['OLLAMA_SERVER_MODE'] == 'both'
        assert app['OLLAMA_HOSTS'] == ['http://172.27.74.16:11434', 'http://172.27.74.49:11434']
        assert app['EMBEDDING_CONCURRENCY'] == 8
        assert app['REQUEST_RETRIES'] == 2
        assert app['QUARANTINE_SECONDS'] == 30
        assert app['HEALTH_TIMEOUT'] == 60
        assert app['EMBEDDING_MODE'] == 'all'
        assert tuple(app['BATCH_CONFIGS']) == ('remaining', 'object', 'task')
        assert not (tmp_path / 'db').exists()
        assert app['FORCE_REBUILD'] is False


def test_all_modes_create_separate_collections_and_catalogs_and_resume(tmp_path):
    (tmp_path / 'pyproject.toml').write_text('')
    app = helpers()
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path)}, clear=True):
        exec(compile(code_with('PROJ_ROOT = resolve_project_root()'), str(NOTEBOOK), 'exec'), app)
    files_by_mode = {}
    expected_kinds = {'remaining': 'table', 'object': 'table', 'task': 'task'}
    for mode, batch in app['BATCH_CONFIGS'].items():
        files_by_mode[mode] = []
        for folder in batch['input_dirs']:
            suffix = batch['input_pattern'].removeprefix('*')
            file = semantics(folder / 'nested', 'manual', suffix=suffix)
            file.write_text(json.dumps({'summary': 'Document', 'objects': [
                record(1, expected_kinds[mode], 'Program'), record(2, 'figure', 'Figure'),
            ]}))
            files_by_mode[mode].append(file)
    original_sources = {file: file.read_bytes() for files in files_by_mode.values() for file in files}
    provider = Provider()
    provider.hosts = app['OLLAMA_HOSTS']
    provider.check_models = AsyncMock()
    provider.aclose = AsyncMock()
    provider.server_snapshots = lambda: [dict(host=host, health='healthy') for host in provider.hosts]
    app.update(OllamaEmbeddingPool=lambda **kwargs: provider,
               EmbeddingProgressDisplay=lambda *args, **kwargs: None)
    indexing = async_cell('index = ObjectEmbeddingIndex(')
    close = async_cell("close_embedding_indexes(globals().get('object_indexes', {}))\nfinally:")

    async def scenario():
        await eval(async_cell('await ollama_client.check_models'), app)
        try:
            assert not (tmp_path / 'db').exists()
            await eval(indexing, app)
            assert [row['mode'] for row in app['results']] == ['remaining', 'object', 'object', 'task', 'task']
            assert {row['status'] for row in app['results']} == {'indexed'}
            snapshots = {}
            for mode, index in app['object_indexes'].items():
                batch = app['BATCH_CONFIGS'][mode]
                rows = app['results_by_mode'][mode]
                assert [Path(row['semantics_file']) for row in rows] == files_by_mode[mode]
                assert index.catalog_path == batch['index_dir'] / 'catalog.sqlite3'
                assert index.collection.name == batch['collection_name']
                assert index.collection.count() == 3 * len(rows)
                for row in rows:
                    document = index.get_object(row['document_id'])
                    kinds = [index.get_object(identifier).type for identifier in document.children_ids]
                    assert kinds == [expected_kinds[mode], 'figure']
                snapshots[index.catalog_path] = index.catalog_path.read_bytes()
            assert len(snapshots) == 3
            assert len({index.collection.id for index in app['object_indexes'].values()}) == 3
            assert len(provider.calls) == 9

            await eval(indexing, app)
            assert len(app['results']) == 5
            assert {row['status'] for row in app['results']} == {'unchanged'}
            assert len(provider.calls) == 9
            assert {path: path.read_bytes() for path in snapshots} == snapshots
            previews = []
            app['display'] = previews.append
            exec(compile(code_with('def catalog_preview'), str(NOTEBOOK), 'exec'), app)
            assert len(previews) == 5
        finally:
            await eval(close, app)

    asyncio.run(scenario())
    provider.check_models.assert_awaited_once_with(app['EMBED_MODEL'], require_all=True)
    provider.aclose.assert_awaited_once()
    assert app['object_indexes'] == app['discovered_batches'] == {}
    assert {file: file.read_bytes() for file in original_sources} == original_sources


def test_notebook_preflight_and_indexing_send_summaries_to_both_servers(tmp_path, monkeypatch):
    from ollama import AsyncClient
    from utils.embedding.embedding_ollama_pool import HEALTH_CHECK_TEXT

    (tmp_path / 'pyproject.toml').write_text('')
    semantics(tmp_path / 'assets/SIASUN/office.remaining/.md', 'a')
    requests = []

    async def show(self, model):
        return {'capabilities': ['embedding']}

    async def embed(self, *, model, input):
        if input != HEALTH_CHECK_TEXT:
            requests.append((str(self._client.base_url).rstrip('/'), input))
        await asyncio.sleep(0)
        return {'embeddings': [[1.0, 2.0]], 'model': model}

    monkeypatch.setattr(AsyncClient, 'show', show)
    monkeypatch.setattr(AsyncClient, 'embed', embed)
    app = helpers()
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path)}, clear=True):
        source = code_with('PROJ_ROOT = resolve_project_root()').replace('EMBEDDING_MODE = "all"', 'EMBEDDING_MODE = "remaining"')
        exec(compile(source, str(NOTEBOOK), 'exec'), app)
    app['EmbeddingProgressDisplay'] = lambda *args, **kwargs: None
    preflight = async_cell('await ollama_client.check_models')
    indexing = async_cell('index = ObjectEmbeddingIndex(')

    async def scenario():
        await eval(preflight, app)
        try:
            await eval(indexing, app)
            assert [(row['mode'], row['status']) for row in app['results']] == [('remaining', 'indexed')]
            assert {host for host, _ in requests} == set(app['OLLAMA_HOSTS'])
            assert {text for _, text in requests} == {'Document', 'Object'}
            assert len(requests) == 2
            await eval(indexing, app)
            assert [row['status'] for row in app['results']] == ['unchanged']
            assert len(requests) == 2
        finally:
            await eval(async_cell("close_embedding_indexes(globals().get('object_indexes', {}))\nfinally:"), app)

    asyncio.run(scenario())


@pytest.mark.parametrize('stale', ['selector', 'client', 'identity', 'concurrency', 'batches'])
def test_indexing_rejects_stale_single_server_runtime_before_opening_database(tmp_path, monkeypatch, stale):
    (tmp_path / 'pyproject.toml').write_text('')
    app = {}
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path)}, clear=True):
        exec(compile(code_with('PROJ_ROOT = resolve_project_root()'), str(NOTEBOOK), 'exec'), app)
    provider = Provider()
    provider.hosts = list(app['OLLAMA_HOSTS'])
    app['ollama_client'] = provider
    if stale == 'selector':
        del app['OLLAMA_SERVER_MODE']
    elif stale == 'client':
        provider.hosts = ['http://172.27.74.49:11434']
    elif stale == 'identity':
        app['EMBEDDING_CONFIG'] = {'provider': 'ollama-pool', 'hosts': ['http://172.27.74.49:11434']}
    elif stale == 'concurrency':
        app['EMBEDDING_CONCURRENCY'] = 4
    else:
        app['discovered_batches'] = {'remaining': (app['BATCH_CONFIGS']['remaining'], [])}
    monkeypatch.setattr(chromadb, 'PersistentClient', lambda **kw: pytest.fail('Opened a stale index'))
    with pytest.raises(RuntimeError, match='Stale embedding'):
        asyncio.run(eval(async_cell('index = ObjectEmbeddingIndex('), app))
    assert not (tmp_path / 'db').exists()


@pytest.mark.parametrize('mode', ['object', 'task', 'remaining', 'all'])
def test_force_rebuild_uses_a_fresh_directory_only_for_selected_mode(tmp_path, mode):
    (tmp_path / 'pyproject.toml').write_text('')
    source = code_with('PROJ_ROOT = resolve_project_root()')
    source = source.replace('EMBEDDING_MODE = "all"', f'EMBEDDING_MODE = "{mode}"')
    source = source.replace('FORCE_REBUILD = False', 'FORCE_REBUILD = True')
    roots = {'remaining': 'object_embeddings/office.remaining',
             'object': 'object_embeddings', 'task': 'task_embeddings'}
    basename = 'qwen3-embedding-8b-172.27.74.16-11434--172.27.74.49-11434'
    old = {name: tmp_path / 'db' / directory / basename / 'catalog.sqlite3' for name, directory in roots.items()}
    for path in old.values():
        path.parent.mkdir(parents=True)
        path.write_bytes(b'previous index')
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path)}, clear=True):
        app = {}
        exec(compile(source, str(NOTEBOOK), 'exec'), app)
    expected = tuple(roots) if mode == 'all' else (mode,)
    assert tuple(app['BATCH_CONFIGS']) == expected
    for name, batch in app['BATCH_CONFIGS'].items():
        assert batch['index_dir'].parent == old[name].parent.parent
        assert batch['index_dir'].name.startswith(f'{basename}-')
        assert not batch['index_dir'].exists()
    assert all(path.read_bytes() == b'previous index' for path in old.values())


def test_host_environment_overrides_cannot_change_embedding_or_comparison_server(tmp_path):
    (tmp_path / 'pyproject.toml').write_text('')
    env = dict(PROJ_ROOT=str(tmp_path), OLLAMA_EMBED_HOSTS='http://old:11434',
               OLLAMA_HOST='http://old:11434', OLLAMA_RAG_HOST='http://other:11434')
    with patch.dict(os.environ, env, clear=True):
        app = {}
        exec(compile(code_with('PROJ_ROOT = resolve_project_root()'), str(NOTEBOOK), 'exec'), app)
        exec(compile(code_with('RAG_HOST ='), str(NOTEBOOK), 'exec'), app)
    assert app['OLLAMA_HOSTS'] == app['HOSTS'] == ['http://172.27.74.16:11434', 'http://172.27.74.49:11434']
    assert app['RAG_HOST'] == 'http://172.27.74.16:11434'


@pytest.mark.parametrize('option,value', [('RIBOSOME_EMBED_REQUEST_RETRIES', '-1'),
    ('RIBOSOME_EMBED_QUARANTINE_SECONDS', 'nan'), ('RIBOSOME_EMBED_HEALTH_TIMEOUT', '0')])
def test_invalid_retry_settings_do_not_create_an_index(tmp_path, option, value):
    (tmp_path / 'pyproject.toml').write_text('')
    with patch.dict(os.environ, {'PROJ_ROOT': str(tmp_path), option: value}, clear=True):
        with pytest.raises(ValueError):
            exec(compile(code_with('PROJ_ROOT = resolve_project_root()'), str(NOTEBOOK), 'exec'), {})
    assert not (tmp_path / 'db').exists()
