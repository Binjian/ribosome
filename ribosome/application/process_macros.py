"""Named numeric parameters for generated RC4 and RC5 program templates."""

import re


PROCESS_MACRO_INSTRUCTIONS = (
    'When generating or adapting a task program, replace concrete configurable process values '
    'such as motion speed, acceleration, blending, wait timeouts and documented recipe settings '
    'with named template macros. Put each definition on its own line before the controller source, '
    'using `#define TRAVEL_SPEED_MM_S 100 // Linear travel speed in mm/s`. Use `${TRAVEL_SPEED_MM_S}` '
    'where the value belongs in an instruction. Names use uppercase ASCII letters, digits and '
    'underscores and start with a letter. Give each definition a short inline `// ` comment '
    'explaining its purpose and any documented units. Use only supported numeric values written '
    'as decimal integers or fractions. Define only macros used in the program. Keep different '
    'settings separate even if they have the same value. Preserve the instruction sequence, '
    'register use, operand syntax and documented values after expansion. Keep structural literals '
    'such as labels intact. Leave verbatim manual listings unchanged and identify unknown settings '
    'without assigning guessed values. '
    'These are template macros expanded before RC4 or RC5 validation.'
)

_NAME = r'[A-Z][A-Z0-9_]*'
_DIRECTIVE = r'^[ \t]*#[ \t]*(?i:define)'
_DEFINITION = re.compile(
    rf'[ \t]*#define[ \t]+(?P<name>{_NAME})[ \t]+'
    r'(?P<value>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?)[ \t]+//[ \t]+(?P<comment>[^\r\n]+)'
)
_DIRECTIVE_START = re.compile(_DIRECTIVE)
_SOURCE_TOKEN = re.compile(
    # Job metadata and saved position data are outside the instruction section.
    r'^[ \t]*#JOB[ \t]*\r?\n(?s:.*?)(?:^[ \t]*#INST[ \t]*\r?\n|\Z)|'
    r'^[ \t]*#PARAM[ \t]*(?:\r?\n|\Z)(?s:.*)\Z|'
    # Preserve quoted strings (including multiline strings) and both dialects' comments.
    r'//[^\n]*|;[^\n]*|! [^\n]*|"[^"]*(?:"|\Z)|'
    rf'(?P<directive>{_DIRECTIVE})|(?P<reference>\$\{{(?:(?P<name>{_NAME})\}})?)',
    re.MULTILINE,
)
_MAX_EXPANDED_CHARS = 1_048_576


def expand_process_macros(code: str) -> str:
    """Remove leading definitions and expand explicit numeric references in source.

    Plain programs pass through unchanged. Expansion skips quoted strings and comments.
    Malformed definitions or references raise ValueError. Locations in parsed output
    refer to the expanded controller source.
    """
    definitions: dict[str, str] = {}
    body = code
    if _DIRECTIVE_START.match(code.lstrip(' \t\r\n')):
        lines = code.split('\n')
        for index, line in enumerate(lines):
            if not line.strip(' \t\r'):
                continue
            if not _DIRECTIVE_START.match(line):
                body = '\n'.join(lines[index:])
                break
            definition = _DEFINITION.fullmatch(line.rstrip('\r'))
            if definition is None or not definition['comment'].strip():
                raise ValueError(
                    f'Malformed process macro definition on line {index + 1}. '
                    'Use #define NAME NUMBER // Purpose of the setting.'
                )
            name = definition['name']
            if name in definitions:
                raise ValueError(f'Duplicate process macro {name}.')
            definitions[name] = definition['value']
        else:
            raise ValueError('Process macro definitions must precede a program.')

    unused = set(definitions)
    expanded_size = len(body)
    maximum_size = max(len(code), _MAX_EXPANDED_CHARS)

    def replace(match: re.Match[str]) -> str:
        nonlocal expanded_size
        if match['directive'] is not None:
            raise ValueError('Process macro definitions must appear before the controller source.')
        if match['reference'] is None:
            return match[0]
        name = match['name']
        if name is None:
            raise ValueError('Malformed process macro reference. Use ${NAME}.')
        if name not in definitions:
            raise ValueError(f'Undefined process macro {name}.')
        unused.discard(name)
        value = definitions[name]
        expanded_size += len(value) - len(match[0])
        if expanded_size > maximum_size:
            raise ValueError('Expanded process macro source is too large.')
        return value

    expanded = _SOURCE_TOKEN.sub(replace, body)
    if unused:
        raise ValueError('Unused process macro definitions: ' + ', '.join(sorted(unused)) + '.')
    return expanded
