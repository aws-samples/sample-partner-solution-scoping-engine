"""Tests for the code scanner that gates every diagram the model asks for."""

import pytest

from awslabs.aws_diagram_mcp_server.scanner import (
    check_dangerous_functions,
    count_code_metrics,
    get_fix_suggestion,
    scan_python_code,
    validate_syntax,
)

DIAGRAM = '''with Diagram("Web", show=False):
    ELB("lb") >> EC2("web") >> RDS("db")
'''


class TestSyntax:
    async def test_valid_code(self):
        assert await validate_syntax(DIAGRAM) == (True, None)

    async def test_reports_the_line_of_a_syntax_error(self):
        valid, message = await validate_syntax('x = 1\ndef f(:\n')

        assert valid is False
        assert message == 'Syntax error at line 2: invalid syntax'


class TestDangerousFunctions:
    @pytest.mark.parametrize('line,name', [
        ("exec('x = 1')", 'exec'),
        ("eval('1 + 1')", 'eval'),
        ("subprocess.run(['ls'])", 'subprocess.'),
        ("os.system('ls')", 'os.system'),
        ("os.popen('ls')", 'os.popen'),
        ("__import__('os')", '__import__'),
        ("pickle.loads(data)", 'pickle.loads'),
    ])
    def test_each_pattern_is_found_with_its_line_number(self, line, name):
        found = check_dangerous_functions(f'x = 1\n{line}\n')

        assert [(f['function'], f['line'], f['code']) for f in found] == [(name, 2, line)]

    def test_clean_code_has_no_matches(self):
        assert check_dangerous_functions(DIAGRAM) == []


class TestScan:
    async def test_a_plain_diagram_passes(self):
        result = await scan_python_code(DIAGRAM)

        assert (result.has_errors, result.syntax_valid, result.security_issues, result.error_message) == (False, True, [], None)

    async def test_syntax_errors_stop_the_scan(self):
        result = await scan_python_code('with Diagram(:\n')

        assert result.has_errors and not result.syntax_valid
        assert result.security_issues == []
        assert result.error_message == 'Syntax error at line 1: invalid syntax'

    @pytest.mark.parametrize('code,line', [
        ("import os\nos.system('ls')\n", 2),
        ("x = eval('1')\n", 1),
        ("exec('print(1)')\n", 1),
        ("import subprocess\nsubprocess.run(['ls'])\n", 2),
        ("import pickle\npickle.loads(b'')\n", 2),
    ])
    async def test_dangerous_code_is_blocked(self, code, line):
        result = await scan_python_code(code)

        assert result.has_errors and result.syntax_valid
        flagged = [i for i in result.security_issues if i.issue_type == 'DangerousFunctionDetection']
        assert flagged and all(i.severity == 'HIGH' and i.line == line for i in flagged)
        assert 'DangerousFunctionDetection' in result.error_message

    async def test_bandit_findings_are_included(self):
        result = await scan_python_code("import os\nos.system('ls')\n")

        assert {'B605', 'DangerousFunctionDetection'} <= {i.issue_type for i in result.security_issues}


class TestMetrics:
    async def test_counts_code_comment_and_blank_lines(self):
        metrics = await count_code_metrics('x = 1\n\n# note\ny = 2\n')

        assert (metrics.total_lines, metrics.code_lines, metrics.comment_lines, metrics.blank_lines) == (4, 2, 1, 1)
        assert metrics.comment_ratio == 25.0

    async def test_empty_code(self):
        metrics = await count_code_metrics('')

        assert (metrics.total_lines, metrics.code_lines, metrics.comment_ratio) == (0, 0, 0)


class TestFixSuggestions:
    def test_known_issue_types_have_specific_advice(self):
        assert 'ast.literal_eval()' in get_fix_suggestion({'issue_type': 'B307'})
        assert 'JSON' in get_fix_suggestion({'issue_type': 'B103'})

    def test_unknown_issue_types_get_the_generic_advice(self):
        assert get_fix_suggestion({'issue_type': 'B999'}).startswith('This is a security issue')
        assert get_fix_suggestion({}).startswith('This is a security issue')
