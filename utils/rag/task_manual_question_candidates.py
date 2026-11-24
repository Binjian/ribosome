"""Extract operational questions with reviewable Markdown evidence."""
from __future__ import annotations

from collections import defaultdict
from itertools import chain
from pathlib import Path
import re

from .generate_program_rag_samples import SOURCE_HINT, question_key
from .generate_regular_object_samples import CATEGORY_BY_MANUAL, Source, good_label, html_rows, title
from .rag_evaluation_samples import plain


CATEGORY_NAMES = dict(CATEGORY_BY_MANUAL.values())
_SKIP_SECTION = re.compile(r'修订|目录|版本记录|安全说明|概述|概要|引言')
_LIST_PREFIX = re.compile(r'^\s*(?:[-*]\s+)?(?:\d+[.、)）]\s*)?')
_FIELD = re.compile(r'^([^：:]{2,55})[：:]\s*(\S.*?)\s*$')
_SETUP = re.compile(r'配置|设置|保存|分配|参数|信号|IO|总线|通道|端口|连接|编号|地址|变量|存储|选项|校正', re.I)
_CONDITION = re.compile(r'必须|需先|只有|才能|不得|不允许|范围内|需在|条件|前提')
_ACTION = re.compile(r'点击|单击|双击|勾选|重启|选择|输入|执行|调用|等待|切换|检查|读取|保存')
_IDENTIFIER = re.compile(r'^[A-Z][A-Z0-9_]*(?:\s*=|\s|$)', re.I)
_HEX = re.compile(r'\b0x[0-9a-f]+\b', re.I)
_HEX_PROMPTS = {
    '发送': '发送',
    '送信': '发送',
    '应答': '应答',
}
_CONTROL_FIELDS = {
    '格式': '的指令格式应如何写',
    '说明': '的参数如何填写',
    '举例': '的示例调用如何写',
}


def _context(source, line):
    return source.context(line).replace('\\_', '_')


def _table_candidates(source):
    """Read instruction tables and explicitly numbered variable mappings."""
    for table in re.finditer(r'<table\b[^>]*>.*?</table>', source.raw, re.S | re.I):
        first = source.raw.count('\n', 0, table.start()) + 1
        if not source.paths[first - 1] or _SKIP_SECTION.search(' '.join(source.paths[first - 1])):
            continue
        topic = _context(source, first)
        application = CATEGORY_NAMES[source.category]
        feature = ''
        template = ''
        for row in re.finditer(r'<tr\b[^>]*>.*?</tr>', table[0], re.S | re.I):
            cells, = html_rows(row[0])
            start = first + table[0].count('\n', 0, row.start())
            end = start + row[0].count('\n')
            if not cells:
                continue
            if len(cells) >= 3 and cells[1] == '功能' and good_label(cells[0]):
                feature = cells[0]
            if len(cells) == 1 and _IDENTIFIER.match(cells[0]) and '参数' in cells[0]:
                template = cells[0].split()[0]
                yield start, end, f'编写{application}作业时，{template}的调用格式是什么？', [cells[0]], 'instruction'
            if feature and cells[0] in _CONTROL_FIELDS and len(cells) > 1:
                question = f'编写{application}作业时，{feature}{_CONTROL_FIELDS[cells[0]]}？'
                facts = [value for value in cells[1:] if value and not re.fullmatch(r'参数\s*\d+', value)]
                yield start, end, question, facts, 'instruction'
            parameter = next((i for i, cell in enumerate(cells[:-1]) if re.fullmatch(r'参数\s*\d+', cell)), None)
            if template and parameter is not None:
                yield (start, end, f'编写{application}作业时，{template}的{cells[parameter]}应如何设置？',
                       [value for value in cells[parameter + 1:] if value], 'parameter')
            if source.category == 'tool_quick_change' and '实型变量' in topic:
                address = next((i for i, cell in enumerate(cells[:-1]) if re.fullmatch(r'4[6-7]\d', cell)), None)
                if address is not None:
                    yield (start, end, f'编写快换子作业时，实型变量{cells[address]}记录什么信息？',
                           [value for value in cells[address + 1:] if value], 'parameter')


