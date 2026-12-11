"""Offline checks for the KUKA Center 智能问答 collection entry point."""

import asyncio
import os
import re
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import requests
from utils.krl import collect_kqa_qa as kqa
from utils.krl import collect_krl_qa as collector
from utils.krl.krl_collection_store import _saved_records

ROOT = Path(__file__).resolve().parents[1]
ANSWER = "## 检查步骤\n\n先确认控制柜型号与 KSS 版本。  \n\n| 项目 | 记录 |\n| --- | --- |\n| 软件 | 待核实 |\n"


def _response(data=None, *, answer=None, code="0"):
    response = MagicMock()
    response.status_code = 200
    response.headers = {"Content-Type": "application/json" if answer is None else "text/plain"}
    response.json.return_value = {"code": code, "data": data}
    response.iter_content.return_value = iter([answer.encode("utf-8")]) if answer is not None else iter([])
    response.__enter__.return_value = response
    return response


def _interrupted_stream(*chunks):
    response = _response(answer="")

    def read_chunks(*args, **kwargs):
        yield from chunks
        raise requests.exceptions.ChunkedEncodingError("private-response-detail")

    response.iter_content.side_effect = read_chunks
    return response


def test_kqa_defaults():
    args = kqa.build_parser().parse_args([])
    assert args.questions == ROOT / "assets/KUKA/KQA/kqa_questions_1000.md"
    assert args.output == ROOT / "assets/KUKA/KQA/kqa_qa_collected.md"
    assert args.start == 1
    assert args.recover_saved_answer is False
    assert kqa.PROFILE.robot_model == "intelligent_customer_service_robot"
    assert kqa.PROFILE.answer_path == "/api/krl/selectQuestionInfo"
    krl_args = collector.build_parser().parse_args([])
    assert krl_args.start == 19
    assert krl_args.output == ROOT / "assets/KUKA/KRL/krl_qa_collected.md"
    with pytest.raises(SystemExit):
        collector.build_parser().parse_args(["--recover-saved-answer"])


def test_kqa_question_bank_is_complete_and_distinct():
    source = kqa.PROFILE.questions
    if not source.is_file():
        pytest.skip("The local KQA question bank is not present")
    questions = collector.parse_questions(source)
    assert [question.id for question in questions] == list(range(1, 1001))
    # Sample identifiers alone must not make repeated prompts appear distinct.
    prompts = [re.sub(r"【样本\d+[^】]*】", "", question.prompt) for question in questions]
    assert len(set(prompts)) == 1000
    assert all(question.title and question.prompt.strip() for question in questions)


