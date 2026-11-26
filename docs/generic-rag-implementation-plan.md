# Improve grounded answer quality in Generic RAG

Keep the current Ollama models and published indexes. Search the Office and task indexes through the generic API, then rank passages from all sources against the question before spending the 24,000-character context budget. Measure success by whether more questions receive a complete, correct answer supported by its citations.

## 1. Freeze the baseline and define success

The full run found the expected source in **3,598 of 4,960 cases (72.5%)**, but the expected location reached the reader in only **1,927 (38.9%)**. All 23 Office manuals already have a published index, yet none of the 460 Office questions received its expected source. In 496 cases, an excerpt from the expected source contained the literal reference, but the response missed the supported literal check. A correct paraphrase can produce that outcome. [Full batch report](../db/generic_rag_evaluation/af023f569467bb38/full.csv)

- Improve the proportion of questions receiving a fully correct, citation-supported answer by at least **10 percentage points** over the baseline on blinded human review. Require the lower bound of a paired 95% confidence interval to exceed zero.
- Before tuning, reserve **300 review cases**, 60 each from saved tasks, manual workflows, coding objects, Office objects, and OCR. Use a fixed seed, spread selections across manuals, and keep every copy of a held-out prompt out of development. Weight the overall result by the five strata’s shares of the full batch.
- Freeze the current report, prompt checkpoints, model settings, and scoring rules. Give each experiment a separate identity covering the enabled indexes and active generations, retrieval settings, context policy, and reader prompt. Reuse compatible query embeddings. Reuse generated answers only when the generation request and supplied evidence match.

## 2. Expand retrieval and rank the evidence jointly

Implement the change in the generic RAG source notebook. Preserve `query(prompt)` and `answer(prompt)`. Add optional Office and task retrievers, and use the same configuration in the interactive example and batch application. [Generic RAG implementation](../nbs/01.rag.generic.ipynb)

| Source | Implementation |
|---|---|
| Office objects | Open the published Office collection and derive its document mapping from the active catalog. Search all 23 manuals. The specialized application retrieved the expected Office source for 428/460 cases using a supplied category. Use that as a diagnostic comparison while keeping generic retrieval question-only. |
| Task programs | Reuse task-record retrieval and full-program rendering. Search it alongside the coding manuals. The specialized retriever found the exact task for 771/850 saved-task cases, while the other 950 task-bank questions refer to manual passages. |
| Coding objects and OCR | Retain exact instruction matches and OCR hybrid search. Add lexical retrieval over active manual titles, headings, identifiers, and passage text. Preserve revision, row, page, and region provenance through ranking. |

Start with **12 candidates per enabled source**. Collect them before per-backend context trimming. Fuse dense and lexical ranks using reciprocal rank fusion, then rerank using explicit matches on manual titles, revisions, command identifiers, and requested fields. Use only the question and catalogs. Share a query embedding across compatible vector spaces.

Select the highest-ranked distinct passages within the existing context budget. Keep table headers and units with the matching row, preserve complete task programs when they fit, and retain competing revisions when the question leaves the version ambiguous. Assign citation labels after selection. Record the original rank, final rank, source location, and context admission for each candidate. [Object evaluation](../nbs/05.application.rag.object.ipynb) · [Task evaluation](../nbs/05.application.rag.task.ipynb)

## 3. Improve generation and citation handling

- Keep `qwen3.8:27b`. For field lookups, request the value, unit, and nearby citation. For procedures and programs, request the steps, prerequisites, identifiers, and parameters needed to answer the question. Ask the reader to identify the supporting revision when retrieved values differ.
- Treat a response beginning with `INSUFFICIENT_EVIDENCE` as an abstention, including when explanatory citations follow. The baseline counted **136** such responses as answered. Retain the evidence and report the classification change separately from quality gains.
- Replay the old and revised reader against identical saved contexts on the development set. Inspect cases where the evidence was present but the reader omitted a step, changed a value, cited the wrong passage, or abstained.

## 4. Validate in stages and promote the winning configuration

1. Run retrieval-only comparisons on development cases for the baseline, expanded indexes, and expanded indexes with joint ranking and context selection. Compare expected sources and passages at candidate retrieval and in final context for all five strata. Track exact task IDs and OCR region coverage. Preserve the original metrics for comparison.
2. Test question-only retrieval, Office catalog discovery, full-task evidence, conflicting revisions, table headers and units, citation alignment, context limits, abstentions, and checkpoint isolation. Verify that duplicate prompts share an answer and retain independent reference scores.
3. Run one full evaluation of the selected configuration. Compare all 4,960 rows against the frozen baseline by bank, retrieval stage, and question type. Record median and p95 latency, embedding and generation calls, and context size.
4. Randomize baseline and candidate order for each review pair. Give reviewers the question, reference, and the answers’ cited excerpts. Award primary credit when the answer covers the requested facts and its material claims are supported. Record partial answers, appropriate abstentions, and unsupported claims. Have a second reviewer independently score 20% of pairs and adjudicate disagreements. Promote when the overall target passes, no bank loses more than five percentage points on reviewed grounded correctness, and the full run completes without unresolved errors. Publish the paired results in the [batch assessment notebook](../nbs/05.application.rag.generic.ipynb).

## Run the evaluation

From the repository root, use the project’s Python environment.

```sh
python -m utils.rag.generic_rag_batch validate
```

This runs the development comparisons, selects the expanded variant with the best mean location recall across the five strata, and uses source recall to break ties. If the selected variant improves on the baseline, it replays both readers against the same development excerpts and starts the full evaluation. The stages are also available individually.

```sh
python -m utils.rag.generic_rag_batch ablate
python -m utils.rag.generic_rag_batch replay --report /path/to/joint/development.csv
python -m utils.rag.generic_rag_batch full --variant joint
```

The full run prints its checkpoint directory. Rerun the same command to reuse finished prompts and retry errors. On completion it writes the paired reports and prepares the blinded review under `blinded-review/`. Give the primary reviewer `primary.md` and `primary.csv`, and the second reviewer `secondary.md` and `secondary.csv`. Keep `private-mapping.json` with the operator.

```sh
python -m utils.rag.generic_rag_review score /path/to/blinded-review primary.csv secondary.csv
```

If the scoring command reports disagreements, fill its adjudication template and pass it with `--adjudication`. The score command writes `results.json` for the notebook to display. Set `GENERIC_RAG_EXPANDED=1` to try the candidate in the interactive notebook.