def _line_candidates(source):
    mode = ''
    message = ''
    previous_label = ''
    for number, raw in enumerate(source.lines, 1):
        if raw.startswith('#'):
            mode = message = previous_label = ''
            continue
        if not raw.strip() or raw.lstrip().startswith(('<', '!', '|', '[')):
            continue
        headings = source.paths[number - 1]
        if not headings or not re.match(r'^\s*\d+', headings[0]) or _SKIP_SECTION.search(' '.join(headings)):
            continue
        topic = _context(source, number)
        line = _LIST_PREFIX.sub('', plain(raw))
        if len(line) > 700 or re.match(r'^(图|表(?:格)?)\s*[\d一二三四五六七八九]', line):
            continue

        # Anchor message-body facts to the request or response that governs them.
        direction = next((prefix for prefix in _HEX_PROMPTS if line.startswith(prefix)), None)
        hex_code = _HEX.search(line)
        if direction and hex_code:
            message = f'{_HEX_PROMPTS[direction]}报文{hex_code[0]}'
        if message and re.match(r'^消息体长度[：:]', line):
            value = _FIELD.fullmatch(line)
            if value:
                yield number, number, f'{topic}的{message}应填写多大的消息体长度？', [value[2].rstrip('；;')], 'parameter'
        elif message and re.match(r'^消息体(?:各字节|第\d|的第|均为|内容)', line):
            yield number, number, f'构造{topic}的{message}时，消息体应如何填充？', [line], 'configuration'

        # The plain-text vision examples annotate individual program instructions inline.
        mode_match = re.fullmatch(r'校正方式([\d、,， ]+)[：:]', line)
        if mode_match:
            mode = f'校正方式{mode_match[1]}'
        if mode and topic.endswith('作业拍照'):
            instruction = re.fullmatch(r'([A-Z][A-Z_\\#0-9.= /]{2,95})\s+([\u3400-\u9fff].{2,44})', line)
            if instruction and not re.match(r'^(?:L\d|NOP\b|END\b|RET\b)', instruction[1]):
                code, action = instruction[1].strip(), instruction[2].strip('；。')
                # A Chinese description followed by source addresses is not an instruction selector.
                if good_label(action, 45):
                    question = f'使用{mode}进行视觉作业拍照时，示例中哪条指令实现“{action}”？'
                    yield number, number, question, [code], 'instruction'

        field = _FIELD.fullmatch(line)
        if not field:
            previous_label = ''
            continue
        label, body = field[1].strip(), field[2].strip()
        if label in {'配置路径', '进入路径', '菜单路径', '设置路径', '操作路径', '路径'} and (
                '->' in body or '→' in body):
            target = previous_label or topic
            yield number, number, f'{target}应通过哪个菜单路径进入？', [body], 'configuration'
        elif label in {'功能描述', '功能说明'}:
            yield number, number, f'{topic}实现什么功能？', [body], 'instruction'
        elif good_label(label, 55) and (_SETUP.search(label) or _SETUP.search(body)) and (
                4 <= len(body) and not re.search(r'^(?:如下表|如下图|见图)\b', body)):
            if _CONDITION.search(body):
                question, kind = f'在{topic}中，设置“{label}”需要满足什么条件？', 'prerequisite'
            elif '存储位置' in label or '存放位置' in label:
                question, kind = f'执行{topic}时，“{label}”所指定的变量用于记录什么？', 'parameter'
            elif _ACTION.search(body):
                question, kind = f'操作{topic}时，如何完成“{label}”这一步？', 'procedure'
            else:
                question, kind = f'在{topic}中，“{label}”应如何设置？', 'configuration'
            yield number, number, question, [body], kind
        previous_label = label if good_label(label, 40) else ''


def manual_workflow_candidates(path: Path, category: str) -> list[dict]:
    """Return distinct operational prompts whose answers occur in the cited lines."""
    source = Source(path.parent, path, '')
    if source.category != category:
        raise ValueError(f'{path}: category is {source.category}, requested {category}')
    by_question = defaultdict(dict)
    candidates = chain(_table_candidates(source), _line_candidates(source))
    for start, end, question, facts, kind in candidates:
        evidence = plain('\n'.join(source.lines[start - 1:end]))
        references = tuple(dict.fromkeys(plain(fact) for fact in facts))
        prompt_key = question_key(question)
        if (not _refs_valid(references, evidence, prompt_key) or SOURCE_HINT.search(question)
                or len(question) > 180 or question.count('？') != 1):
            continue
        heading = ' / '.join(source.paths[start - 1])
        by_question[prompt_key].setdefault(references, dict(
            question=question, reference='\n'.join(references), line_start=start,
            line_end=end, kind=kind, heading=heading,
        ))
    return [next(iter(matches.values())) for matches in by_question.values() if len(matches) == 1]


def _refs_valid(references, evidence, prompt_key):
    return bool(references and all(
        reference and reference in evidence and (len(reference) < 3 or question_key(reference) not in prompt_key)
        for reference in references
    ))
