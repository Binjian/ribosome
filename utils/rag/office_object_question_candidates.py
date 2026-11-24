"""Extract source-backed Object RAG questions from converted Office documents."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
import unicodedata

from .rag_evaluation_samples import plain


_CHINESE = re.compile(r'[\u3400-\u9fff]')
_SLIDE = re.compile(r'<!--\s*Slide number:\s*\d+\s*-->')
_SKIP_TOPIC = re.compile(
    r'目录|修订|更新日志|联系方式|版权|文件历次|文件编号|版本号|文件状态|保密等级|'
    r'revision(?: history| date)?|main changes|table of contents|contact us|copyright|all rights reserved',
    re.I,
)
_HEADER_CELL = re.compile(
    r'^(?:sn|no\.?|name|type|item|value|quantity|length|version|date|data|changes|details|content|'
    r'description|axis joint value|oil supply position|revision date|main changes|'
    r'名称|型号|参数|数值|序号|数量|日期|说明|版本|项目|内容|描述|'
    r'工艺设备|型号/系列|通讯协议|功能|备注|电机协议|编码器型号|驱动器型号|品牌)$',
    re.I,
)
_NON_ANSWER = re.compile(r'^(?:nan|n/?a|none|无|null|不适用|空白|[○〇□×√✓✕\-—/])$', re.I)
_NUMBER = re.compile(
    r'(?<![A-Za-z0-9._/])[-+−－±＋]?\d+(?:[.,．]\d+)*(?:\s*(?:[-–~～±×x]\s*[-+−－±＋]?\d+(?:[.,．]\d+)*))*'
    r'(?:\s*(?:°/s|°C|°|℃|％|%|mm(?:²|³)?|cm|kW|kVA|MPa|mA|kg(?:·m²)?|N·m|kN|Hz|rpm|'
    r'V(?:AC|DC)?|A|ms|s|min|m(?:/s[²2]?)?|h|μm|年|个月|小时|分钟|秒|吨|米|毫米|台|个|次|轴|件))?(?![A-Za-z0-9])',
    re.I,
)
_TABLE_SEPARATOR = re.compile(r'[:\-\s]+')
_DESIGN_FACTS = (
    ('新松机器人产品设计的品牌色可以通过哪些载体强制使用？', '通过产品表面喷涂、品牌LOGO等载体强制使用'),
    ('新松机器人产品造型语言的三个关键要素是什么？', '产品廓形、产品造型特征和细节特征'),
    ('新松机器人的辅助色可以单独出现吗？', '需与品牌色/形象色搭配使用，不得单独出现'),
    ('新松机器人产品中的品牌色和形象色分别是什么？',
     '品牌色：燃动红，通过产品表面喷涂、品牌LOGO等载体强制使用；\n形象色：质朴白，通过产品表面喷涂强制使用；'),
    ('新松重型机器人产品的红色与白色推荐占比是多少？', '重型品类 红：白 9：1'),
    ('新松轻型机器人产品的白色与红色推荐占比是多少？', '轻型品类 白：红 9：1'),
    ('新松3C品类机器人产品的白色与红色推荐占比是多少？', '3C品类 白：红 10：0'),
    ('新松预研品类机器人产品的白色与黑色推荐占比是多少？', '预研品类 白：黑 7：3'),
    ('新松机器人的峰脊造型语言源自哪两个设计意象？',
     '科学巨匠手中的“笔”和象征制造业发展基础的“钢梁”'),
    ('新松机器人开放的大面形体采用什么造型？', '开放的大面形体使用光束峰造型'),
    ('新松机器人规则闭合体块面选用哪种造型特征？', '在规则的闭合体块面上选择合中脊特征'),
    ('新松机器人二通连接结构的单脊、双脊分别适用于什么情况？',
     '单脊适用于关节内部空间要求较大结构，双脊适用于关节内部空间要求较小结构'),
    ('新松机器人固定观察窗的增强特征应放在什么位置？', '统一设计于窗的竖直边两侧'),
    ('新松机器人矩形开口配套盖板的四角特征应该如何布置？',
     '首选光束峰造型为四角细节增强特征，统一设计于矩形口沿的长边两侧'),
    ('新松机器人外观面需要较大面积的孔时，首选哪种孔型特征？', '对孔面积要求较大时，首选合中脊造型为孔型细节增强特征'),
    ('新松机器人外观面需要较小面积的孔时，首选哪种孔型特征？', '对孔面积要求较小时，首选钻石峰造型为孔型细节增强特征'),
    ('新松机器人外露支架应选用什么外观设计特征？', '支架特征为显著外露的支架，选用光束峰特征进行外观设计'),
    ('新松机器人的灯光外观应采用哪种造型特征？', '采用钻石峰特征进行外观设计，体现产品的科技和先锋感'),
    ('新松机器人产品标识由哪些部分组成？', '新松机器人产品标识由品牌LOGO与机器人子LOGO组成'),
    ('新松机器人产品竖直部件上的英文标识应如何定向？', 'LOGO布置应以“S”字母在上朝下布置'),
    ('新松机器人灰色品牌标识可以单独使用吗？', '灰色LOGO可单独使用，不必有跑道圆底色出现'),
    ('新松机器人柜体大面积装饰图形应该放在哪里，采用什么颜色？',
     '图案需布置在无LOGO的外观面，颜色为辅助色中的灰色RAL7040'),
    ('新松机器人按钮面板的功能性图标推荐采用什么颜色？', '颜色为辅助色中的黑色RAL9004'),
    ('新松机器人轻型物流纸箱非标识面使用什么装饰造型？', '选择“钻石峰”形态作为非LOGO面的装饰'),
    ('新松机器人小臂的外形选用哪种识别特征？', '机器人小臂造型使用合中脊特征设计形象'),
    ('新松机器人基座的外形选用哪种识别特征？', '机器人基座造型使用光束峰特征设计形象'),
)
_ENGLISH_PROFILE_FACTS = (
    ('Which countries are listed as locations of SIASUN subsidiaries or overseas regional centers?',
     'South Korea, Singapore, Thailand, Malaysia and Germany'),
    ('What design is used for the SIASUN industrial robot’s external emergency stop output?',
     'Dual-loop External emergency stop output'),
    ('How are products moved between stations in the ceramic bathroom accessory manufacturing example?',
     'Product transference between stations will be achieved through robots and conveyor lines'),
    ('What benefit does robotic glaze spraying provide in the ceramic bathroom accessory example?',
     'The glaze spraying process is all completed by robots, which effectively ensures products consistency and improves products quality.'),
    ('How do the robots maximize the usable kiln car area when loading products?',
     'automatically plan the placement position according to different kinds of the product model to maximize the use of the kiln car area'),
    ('How does MES support product traceability on the ceramic bathroom accessory production line?',
     'the production data of each station and link is recorded and uploaded in real time'),
    ('How does the warehouse example arrange different products in shipping order?',
     'Through dynamic caching, a wide range of products are converted into the order of the actual shipping requirements, and sorted out of the warehouse'),
)
_CASE_PROFILE_FACTS = (
    ('新松工业机器人支持哪些仿真与编程功能？', '支持用户场景的3D仿真，离线编程等功能'),
    ('如何避免新松机器人涂胶作业发生漏胶或堆胶？', '具备实时速度与涂胶量匹配，涂胶异常报警及展示功能'),
    ('新松机器人的涂胶快捷键支持哪些操作？', '快捷加热、排胶、填充等功能'),
    ('基于三维模型的新松免示教打磨系统有哪些功能？', '复杂三维曲线路径规划、工艺生成、视觉定位、自动打磨'),
    ('新松机器人激光焊方案采用什么信号传输方式？', '通过数字量模拟量信号控制，实现高效稳定的数据传输'),
    ('新松机器人激光焊方案可控制哪些关键设备？', '激光器、激光焊接头、送丝设备、水冷系统'),
)
_SAFETY_FACTS = (
    ('What is required of external power sources connected to the SIASUN robot control system during power isolation?',
     'be sure to cut off all external power sources to and in connection with the control system'),
    ('Which teach pendant controls are available for the program in automatic mode?',
     'the power-on, start, pause, and reset buttons on the teach pendant'),
    ('Which external controls operate the robot program in remote mode?',
     'the external power-on, start, pause, and reset buttons'),
    ('What happens to a running SIASUN robot if the safety gate opens in automatic mode?',
     'The robot will stop if the safety gate is opened.'),
    ('What position must the SIASUN robot’s three-way enabling switch be in before the robot can move?',
     'The robot can be operated only when the three-way switch is set to the middle position'),
    ('How should a worker verify the robot and peripherals are stopped before entering the safety fence?',
     'confirm if the robot or other devices are stopped and in a safe state by checking the state indicator LEDs or interfaces'),
    ('What should a worker confirm before leaving and closing the safety gate?',
     'Confirm if any persons are still in the safety fence before get out of and close the safety gate'),
    ('What work justifies entering the SIASUN robot safety fence?',
     'Do not enter the safety fence for any purposes other than teaching, maintenance or repair.'),
    ('What should a team establish during debugging if proper protections are absent?',
     'designate a restricted area and take adequate measures to prevent any persons from entering without authorization'),
    ('Which safety circuits are checked before putting the SIASUN robot system into use?',
     'Check if all emergency stop buttons, safety gate and other safety protection circuits functions normally.'),
)
_CURATED_FACTS = {
    '产品识别设计标准': _DESIGN_FACTS,
    'industrial robot BG Introduction': _ENGLISH_PROFILE_FACTS,
    '宣传（案例版）': _CASE_PROFILE_FACTS,
    'Robot Safety Manual': _SAFETY_FACTS,
}


def office_text(raw):
    """Normalize formatting while preserving the words and values in source."""
    text = plain(raw)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'\\([^\w\s])', r'\1', text)
    return text.replace('`', '').replace('\\_', '_').replace('\u200b', '').strip()


def _norm(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()


def _topic(value):
    return re.sub(r'^\s*(?:(?:第\s*)?\d+(?:\.\d+)*[.、)）\s]+|[-*▶]+\s*)',
                  '', office_text(value)).strip(' #：:')


def _subject(path):
    stem = re.sub(r'^\d{8}\s*|^(?:SR|SX)\d{6,}\s*[-_]?\s*', '', path.stem).strip('《》 ')
    model = re.search(r'(SR\d+[A-Z]?)-(\d+)-(\d+\.\d+)', stem)
    if model:
        return f'{model[1]}-{model[2]}/{model[3]}'
    stem = re.sub(r'[(（]\d+压缩版[)）]$|[（(][A-Z][-._]\d+[）)]$|'
                  r'(?:[-_ ]?(?:[A-Z][_.-]\d+|V\d+(?:\.\d+)+)|\s+\d{6})$', '', stem,
                  flags=re.I).strip('《》- ')
    return stem


def _headings(lines):
    headings = []
    parents = []
    slide = False
    slide_title = ''
    for raw in lines:
        line = raw.strip()
        match = re.match(r'^(#{1,6})\s+(.+)', line)
        if _SLIDE.fullmatch(line):
            slide = True
            slide_title = ''
        elif match:
            title = _topic(match[2])
            if title.lower() not in {'notes', ''}:
                level = len(match[1])
                parents = [(depth, h) for depth, h in parents if depth < level]
                parents.append((level, title))
        elif slide and not slide_title and line and not line.startswith(('!', '<', '|')):
            title = _topic(line)
            if (3 <= len(title) <= 48 and not re.search(r'[。；;：:!?！？]', title)
                    and re.search(r'[^\W\d_]', title)):
                slide_title = title
        headings.append(slide_title if slide else ' › '.join(h for _, h in parents))
    return headings


def _markdown_tables(lines):
    rows = []
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if line.startswith('|') and line.endswith('|'):
            columns = re.split(r'(?<!\\)\|', line[1:-1])
            rows.append((number, number, [office_text(cell) for cell in columns]))
        elif rows:
            yield rows
            rows = []
    if rows:
        yield rows


def _html_tables(lines):
    raw = '\n'.join(lines)
    for table in re.finditer(r'<table\b[^>]*>.*?</table>', raw, re.I | re.S):
        rows = []
        start = raw.count('\n', 0, table.start()) + 1
        for row in re.finditer(r'<tr\b[^>]*>(.*?)</tr>', table[0], re.I | re.S):
            first = start + table[0].count('\n', 0, row.start())
            last = first + row[0].count('\n')
            values = [office_text(cell) for cell in re.findall(
                r'<t[dh]\b[^>]*>(.*?)</t[dh]>', row[1], re.I | re.S)]
            rows.append((first, last, values))
        if rows:
            yield rows


def _label(value, limit=72):
    return bool(
        2 <= len(value) <= limit and re.search(r'[^\W\d_]', value)
        and not re.search(r'[。；;!?！？]|^https?://|@|\.png$|\.jpg$', value, re.I)
        and not _SKIP_TOPIC.search(value)
    )


def _table_facts(rows):
    headers = ()
    if len(rows) > 1 and any(rows[1][2]) and all(
            not cell or _TABLE_SEPARATOR.fullmatch(cell) for cell in rows[1][2]):
        headers = rows[0][2]
    specification = any(
        len(cells) == 6 and re.search(r'最大(?:动作)?速度|[运动作]{2}范围|moving speed|range of motion',
                                      ' '.join(cells), re.I)
        for _, _, cells in rows
    )
    group_labels = {}
    for index, (first, last, cells) in enumerate(rows):
        if any(_SKIP_TOPIC.search(cell) for cell in cells):
            if index < 3:
                return
            continue
        present = [(position, cell) for position, cell in enumerate(cells)
                   if cell and not _NON_ANSWER.fullmatch(cell)]
        if len(present) < 2 or all(_TABLE_SEPARATOR.fullmatch(cell) for _, cell in present):
            continue
        if specification and len(cells) == 6 and any(
                re.fullmatch(r'J[1-7]轴?', cells[column], re.I) for column in (1, 4)):
            # Specification slides have two independent three-column groups.
            for column in (0, 3):
                label, axis, value = cells[column:column + 3]
                if label and axis:
                    group_labels[column] = label
                if axis and value and column in group_labels:
                    yield first, last, f'{axis} {group_labels[column]}', value
            continue
        if index == 0 and headers:
            continue
        if (sum(bool(_HEADER_CELL.fullmatch(value)) for _, value in present) >= 2
                or (len(present) > 2 and present[0][1] == '控制器型号')):
            headers = cells
            continue
        label_pos, label = present[0]
        if re.fullmatch(r'\d{1,3}', label) and len(present) >= 3:
            label_pos, label = present[1]
        if (not _label(label) or _HEADER_CELL.fullmatch(label)
                or re.match(r'^V\d|^(?:figure|table|图|表)\s*\d', label, re.I)
                or label.lower() in {'model', '产品型号', 'configuration', 'parameter', '标准配置', '可选配置'}):
            continue
        answers = present[present.index((label_pos, label)) + 1:]
        for position, value in answers:
            header = headers[position] if position < len(headers) and index > 1 else ''
            if _HEADER_CELL.fullmatch(value) or re.match(r'^unnamed:|^\d+(?:\.\d+)+节', value, re.I):
                continue
            if header.lower() in {'序号', 'sn', 'no.'}:
                # A second numbering column starts a parallel table within the same row.
                break
            if len(answers) > 1 and not _label(header):
                continue
            key = f'{label} / {header}' if len(answers) > 1 and header != label else label
            yield first, last, key, value


def _configuration_facts(rows, headings):
    """Find fields on product rows by their unique assembly code."""
    fields = {'电柜类型', 'IO配置', '本体色号', '示教器线缆', '示教器', '包装类型', '产品状态', '焊接管线'}
    code_column, wanted = None, {}
    for first, last, cells in rows:
        heading = headings[first - 1]
        if not re.search(r'(?:小|大)负载产品', heading):
            continue
        if '新总成码' in cells:
            code_column = cells.index('新总成码')
            wanted = {i: name for i, name in enumerate(cells) if name in fields}
            continue
        if code_column is None or len(cells) <= code_column:
            continue
        code = cells[code_column]
        if not re.fullmatch(r'[A-Z][A-Z0-9]+-[A-Z0-9/.-]+-[A-Z0-9-]+', code):
            continue
        for index, field in wanted.items():
            if index < len(cells) and cells[index] and not _NON_ANSWER.fullmatch(cells[index]):
                yield first, last, f'{code} / {field}', cells[index]


def office_candidates(path: Path) -> list[dict]:
    """Return distinct questions with exact 1-based Markdown evidence spans."""
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    headings = _headings(lines)
    subject = _subject(path)
    language_probe = ''.join(lines)
    chinese = len(_CHINESE.findall(language_probe)) > len(language_probe) // 30
    choices = defaultdict(list)

    def add(question, reference, first, last, kind):
        reference = reference.strip()
        if (not 1 <= len(reference) <= 310 or not re.search(r'\w', reference)
                or not 12 <= len(question) <= 280 or not question.endswith(('？', '?'))
                or _NON_ANSWER.fullmatch(reference)):
            return
        if len(reference) > 2 and _norm(reference) in _norm(question):
            return
        evidence = office_text('\n'.join(lines[first - 1:last]))
        if reference not in evidence:
            return
        choices[_norm(question)].append(dict(
            question=question, reference=reference, line_start=first, line_end=last,
            kind=kind, heading=headings[first - 1],
        ))

    for marker, facts in _CURATED_FACTS.items():
        if marker not in path.stem:
            continue
        for question, exact in facts:
            line_count = exact.count('\n') + 1
            reference = office_text(exact)
            for first, _ in enumerate(lines, 1):
                last = first + line_count - 1
                if reference in office_text('\n'.join(lines[first - 1:last])):
                    add(question, reference, first, last, 'design' if facts is _DESIGN_FACTS else 'prose')
                    break

    for tables in (_markdown_tables, _html_tables):
        for table in tables(lines):
            facts = (_configuration_facts(table, headings) if '机器人产品配置清单' in path.stem
                     else _table_facts(table))
            for first, last, label, value in facts:
                heading = headings[first - 1]
                if _SKIP_TOPIC.search(heading):
                    continue
                section = heading.split(' › ')[-1]
                section = section if _label(section, 45) and section not in label and section not in subject else ''
                named = f'{subject}的{section.removeprefix("Sheet: ")}' if chinese and section else (
                    f'{subject} ({section})' if section else subject)
                question = (f'{named}中，“{label}”对应的规格或取值是什么？' if chinese else
                            f'What value is specified for “{label}” in {named}?')
                add(question, value, first, last, 'table')

    for number, raw in enumerate(lines, 1):
        if raw.lstrip().startswith(('|', '<', '#', '!', '[', '>')) or not raw.strip():
            continue
        line = _topic(raw)
        heading = headings[number - 1]
        if _SKIP_TOPIC.search(heading) or _SKIP_TOPIC.search(line[:24]) or not 12 <= len(line) <= 700:
            continue
        if re.search(r'https?://|\(#_Toc|\.png\b|\.jpg\b|@|^(?:图|表|figure|table)\s*[\d.\-]+|'
                     r'^(?:地址|电话|邮编|address)\s*[：:]|\b(?:telephone|fax|e-mail)\b',
                     line, re.I):
            continue
        match = re.fullmatch(r'([^:：]{2,66})[:：]\s*(.{2,300})', line)
        if match and _label(match[1]) and re.search(r'\w', match[2]) and not _SKIP_TOPIC.search(match[1]):
            label, value = (part.strip() for part in match.groups())
            question = (f'{subject}中的“{label}”具体指什么？' if chinese else
                        f'What is specified for “{label}” in {subject}?')
            add(question, value.strip(), number, number, 'field')
        for sentence in re.split(r'(?<=[。；;])\s*|(?<=\.)\s+(?=[A-Z])', line):
            if not 18 <= len(sentence) <= 280 or not re.search(r'[^\W\d_]', sentence):
                continue
            for match in _NUMBER.finditer(sentence):
                value = match[0].strip()
                if (len(value) < 2 or re.fullmatch(r'\d{1,2}', value)
                        or len(re.findall(re.escape(value), sentence)) != 1
                        or sentence[match.end():].startswith(('节', '章'))
                        or re.search(r'(?:section|chapter|figure|table)\s*$', sentence[:match.start()], re.I)):
                    continue
                left = sentence[max(0, match.start() - 58):match.start()].strip()
                right = sentence[match.end():match.end() + 58].strip()
                if not chinese:
                    if match.start() > 58 and ' ' in left:
                        left = left.split(' ', 1)[1]
                    if match.end() + 58 < len(sentence) and ' ' in right:
                        right = right.rsplit(' ', 1)[0]
                if len(left) + len(right) < 15:
                    continue
                masked = f'{left}〔空缺〕{right}' if chinese else f'{left} [blank] {right}'.strip()
                question = (f'{subject}提到“{masked}”，空缺处是什么？' if chinese else
                            f'What completes this statement about {subject}: “{masked}”?')
                add(question, value, number, number, 'value')

    return [candidates[0] for candidates in choices.values()
            if len({_norm(candidate['reference']) for candidate in candidates}) == 1]
