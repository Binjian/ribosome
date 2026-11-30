"""Macro expansion preserves controller values and distinguishes code from text."""

import pytest

from ribosome.application.process_macros import expand_process_macros


@pytest.mark.parametrize('dialect, register, motion', [
    ('rc4', 'R1', 'MOVL P2 VL=${TRAVEL_SPEED} ACC=${ACCELERATION}'),
    ('rc5', 'R[1]', 'MOVL P[2] V = ${TRAVEL_SPEED} ACC = ${ACCELERATION} FINE'),
])
def test_numeric_macros_expand_to_matching_controller_syntax(dialect, register, motion):
    validate_syntax = pytest.importorskip('treesitter4robotcode.dialects').validate_syntax
    template = (
        '#define TRAVEL_SPEED 12.5 // Linear travel speed\r\n'
        '#define ACCELERATION 60 // Motion acceleration\r\n'
        '#define OFFSET -0.25 // Tool offset\r\n\r\n'
        f'NOP\r\nSET {register} ${{OFFSET}}\r\n{motion}\r\nEND\r\n'
    )

    expanded = expand_process_macros(template)

    assert expanded == (
        f'NOP\r\nSET {register} -0.25\r\n'
        + motion.replace('${TRAVEL_SPEED}', '12.5').replace('${ACCELERATION}', '60')
        + '\r\nEND\r\n'
    )
    assert validate_syntax(expanded, dialect)['valid']


def test_comments_and_literals_are_untouched():
    code = (
        'NOP\n'
        '// Write ${UNCHANGED} and #define as literal text\n'
        'SET S[1] "${UNCHANGED}\n#define UNCHANGED 1 // Quoted text"\n'
        'END\n'
    )
    assert expand_process_macros(code) == code
    definition = '#define INITIAL_VALUE 0 // Initial register value\n'
    template = code.replace('NOP\n', 'NOP\nSET I[1] ${INITIAL_VALUE}\n')
    assert expand_process_macros(definition + template) == code.replace('NOP\n', 'NOP\nSET I[1] 0\n')


def test_job_file_macro_expansion_is_limited_to_the_instruction_section():
    template = (
        '#define INITIAL_VALUE 5 // Working register initial value\n'
        '#JOB\nCOMMENT "Quoted heading ${LITERAL}\n'
        '#INST\nNOP\nSET I[1] ${INITIAL_VALUE}\nEND\n'
        '#PARAM\n${POSITION_DATA}\n'
    )
    assert expand_process_macros(template) == (
        '#JOB\nCOMMENT "Quoted heading ${LITERAL}\n'
        '#INST\nNOP\nSET I[1] 5\nEND\n'
        '#PARAM\n${POSITION_DATA}\n'
    )


@pytest.mark.parametrize('template, message', [
    ('NOP\nSET I[1] ${MISSING}\nEND', 'Undefined process macro MISSING'),
    ('NOP\nSET I[1] ${VALUE\nEND', 'Malformed process macro reference'),
    ('#define VALUE 1\nNOP\nEND', 'Malformed process macro definition'),
    ('#define VALUE 1 //   \nNOP\nEND', 'Malformed process macro definition'),
    ('#define VALUE 1e3 // Description\nNOP\nEND', 'Malformed process macro definition'),
    ('#define VALUE 1 // One\n#define VALUE 2 // Two\nNOP\nEND', 'Duplicate process macro VALUE'),
    ('#define VALUE 1 // Description\nNOP\n// ${VALUE}\nEND', 'Unused process macro definitions: VALUE'),
    ('NOP\n#define VALUE 1 // Description\nEND', 'definitions must appear before the controller source'),
])
def test_invalid_templates_are_rejected(template, message):
    with pytest.raises(ValueError, match=message):
        expand_process_macros(template)