@pytest.mark.parametrize("module", [False, True])
def test_kqa_dry_run_from_another_directory_does_not_create_output(module, tmp_path):
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    if module:
        environment["PYTHONPATH"] = str(ROOT)
        entry = ["-m", "utils.krl.collect_kqa_qa"]
    else:
        entry = [str(ROOT / "utils/krl/collect_kqa_qa.py")]
    source = tmp_path / "questions.md"
    source.write_text(
        "## 0001 控制系统版本\n\n如何确认控制柜型号与 KSS 版本？\n\n"
        "## 0002 操作日志\n\n如何查找最近的操作日志？\n",
        encoding="utf-8",
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    output = work_dir / "absent" / "qa.md"
    result = subprocess.run(
        [sys.executable, *entry, "--dry-run", "--concurrency", "1",
         "--questions", str(source), "--output", str(output)],
        cwd=work_dir, env=environment, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "Source: 2 questions; saved: 0; pending: 2" in result.stdout
    assert "Next: 0001 " in result.stdout
    assert not list(work_dir.iterdir())


def test_kqa_help_works_without_local_settings_from_another_directory(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "utils/krl/collect_kqa_qa.py"), "--help"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "智能问答" in result.stdout
    assert "--concurrency" in result.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("entry", "profile"), [
    pytest.param(kqa.main, kqa.PROFILE, id="kqa"),
    pytest.param(collector.main, collector.KRL_PROFILE, id="krl"),
])
@pytest.mark.parametrize("outcome", ["preview", "verified", "flagged"])
def test_question_ids_retries_exact_cases_in_kqa_and_krl(entry, profile, outcome, tmp_path, monkeypatch, capsys):
    source = tmp_path / "questions.md"
    source.write_text("## 0001 控制柜型号\n\n如何确认控制柜型号？\n\n"
                      "## 0002 软件版本\n\n如何确认 KSS 版本？\n\n"
                      "## 0003 操作日志\n\n如何查找最近的操作日志？\n", encoding="utf-8")
    first, neighbor, missing = collector.parse_questions(source)
    output = tmp_path / "qa.md"
    store = collector.CollectionStore(output, (first, neighbor, missing), title=profile.title, mode=profile.mode)
    store.save(first, collector.REFUSAL, {"answer_check_passed": False})
    store.save(neighbor, "原有回答", {"answer_check_passed": True})
    before = output.read_bytes()
    previous_neighbor = _saved_records(output)[1]
    arguments = ["--questions", str(source), "--output", str(output), "--concurrency", "1",
                 "--delay", "0", "--question-ids", " 0001, 3 "]
    monkeypatch.setattr(requests.Session, "request", lambda *_, **__: pytest.fail("live request"))

    if outcome == "preview":
        monkeypatch.setattr(collector, "load_credentials", lambda *_: pytest.fail("dry run requested login"))
        assert entry([*arguments, "--dry-run"]) == 0
        assert "Selected question IDs: 0001, 0003" in capsys.readouterr().out
        assert output.read_bytes() == before
        return

    asked = []
    verified = outcome == "verified"

    def ask(client, question):
        assert client.profile == profile
        asked.append(question)
        return ANSWER if verified else collector.REFUSAL, {"answer_check_passed": verified}

    monkeypatch.setattr(collector, "load_credentials", lambda _: ("test-account", "test-password"))
    monkeypatch.setattr(collector.KukaClient, "login", Mock())
    monkeypatch.setattr(collector.KukaClient, "ask", ask)
    assert entry(arguments) == (0 if verified else 1)
    assert asked == [first, missing]
    assert list(tmp_path.glob("qa*.md")) == [output]
    if verified:
        replaced, retained, appended = _saved_records(output)
        assert replaced.question == first and appended.question == missing
        assert replaced.answer == appended.answer == ANSWER
        assert replaced.metadata["answer_check_passed"] is True
        assert retained.raw.rstrip() == previous_neighbor.raw.rstrip()
    else:
        assert output.read_bytes() == before


@pytest.mark.parametrize("reuse_conversation", [False, True])
def test_kqa_ask_selects_smart_mode_and_checks_persisted_answer(reuse_conversation):
    question = collector.Question(1, "控制系统版本", "如何确认控制柜型号与 KSS 版本？")
    session = Mock()
    conversation = {"sessionId": "smart-session"}
    opening = [_response(conversation)]
    if reuse_conversation:
        opening = [
            _response(code=1), _response({"TODAY": [conversation]}),
            _response({"questionInfos": []}),
        ]
    session.request.side_effect = [
        *opening,
        _response(answer=ANSWER),
        _response({"status": True}),
        _response({"answerContent": ANSWER, "id": "smart-answer", "time": "server-time"}),
    ]
    answer, metadata = collector.KukaClient(session, profile=kqa.PROFILE).ask(question)
    assert answer == ANSWER
    assert metadata["mode"] == "智能问答"
    assert metadata["robot_model"] == "intelligent_customer_service_robot"
    assert metadata["answer_check_passed"] is True
    assert metadata["answer_id"] == "smart-answer"
    create, *lookup, stream, check, persisted = session.request.call_args_list
    assert create.args == ("POST", collector.CHAT_URL + "/api/session/saveOrUpdate")
    if reuse_conversation:
        assert [call.args[1].removeprefix(collector.CHAT_URL) for call in lookup] == [
            "/api/session/select", "/api/question/select",
        ]
        assert lookup[-1].kwargs["json"] == conversation
    else:
        assert not lookup
    assert stream.args == ("POST", collector.CHAT_URL + "/api/efs/stream")
    payload = stream.kwargs["json"]
    assert payload["robotModel"] == "intelligent_customer_service_robot"
    assert payload["question"] == question.prompt
    assert payload["requestId"] == payload["sessionId"] == "smart-session"
    assert payload["networkSearchFlag"] is False
    assert payload["repeatFlag"] is False
    assert check.kwargs["json"] == {"content": ANSWER, "uuid": payload["uuid"]}
    assert persisted.args == ("POST", collector.CHAT_URL + "/api/krl/selectQuestionInfo")
    assert persisted.kwargs["json"] == {
        "question": question.prompt, "content": question.prompt,
        "sessionId": "smart-session", "requestId": "smart-session", "uuid": payload["uuid"],
    }


@pytest.mark.parametrize("concurrency", [1, 2])
def test_kqa_cli_recovers_delayed_saved_answer_for_the_interrupted_attempt(concurrency, tmp_path, monkeypatch):
    source = tmp_path / "questions.md"
    source.write_text("## 0188 工艺步骤\n\n完整问题\n", encoding="utf-8")
    output = tmp_path / "qa.md"
    question, = collector.parse_questions(source)
    request = Mock(side_effect=[
        _response({"sessionId": "interrupted-session"}), _interrupted_stream(), _response(),
        _response({"answerContent": ANSWER, "id": "saved-188", "time": 80,
                   "questionContent": question.prompt}),
        _response({"status": True}),
    ])
    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(collector, "load_credentials", lambda username=None: ("test-user", "test-password"))
    monkeypatch.setattr(collector.KukaClient, "login", lambda *args, **kwargs: None)

    assert kqa.main([
        "--questions", str(source), "--output", str(output), "--start", "188",
        "--concurrency", str(concurrency), "--recover-saved-answer", "--retries", "1", "--retry-delay", "0",
    ]) == 0
    record, = _saved_records(output)
    assert record.question == question and record.answer == ANSWER
    assert record.metadata["answer_id"] == "saved-188"
    assert record.metadata["answer_source"] == "persisted_after_stream_failure"
    assert record.metadata["answer_check_passed"] is True
    create, stream, first_lookup, second_lookup, check = request.call_args_list
    assert create.args[1].endswith("/api/session/saveOrUpdate")
    assert stream.args[1].endswith("/api/efs/stream")
    uuid = stream.kwargs["json"]["uuid"]
    assert first_lookup == second_lookup
    assert second_lookup.args[1].endswith("/api/krl/selectQuestionInfo")
    assert second_lookup.kwargs["json"] == {
        "question": question.prompt, "content": question.prompt, "sessionId": "interrupted-session",
        "requestId": "interrupted-session", "uuid": uuid,
    }
    assert check.args[1].endswith("/api/check")
    assert check.kwargs["json"] == {"content": ANSWER, "uuid": uuid}


@pytest.mark.parametrize("enabled,chunks,lookups", [
    pytest.param(False, (), (), id="default-keeps-full-stream"),
    pytest.param(True, (b"partial",), (), id="partial-stream-keeps-full-stream"),
    pytest.param(True, (), (None, None), id="persisted-answer-never-appears"),
    pytest.param(True, (), ({"answerContent": ANSWER, "time": 80},), id="missing-id"),
    pytest.param(True, (), ({"answerContent": ANSWER, "id": "saved", "time": 0},), id="invalid-time"),
    pytest.param(True, (), ({"answerContent": ANSWER, "id": "saved", "time": 80,
                             "uuid": "wrong-uuid"},), id="wrong-uuid"),
    pytest.param(True, (), ({"answerContent": ANSWER, "id": "saved", "time": 80,
                             "questionContent": "another prompt"},), id="wrong-question"),
])
def test_kqa_retries_in_a_fresh_conversation_when_saved_answer_cannot_be_recovered(enabled, chunks, lookups):
    question = collector.Question(188, "工艺步骤", "完整问题")
    session = Mock()
    session.request.side_effect = [
        _response({"sessionId": "interrupted"}), _interrupted_stream(*chunks),
        *(_response(lookup) for lookup in lookups),
        _response({"sessionId": "retried"}), _response(answer=ANSWER),
        _response({"status": True}), _response({"answerContent": ANSWER, "id": "verified"}),
    ]
    client = collector.KukaClient(session, profile=kqa.PROFILE, retries=1, retry_delay=0,
                                  recover_saved_answer=enabled)
    answer, metadata = client.ask(question)
    assert answer == ANSWER and metadata["answer_id"] == "verified"
    assert "answer_source" not in metadata
    _, first_stream, *probe_calls, second_create, second_stream, check, verified = session.request.call_args_list
    assert len(probe_calls) == len(lookups)
    assert all(call.args[1].endswith("/api/krl/selectQuestionInfo") for call in probe_calls)
    assert second_create.args[1].endswith("/api/session/saveOrUpdate")
    original = first_stream.kwargs["json"]
    regenerated = second_stream.kwargs["json"]
    assert original["sessionId"] == "interrupted" and regenerated["sessionId"] == "retried"
    assert original["uuid"] != regenerated["uuid"]
    assert check.kwargs["json"] == {"content": ANSWER, "uuid": regenerated["uuid"]}
    assert verified.kwargs["json"]["uuid"] == regenerated["uuid"]


def test_kqa_cli_saves_verified_faq_notice_and_continues(tmp_path, monkeypatch):
    source = tmp_path / "questions.md"
    source.write_text("".join(
        f"## {number:04d} 操作问题{number}\n\n如何检查设备项目{number}？\n\n"
        for number in range(12, 15)
    ), encoding="utf-8")
    output = tmp_path / "qa.md"
    questions = collector.parse_questions(source)
    store = collector.CollectionStore(output, questions, title=kqa.PROFILE.title, mode=kqa.PROFILE.mode)
    store.save(questions[0], ANSWER)
    before, = _saved_records(output)

    notice = "<p>非常抱歉，您的问题小库还需学习一下才可以哦</p>"
    streamed = "##FAQ##" + notice
    request = Mock(side_effect=[
        _response({"sessionId": "session-13"}), _response(answer=streamed),
        _response({"status": True}), _response({"answerContent": notice, "id": "faq-13"}),
        _response({"sessionId": "session-14"}), _response(answer=ANSWER),
        _response({"status": True}), _response({"answerContent": ANSWER}),
    ])
    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(collector, "load_credentials", lambda username=None: ("test-user", "test-password"))
    monkeypatch.setattr(collector.KukaClient, "login", lambda *args, **kwargs: None)

    assert kqa.main([
        "--questions", str(source), "--output", str(output), "--start", "12",
        "--concurrency", "1", "--delay", "0", "--retry-delay", "0",
    ]) == 0
    preserved, faq, next_answer = _saved_records(output)
    assert (preserved.question, preserved.answer, preserved.metadata) == (
        before.question, before.answer, before.metadata,
    )
    assert faq.question.id == 13 and faq.answer == notice
    assert faq.metadata["answer_id"] == "faq-13"
    assert faq.metadata["answer_check_passed"] is True
    assert next_answer.question.id == 14 and next_answer.answer == ANSWER
    assert request.call_count == 8
    assert request.call_args_list[2].kwargs["json"]["content"] == streamed
    assert not output.with_name(".qa.diagnostics").exists()


@pytest.mark.parametrize("streamed, persisted", [
    ("##FAQ##" + ANSWER, ANSWER[:20]),
    ("正文\n##FAQ##" + ANSWER, "正文\n" + ANSWER),
])
def test_kqa_faq_verification_still_rejects_different_answer_text(streamed, persisted):
    question = collector.Question(13, "问题", "检查项目")
    session = Mock()
    session.request.side_effect = [
        _response({"sessionId": "session-13"}), _response(answer=streamed),
        _response({"status": True}), _response({"answerContent": persisted}),
    ]
    client = collector.KukaClient(session, profile=kqa.PROFILE, retries=0)
    with pytest.raises(collector.UnverifiedAnswerError, match="Stream and saved answer differ"):
        client.ask(question)


@pytest.mark.parametrize("concurrency", [1, 2])
def test_kqa_collects_from_one_and_resumes_with_matching_mode_for_all_workers(
    concurrency, tmp_path, monkeypatch,
):
    source = tmp_path / "questions.md"
    source.write_text("\n".join(
        f"## {number:04d} 操作问题{number}\n\n如何检查设备项目{number}？\n"
        for number in range(1, 4)
    ), encoding="utf-8")
    output = tmp_path / "answers" / "qa.md"
    arguments = [
        "--questions", str(source), "--output", str(output), "--batch-size", "1",
        "--concurrency", str(concurrency), "--delay", "0",
    ]
    asked = []
    logins = []

    def fail_network(*args, **kwargs):
        raise AssertionError("Offline KQA test attempted an HTTP request")

    def login(client, username, password, *, accept_terms):
        assert client.profile == kqa.PROFILE
        assert accept_terms is True
        logins.append(client.session)

    def ask(client, question):
        assert client.profile == kqa.PROFILE
        asked.append(question.id)
        return ANSWER, {"mode": client.profile.mode, "robot_model": client.profile.robot_model}

    monkeypatch.setattr(requests.Session, "request", fail_network)
    monkeypatch.setattr(collector, "load_credentials", lambda username=None: ("test-account", "test-password"))
    monkeypatch.setattr(collector.KukaClient, "login", login)
    monkeypatch.setattr(collector.KukaClient, "ask", ask)
    assert kqa.main([*arguments, "--max-questions", "2"]) == 0
    before = {path: path.read_bytes() for path in output.parent.glob("qa*.md")}
    assert len(before) == 2
    for path in before:
        text = path.read_text(encoding="utf-8")
        assert "KQA" in text.splitlines()[0]
        assert "智能问答模式" in text
        assert "KRL编程模式" not in text
        record, = _saved_records(path)
        assert record.answer == ANSWER
        assert record.metadata["mode"] == "智能问答"
        assert record.metadata["robot_model"] == kqa.PROFILE.robot_model

    assert kqa.main(arguments) == 0
    assert sorted(asked) == [1, 2, 3]
    assert len(logins) == 2
    assert all(path.read_bytes() == content for path, content in before.items())
    assert len(list(output.parent.glob("qa*.md"))) == 3
    assert kqa.main(arguments) == 0
    assert sorted(asked) == [1, 2, 3]
    assert len(logins) == 2


def test_kqa_gap_insertion_preserves_existing_intro_and_labels_new_batches(tmp_path):
    questions = [collector.Question(number, f"检查{number}", f"如何检查项目{number}？")
                 for number in range(1, 4)]
    output = tmp_path / "qa.md"
    store = collector.CollectionStore(
        output, questions, batch_size=1, title=kqa.PROFILE.title, mode=kqa.PROFILE.mode,
    )
    metadata = {"mode": "智能问答", "robot_model": "intelligent_customer_service_robot"}
    store.save(questions[2], ANSWER, metadata)
    old_text = output.read_text(encoding="utf-8")
    old_text = old_text.replace("\n\n", "\n\n保留本地采集说明。\n\n", 1)
    output.write_text(old_text, encoding="utf-8")
    prefix = old_text.split("## 样本", 1)[0]
    store.save(questions[0], "第一条完整回答", metadata)
    store.save(questions[1], "第二条完整回答", metadata)
    assert output.read_text(encoding="utf-8").startswith(prefix)
    records = []
    for path in sorted(tmp_path.glob("qa*.md")):
        text = path.read_text(encoding="utf-8")
        assert text.startswith("# " + kqa.PROFILE.title + "\n")
        assert "智能问答模式" in text
        assert "KRL编程模式" not in text
        if path != output:
            assert "保留本地采集说明。" not in text
        records.extend(_saved_records(path))
    assert [record.question.id for record in records] == [1, 2, 3]
    assert records[-1].answer == ANSWER
    assert records[-1].metadata["robot_model"] == "intelligent_customer_service_robot"


def test_kqa_protocol_mismatches_drain_and_regenerate_serially(tmp_path, monkeypatch):
    """Regenerate answers serially after exhausting retries on content mismatches."""
    questions = [collector.Question(number, f"问题{number}", f"检查项目{number}")
                 for number in range(1, 16)]
    output = tmp_path / "qa.md"
    store = collector.CollectionStore(
        output, questions, title=kqa.PROFILE.title, mode=kqa.PROFILE.mode,
    )
    for question in questions[:10]:
        store.save(question, ANSWER, {"session_id": f"preserved-{question.id}"})
    before = {
        record.question.id: (record.question, record.answer, record.metadata)
        for record in _saved_records(output)
    }
    bad_stream, bad_saved = "stream-notice-" + "x" * 21, "persisted-notice-" + "y" * 11
    first_mismatch = threading.Event()
    initial_started = {number: threading.Event() for number in (11, 12)}
    fourteen_started = threading.Event()
    draining = threading.Event()
    both_failed = threading.Event()
    queued = set()
    original_warning = collector.LOG.warning

    def warning(message, *args, **kwargs):
        original_warning(message, *args, **kwargs)
        if "draining" in message:
            queued.add(args[0])
            draining.set()
            if queued == {13, 14}:
                both_failed.set()

    monkeypatch.setattr(collector.LOG, "warning", warning)
    lock = threading.Lock()
    sessions = {}
    attempts = Counter()
    fetches = Counter()
    generations = []
    active = set()
    prompts = {question.prompt: question.id for question in questions}

    def request(method, url, **kwargs):
        assert method == "POST"
        payload = kwargs["json"]
        if url.endswith("/api/session/saveOrUpdate"):
            with lock:
                session_id = f"conversation-{len(sessions) + 1}"
                sessions[session_id] = {}
            return _response({"sessionId": session_id})
        if url.endswith("/api/efs/stream"):
            number = prompts[payload["question"]]
            session_id = payload["sessionId"]
            with lock:
                attempts[number] += 1
                attempt = attempts[number]
                if attempt > 1 or number == 15:
                    assert not active, "Recovery and subsequent questions must be serial"
                active.add(session_id)
                sessions[session_id].update(number=number, attempt=attempt, uuid=payload["uuid"])
                generations.append((number, session_id, payload["uuid"]))
            assert payload["robotModel"] == kqa.PROFILE.robot_model
            if number in initial_started:
                initial_started[number].set()
            if number == 11:
                assert first_mismatch.wait(5)
            if number == 12:
                assert both_failed.wait(5), "Both unverified calls must drain before recovery"
            if number == 14 and attempt == 1:
                fourteen_started.set()
            return _response(answer=bad_stream if number in (13, 14) and attempt == 1 else ANSWER)
        if url.endswith("/api/check"):
            assert payload["content"] in (ANSWER, bad_stream)
            return _response({"status": True})
        assert url.endswith("/api/krl/selectQuestionInfo")
        session_id = payload["sessionId"]
        state = sessions[session_id]
        number, attempt = state["number"], state["attempt"]
        assert payload["uuid"] == state["uuid"]
        assert payload["requestId"] == session_id
        assert payload["question"] == payload["content"] == questions[number - 1].prompt
        fetches[number, attempt] += 1
        if number in (13, 14) and attempt == 1:
            assert all(event.wait(5) for event in initial_started.values())
            first_mismatch.set()
            if fetches[number, attempt] == 4:
                assert (fourteen_started if number == 13 else draining).wait(5)
                with lock:
                    active.remove(session_id)
            return _response({"answerContent": bad_saved})
        with lock:
            active.remove(session_id)
        return _response({"answerContent": ANSWER, "id": f"answer-{number}"})

    clients = []
    for _ in range(3):
        session = Mock()
        session.request.side_effect = request
        clients.append(collector.KukaClient(session, retry_delay=0, profile=kqa.PROFILE))
    asyncio.run(collector._collect_concurrently(clients, questions[10:], store, delay=0))

    order = [number for number, _, _ in generations]
    assert sorted(order[:3]) == [11, 12, 13]
    assert order[3:] == [14, 13, 14, 15]
    assert attempts == {11: 1, 12: 1, 13: 2, 14: 2, 15: 1}
    assert fetches[13, 1] == fetches[14, 1] == 4
    for number in (13, 14):
        first, second = [entry for entry in generations if entry[0] == number]
        assert first[1] != second[1] and first[2] != second[2]
    records = _saved_records(output)
    assert [record.question.id for record in records] == list(range(1, 16))
    assert all(record.answer == ANSWER for record in records)
    assert all((record.question, record.answer, record.metadata) == before[record.question.id]
               for record in records[:10])
    assert bad_stream not in output.read_text(encoding="utf-8")
    assert bad_saved not in output.read_text(encoding="utf-8")
