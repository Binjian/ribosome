"""Shared single-question and batch Coding RAG for SIASUN SPF."""

import json
import os
import re
from dataclasses import dataclass, replace
from html import unescape
from pathlib import Path

from ollama import AsyncClient
from ribosome.ollama_config import OLLAMA_EMBED_HOST, OLLAMA_RAG_HOST, OLLAMA_TRUST_ENV
from ribosome.rag.generic import GenericRAGQueryResult, RAGEvidence
from treesitter4robotcode.dialects import normalize_dialect, validate_syntax

from .generic_rag_sources import GenericRAGIndexes, open_generic_rag


@dataclass(frozen=True)
class ManualReference:
    title: str
    target: str
    line: int


@dataclass(frozen=True)
class CodingRequest:
    prompt: str
    title: str | None = None
    source: ManualReference | None = None
    host_only: bool = False


BANK_HEADING = re.compile(r"^## ([0-9]{4}) (.+)$", re.MULTILINE)
BANK_SOURCE = re.compile(r"^资料依据\s*\[(.+?)\]\(<([^>\n]+)#L([0-9]+)>\)\s*$", re.MULTILINE)
SAMPLE_TAG = re.compile(r"^【样本([0-9]{4})｜")
COMMANDS = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]{2,}(?![A-Za-z0-9_])")


def _bank_sections(question_bank):
    bank = question_bank.read_text(encoding="utf-8")
    sections = list(BANK_HEADING.finditer(bank))
    for index, heading in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(bank)
        yield heading[1], heading[2], bank[heading.end():end]


def _parse_bank_request(key, title, body):
    ref = BANK_SOURCE.search(body)
    if ref is None:
        raise ValueError(f"Question {key} has no manual reference.")
    return CodingRequest(
        body[:ref.start()].strip(), f"样本{key}｜{title}", ManualReference(ref[1], ref[2], int(ref[3])),
        title.split("｜", 1)[0] == "离线接口",
    )


def load_coding_bank(question_bank: Path) -> dict[str, CodingRequest]:
    """Read the question bank once and index its requests in source order."""
    requests = {}
    for key, title, body in _bank_sections(question_bank):
        if key in requests:
            raise ValueError(f"Question {key} appears more than once in {question_bank.name}.")
        requests[key] = _parse_bank_request(key, title, body)
    if not requests:
        raise ValueError(f"No coding questions found in {question_bank}.")
    return requests


def load_coding_request(prompt, question_id, question_bank):
    """Load a bank entry by ID, or accept the user's prompt verbatim."""
    prompt = prompt.strip()
    supplied_id = str(question_id).strip() if question_id is not None else ""
    if prompt and supplied_id:
        raise ValueError("Set either PROMPT or QUESTION_ID.")
    if supplied_id and not re.fullmatch(r"[0-9]{1,4}", supplied_id):
        raise ValueError("QUESTION_ID must have one to four digits.")

    tag = SAMPLE_TAG.match(prompt)
    key = supplied_id.zfill(4) if supplied_id else tag[1] if tag else None
    if key is None:
        if not prompt:
            raise ValueError("Set PROMPT or QUESTION_ID to select a request.")
        return CodingRequest(prompt)

    for section_id, title, body in _bank_sections(question_bank):
        if section_id != key:
            continue
        request = _parse_bank_request(key, title, body)
        if prompt and prompt not in (request.prompt, body.strip()):
            # An edited or unrelated prompt can reuse the sample tag.
            return CodingRequest(prompt)
        return request
    if supplied_id:
        raise ValueError(f"Question {key} is absent from {question_bank.name}.")
    return CodingRequest(prompt)


def manual_path(source: ManualReference, question_bank: Path) -> Path:
    """Resolve the manual, including links from before the corpus move."""
    path = question_bank.parent / source.target
    if path.is_file():
        return path
    return question_bank.parent / source.target.removeprefix("../")


