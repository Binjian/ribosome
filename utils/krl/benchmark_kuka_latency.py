#!/usr/bin/env python3
"""Sample KQA, KRL and KRLU latency and export CSV and JSON reports.

The default measures live verified-answer latency, including KRLU project
training and any retries. Use --source archive to sample the provider-reported
server times already saved by the collectors, without signing in or submitting
questions. The two timing scopes are reported separately.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import random
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from . import collect_krl_qa as collector
    from .collect_kqa_qa import PROFILE as KQA_PROFILE
    from .collect_krlu_qa import PROFILE as KRLU_PROFILE
    from .collect_krlu_qa import KrluClient
    from .krl_collection_store import _atomic_bytes, _saved_records
else:
    import collect_krl_qa as collector
    from collect_kqa_qa import PROFILE as KQA_PROFILE
    from collect_krlu_qa import PROFILE as KRLU_PROFILE
    from collect_krlu_qa import KrluClient
    from krl_collection_store import _atomic_bytes, _saved_records


PROFILES = {"KQA": KQA_PROFILE, "KRL": collector.KRL_PROFILE, "KRLU": KRLU_PROFILE}
TIMING_SCOPES = {
    "live": "Client wall time from question start through verified saved answer, "
            "including KRLU training, retries, and provider waits during the call. "
            "Login and spacing before each measurement are excluded.",
    "archive": "KUKA Center server_time from the archived reply, in seconds.",
}
SUMMARY_COLUMNS = ("group", "sampled", "measured", "median_s", "p95_s")


def default_asset_root():
    for parent in Path(__file__).resolve().parents:
        root = parent / "assets" / "KUKA"
        if all((root / group).is_dir() for group in PROFILES):
            return root
    return collector.ROOT / "assets" / "KUKA"


def load_banks(asset_root, sample_size, seed):
    rng = random.Random(seed)
    banks, selected = {}, {}
    for group, profile in PROFILES.items():
        path = asset_root / group / profile.questions.name
        questions = collector.parse_questions(path)
        if len(questions) < sample_size:
            raise ValueError(f"{group} has {len(questions)} questions, fewer than the {sample_size} requested")
        banks[group] = {question.id: question for question in questions}
        selected[group] = sorted(rng.sample(questions, sample_size), key=lambda question: question.id)
    return banks, selected


def archive_timings(asset_root, banks, selected, samples):
    for group, profile in PROFILES.items():
        folder = asset_root / group
        replies = {}
        for path in sorted(folder.glob(f"{profile.output.stem}*.md")):
            for record in _saved_records(path):
                question_id = record.question.id
                if question_id in replies or record.question != banks[group].get(question_id):
                    raise ValueError(f"Duplicate or mismatched {group} case {question_id:04d} in {path.name}")
                replies[question_id] = record.metadata or {}
        for question, sample in zip(selected[group], samples[group], strict=True):
            metadata = replies.get(question.id)
            if metadata is None:
                sample["status"] = "missing_reply"
            elif metadata.get("answer_check_passed") is False:
                sample["status"] = "flagged"
            else:
                seconds = metadata.get("server_time")
                if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0:
                    sample.update(status="measured", elapsed_s=seconds)
                else:
                    sample["status"] = "missing_server_time"


def live_timings(args, selected, samples):
    import requests

    if args.env_file is not None:
        collector.ENV_FILE = args.env_file
    username, password = collector.load_credentials(args.username)
    options = {
        "request_timeout": args.request_timeout,
        "answer_timeout": args.answer_timeout,
        "retries": args.retries,
        "auto_captcha": args.auto_captcha,
    }
    with requests.Session() as session:
        session.headers.update({
            "User-Agent": "ribosome-kuka-latency/1.0",
            "Referer": collector.MAIN_URL + "/chat",
        })
        collector.KukaClient(session, **options).login(username, password, accept_terms=True)
        for group, profile in PROFILES.items():
            is_krlu = group == "KRLU"
            delay = args.krlu_delay if is_krlu else args.delay
            factory = KrluClient if is_krlu else collector.KukaClient
            client = factory(session, profile=profile, **options)
            if is_krlu:
                client.project_pacing = collector.ProjectPacing(1, delay)
            next_start = time.monotonic()
            for question, sample in zip(selected[group], samples[group], strict=True):
                time.sleep(max(0, next_start - time.monotonic()))
                collector.LOG.info("Measuring %s %04d", group, question.id)
                started = time.monotonic()
                next_start = started + delay
                try:
                    _, metadata = collector._ask_sequentially(client, question, retry_rejected=is_krlu)
                except collector.CollectionError as error:
                    sample.update(status="error", error=collector._failure_reason(error))
                    if isinstance(error, (collector.SessionAccessError, collector.RateLimitedError)):
                        raise
                else:
                    if metadata.get("answer_check_passed") is True:
                        sample.update(status="measured", elapsed_s=time.monotonic() - started)
                    else:
                        sample["status"] = "flagged"


def summarize(group, samples):
    durations = [sample["elapsed_s"] for sample in samples if sample["status"] == "measured"]
    p95 = statistics.quantiles(durations, n=100, method="inclusive")[94] if len(durations) > 1 else None
    if len(durations) == 1:
        p95 = durations[0]
    return {
        "group": group,
        "sampled": len(samples),
        "measured": len(durations),
        "median_s": round(statistics.median(durations), 3) if durations else None,
        "p95_s": round(p95, 3) if p95 is not None else None,
    }


def write_report(output, report):
    output.parent.mkdir(parents=True, exist_ok=True)
    _atomic_bytes(output, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    csv_path = output.with_suffix(".csv")
    csv_stream = io.StringIO(newline="")
    writer = csv.DictWriter(csv_stream, ("source", "timing_scope", *SUMMARY_COLUMNS))
    writer.writeheader()
    writer.writerows({"source": report["source"], "timing_scope": report["timing_scope"], **row}
                     for row in report["summary"])
    _atomic_bytes(csv_path, csv_stream.getvalue().encode("utf-8"))
    print(f"Report {output}\nSummary {csv_path}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=TIMING_SCOPES, default="live")
    parser.add_argument("--sample-size", type=int, default=10, help="Questions per group (default: 10)")
    parser.add_argument("--seed", type=int, default=0, help="Sampling seed (default: 0)")
    parser.add_argument("--asset-root", type=Path, default=default_asset_root(), help="KUKA asset directory")
    parser.add_argument("--output", type=Path, help="JSON report path (default: timestamped file in KQA)")
    parser.add_argument("--env-file", type=Path, help="Collector credential settings file for live mode")
    parser.add_argument("--username", help="Override the collector's login account")
    parser.add_argument("--auto-captcha", action="store_true", help="Use the collector's optional CAPTCHA reader")
    parser.add_argument("--request-timeout", type=float, default=180)
    parser.add_argument("--answer-timeout", type=float, default=900)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--delay", type=float, default=2, help="Minimum KQA and KRL start spacing in seconds")
    parser.add_argument("--krlu-delay", type=float, default=40, help="Minimum KRLU start spacing in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Print the sample IDs without collecting or exporting")
    args = parser.parse_args(argv)
    if args.sample_size < 1 or args.retries < 0:
        parser.error("sample size must be positive and retries must be nonnegative")
    if not all(math.isfinite(value) and value > 0 for value in (args.request_timeout, args.answer_timeout)):
        parser.error("timeouts must be finite and positive")
    if not all(math.isfinite(value) and value >= 0 for value in (args.delay, args.krlu_delay)):
        parser.error("delays must be finite and nonnegative")
    if args.output is not None and args.output.suffix != ".json":
        parser.error("--output must end in .json")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        banks, selected = load_banks(args.asset_root, args.sample_size, args.seed)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    for group, questions in selected.items():
        print(f"{group} samples " + ", ".join(f"{question.id:04d}" for question in questions), flush=True)
    if args.dry_run:
        return 0

    started = datetime.now(timezone.utc)
    samples = {group: [{"case_id": f"{group}_{question.id:04d}", "status": "not_run"} for question in questions]
               for group, questions in selected.items()}
    error_message = None
    exit_code = 0
    try:
        if args.source == "archive":
            archive_timings(args.asset_root, banks, selected, samples)
        else:
            live_timings(args, selected, samples)
    except (collector.CollectionError, OSError, ValueError, ImportError) as error:
        error_message = str(error) if args.source == "archive" else collector._failure_reason(error)
        exit_code = 1
    except KeyboardInterrupt:
        error_message = "Interrupted"
        exit_code = 130
    summary = [summarize(group, values) for group, values in samples.items()]
    report = {
        "started_at": started.isoformat(),
        "source": args.source,
        "timing_scope": TIMING_SCOPES[args.source],
        "percentile_method": "linear interpolation",
        "sample_size": args.sample_size,
        "seed": args.seed,
        "error": error_message,
        "summary": summary,
        "samples": samples,
    }
    output = args.output or (
        args.asset_root / "KQA" / f"kuka_latency_{args.source}_{started:%Y%m%dT%H%M%SZ}.json"
    )
    write_report(output, report)
    if error_message:
        collector.LOG.error("%s", error_message)
    return exit_code or int(any(row["sampled"] != row["measured"] for row in summary))


if __name__ == "__main__":
    raise SystemExit(main())
