# KUKA chatbot collection (KRL, KQA, and KRLU)

[All utility groups](../README.md)

Collect original answers from [KUKA Center](https://www.kukacenter.com/chat) in
**KRL编程**, **智能问答**, or **KRL程序理解** mode, keeping the complete question and answer as Markdown. Completed
pairs are reused across runs, and each output file holds up to 20 pairs.

## Utilities

| Module | Interface | Purpose |
| --- | --- | --- |
| [collect_krl_qa.py](collect_krl_qa.py) | CLI; `KukaClient` | Authenticate, submit prompts to the KRL model, consume streamed answers, check them, and publish completed pairs. |
| [collect_kqa_qa.py](collect_kqa_qa.py) | CLI | Collect 智能问答 answers using the shared client and storage, with separate KQA defaults. |
| [collect_krlu_qa.py](collect_krlu_qa.py) | CLI | Upload generated KRL samples, wait for training, and collect KRL程序理解 answers with separate KRLU defaults. |
| [solve_captcha.py](solve_captcha.py) | CLI; `solve_captcha` | Read four CAPTCHA characters locally from image bytes, a URL, or a file; used by all collectors with `--auto-captcha`. |
| [generate_krlu_questions.py](generate_krlu_questions.py) | CLI | Reproduce the 1,000-question KRLU bank from program templates and comprehension scenarios. |
| [krl_collection_store.py](krl_collection_store.py) | Python library | Parse numbered prompts, validate existing output, identify pending questions, and append completed answers atomically. |

## KRLU: collect KRL程序理解 pairs

The [KRLU question bank](../../assets/KUKA/KRLU/krlu_questions_1000.md) contains
1,000 Chinese program comprehension questions. Every question includes an original
generated KRL sample, its assumptions, and targeted questions about its behavior.
The bank covers data, control flow, subprograms, motion, coordinate transforms,
I/O, timers, interrupts, and application sequences. These are source prompts;
chatbot answers are collected separately.

```sh
.venv/bin/python utils/krl/collect_krlu_qa.py --dry-run
.venv/bin/python utils/krl/collect_krlu_qa.py --max-questions 1
.venv/bin/python utils/krl/collect_krlu_qa.py
```

For a longer KRLU run, start with two workers and a 40-second interval:

```sh
uv run utils/krl/collect_krlu_qa.py --concurrency 2 --delay 40 --auto-captcha
```

KRLU spaces project starts across workers, including generation retries. An
HTTP 429, an unrecovered conversation-creation rejection (code 1), an
interrupted chunked stream, or a progress-only answer reduces generation to
one project at a time once active projects finish. Each such event doubles
the interval up to 120 seconds (a longer configured delay is preserved).
HTTP 429 also pauses subsequent requests across workers for at least the
service's valid `Retry-After`. These settings carry through automatic
restarts in the same command. The starting values are operating choices;
the service's exact quota is unverified.

KRLU starts at **0001** and reads `assets/KUKA/KRLU/krlu_questions_1000.md`.
Answers go to `assets/KUKA/KRLU/krlu_qa_collected.md`, then
`krlu_qa_collected_002.md`, and so on, with 20 pairs per file by default.
The collector shares the account settings in `utils/krl/.env`, manual or automatic CAPTCHA,
retries, concurrency, integrity checks, atomic publication, and ID-based resume
described below. The module entry point is
`python -m utils.krl.collect_krlu_qa --dry-run`.

KRL程序理解 has a separate workflow in the
[public frontend](https://chat.kukacenter.com/): each new conversation receives
the sample's `.src` and optional `.dat` files through `/api/uploadFiles`, followed
by `/api/krl/train` and bounded `/api/krl/queryStatus` polling. The status lookup
can return `code=1` before the training record is available. Collection waits
for successful training before submitting the complete prompt to
`/api/krl/stream`. This endpoint does not receive `robotModel` or
`networkSearchFlag`. The answer check and persisted-answer verification use
the same endpoints as the other modes. No files are uploaded during a dry run.

Custom KRLU sources must retain one complete program file per fenced `krl`
block, beginning with a filename comment such as `; FILE: KRLU_0001.src`.
Companion data modules use their matching `.dat` filenames. The filename
marker and the entire code block remain in the saved question. Invalid or
missing source files are rejected before login. Each question has its own
conversation and training context, including when collecting concurrently.
`--answer-timeout` bounds project preparation and then separately bounds answer
generation; training status and file readiness are polled every two seconds.
If the HTTPS connection or proxy tunnel fails before the stream POST is sent,
the collector retries submission with the same trained project and question UUID.

When a question exhausts its retries, KRLU records the ID, title, full prompt,
and last failure reason in `assets/KUKA/KRLU/krlu_qa_collected.failed.json` and moves
on. A custom `--output` gets its own `.failed.json` file beside the answer
batches. Regular runs skip matching entries in that report, and `--dry-run`
shows how many are in the selected range. `--retry-failed` selects only those
questions. Once an answer is saved, its entry is cleared from the report.
`--max-questions` limits the number of selected KRLU questions, including any
that fail. Login, session access, conversation creation, and local write
failures stop the current attempt and use the usual restart policy.
Normal runs also retry prompts older versions recorded with a
`/api/session/saveOrUpdate:` rejection. Saving the answer clears that entry.

The source bank can be reproduced or checked offline:

```sh
.venv/bin/python utils/krl/generate_krlu_questions.py --check
.venv/bin/python utils/krl/generate_krlu_questions.py --output /tmp/krlu_questions_1000.md
```

Regenerating the default source after changing templates can change prompt
hashes. Review those changes before resuming an existing collection.

Start with one live question to check the site's current upload/training
behavior before a longer collection. Failed training, interrupted streams,
or a mismatching persisted answer do not publish a completed QA pair;
rerunning requests only missing IDs. Existing KRL and KQA output series are
independent of KRLU.

## KQA: collect 智能问答 pairs

The [KQA question bank](../../assets/KUKA/KQA/kqa_questions_1000.md) contains 1,000
Chinese questions about KUKA robots: selection, installation, safety, operation,
commissioning, maintenance, troubleshooting, communication, and application
integration. It is a prompt inventory; answers are collected from the chatbot.

```sh
.venv/bin/python utils/krl/collect_kqa_qa.py --dry-run
.venv/bin/python utils/krl/collect_kqa_qa.py --max-questions 1
.venv/bin/python utils/krl/collect_kqa_qa.py
```

KQA starts at **0001** and reads `assets/KUKA/KQA/kqa_questions_1000.md`. New answers
go into `assets/KUKA/KQA/kqa_qa_collected.md`, then `kqa_qa_collected_002.md`, and so
on, with 20 pairs per file by default. Rerunning skips completed IDs across all
batches. KRL keeps its existing defaults, including starting at 0019.

All collectors use `utils/krl/.env`, the same account/CAPTCHA login, CLI
options, retry policy, source-order batching, heading repair, and atomic resume
rules documented below. KQA also supports `--concurrency 2 --max-questions 4`
and the module entry point `python -m utils.krl.collect_kqa_qa --dry-run`.
Dry runs report the selected mode/model and do not make network requests or
create output files. Use a separate output series for each mode.

The [public chat frontend](https://chat.kukacenter.com/) identifies 智能问答
as `intelligent_customer_service_robot`; KRL编程 uses `krl_question_robot`.
Both tabs use `/api/efs/stream`, `/api/check`, and
`/api/krl/selectQuestionInfo` (including the `krl` path for 智能问答).
New KQA batches have a KQA title and 智能问答 provenance; record metadata includes
the selected mode and model. All collectors retain the existing storage
format's `krl-qa-record` / `krl-qa-complete` integrity markers so parsing,
heading repair, and recovery use the same implementation.

For a KQA question whose stream closes before delivering answer bytes, use
`--recover-saved-answer` to try the web client's saved-answer fallback. For example:

```sh
uv run utils/krl/collect_kqa_qa.py --start 188 --end 188 --concurrency 1 --recover-saved-answer
```

The collector looks up the same generation with the configured retry budget,
checks its server answer ID and duration, and applies the usual answer check.
Recovered records carry `answer_source: persisted_after_stream_failure` in
their metadata. The endpoint provides a persisted snapshot without a generation
completion flag. Standard runs require a complete stream and comparison with
the saved answer.

## Requirements

Run the commands below from the repository root, using the project Python
environment. Live collection uses `requests` for HTTP; reading settings from
`utils/krl/.env` uses `python-dotenv`, including during `--dry-run`.
`--help` and the storage module use only the standard library.

```sh
uv pip install --python .venv/bin/python requests python-dotenv
.venv/bin/python utils/krl/collect_krl_qa.py --help
```

In an environment with pip installed,
`python -m pip install requests python-dotenv` is an alternative; use that
environment's Python for the collector too.
Live collection requires a KUKA Center account, connectivity to its login/chat
services, and either manual CAPTCHA entry or the optional local OCR dependency.

## Tutorial: inspect, collect one answer, then resume

### 1. Check the input and existing batches offline

```sh
.venv/bin/python utils/krl/collect_krl_qa.py --dry-run
```

The default input is `assets/KUKA/KRL/krl_questions_1000.md`. Questions begin with
headings such as `## 0019 真空搬运`; the complete body under each heading is sent
as the prompt. Numbered headings inside fenced code do not split a question.
IDs must be unique, increasing, and have nonempty prompt bodies.

With samples 0001–0018 already saved, the report shows 1,000 source questions,
18 saved pairs, and 982 pending, beginning at **0019 真空搬运**. The dry run makes
no login or chatbot requests and creates no output directories or lock files.

### 2. Collect one missing answer

```sh
.venv/bin/python utils/krl/collect_krl_qa.py --max-questions 1
```

Live runs read credentials from `utils/krl/.env` beside `collect_krl_qa.py`.
When a vendored collector has no local file, it uses `utils/krl/.env` from the
checkout that owns the linked `assets/KUKA` directory. Use these exact variable
names (`ACCOUT` is the expected spelling):

```dotenv
KUKACENTER_ACCOUT=your-account
KUKACENTER_PASSWORD='your-password'
COLLECT_CONCURRENCY=2
```

Existing process environment variables override `utils/krl/.env`; `--username`
overrides the account from either source. If no account is configured, the existing
`13918961550` default is used. If the password is absent, the collector asks for
it at a hidden prompt. Credential values are read literally without `${...}`
interpolation, and unrelated `.env` values are not exported into the process.

All three collectors automatically accept the site's login policies. Open the
temporary image at the path printed in the terminal and enter the four-character
CAPTCHA. The image is removed after the login attempt.

To read and submit the four characters automatically, install the optional
[ddddocr](https://github.com/sml2h3/ddddocr) engine in the same Python environment
and add `--auto-captcha` to any collector:

```sh
uv pip install --python .venv/bin/python 'ddddocr>=1.6,<2'
.venv/bin/python utils/krl/collect_kqa_qa.py --auto-captcha
.venv/bin/python utils/krl/collect_krl_qa.py --auto-captcha
.venv/bin/python utils/krl/collect_krlu_qa.py --auto-captcha
```

Each command runs its own collection; choose the mode you need. OCR runs on the
downloaded image locally, preserving character case, the challenge UUID, and the
existing HTTP session. OCR output must be exactly four ASCII letters or digits.
An OCR error ends the attempt before the login POST. If CAS rejects the
automatic submission, an interactive run offers one fresh CAPTCHA for manual
entry. A second rejection or a rejection in a non-interactive run stops collection.

The standalone helper accepts an image URL, a local path, or a `file://` URL and
prints only the recognized code plus a newline to stdout (errors go to stderr,
with exit status 1):

```sh
.venv/bin/python utils/krl/solve_captcha.py 'https://example.com/captcha.png'
.venv/bin/python utils/krl/solve_captcha.py /tmp/captcha.png
```

Use the collector option for automatic login: it reads the challenge that the
collector already downloaded. A separate URL request can create a different
challenge or lack the login session's cookies.

The script has no password command-line option and keeps loaded passwords and
authentication cookies in memory.

The login page, CAPTCHA download, and chat-signature request each use the
configured retry budget for temporary connection failures. A CAPTCHA download
retry requests a fresh challenge before displaying the image. The collector
submits each authentication form once per attempt.

Each question gets its own conversation with the KRL model. The collector waits
for the complete UTF-8 stream, applies the site's answer check, and compares the
persisted Markdown answer with the stream before saving it. It preserves code
fences, tables, indentation, and any reasoning/reference sections returned by
the service. Comparison tolerates CRLF/LF line-ending differences and outer
newlines, while preserving spaces and indentation; the original persisted
Markdown is saved verbatim. If the site's check rejects an answer, it saves the
refusal shown by the frontend.

KQA streams can begin with a `##FAQ##` marker that KUKA omits from the saved
answer. The collector sends the full stream to the site's answer check and
ignores the leading marker when comparing it with the saved answer. A verified
notice that KUKA cannot answer yet is saved verbatim and collection continues.

If creating a conversation returns `code=1`, all three collectors check whether
the newest conversation is empty, using the same history checks as the web
client. KRLU can resume a trained project in that chat when the complete set of
ready files matches the sample's numbered `KRLU_NNNN.src` and optional
`.dat` filenames. It sends the prompt directly in that case. A chat with no
project files can receive a fresh upload. The collector can use that conversation once, and workers
share the same record of which conversations have already been assigned during
the run. KUKA Center rejects creating a second empty conversation, which can
happen during KRLU training before the first prompt is submitted. When no
conversation is eligible during a concurrent run, the collector drains active
questions, retries the deferred question once, and continues with one worker.
`--retries 0` disables the serial retry.

### 3. Continue the remaining questions

```sh
.venv/bin/python utils/krl/collect_krl_qa.py
```

If a live collection attempt fails, all three CLIs resume using the saved
batches after a 10-second wait. Consecutive failures without a new answer
increase the wait to 20 and then 40 seconds. The fourth consecutive failure
without a save exits with status 1. Saving an answer resets the backoff.
KRLU also succeeds when the remaining selected questions are recorded in the
failed-question report.
`--start`, `--end`, and `--max-questions` define the selection across attempts.
Ctrl+C, a blank CAPTCHA entry, or end-of-input at a prompt stops the run.
Only fully checked answers are published. An interrupted question can be asked
again if it has no saved answer.

During collection, transient connection errors, TLS disconnects, timeouts,
interrupted streams, and HTTP 408/429/500/502/503/504 responses get up to three
additional attempts.
Retries wait 5, 10, then 20 seconds by default; the configurable delay doubles
up to 60 seconds. A generation retry discards the partial stream and starts a
fresh conversation and question UUID when the previous remote request may still
finish. KRLU reuses training for connection failures before submission. Once a
stream is complete, failures in the answer check or saved-answer
fetch retry only that step, retaining the original stream and identifiers.
Missing, empty, or mismatching persisted answers also retry the fetch, allowing
a delayed server save to catch up. HTTP failures and verification mismatches
share the same fetch retry budget; neither generation nor the answer check is
repeated during those fetch retries. If verification exhausts that budget with
a mismatch, both sequential and concurrent CLI runs retry the unverified
question once in a fresh conversation. Concurrent runs first pause new questions
and drain active calls, saving their verified answers, then continue with one
worker for the rest of the run. Sequential runs retry before moving to the next
question. This gives an unusable generation a chance to recover without
overlapping new requests.
The replacement answer must still pass the full check and exact stream/saved
comparison. After a second exhausted mismatch, KRLU records the question and
continues. KRL and KQA end the attempt. Session access errors stop new work and
drain active calls.
`--retries 0` also disables this recovery.

A persistent mismatch always prevents publication of that answer. Its log includes
the raw stream/saved character counts and the first differing offset in the
comparison (starting at zero), without printing answer text.

On the first mismatch in each generation, the CLI also saves a private diagnostic
JSON file beside the output in `.<output-stem>.diagnostics/`. For KQA, the default
directory is `assets/KUKA/KQA/.kqa_qa_collected.diagnostics/`. Each file contains the
raw `streamed_answer` and `saved_answer`, and is written with permissions `0600`.
The writer does not add credentials, cookies, request headers, or session request
payloads. These files remain separate from collected answers and never mark a
question complete. Use `--diagnostics-dir PATH` to choose another directory, or
`--no-diagnostics` to disable response capture.

For repeated short responses, compare the two diagnostic fields to see whether
the answer text differs or the stream carries an extra marker.

Use `--retries 0` to disable retries within each attempt, or adjust `--retries`
and `--retry-delay`. Authentication/API rejections and malformed response types
can end the current attempt. The CLI restart limit and backoff still apply
with `--retries 0`.

### 4. Collect concurrently

Start with two concurrent questions and a small run:

```sh
.venv/bin/python utils/krl/collect_krl_qa.py --concurrency 2 --max-questions 4
```

Concurrency defaults to `COLLECT_CONCURRENCY` from the process environment, then
`utils/krl/.env`, then 1 when unset. For example, `COLLECT_CONCURRENCY=2` in that
file enables two workers without a command-line option. `--concurrency` overrides
both sources, including invalid defaults; `--concurrency 1` selects sequential
collection. Configured values must be positive integers.

With concurrency greater than 1, `--delay` is the minimum global spacing between
dispatches of new questions, allowing their streamed answers to overlap. Stage retries keep their
existing backoff and are not subject to this spacing.

Answers are stored in question-list order, regardless of which request finishes
first. Each validated answer is inserted into its source-order position and
the Markdown batches are adjusted as needed. Completed answers remain saved
even if an earlier question fails; filling that gap on resume restores its
correct position without requesting the completed answers again.

Login and CAPTCHA happen once per attempt. Workers have independent HTTP sessions with
copied authentication cookies, but still use the same account. KUKA Center's
account concurrency limits are unverified; measure a small run before increasing
concurrency. More workers do not guarantee faster service-side generation.

After a terminal failure that stops the attempt or the first Ctrl+C, the
collector stops starting questions, finishes active questions with their
configured retries, and saves validated answers. Graceful
shutdown can wait through HTTP timeouts and retry backoff. Keep the process
running until it exits to retain these answers. An output-write failure stops
all further publication while active HTTP calls drain.

If a question exhausts its retries for conversation creation, saved-answer
mismatches, or interrupted chunked streams, the coordinator drains active calls
and makes one recovery pass in a fresh conversation with the configured retry
budget. Deferred questions run sequentially. The one-worker limit carries over
to subsequent attempts in the same invocation. Each recovered answer goes
through the full stream and saved-answer verification.

For a bounded session or a separate collection:

```sh
.venv/bin/python utils/krl/collect_krl_qa.py --end 40
.venv/bin/python utils/krl/collect_krl_qa.py \
  --questions assets/KUKA/KRL/krl_questions_1000.md \
  --output assets/KUKA/KRL/krl_qa_trial.md --start 19 --end 20
```

## Output and resume rules

For KRL, with either sequential or concurrent collection, the existing 18 pairs stay in
`assets/KUKA/KRL/krl_qa_collected.md`. Samples 0019 and
0020 fill that file; samples 0021–0040 go into `krl_qa_collected_002.md`, then
0041–0060 into `_003.md`, and so on. A new collection beginning at 0019 instead
holds 0019–0038 in its first file. The final batch can contain fewer than 20
pairs. Existing introductory text, including historical manual counts, is
preserved; the dry-run report reflects the actual saved records.

All modes store completed QAs in the order of the source question list. Each
batch holds at most `--batch-size` pairs; gaps can remain when a question fails
or a selected range skips questions. Removing complete records can also leave
a partially filled earlier batch. Resume checks completed IDs across all
batches and requests only missing questions. When the original batch has room
at the insertion point, the new record goes back there. Inserting into a full
batch can move existing records between batches, preserving their prompts,
exact answer text, and metadata. Existing introductory text stays with its
original file.

Live runs also repair batches produced by the older completion-order behavior,
and nest saved answer headings beneath their `### 小库原始回答` label, before
login or collection. Dry runs inspect existing files without rewriting
them. A multi-file rewrite uses a rollback journal: failure or cancellation
restores the previous batch contents, and a later live run recovers an update
interrupted by a process crash under the output lock.

The heading hierarchy is H1 collection → H2 sample → H3 question/answer labels
→ H4 answer sections → H5 subsections. Each answer's shallowest ATX heading
becomes H4; relative levels are retained up to Markdown's H6 limit. Fenced code,
indented code, and non-heading text are preserved. Original heading levels are
stored in record metadata so the exact original response, answer hash, and
length remain available to the storage library and resume checks.

Repair an existing collection without logging in or requesting answers:

```sh
python utils/krl/collect_krl_qa.py --repair-headings
```

This command uses only the standard library, holds the output lock, preserves
existing collection metadata, and exits after repairing saved records. Repeating
it makes no further changes. It cannot be combined with `--dry-run`.

New records include source and exact-answer hashes, answer length, completion
markers, and collection metadata. Existing prompts must still match the input.
Edited answers in new integrity-marked records, duplicate IDs, malformed batches,
numbering gaps, or changed prompts stop collection rather than silently replacing
records. Legacy manually collected answers have no answer hashes, so their
contents cannot be checked for edits until a heading repair adds integrity
markers for their currently saved text. Continue an existing series with the same
batch size; choose a new output path for a different batching scheme.

Each completed pair is written through a temporary file and atomic replacement.
The CLI holds an operating-system lock for the output series. Its hidden
`.<output_stem>.lock` file remains on disk, but the lock itself is released when
the process exits or crashes.

## Options

| Option | Default | Use |
| --- | --- | --- |
| `--questions` | `assets/KUKA/KRL/krl_questions_1000.md` | Source question file. |
| `--output` | `assets/KUKA/KRL/krl_qa_collected.md` | First file in the output series. |
| `--username` | `KUKACENTER_ACCOUT` from the environment / `utils/krl/.env`, or built-in account | Override the login account. |
| `--start` / `--end` | 19 / last source ID | Inclusive sample range. |
| `--batch-size` | 20 | Maximum pairs per file. |
| `--max-questions` | All pending in the range | Limit newly collected pairs this run. |
| `--concurrency` | `COLLECT_CONCURRENCY` from the environment / `utils/krl/.env`, or 1 | Maximum simultaneous questions; overrides configured defaults. |
| `--delay` | KRLU 40 seconds, other modes 2 seconds | Sequential pause; with concurrency > 1, global spacing between new-question dispatches. |
| `--request-timeout` | 180 seconds | Non-streaming HTTP read idle timeout; connection timeout is 20 seconds. |
| `--answer-timeout` | 900 seconds | Streaming read idle timeout and answer-duration limit checked as chunks arrive. |
| `--retries` | 3 | Additional attempts for login GETs and collection steps after transient HTTP failures or missing or mismatching persisted answers. Set to 0 to disable retries within each attempt. |
| `--retry-delay` | 5 seconds | Initial retry delay, doubling up to 60 seconds. |
| `--diagnostics-dir` | `.<output-stem>.diagnostics/` beside the output file | Directory for private JSON files containing unverified stream/saved responses. |
| `--no-diagnostics` | Off | Disable unverified-response diagnostic files. |
| `--accept-login-terms` | On | Accept the site's login policies. Existing commands can keep using this flag. |
| `--dry-run` | Off | Validate files and report pending work without network access. |
| `--repair-headings` | Off | Repair saved answer headings offline and exit without login or new questions. |

Default source/output paths resolve from the script's repository location;
custom relative paths resolve from your current working directory. The module
entry point is also supported from the repository root:

```sh
.venv/bin/python -m utils.krl.collect_krl_qa --dry-run
```

## Tutorial: inspect collection state from Python

This read-only example can run from the repository root:

```python
from pathlib import Path
from utils.krl.krl_collection_store import CollectionStore, parse_questions

questions = parse_questions(Path("assets/KUKA/KRL/krl_questions_1000.md"))
store = CollectionStore(Path("assets/KUKA/KRL/krl_qa_collected.md"), questions, batch_size=20)
pending = store.pending(start=19)
print(f"Saved: {len(store.completed_ids)}; pending: {len(pending)}")
if pending:
    print(pending[0].id, pending[0].title)
```

`Question` exposes `id`, `title`, `prompt`, and `sha256`. A custom collector can
call `store.save(question, answer, metadata=None)` after confirming that its
answer is complete; the return value is the destination `Path`. The storage
library does not hold a long-lived process lock, so use the CLI's `output_lock`
when coordinating custom writers. Saving the same exact answer twice is
idempotent; a different answer for an existing sample is rejected.

## Troubleshooting and validation

| Symptom | Next step |
| --- | --- |
| CAS rejects login | Check the configured account and password. Run interactively to enter a fresh CAPTCHA. |
| HTTP 463 at `/api-b/program_assistant/api/sign` | Update the collector and rerun. Main-site service requests need the frontend's `/api` proxy prefix: `/api/api-b/program_assistant/api/sign`. Completed pairs are reused. |
| `ConnectionError` or HTTP timeout | If step retries are exhausted, the CLI backs off and resumes. Check connectivity or the configured proxy if failures persist. Increase `--answer-timeout` if generation needs longer silent intervals. |
| `SSLError` | A TLS connection that closes or resets uses the affected step's retry budget. Certificate verification failures and other TLS errors stop collection. Check the certificate or proxy configuration if the log reports a verification failure. |
| `ChunkedEncodingError` | The HTTP response was incomplete or malformed. The warning gives the elapsed time since response headers and the number of answer bytes delivered to the collector. A `Retrying` line marks the start of each new attempt. Concurrent runs get a serial recovery pass if their generation retries end with this error. |
| API rejection, quota limit, or expired login | Resolve the service/account issue, then rerun; completed pairs remain saved. |
| `Question ... failed: /api/session/saveOrUpdate: API rejected request (code=...)` | Conversation creation failed before generation. For `code=1`, check the newest chat for a project with zero questions. KRLU can use an empty project or resume the matching numbered sample after training completes. |
| Stream and persisted answer differ | The collector first refetches with the same stream/conversation up to `--retries` times. Both sequential and concurrent CLI runs then retry the unverified question once in a fresh conversation. Concurrent runs first drain active calls and continue with one worker. KRLU records a repeated failure in its `.failed.json` report. KRL and KQA end the attempt. `--retries 0` disables recovery. The private diagnostic JSON contains the `streamed_answer` and `saved_answer` texts. |
| Another collector owns the output | Wait for or stop that process; an existing lock file alone does not mean it is locked. |
| Saved-record conflict | Compare the source and output files; retain the original series or choose a separate output path. |

Exit status is 0 for success, 1 for collection failures, 130 for Ctrl+C,
a blank CAPTCHA entry, or end-of-input at an interactive prompt, and 2 for
invalid command-line arguments.
The frontend HTTP interface can change, so live collection still requires an
initial account/CAPTCHA check.

```sh
.venv/bin/python -m pytest --confcutdir=tests -q \
  tests/test_collect_krl_qa.py tests/test_collect_kqa_qa.py tests/test_collect_krlu_qa.py \
  tests/test_krl_collection_store.py tests/test_solve_captcha.py
```

These tests use fake HTTP responses and temporary files; they do not log in or
submit chatbot questions.

## Concurrent collection implementation plan

The implemented design follows these decisions:

1. Add a positive `--concurrency` option, defaulting to `COLLECT_CONCURRENCY` from
   the environment / `utils/krl/.env`, then 1, and show it in dry-run output.
   Keep the synchronous path for sequential runs and add no dependencies.
2. Authenticate once, then allocate at most `min(concurrency, pending_count)`
   independent worker sessions with copied headers and complete cookie jars.
   Run whole `KukaClient.ask()` calls with `asyncio.to_thread()`, retaining the
   existing generation/check/fetch retry boundaries and settings.
3. Filter completed questions and apply `--max-questions` before scheduling.
   Bound active calls and globally space new-question dispatches with `--delay`.
   Process available failures before starting replacement work.
4. Keep one coordinator as the only writer under the existing process lock.
   Insert validated answers in source-question order, including across batch
   boundaries and resumed gaps. Keep per-file atomic publication and use a
   rollback journal for multi-file reordering, preserving existing answers,
   metadata, integrity checks, and ID-based resume.
5. On terminal failure or Ctrl+C, stop dispatching and drain active calls before
   closing sessions or releasing the output lock. Save validated successes and
   exit 1 or 130. On a write failure, stop further publishing while draining.
6. Verify offline: CLI validation, unchanged sequential behavior, one login and
   isolated sessions, bounded overlap, global spacing, single-writer saves,
   source-order batching/resume, rollback/recovery, retry preservation, and
   graceful failure/Ctrl+C.
   Live service concurrency and performance require a separate small trial.
