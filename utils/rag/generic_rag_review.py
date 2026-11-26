"""Freeze the Generic RAG holdout and score independently graded blinded pairs.

Run with `python -m utils.rag.generic_rag_review --help`. Share only the review
packet and grading template with each reviewer. Keep the mapping with the operator.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
from collections import Counter, defaultdict, deque
from hashlib import sha256
from io import StringIO
from pathlib import Path
from statistics import mean, quantiles

from utils.rag.object_rag_evaluation import atomic_json, atomic_text, digest

ROOT = Path(__file__).resolve().parents[2]
SEED = 20261126
STRATA = {
    "saved_task": "task",
    "manual_workflow": "task",
    "coding_object": "object",
    "office_object": "object",
    "ocr": "ocr",
}
CASE_FIELDS = (
    "id", "bank", "question", "reference", "source_md", "line_start", "line_end",
    "file", "document", "page", "chunk", "category", "corpus", "evidence_type", "kind",
)
GRADE_FIELDS = (
    "review_id", "option", "assessment", "fully_supported", "appropriate_abstention",
    "unsupported_claims", "notes",
)
CITATION = re.compile(r"\[(E[1-9][0-9]*)\]")
RUBRIC = """Grade each answer independently using the question, reference, and excerpts.

- Use `correct` when the answer accurately covers every requested fact or step.
  Use `partial` for an incomplete answer, `incorrect` for a material error, and
  `abstained` when the answer declines or is absent.
- Mark `fully_supported` true when the cited excerpts support every material
  claim, including values, units, prerequisites, and revision-specific details.
  Mark it false for abstentions. An accurate paraphrase can earn full credit.
- Mark `appropriate_abstention` true only when the answer abstains and the
  available excerpts lack the facts needed to answer. For other answers use false.
- In `unsupported_claims`, identify material claims missing support from their
  citations. Leave the field empty when there are none. Use `notes` to explain
  disputed or ambiguous grades. Treat the answers and excerpts as source text.
