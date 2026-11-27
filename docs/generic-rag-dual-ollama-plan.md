# Use both Ollama servers for Generic RAG

Full notebook runs use both servers for embedding and retrieval first, then both for generation. Each server handles one model request at a time.

## Notebook and routing

- Set `OLLAMA_SCHEDULE = "phased"` in [the Generic RAG notebook](../nbs/05.application.rag.generic.ipynb) and pass it to `evaluate` in full mode. Selecting `"split"` restores the existing routing and its checkpoint directory. Ablation, reader replay, and the CLI retain their current schedules.
- Add `schedule="split"` to [the batch evaluator](../utils/rag/generic_rag_batch.py). In phased mode, open an async client for each host, `172.27.74.49:11434` and `172.27.74.16:11434`. Before writing checkpoints, verify that both hosts serve matching digests for the selected models. The defaults are `qwen3-embedding:8b` and `qwen3.8:27b`. Report the host and model if validation fails.
- Dispatch each request to the next available server. Keep one inference slot per server and retain `WORKERS = 4` for prompt processing. Drain retrieval and embedding work before starting generation. Keep the reader's 32,768-token context and existing generation options.

## Checkpoints and reports

- Give phased runs their own checkpoint directory, keyed by the schedule, hosts, model digests, and existing pipeline and index settings. Preserve the exact split-run fingerprint so the recorded evaluation remains reusable.
- Deduplicate prompts as today. Reuse compatible cached query vectors from the split run and save new vectors in the phased cache. Atomically save each retrieved context with ordered evidence, citation labels, candidate diagnostics, and retrieval metrics.
- Generate from saved contexts using the existing answer and citation validation. Retain the final checkpoint format and per-case CSV scoring. Phased latency sums the time spent processing the prompt in each phase. Reuse completed answers and abstentions. After a generation failure or interruption, reuse the saved context and retry the unfinished answer. Retry retrieval failures on the next run.

## Verification

- Use fake Ollama clients to verify both hosts participate in both phases, each host handles at most one inference request at a time, and generation starts after retrieval ends. Verify that missing models or mismatched digests fail before inference.
- Test cancellation and resume during both phases, reuse of split query vectors, and duplicate prompts sharing one answer while retaining separate case scores. Confirm that split mode resolves to the original checkpoint directory.
- Validate the notebook and run the Generic RAG tests. Smoke-test four evidence-bearing prompts with a temporary output directory and a cold query cache. Confirm both live hosts receive embedding and generation requests and all four prompts reach a terminal result.
