"""Sample twenty source-grounded Object RAG questions per SIASUN Markdown file."""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import hashlib
from io import StringIO
from itertools import zip_longest
import json
from pathlib import Path
import random
import re
import unicodedata

from .object_rag_evaluation import atomic_text, digest
from .office_object_question_candidates import office_candidates, office_text
from .rag_evaluation_samples import plain


CORPORA = {'code-docs.4.0': '4.0', 'code-docs.5.0': '5.0', 'office.remaining': ''}
PER_FILE = 20
SEED = 41
OUTPUT = Path('db/object_rag_tests/sampled_questions.csv')
FIELDS = (
    'id', 'category', 'question', 'corpus', 'profile', 'source_md',
    'line_start', 'line_end', 'reference', 'kind', 'heading', 'source_sha256',
)


def manual_banks(root):
    """Index previously authored coding cases by their exact source contents."""
    regular = json.loads((root / 'evaluation_samples/regular_object_rag_3000.json').read_text(encoding='utf-8'))
    notebook = root / 'nbs/06.test.rag.object.question_with_category.ipynb'
    supplemental = []
    for cell in json.loads(notebook.read_text(encoding='utf-8'))['cells']:
        source = ''.join(cell['source'])
        if re.search(r'^\w+_SAMPLE_CASES = \[', source, re.M):
            assignment = ast.parse(source).body[0]
            supplemental.extend(ast.literal_eval(assignment.value))
    by_hash = defaultdict(list)
    # The short load-analysis manual already has twenty distinct curated questions.
    regular_cases = [case for case in regular['cases'] if case['category'] != 'load_analysis']
    for case in [*regular_cases, *supplemental]:
        by_hash[case['references'][0]['sha256']].append(case)
    return by_hash


def manual_candidates(cases, lines):
    for case in cases:
        ref, = case['references']
        start, end = ref['line_start'], ref['line_end']
        excerpt = '\n'.join(lines[start - 1:end])
        if excerpt.strip() != ref['excerpt'].strip():
            continue
        evidence = plain(excerpt)
        facts = list(dict.fromkeys(plain(value) for value in case['expected_facts']))
        if not facts or any(not value or value not in evidence for value in facts):
            continue
        # The sampled notebook sometimes appends a generic instruction after the question.
        question = re.match(r'^.+?[？?]', case['question'])
        if not question:
            continue
        prompt = normalized_question(question[0])
        if any(len(value) >= 3 and normalized_question(value) in prompt for value in facts):
            continue
        yield dict(category=case['category'], question=question[0], kind=case['kind'],
                   line_start=start, line_end=end, reference='\n'.join(facts),
                   heading=' / '.join(case['heading_path']))


def normalized_question(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()


def select_candidates(candidates, source):
    """Sample by topic and question type, preferring distinct evidence spans."""
    rng = random.Random(int(digest([SEED, source])[:16], 16))
    groups = defaultdict(list)
    for candidate in candidates:
        topic = candidate.get('heading', '').partition(' / ')[0]
        groups[topic, candidate['kind']].append(candidate)
    keys = sorted(groups)
    rng.shuffle(keys)
    for key in keys:
        rng.shuffle(groups[key])
    ranked = [candidate for batch in zip_longest(*(groups[key] for key in keys))
              for candidate in batch if candidate is not None]

    questions, spans = set(), set()
    distinct, same_span = [], []
    for candidate in ranked:
        question = normalized_question(candidate['question'])
        if question in questions:
            continue
        questions.add(question)
        span = candidate['line_start'], candidate['line_end']
        (same_span if span in spans else distinct).append(candidate)
        spans.add(span)
    if len(questions) < PER_FILE:
        raise ValueError(f'{source}: found only {len(questions)} distinct questions')
    return sorted(distinct + same_span, key=lambda candidate: candidate['kind'] == 'value')[:PER_FILE]


def generate(root):
    by_hash = manual_banks(root)
    for corpus, profile in CORPORA.items():
        folder = root / 'assets/SIASUN' / corpus
        paths = sorted(path for path in folder.rglob('*.md') if path.is_file())
        if not paths:
            raise FileNotFoundError(f'No Markdown files under {folder}')
        for path in paths:
            relative = path.relative_to(root).as_posix()
            raw = path.read_bytes()
            checksum = hashlib.sha256(raw).hexdigest()
            lines = raw.decode('utf-8-sig').splitlines()
            if profile:
                candidates = manual_candidates(by_hash[checksum], lines)
                normalize_evidence = plain
            else:
                subfolder = path.relative_to(folder).parts[:-1]
                category = next((part for part in subfolder if part != '.md'), corpus)
                candidates = (dict(candidate, category=category) for candidate in office_candidates(path))
                normalize_evidence = office_text
            for candidate in select_candidates(candidates, relative):
                start, end = candidate['line_start'], candidate['line_end']
                evidence = normalize_evidence('\n'.join(lines[start - 1:end]))
                expected = candidate['reference'].splitlines()
                if (not 1 <= start <= end <= len(lines) or not expected
                        or any(not normalize_evidence(fact) or normalize_evidence(fact) not in evidence
                               for fact in expected)):
                    raise ValueError(f'{relative}:{start}-{end}: reference differs from the source')
                question = candidate['question'].strip()
                if '\n' in question or not question.endswith(('?', '？')):
                    raise ValueError(f'{relative}:{start}: expected a single-line question')
                yield dict(candidate, question=question,
                           id='object_sample_' + digest([relative, question])[:24],
                           corpus=corpus, profile=profile, source_md=relative, source_sha256=checksum)


def main():
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=root)
    parser.add_argument('--output', type=Path, help=f'CSV path (default: {OUTPUT} under --root)')
    args = parser.parse_args()
    output = args.output or args.root / OUTPUT
    stream = StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator='\n')
    writer.writeheader()
    totals = Counter()
    for row in generate(args.root):
        writer.writerow(row)
        totals[row['corpus']] += 1
    atomic_text(output, stream.getvalue())
    print(f'{output}: {sum(totals.values())} questions ({dict(totals)})')


if __name__ == '__main__':
    main()