def manual_evidence(source, question_bank, *, prompt=""):
    if source is None:
        return ()

    path = manual_path(source, question_bank)
    lines = path.read_text(encoding="utf-8").splitlines()
    if not 1 <= source.line <= len(lines):
        raise ValueError(f"Manual anchor {source.line} lies outside {path.name}.")

    def clean(line):
        if line.lstrip().startswith("![]("):
            return ""
        line = re.sub(r"</p>\s*<p>", " | ", line, flags=re.IGNORECASE)
        line = re.sub(r"</?(?:table|tr|td|th|p)\b[^>]*>", "", line, flags=re.IGNORECASE)
        return unescape(line).strip()

    def format_annotations(rows):
        # Some manuals list names by position in a format table and number the descriptions.
        notes = []
        for index in range(len(rows) - 3):
            label, form, detail, description = rows[index:index + 4]
            if label != "格式" or detail != "说明" or not COMMANDS.match(form):
                continue
            fields = re.sub(r"[ \t]+=", "=", form).split()[1:]
            definitions = re.findall(r"<参数([0-9]+)>[：:]\s*([^|]+)", description)
            if definitions and [int(number) for number, _ in definitions] == list(range(1, len(fields) + 1)):
                pairs = "; ".join(f"{field.rstrip('=')} → {meaning.strip().rstrip('；')}"
                                  for field, (_, meaning) in zip(fields, definitions, strict=True))
                notes.append(f"{form.split()[0]} 参数按格式行次序对应说明 — {pairs}")
        return notes

    def excerpt(title, index, before, after):
        start = max(0, index - before)
        stop = min(len(lines), index + after + 1)
        stop = next(
            (row for row in range(index + 1, stop) if re.match(r"^#{1,6} ", lines[row])),
            stop,
        )
        rows = list(filter(None, (clean(line) for line in lines[start:stop])))
        text = "\n".join((*rows, *format_annotations(rows)))
        # Keep line 1-based source locations and bound each passage for generation.
        return RAGEvidence(
            "manual", text, f"{title} · {path.name} · Markdown L{start + 1}–L{stop}",
            {"source_file": str(path), "line_start": start + 1, "line_end": stop},
        )

    primary = excerpt(source.title, source.line - 1, before=15, after=115)
    commands = set(COMMANDS.findall(prompt))
    if commands:
        # In HTML tables the format label precedes the native command row.
        for index, line in enumerate(lines):
            if primary.metadata["line_start"] <= index + 1 <= primary.metadata["line_end"]:
                continue
            if commands.isdisjoint(COMMANDS.findall(line)):
                continue
            if not any("格式" in row for row in lines[max(0, index - 3):index + 1]):
                continue
            command = COMMANDS.match(clean(line))
            if command and command[0] in commands:
                manual_title = source.title.split(" · ", 1)[0]
                return primary, excerpt(manual_title + " · 指令格式", index, before=12, after=43)
    return (primary,)


def controller_dialect(request, configured=None):
    if configured:
        return normalize_dialect(configured)
    named = set(re.findall(r"(?<![A-Za-z0-9])RC[ -]?([45])(?![0-9])", request.prompt, re.I))
    if len(named) == 1:
        return "rc" + named.pop()
    if not named and request.source:
        profile = request.source.target.removeprefix("../").split("/", 1)[0]
        return {"code-docs.4.0": "rc4", "code-docs.5.0": "rc5"}.get(profile)
    return None