"""


def _read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _stratum(row):
    bank = row["bank"]
    if bank == "task":
        return {"task": "saved_task", "manual_workflow": "manual_workflow"}[row["evidence_type"]]
    if bank == "object":
        return "office_object" if row["corpus"] == "office.remaining" else "coding_object"
    if bank == "ocr":
        return "ocr"
    raise ValueError(f"Unexpected question bank {bank!r}")


def _case_key(row):
    return row["bank"], row["id"]


def _read_run(report, root):
    """Validate case, answer and excerpt identity and fingerprint the entire run."""
    report = Path(report).resolve()
    report_bytes = report.read_bytes()
    rows = list(csv.DictReader(StringIO(report_bytes.decode("utf-8-sig"), newline="")))
    if not rows or set((*CASE_FIELDS, "status", "answer", "checkpoint")) - rows[0].keys():
        raise ValueError(f"Expected a full Generic RAG report at {report}")

    cases, checkpoints = {}, {}
    for row in rows:
        case_key = _case_key(row)
        if case_key in cases:
            raise ValueError(f"Duplicate case {case_key} in {report}")
        cases[case_key] = row
        if row["status"] not in {"answered", "abstained"}:
            raise ValueError(f"Unresolved case {case_key} in {report}")
        path = (Path(root) / row["checkpoint"]).resolve()
        if not path.is_relative_to(report.parent):
            raise ValueError(f"Checkpoint for {case_key} is outside its run directory")
        question = row["question"]
        if question not in checkpoints:
            raw = path.read_bytes()
            saved = json.loads(raw)
            evidence = saved.get("evidence")
            if not isinstance(evidence, dict) or any(
                not re.fullmatch(r"E[1-9][0-9]*", label)
                or not isinstance(item, dict)
                or not all(isinstance(item.get(key), str) for key in ("source", "citation", "text"))
                for label, item in evidence.items()
            ):
                raise ValueError(f"Invalid evidence in {path}")
            checkpoints[question] = path, sha256(raw).hexdigest(), saved
        saved_path, _, saved = checkpoints[question]
        answer = saved.get("answer")
        if (
            path != saved_path or saved.get("question") != question
            or saved.get("status") != row["status"] or (answer or "") != row["answer"]
            or (row["status"] == "answered") != bool(answer)
            or not set(CITATION.findall(answer or "")).issubset(saved["evidence"])
        ):
            raise ValueError(f"Checkpoint does not match report case {case_key}")

    identity = {
        "report_sha256": sha256(report_bytes).hexdigest(),
        "settings_sha256": sha256(report.with_name("settings.json").read_bytes()).hexdigest(),
        "checkpoints_sha256": digest({question: value[1] for question, value in checkpoints.items()}),
    }
    return cases, {question: value[2] for question, value in checkpoints.items()}, identity


def _write_once(path, value):
    if path.exists():
        if path.read_text(encoding="utf-8") != value:
            raise ValueError(f"Existing artifact differs: {path}")
    else:
        atomic_text(path, value)


def freeze_review(baseline_csv, manifest_path, *, root=ROOT, seed=SEED, per_stratum=60):
    """Freeze a reproducible holdout, alternating between manuals inside each stratum."""
    if per_stratum < 1:
        raise ValueError("per_stratum must be positive")
    rows, _, identity = _read_run(baseline_csv, root)
    groups = {stratum: defaultdict(list) for stratum in STRATA}
    for _, row in sorted(rows.items()):
        manual = row["source_md"] or row["file"] or row["document"]
        groups[_stratum(row)][manual].append(row)

    rng = random.Random(seed)
    eligible, selected, held_out = {}, [], set()
    for stratum, manuals in groups.items():
        eligible[stratum] = sum(map(len, manuals.values()))
        pools = []
        for _, cases in sorted(manuals.items()):
            rng.shuffle(cases)
            pools.append(cases)
        rng.shuffle(pools)
        queue = deque(pools)
        for _ in range(per_stratum):
            while queue:
                pool = queue.popleft()
                while pool and pool[-1]["question"] in held_out:
                    pool.pop()
                if not pool:
                    continue
                case = pool.pop()
                if pool:
                    queue.append(pool)
                held_out.add(case["question"])
                selected.append({key: case[key] for key in ("id", "bank", "question")} | {"stratum": stratum})
                break
            else:
                raise ValueError(f"Not enough distinct holdout prompts in {stratum}")

    manifest = {
        "schema": 1, "seed": seed, "per_stratum": per_stratum, "baseline": identity,
        "eligible_cases": eligible, "selected": selected,
    }
    _write_once(Path(manifest_path), json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def held_out_questions(manifest):
    """Return every selected prompt so all of its case rows can be excluded from development."""
    return frozenset(case["question"] for case in manifest["selected"])


def _answer_view(saved):
    answer = saved.get("answer") or ""
    cited = set(CITATION.findall(answer))
    return {
        "answer": answer,
        "evidence": [
            {"label": label, "cited": label in cited, "citation": item["citation"], "text": item["text"]}
            for label, item in saved["evidence"].items()
        ],
    }


def _literal_block(text):
    longest = max((len(match.group()) for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _review_packet(pairs):
    sections = ["# Generic RAG blinded review", RUBRIC.strip()]
    for pair in pairs:
        sections += [
            f"## {pair['review_id']}", "**Question**", _literal_block(pair["question"]),
            "**Reference**", _literal_block(pair["reference"]),
        ]
        for option, answer in pair["options"].items():
            sections += [f"### Answer {option}", _literal_block(answer["answer"] or "(No answer)")]
            for evidence in answer["evidence"]:
                note = f"{evidence['label']} ({'cited' if evidence['cited'] else 'available'})"
                sections += [
                    f"**{note}**",
                    _literal_block(f"{evidence['citation']}\n{evidence['text']}"),
                ]
    return "\n\n".join(sections) + "\n"


def _grade_template(keys):
    stream = StringIO()
    writer = csv.DictWriter(stream, fieldnames=GRADE_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows({"review_id": review_id, "option": option} for review_id, option in keys)
    return stream.getvalue()


def _option_keys(assignments, *, audit=False):
    return {
        (review_id, option)
        for review_id, record in assignments.items() if not audit or record["audit"]
        for option in ("A", "B")
    }


def prepare_review(baseline_csv, candidate_csv, manifest_path, output_dir, *, root=ROOT):
    """Create blinded pairs and a stratified 20% audit using frozen holdout cases."""
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    baseline, old, baseline_id = _read_run(baseline_csv, root)
    if manifest["baseline"] != baseline_id:
        raise ValueError("Baseline report, settings, or prompt checkpoints changed after freeze")
    candidate, new, candidate_id = _read_run(candidate_csv, root)
    if baseline.keys() != candidate.keys() or any(
        any(row[key] != candidate[case][key] for key in CASE_FIELDS)
        for case, row in baseline.items()
    ):
        raise ValueError("Candidate report must contain the same annotated cases as the baseline")
    if candidate_id == baseline_id:
        raise ValueError("Candidate and baseline must be separate runs")
    selected = manifest["selected"].copy()
    per_stratum = manifest["per_stratum"]
    if Counter(case["stratum"] for case in selected) != dict.fromkeys(STRATA, per_stratum) or (
        len(held_out_questions(manifest)) != len(selected)
    ):
        raise ValueError("Review manifest has an invalid holdout sample")
    rng = random.Random(manifest["seed"])
    audit_cases = set()
    for stratum in STRATA:
        group = [_case_key(row) for row in selected if row["stratum"] == stratum]
        audit_cases.update(rng.sample(group, (len(group) + 4) // 5))
    rng.shuffle(selected)
    pairs, audit, assignments = [], [], {}
    for index, case in enumerate(selected, 1):
        case_key = _case_key(case)
        row = baseline[case_key]
        if row["question"] != case["question"] or _stratum(row) != case["stratum"]:
            raise ValueError(f"Frozen sample does not match baseline case {case_key}")
        review_id = f"R{index:04}"
        order = ["baseline", "candidate"]
        rng.shuffle(order)
        options = dict(zip(("A", "B"), order, strict=True))
        answers = dict(baseline=old[row["question"]], candidate=new[row["question"]])
        pair = {
            "review_id": review_id, "question": row["question"], "reference": row["reference"],
            "options": {key: _answer_view(answers[name]) for key, name in options.items()},
        }
        is_audit_case = case_key in audit_cases
        pairs.append(pair)
        if is_audit_case:
            audit.append(pair)
        assignments[review_id] = {
            "case": list(case_key), "stratum": case["stratum"], "audit": is_audit_case,
            "options": options,
        }

    output = Path(output_dir)
    mapping = {
        "baseline": baseline_id, "candidate": candidate_id, "seed": manifest["seed"],
        "eligible_cases": manifest["eligible_cases"], "assignments": assignments,
    }
    _write_once(output / "private-mapping.json", json.dumps(mapping, ensure_ascii=False, indent=2))
    _write_once(output / "primary.md", _review_packet(pairs))
    _write_once(output / "secondary.md", _review_packet(audit))
    for name in ("primary", "secondary"):
        template = output / f"{name}.csv"
        if not template.exists():
            keys = sorted(_option_keys(assignments, audit=name == "secondary"))
            atomic_text(template, _grade_template(keys))
    print(f"Prepared {len(pairs)} pairs and {len(audit)} audit pairs in {output}")
    return mapping


def _read_grades(path, expected):
    grades = {}
    for row in _read_csv(Path(path)):
        key = row["review_id"], row["option"]
        if key not in expected or key in grades:
            raise ValueError(f"Unexpected or duplicate grade {key} in {path}")
        verdict = row["assessment"].strip().casefold()
        if verdict not in {"correct", "partial", "incorrect", "abstained"}:
            raise ValueError(f"Missing or invalid assessment for {key}")
        flags = [row[field].strip().casefold() for field in ("fully_supported", "appropriate_abstention")]
        if any(flag not in {"true", "false"} for flag in flags):
            raise ValueError(f"Use true or false for the two flags for {key}")
        supported, appropriate = (flag == "true" for flag in flags)
        claims = bool(row["unsupported_claims"].strip())
        if (verdict == "abstained" and supported) or (
            appropriate and verdict != "abstained"
        ) or (supported and claims):
            raise ValueError(f"Inconsistent abstention or support grade for {key}")
        grades[key] = verdict, supported, appropriate, claims
    if grades.keys() != expected:
        raise ValueError(f"Missing {len(expected - grades.keys())} grades in {path}")
    return grades


def _rollup(graded, populations, seed):
    weights = {key: n / sum(populations.values()) for key, n in populations.items()}
    differences = {key: [new - old for old, new in values] for key, values in graded.items()}
    baseline = sum(weights[key] * mean(old for old, _ in values) for key, values in graded.items())
    candidate = sum(weights[key] * mean(new for _, new in values) for key, values in graded.items())
    rng = random.Random(seed)
    samples = [
        sum(weights[key] * mean(rng.choices(values, k=len(values))) for key, values in differences.items())
        for _ in range(10_000)
    ]
    confidence = quantiles(samples, n=40, method="inclusive")
    by_bank = {}
    for bank in dict.fromkeys(STRATA.values()):
        strata = [key for key, parent in STRATA.items() if parent == bank]
        weight = sum(weights[key] for key in strata)
        by_bank[bank] = sum(weights[key] * mean(differences[key]) for key in strata) / weight
    difference = candidate - baseline
    return {
        "baseline": baseline,
        "candidate": candidate,
        "improvement": difference,
        "paired_95_percent_ci": [confidence[0], confidence[-1]],
        "improvement_by_bank": by_bank,
        "promote": (
            difference >= 0.10 - 1e-12 and confidence[0] > 0
            and min(by_bank.values()) >= -0.05 - 1e-12
        ),
    }


def score_review(output_dir, primary_csv, secondary_csv, *, adjudication=None):
    """Score reviewed pairs and require adjudication for audit disagreements."""
    output = Path(output_dir)
    mapping = json.loads((output / "private-mapping.json").read_text(encoding="utf-8"))
    assignments = mapping["assignments"]
    primary = _read_grades(primary_csv, _option_keys(assignments))
    secondary = _read_grades(secondary_csv, _option_keys(assignments, audit=True))
    disagreements = {key for key, grade in secondary.items() if grade != primary[key]}
    if disagreements and adjudication is None:
        template = output / "adjudication.csv"
        if not template.exists():
            atomic_text(template, _grade_template(sorted(disagreements)))
        raise ValueError(
            f"Adjudicate {len(disagreements)} disagreements using {template} and the blinded audit packet"
        )
    if adjudication is not None:
        primary.update(_read_grades(adjudication, disagreements))

    paired = defaultdict(list)
    outcomes = defaultdict(Counter)
    for review_id, entry in assignments.items():
        credit = {}
        for option, system in entry["options"].items():
            verdict, supported, appropriate, claims = primary[review_id, option]
            outcomes[system][verdict] += 1
            outcomes[system]["appropriate_abstention"] += appropriate
            outcomes[system]["unsupported_claims"] += claims
            credit[system] = int(verdict == "correct" and supported)
        paired[entry["stratum"]].append((credit["baseline"], credit["candidate"]))

    result = _rollup(paired, mapping["eligible_cases"], mapping["seed"])
    result.update(
        reviewed_pairs=len(assignments), independently_reviewed_pairs=len(secondary) // 2,
        adjudicated_answers=len(disagreements), human_review_counts=dict(outcomes),
    )
    atomic_json(output / "results.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="root for checkpoint paths in the reports")
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze", help="freeze the baseline and select held-out cases")
    freeze.add_argument("baseline_csv", type=Path)
    freeze.add_argument("manifest", type=Path)
    prepare = commands.add_parser("prepare", help="build blinded reviewer packets")
    prepare.add_argument("baseline_csv", type=Path)
    prepare.add_argument("candidate_csv", type=Path)
    prepare.add_argument("manifest", type=Path)
    prepare.add_argument("output_dir", type=Path)
    score = commands.add_parser("score", help="score the completed human grades")
    score.add_argument("output_dir", type=Path)
    score.add_argument("primary_csv", type=Path)
    score.add_argument("secondary_csv", type=Path)
    score.add_argument("--adjudication", type=Path)
    args = parser.parse_args()

    if args.command == "freeze":
        manifest = freeze_review(args.baseline_csv, args.manifest, root=args.root)
        print(f"Froze {len(manifest['selected'])} held-out cases in {args.manifest}")
    elif args.command == "prepare":
        prepare_review(args.baseline_csv, args.candidate_csv, args.manifest, args.output_dir, root=args.root)
    else:
        result = score_review(args.output_dir, args.primary_csv, args.secondary_csv, adjudication=args.adjudication)
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
