"""Sample fifty task and workflow questions per SIASUN coding manual."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from hashlib import sha256
from io import StringIO
from itertools import zip_longest
from pathlib import Path
import random
import re

from .generate_object_questions import manual_banks, manual_candidates, normalized_question
from .generate_program_rag_samples import candidate_questions
from .generate_regular_object_samples import CATEGORY_BY_MANUAL
from .object_rag_evaluation import atomic_text, digest
from .rag_evaluation_samples import plain
from .task_load_analysis_questions import load_analysis_candidates
from .task_manual_question_candidates import manual_workflow_candidates
from .task_program_question_candidates import additional_task_questions
from .task_rag_questions import file_sha256, load_task_bank


CORPORA = {'code-docs.4.0': '4.0', 'code-docs.5.0': '5.0'}
PER_FILE = 50
BANK_FOLDER = Path('db/task_rag_tests/question_with_tasks')
OUTPUT = BANK_FOLDER / 'sampled_questions.csv'
TASK_METADATA = (
    'task_id', 'task_object_id', 'task_content_digest', 'tasks_json',
    'task_source_sha256', 'source_bank_case_id',
)
FIELDS = (
    'id', 'category', 'question', 'corpus', 'profile', 'source_md', 'line_start',
    'line_end', 'reference', 'evidence_type', *TASK_METADATA, 'kind', 'heading', 'source_sha256',
)
WORKFLOW_KINDS = {'procedure', 'prerequisite', 'instruction', 'workflow', 'program', 'configuration'}


def load_sampled_task_cases(path, root):
    """Check saved source references and adapt the sampled CSV for Task RAG."""
    root = Path(root)
    sources, task_hashes, cases = {}, {}, []
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        if sorted(reader.fieldnames or ()) != sorted(FIELDS):
            raise ValueError(f'Invalid sampled task question CSV columns: {path}')
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f'Invalid sampled task question CSV row: {reader.line_num}')
            source = row['source_md']
            if source not in sources:
                raw = (root / source).read_bytes()
                sources[source] = sha256(raw).hexdigest(), raw.decode('utf-8-sig').splitlines()
            checksum, lines = sources[source]
            if checksum != row['source_sha256']:
                raise ValueError(f'Markdown source changed: {source}')
            start, end = int(row['line_start']), int(row['line_end'])
            excerpt = '\n'.join(lines[start - 1:end])
            source_text = plain(excerpt)
            facts = row['reference'].splitlines()
            evidence_type = row['evidence_type']
            if (not 1 <= start <= end <= len(lines) or not facts
                    or any(not fact or fact not in source_text for fact in facts)):
                raise ValueError(f'Invalid evidence for {row["id"]}')
            if evidence_type == 'task':
                task_source = row['tasks_json']
                if not all(row[key] for key in TASK_METADATA):
                    raise ValueError(f'Missing task metadata for {row["id"]}')
                if task_source not in task_hashes:
                    task_hashes[task_source] = file_sha256(root / task_source)
                if task_hashes[task_source] != row['task_source_sha256']:
                    raise ValueError(f'Task source changed: {task_source}')
            elif evidence_type != 'manual_workflow' or any(row[key] for key in TASK_METADATA):
                raise ValueError(f'Invalid evidence type or task metadata for {row["id"]}')
            case = {key: row[key] for key in ('id', 'category', 'question', 'profile', 'source_md',
                    'kind', 'evidence_type', 'task_id', 'task_object_id', 'task_content_digest')}
            cases.append(dict(case, heading_path=row['heading'].split(' / ') if row['heading'] else [],
                              representation=evidence_type, anchors=[], expected_facts=facts,
                              references=[dict(source=source, sha256=checksum, line_start=start,
                                               line_end=end, excerpt=excerpt)]))
    if not cases or len({case['id'] for case in cases}) != len(cases):
        raise ValueError(f'Empty or duplicate sampled task cases: {path}')
    return cases


def corpus_path(value):
    parts = Path(value).parts
    start = next(index for index, part in enumerate(parts) if part in CORPORA)
    return Path(*parts[start:])


def task_cases_by_source(root):
    bank = load_task_bank(root / BANK_FOLDER / 'questions.csv', root)
    by_source = defaultdict(list)
    for case in bank['cases']:
        by_source[corpus_path(case['source_md'])].append(case)
    return by_source


def task_candidates(cases, path, root, lines):
    for case in cases:
        source_ref, = case['references']
        start, end = source_ref['line_start'], source_ref['line_end']
        excerpt = plain('\n'.join(lines[start - 1:end]))
        if not 1 <= start <= end <= len(lines) or plain(source_ref['excerpt']) != excerpt:
            raise ValueError(f'Task source lines changed for {case["id"]}: {path}')
        task_metadata = {key: case[key] for key in ('task_id', 'task_object_id', 'task_content_digest')}
        task_source = root / 'assets/SIASUN' / corpus_path(case['tasks_json'])
        for variant in (dict(case, intent='authored_task'), *candidate_questions(case),
                        *additional_task_questions(case)):
            facts = tuple(dict.fromkeys(plain(fact) for fact in variant['expected_facts']))
            if not facts or any(not fact or fact not in excerpt for fact in facts):
                raise ValueError(f'Task answer differs from its Markdown evidence: {case["id"]}')
            yield dict(task_metadata, question=variant['question'], reference='\n'.join(facts),
                       kind=variant['intent'], heading=' / '.join(case['heading_path']),
                       line_start=start, line_end=end, evidence_type='task',
                       tasks_json=task_source.relative_to(root).as_posix(),
                       task_source_sha256=source_ref['sha256'], source_bank_case_id=case['id'])


def rank_candidates(candidates, source, *, from_tasks=False):
    """Distribute sampled questions across saved tasks or manual sections."""
    rng = random.Random(int(digest([41, source, from_tasks])[:16], 16))
    groups, references = defaultdict(list), defaultdict(set)
    for case in candidates:
        prompt = case['question']
        key = normalized_question(prompt)
        facts = case['reference'].splitlines()
        if (not prompt.endswith(('？', '?')) or '\n' in prompt or '\r' in prompt or not facts
                or any(len(fact) >= 3 and normalized_question(fact) in key for fact in facts)):
            continue
        references[key].add(normalized_question(case['reference']))
        group = case['task_id'] if from_tasks else case.get('heading', '').partition(' / ')[0]
        groups[group].append((key, case))
    keys = sorted(groups, key=str)
    rng.shuffle(keys)
    for key in keys:
        group = groups[key]
        rng.shuffle(group)
        if from_tasks:
            group.sort(key=lambda item: item[1]['kind'] != 'authored_task')
    used = set()
    for batch in zip_longest(*(groups[key] for key in keys)):
        for item in batch:
            if item is None:
                continue
            key, case = item
            if key not in used and len(references[key]) == 1:
                used.add(key)
                yield case


def sample_file(ranked_tasks, manual_cases, source):
    questions = set()
    ranked_manual = rank_candidates(manual_cases, source)
    # Prefer explicit workflows and procedures when saved task questions are scarce.
    manual = sorted(ranked_manual, key=lambda case: case['kind'] not in WORKFLOW_KINDS)
    selected = []
    for row in (*ranked_tasks, *manual):
        key = normalized_question(row['question'])
        if key not in questions:
            selected.append(row)
            questions.add(key)
        if len(selected) == PER_FILE:
            return selected
    raise ValueError(f'{source}: only {len(selected)} distinct grounded questions')


def generate(root):
    by_source = task_cases_by_source(root)
    by_hash = manual_banks(root)
    for corpus, profile in CORPORA.items():
        folder = root / 'assets/SIASUN' / corpus
        paths = sorted(path for path in folder.rglob('*.md') if path.is_file())
        if not paths:
            raise FileNotFoundError(f'No Markdown files under {folder}')
        for path in paths:
            relative = path.relative_to(root).as_posix()
            raw = path.read_bytes()
            checksum = sha256(raw).hexdigest()
            lines = raw.decode('utf-8-sig').splitlines()
            manual_id = re.search(r'SX\d+', path.name)[0]
            category, _ = CATEGORY_BY_MANUAL[manual_id]
            candidates = task_candidates(by_source[corpus_path(relative)], path, root, lines)
            task_rows = list(rank_candidates(candidates, relative, from_tasks=True))
            manual_rows = []
            if len(task_rows) < PER_FILE:
                if category == 'load_analysis':
                    manual_rows = load_analysis_candidates(lines)
                else:
                    manual_rows = [*manual_workflow_candidates(path, category),
                                   *manual_candidates(by_hash[checksum], lines)]
            for row in sample_file(task_rows, manual_rows, relative):
                start, end = row['line_start'], row['line_end']
                excerpt = plain('\n'.join(lines[start - 1:end]))
                if not 1 <= start <= end <= len(lines) or any(
                        plain(fact) not in excerpt for fact in row['reference'].splitlines()):
                    raise ValueError(f'{relative}:{start}-{end}: answer differs from source')
                yield dict(row, id='task_sample_' + digest([relative, row['question']])[:24],
                           corpus=corpus, profile=profile, category=category,
                           source_md=relative, source_sha256=checksum,
                           evidence_type=row.get('evidence_type', 'manual_workflow'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--output', type=Path, help=f'CSV path (default: {OUTPUT} under --root)')
    args = parser.parse_args()
    output = args.output or args.root / OUTPUT
    stream = StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator='\n')
    writer.writeheader()
    totals = Counter()
    for row in generate(args.root):
        writer.writerow(row)
        totals[row['corpus'], row['evidence_type']] += 1
    atomic_text(output, stream.getvalue())
    print(f'{output}: {sum(totals.values())} questions ({dict(totals)})')


if __name__ == '__main__':
    main()