ANSWER_SECTIONS = {
    "prerequisites": "前置条件与作业资源",
    "source": "完整 SPF 程序",
    "parameters": "工艺参数与单位",
    "io": "I/O 与握手",
    "flow": "正常与异常流程",
    "verification": "验证步骤",
}
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["complete", "needs_input", "host_only"]},
        **{field: {"type": "string"} for field in (*ANSWER_SECTIONS, "message")},
    },
    "required": ["status", *ANSWER_SECTIONS, "message"],
    "additionalProperties": False,
}
CITATION_LABEL = re.compile(r"\[(E[0-9]+)\]")
INSTRUCTIONS = """
用中文编写新松机器人控制器作业。用户请求决定目标、点号、寄存器、I/O、动作顺序和显式数值。
编号摘录是资料，只能作为事实依据。题库首段手册摘录指定应用版本。区分用户明确指定的控制器型号、
根据题库资料目录选择的语法检查方言、应用手册修订版和技术包。使用题目指定版本的 SPF 语法。
优先采用指令参数定义解释模板。保留题述参数和值，按可核验的单位填写。必需且题目未给的值
应来自同一适用手册的明确示例。参数含义以指令定义为准，按定义中的参数顺序对应字段。
若缺少实现请求必不可少且无法从证据补齐的输入，将 status 设为 needs_input，在 message 中列出具体缺项，
其余字段填空字符串。若任务仅为上位机 C++ 离线接口调用，status 设为 host_only，在 message 说明理由。
成功时将 status 设为 complete，message 留空，按下列说明填写各字段。
- prerequisites 写示教点、坐标系、工艺文件、工具及作业前置条件，区分配置项和题目给定值。
- source 只写从 NOP 到 END 的新松指令，每行一条，不添加 Markdown 围栏、引用或解释。
  如果题目只指定若干指令或点位，就把这些指令包在 NOP 和 END 之间，不抄入模板的额外点位、
  回退动作、I/O 或工艺子作业。只把为运行该段确实必需的外部准备写入 prerequisites。
- parameters 写 Markdown 表格，逐项列出参数、值、单位、用途和来源「题目给定」或「手册示例」。
  用途应忠实于「参数按格式行次序对应说明」或指令定义，为每组手册值标注具体引用。
  示例量级来自手册时，标为「手册示例」，即使符号由题意决定。只有证据明确给出该字段的物理单位时
  才给出该单位。例如字段的定义只写「时间/距离」时，时间单位写「摘录未注明」，不推定为 ms 或 s。
  参数的符号规则可在表格后解释。
- io 只写属于所请求作业且有明确依据的 I/O、握手、超时和复位。若只请求运动附加工艺指令，
  简述其工艺功能，可以列出需现场确认的接口状态。
- flow 写代码中的正常执行步骤及有依据的异常处理。
- verification 写适用的点位、参数及联锁验证步骤。
其他字段写 Markdown 内容，不写章节标题或代码围栏。必要的外部准备写在 prerequisites。
引用以 [E1] 形式贴近支持的陈述，题库作业须引用首条指定手册摘录。仅当题目或引用明确给出时，
才写 I/O 地址、握手条件、超时时间、报警、停机和复位动作。避免从指令名称、模板调用或等待指令
推断工艺设备内部确认、超时报警或安全停机。回答要简洁，避免重复参数表与流程的内容。
"""


def ollama_coding_generator(client, model, dialect):
    async def generate(result, feedback=None):
        target = dialect.upper() if dialect else "由题目和手册确定"
        content = f"目标方言\n{target}\n\n手册摘录\n{result.context}\n\n作业请求\n{result.prompt}"
        if feedback:
            content += f"\n\n上一份回答未通过格式检查\n{feedback}\n请重新输出完整回答。"
        response = await client.chat(
            model=model,
            messages=[
                {"role": "system", "content": INSTRUCTIONS},
                {"role": "user", "content": content},
            ],
            format=ANSWER_SCHEMA,
            think=False,
            options={"temperature": 0, "num_ctx": 32768, "num_predict": 4096},
        )
        try:
            return json.loads(response["message"]["content"])
        except json.JSONDecodeError as exc:
            raise ValueError("请输出完整的 JSON 对象，程序换行使用 JSON 字符串转义。") from exc
    return generate


@dataclass(frozen=True)
class CodingAnswer:
    status: str
    markdown: str
    source: str | None = None
    validation: dict | None = None
    retrieval: GenericRAGQueryResult | None = None


def checked_answer(payload, result, *, pinned, dialect):
    if not isinstance(payload, dict):
        raise ValueError("请输出符合指定结构的 JSON 对象。")
    status = payload.get("status")
    if status in ("needs_input", "host_only"):
        body = payload.get("message")
        if (isinstance(body, str) and body.strip() and "```" not in body
                and set(CITATION_LABEL.findall(body)) <= result.citations.keys()):
            return CodingAnswer(status, body.strip(), retrieval=result)
        raise ValueError("请在 message 中提供说明并仅使用有效的引用编号。")

    sections = {field: payload.get(field) for field in ANSWER_SECTIONS}
    if status != "complete" or not all(
        isinstance(body, str) and body.strip() and "```" not in body for body in sections.values()
    ):
        raise ValueError("请填写全部六个字段，字段内容无需 Markdown 代码围栏。")
    table_separator = r"^\|(?:[ \t]*:?-{3,}:?[ \t]*\|)+[ \t]*$"
    if not re.search(table_separator, sections["parameters"], re.MULTILINE):
        raise ValueError("请在 parameters 字段提供 Markdown 参数表。")
    source = sections.pop("source").strip()
    lines = [line.strip() for line in source.splitlines() if line.strip()]
    if (len(lines) < 3 or lines[0] != "NOP" or lines[-1] != "END"
            or lines.count("NOP") != 1 or lines.count("END") != 1
            or not any(not line.startswith(("//", ";")) for line in lines[1:-1])
            or CITATION_LABEL.search(source)):
        raise ValueError("请提供从 NOP 到 END 的完整指令程序，并将引用移至代码块外。")
    labels = set(CITATION_LABEL.findall("\n".join(sections.values())))
    if not labels or not labels <= result.citations.keys() or (pinned and "E1" not in labels):
        raise ValueError("请在正文引用有效的证据编号，题库作业须引用 [E1]。")
    validation = validate_syntax(source, dialect) if dialect else None
    sections["source"] = f"```spf\n{source}\n```"
    markdown = "\n\n".join(f"#### {title}\n\n{sections[field].strip()}"
                           for field, title in ANSWER_SECTIONS.items())
    return CodingAnswer("complete", markdown, source, validation, result)


