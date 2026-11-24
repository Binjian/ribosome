"""Draw additional program questions from explicit values and control flow."""
from __future__ import annotations

from collections import Counter, defaultdict
import re

from .generate_program_rag_samples import PARAMETER, SOURCE_HINT, plain, question_key, task_rows, topic_for


OUTPUT = re.compile(r"OUT\s*(DO\[\d+\]|OT#\d+|OG#\d+)\s*=?\s*([^\s;]+)\s*;?$")
WAIT = re.compile(r"WAIT\s+(.+?)\s+(T\s*=\s*\S+?)\s*;?$")
DELAY = re.compile(r"DELAY\s+(T\s*=\s*\S+?)\s*;?$")
CALL = re.compile(r"CALL\s+([A-Za-z_][\w.]*)\s*;?$")
MOTION = re.compile(r"(MOV[JLC]|LASERL|GLUEL|STUDJ|SPRL|FDSJ)\s*(PR?(?:\[\d+\]|\d+))")
MOTION_SETTING = re.compile(r"(VJ|VL|V|ACC|CNT)\s*=\s*([+-]?\d+(?:\.\d+)?)")
INPUT_IF = re.compile(r"IF\s+(?:DI\[\d+\]|IN#\d+)\s*==?\s*[01]")


def additional_task_questions(case):
    """Return questions about task facts that the base sampler does not target."""
    excerpt = case["references"][0]["excerpt"]
    evidence = plain(excerpt)
    rows = task_rows(excerpt)
    topic = topic_for(case).replace("的程序示例作业", "程序示例")
    codes = [row["code"] for row in rows]
    counts = Counter(codes)
    roles = [row["description"].strip("/ ;。；") for row in rows]
    role_counts = Counter(roles)
    movement_counts = Counter(match.groups() for code in codes if (match := MOTION.match(code)))
    loops = [code for code in codes if code.startswith("WHILE ")]
    input_blocks = [code for code in codes if INPUT_IF.fullmatch(code)]
    questions = {}

    def add(intent, prompt, *facts):
        question = f"在{topic}中，{prompt}？"
        quotes = list(dict.fromkeys(plain(fact) for fact in facts))
        key = question_key(question)
        if not quotes or any(not quote or quote not in evidence
                             or question_key(quote) in key for quote in quotes):
            return
        if len(question) <= 300 and question.count("？") == 1 and "?" not in question and not SOURCE_HINT.search(question):
            questions.setdefault(key, dict(question=question, expected_facts=quotes, intent=intent))

    def adjacent(index, directions=(-1, 1)):
        for offset in directions:
            target = index + offset
            if 0 <= target < len(codes):
                code = codes[target]
                if code and counts[code] == 1 and len(code) <= 55:
                    return f"“{code}”{'之后' if offset < 0 else '之前'}"
        return ""

    outputs = defaultdict(list)
    calls = []
    delay_count = sum(bool(DELAY.fullmatch(code)) for code in codes)
    for index, (code, role) in enumerate(zip(codes, roles, strict=True)):
        if output := OUTPUT.fullmatch(code):
            signal, state = output.groups()
            outputs[signal].append((code, state))
            where = adjacent(index)
            if where:
                add("output_value", f"{where}紧接的 OUT 指令把输出 {signal} 设成什么值", code)
            else:
                occurrence = len(outputs[signal])
                add("output_value", f"第{occurrence}次独立 OUT 写入 {signal} 时设置的值是什么", code)

        if delay := DELAY.fullmatch(code):
            where = adjacent(index, (1, -1))
            if where and (delay_count > 1 or not adjacent(index, (-1,))):
                add("delay_duration", f"{where}紧邻的 DELAY 指令把 T 设为什么值", delay[1])

        if CALL.fullmatch(code):
            calls.append(code)
            where = adjacent(index)
            if where:
                add("subprogram_target", f"{where}的 CALL 指令调用哪个子作业", code)

        if wait := WAIT.fullmatch(code):
            condition, timeout = wait.groups()
            signal = re.split(r"\s*[=<>]", condition, maxsplit=1)[0]
            where = adjacent(index)
            if where and counts[code] == 1:
                add("wait_condition", f"{where}的 WAIT 对 {signal} 检查什么状态，T 设为什么值", code)
            elif role and role_counts[role] > 1 and counts[code] == 1:
                add("wait_timeout", f"等待 {signal} 时采用什么状态判定及超时设置", condition, timeout)

        if code.startswith("IF "):
            condition, marker, action = code[3:].partition(" : ")
            if inline_output := OUTPUT.fullmatch(action):
                add("inline_action", f"满足判断 {condition} 时，IF 在同一行执行什么输出操作", action)
                add("inline_condition", f"行内输出 {inline_output[1]} 的附加指令由什么输入条件触发", condition)
            elif not marker and input_blocks == [code]:
                add("input_condition", "进入多行 IF 区间要满足哪项输入信号判定", code)

        if movement := MOTION.match(code):
            verb, point = movement.groups()
            if role_counts[role] == 1 and role in {"安全点", "接近点", "焊接起点", "焊接终点", "离开点"}:
                add("motion_target", f"到达{role}时使用什么运动指令及目标点", movement[0])
            if movement_counts[verb, point] > 1:
                continue
            # Compact laser examples omit spaces between consecutive assignments.
            parameters = {match[1].upper(): match[0] for match in PARAMETER.finditer(code)}
            parameters.update({match[1]: match[0] for match in MOTION_SETTING.finditer(code)})
            for names, label in (
                (("ACC", "CNT"), "ACC 和 CNT"),
                (("GUN", "PROGNO"), "GUN 和 PROGNo"),
                (("RCNO", "NEXTPROGNO", "GUNOPEN"), "RCNo、NEXTPROGNo 和 GUNOPEN"),
                (("INTERLOCK",), "互锁值 INTERLOCK"),
            ):
                if all(name in parameters for name in names) and len(parameters) > len(names):
                    add("motion_settings", f"用 {verb} 到达 {point} 时，{label}分别怎样设置",
                        *(parameters[name] for name in names))

    for signal, writes in outputs.items():
        if len(writes) > 1 and len({state for _, state in writes}) > 1:
            add("output_transitions", f"程序中各条独立 OUT 按出现顺序给 {signal} 设置了哪些值",
                *(code for code, _ in writes))

    # Adjacent output writes form a distinct sequence of channel/value pairs.
    index = 0
    while index < len(codes):
        start = index
        while index < len(codes) and OUTPUT.fullmatch(codes[index]):
            index += 1
        if index - start >= 2 and start and counts[codes[start - 1]] == 1 and len(codes[start - 1]) <= 55:
            add("output_block", f"“{codes[start - 1]}”之后，连续的 OUT 指令依次写入哪些通道和值",
                *codes[start:index])
        index = max(index, start + 1)

    if len(calls) > 1 and len(set(calls)) == len(calls):
        add("subprogram_order", "从上到下，各条 CALL 指令依次指定哪些子作业", *calls)

    if len(loops) == 1 and counts["ENDWHILE"] == 1:
        add("loop_condition", "WHILE 使用什么表达式作为循环条件", loops[0][6:])
        add("loop_boundary", f"“{loops[0]}”开启的循环区间由哪条指令显式结束", "ENDWHILE")
    if len(input_blocks) == 1 and counts["ENDIF"] == 1:
        add("conditional_boundary", f"“{input_blocks[0]}”开启的多行条件区间由哪条指令结束", "ENDIF")
    if counts["ENDIF"] == 1 and "ENDWHILE" in codes:
        closing_if, closing_loop = codes.index("ENDIF"), codes.index("ENDWHILE")
        span = codes[closing_if + 1:closing_loop]
        if (len(span) == 2 and DELAY.fullmatch(span[0]) and OUTPUT.fullmatch(span[1])):
            add("loop_tail", "结束 IF 区间后、结束循环前，程序依次执行什么延时和输出操作", *span)
    parsed = [code for code in codes if code]
    if len(parsed) >= 3 and parsed[0] == "NOP" and parsed[-1] == "END":
        add("program_boundaries", "所列程序开头和结尾分别使用什么标记指令", "NOP", "END")

    if case["category"] == "tracking":
        _tracking_questions(codes, add)
    return list(questions.values())


def _tracking_questions(codes, add):
    for code in codes:
        if read_speed := re.fullmatch(r"FL_GETV\s+(R\d+)\s+(F\d+)", code):
            add("tracking_speed_register", f"FL_GETV 为 {read_speed[2]} 通路读到的速度写入哪个变量",
                read_speed[1])
        if irq := re.fullmatch(r"IRQON\s+(LEV=\d+)\s+(OT#\d+=\d+)\s+(SUB\d+)", code):
            add("tracking_interrupt", f"IRQON 以什么监控输出判定触发 {irq[3]}，中断等级怎样设置", irq[2], irq[1])
        if offset := re.fullmatch(r"FL_MOVL\s+(VL=\w+)\s+(T=\w+)\s+(#\d+)", code):
            add("tracking_offset", f"编号为 {offset[3]} 的 FL_MOVL 如何给 VL 和 T 指定变量", offset[1], offset[2])
        if pursuit := re.fullmatch(r"GR_MOVP\s+(PR\d+)\s+(VL=\w+)\s+(T=\w+)", code):
            add("tracking_pursuit", f"GR_MOVP 追捕 {pursuit[1]} 时，VL 与 T 分别引用哪个变量",
                pursuit[2], pursuit[3])
