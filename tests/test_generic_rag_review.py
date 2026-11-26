import csv
import json
from collections import Counter

import pytest
from utils.rag.generic_rag_review import (
    CASE_FIELDS,
    GRADE_FIELDS,
    STRATA,
    freeze_review,
    held_out_questions,
    prepare_review,
    score_review,
)


def write_csv(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def make_run(root, name):
    run = root / name
    run.mkdir()
    (run / "settings.json").write_text(json.dumps({"experiment": name}))
    rows = []
    for stratum, bank in STRATA.items():
        for index in range(6):
            question = f"{stratum}-{max(index, 1)}"
            checkpoint = run / f"{question}.json"
            answer = f"{name} text [E1]"
            checkpoint.write_text(json.dumps({
                "question": question, "status": "answered", "answer": answer,
                "evidence": {"E1": {"source": bank, "citation": "Manual", "text": "Reference evidence"}},
            }))
            row = dict.fromkeys(CASE_FIELDS, "")
            row.update(
                id=f"case-{stratum}-{index}", bank=bank, question=question, reference="Reference",
                file=f"manual-{index // 2}", status="answered", answer=answer,
                checkpoint=str(checkpoint.relative_to(root)),
                corpus="office.remaining" if stratum == "office_object" else "",
                evidence_type="task" if stratum == "saved_task" else stratum,
            )
            rows.append(row)
    report = run / "full.csv"
    write_csv(report, [*CASE_FIELDS, "status", "answer", "checkpoint"], rows)
    return report


def grade_rows(assignments, *, audit=False):
    return [
        {
            "review_id": review_id, "option": option,
            "assessment": "correct" if system == "candidate" else "incorrect",
            "fully_supported": "true" if system == "candidate" else "false",
            "appropriate_abstention": "false",
        }
        for review_id, entry in assignments.items()
        if not audit or entry["audit"]
        for option, system in entry["options"].items()
    ]


def test_freeze_and_grade_blinded_pairs(tmp_path):
    baseline = make_run(tmp_path, "first")
    candidate = make_run(tmp_path, "second")
    manifest_path = tmp_path / "holdout.json"
    manifest = freeze_review(baseline, manifest_path, root=tmp_path, per_stratum=5)
    assert manifest == freeze_review(baseline, manifest_path, root=tmp_path, per_stratum=5)
    assert Counter(case["stratum"] for case in manifest["selected"]) == dict.fromkeys(STRATA, 5)
    assert len(held_out_questions(manifest)) == 25
    with baseline.open(newline="", encoding="utf-8") as stream:
        development = [row for row in csv.DictReader(stream) if row["question"] not in held_out_questions(manifest)]
    assert not development  # The extra five rows repeat holdout prompts.

    directory = tmp_path / "review"
    mapping = prepare_review(baseline, candidate, manifest_path, directory, root=tmp_path)
    packet = (directory / "primary.md").read_text()
    assert manifest["selected"][0]["id"] not in packet
    assert "### Answer A" in packet and "### Answer B" in packet and "**E1 (cited)**" in packet
    assert (directory / "secondary.md").read_text().count("## R") == 5

    primary, secondary = directory / "primary.csv", directory / "secondary.csv"
    assignments = mapping["assignments"]
    primary_grades = grade_rows(assignments)
    audit_grades = grade_rows(assignments, audit=True)
    write_csv(primary, GRADE_FIELDS, primary_grades)
    prepare_review(baseline, candidate, manifest_path, directory, root=tmp_path)
    assert "correct" in primary.read_text()

    original = audit_grades[0].copy()
    audit_grades[0].update(assessment="abstained", fully_supported="false")
    write_csv(secondary, GRADE_FIELDS, audit_grades)
    with pytest.raises(ValueError, match="Adjudicate 1 disagreement"):
        score_review(directory, primary, secondary)
    adjudication = directory / "adjudication.csv"
    write_csv(adjudication, GRADE_FIELDS, [original])
    result = score_review(directory, primary, secondary, adjudication=adjudication)
    assert result["reviewed_pairs"] == 25
    assert result["independently_reviewed_pairs"] == 5
    assert result["adjudicated_answers"] == 1
    assert result["improvement"] == pytest.approx(1)
    assert result["paired_95_percent_ci"] == pytest.approx([1, 1])
    assert result["promote"]

    for grade in [*primary_grades, *audit_grades]:
        if assignments[grade["review_id"]]["stratum"] == "ocr":
            winner = assignments[grade["review_id"]]["options"][grade["option"]] == "baseline"
            grade.update(assessment="correct" if winner else "incorrect",
                         fully_supported="true" if winner else "false")
        elif grade["review_id"] == original["review_id"] and grade["option"] == original["option"]:
            grade.update(original)
    write_csv(primary, GRADE_FIELDS, primary_grades)
    write_csv(secondary, GRADE_FIELDS, audit_grades)
    result = score_review(directory, primary, secondary)
    assert result["improvement"] == pytest.approx(0.6)
    assert result["improvement_by_bank"]["ocr"] == pytest.approx(-1)
    assert not result["promote"]


def test_frozen_review_rejects_changed_evidence(tmp_path):
    baseline = make_run(tmp_path, "first")
    candidate = make_run(tmp_path, "second")
    manifest = tmp_path / "holdout.json"
    freeze_review(baseline, manifest, root=tmp_path, per_stratum=1)
    checkpoint = next(baseline.parent.glob("ocr-*.json"))
    report = json.loads(checkpoint.read_text())
    report["evidence"]["E1"]["text"] = "Different evidence from the frozen run"
    checkpoint.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="changed after freeze"):
        prepare_review(baseline, candidate, manifest, tmp_path / "review", root=tmp_path)