async def generate_coding_answer(request, rag, generate, *, evidence=(), dialect=None):
    if request.host_only:
        return CodingAnswer("host_only", "这是上位机 C++ 离线接口题，应用场景为接口库调用。")
    dialect = controller_dialect(request, dialect)
    retrieved = await rag.query(request.prompt)
    result = retrieved
    if evidence:
        # Generic RAG diagnostics refer to the indexes-only citation order.
        offset_labels = {label: f"E{number}" for number, label in
                         enumerate(retrieved.citations, start=len(evidence) + 1)}
        diagnostics = tuple(
            dict(entry, selected_label=offset_labels.get(entry.get("selected_label")))
            for entry in retrieved.diagnostics
        )
        result = replace(retrieved, evidence=(*evidence, *retrieved.evidence), diagnostics=diagnostics)
    if not result.evidence:
        return CodingAnswer("no_evidence", "未检索到相关的手册资料。", retrieval=result)

    feedback = None
    for _ in range(2):
        try:
            payload = await generate(result, feedback)
            return checked_answer(payload, result, pinned=bool(evidence), dialect=dialect)
        except ValueError as exc:
            feedback = str(exc)
    return CodingAnswer("invalid_answer", feedback, retrieval=result)


def coding_rag_config(root: Path) -> tuple[GenericRAGIndexes, str, str, str]:
    """Resolve published indexes and the configured embedding and generation models."""
    embed_model = os.getenv("OLLAMA_EMBED_MODEL") or "qwen3-embedding:8b"
    model = os.getenv("OLLAMA_RAG_MODEL") or os.getenv("OLLAMA_SUMMARY_MODEL")
    if not model:
        raise ValueError("Set OLLAMA_RAG_MODEL to enable coding answer generation.")
    embed_host = os.getenv("OLLAMA_EMBED_HOST") or OLLAMA_EMBED_HOST
    rag_host = os.getenv("OLLAMA_RAG_HOST") or OLLAMA_RAG_HOST

    def configured_path(variable, default=None):
        value = os.getenv(variable) or default
        return root / Path(value).expanduser() if value else None

    # The OCR namespace includes the corpus path in the original index checkout.
    indexes = GenericRAGIndexes.discover(
        (root / "db").resolve().parent, embed_model,
        object_index=configured_path("OBJECT_RAG_INDEX"),
        ocr_index=configured_path("OCR_RAG_INDEX"),
        mapping_dir=configured_path("OBJECT_RAG_MAPPING_DIR", "assets/coding_categories"),
        embed_host=embed_host, rag_host=rag_host,
    )
    return indexes, embed_host, rag_host, model


def open_coding_retriever(stack, indexes, *, embedder):
    """Open the coding-object and OCR retriever with a caller-owned embedding client."""
    return open_generic_rag(
        stack, indexes, embedder=embedder, expanded=False, joint_ranking=True,
        candidate_limit=16, max_context_chars=18_000,
    )


def open_coding_rag(stack, root):
    """Open retrieval and generation on their configured single-question hosts."""
    indexes, embed_host, rag_host, model = coding_rag_config(root)
    key = os.getenv("OLLAMA_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}

    def client(host):
        connection = AsyncClient(host=host, headers=headers, timeout=300, trust_env=OLLAMA_TRUST_ENV)
        stack.push_async_callback(connection.close)
        return connection

    rag = open_coding_retriever(stack, indexes, embedder=client(embed_host))
    return rag, client(rag_host), model
