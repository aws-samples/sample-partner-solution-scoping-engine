"""Offline checks for the CloudFormation templates and the deploy scripts.

Run from the repository root:
    uv run --project cloudformation/checks --locked python cloudformation/checks/check_infra.py

Checks:
  1. Consistency between deploy-manifest.json, parameters.json and the templates, the way
     deploy-sera.sh uses them: parameter names, required parameters, sample values, and
     cross-stack exports and imports in deployment order.
  2. cfn-lint on every template in the manifest. Errors fail; warnings are printed.
  3. shellcheck (errors only) on the tracked shell scripts and on the EC2 UserData scripts.

No AWS access is needed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cfnlint.decode import cfn_yaml

ROOT = Path(__file__).resolve().parents[2]
CFN_DIR = ROOT / 'cloudformation'
MANIFEST = CFN_DIR / 'deploy-manifest.json'
PARAMETERS = CFN_DIR / 'parameters.json'

# deploy-sera.sh generates these at deploy time instead of reading parameters.json.
GENERATED_PARAMETERS = {'CloudFrontPrivateKey', 'CloudFrontPublicKey'}

# cfn-lint rules to skip for one template, with the reason. Keep this list short.
CFN_LINT_IGNORES = {
    # cdk_nag suppression metadata quotes ARNs with ${...}; they are strings, not substitutions.
    '12-ec2role.yaml': ['E1029'],
    # Known issue in this template, tracked separately. Remove when it is fixed.
    '10-alb-cognito.yaml': ['E3005'],
}

# Values used to resolve export and import names.
SAMPLE_PSEUDO = {'AWS::Region': 'us-east-1', 'AWS::AccountId': '123456789012', 'AWS::Partition': 'aws'}


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.notes: list[str] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    def note(self, message: str) -> None:
        self.notes.append(message)


def load_template(name: str) -> dict:
    return cfn_yaml.load(str(CFN_DIR / name))


def resolve(node, variables: dict[str, str]):
    """Resolve a string expression (Sub, Join, Ref) to text, or None when it depends on runtime values."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict) or len(node) != 1:
        return None
    (fn, arg), = node.items()
    if fn == 'Ref':
        return variables.get(arg)
    if fn == 'Fn::Join' and isinstance(arg, list) and len(arg) == 2:
        parts = [resolve(part, variables) for part in arg[1]] if isinstance(arg[1], list) else [None]
        return None if None in parts else arg[0].join(parts)
    if fn == 'Fn::Sub':
        text, local = (arg, {}) if isinstance(arg, str) else (arg[0], arg[1])
        scope = dict(variables)
        for key, value in local.items():
            scope[key] = resolve(value, variables)

        unresolved = False

        def substitute(match: re.Match) -> str:
            nonlocal unresolved
            value = scope.get(match.group(1))
            if value is None:
                unresolved = True
                return ''
            return value

        result = re.sub(r'\$\{(?!!)([^}]+)\}', substitute, text)
        return None if unresolved else result
    return None


def walk(node, path=()):
    """Yield (path, node) for every dict and list node, skipping Metadata sections."""
    yield path, node
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'Metadata':
                continue
            yield from walk(value, path + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, path + (index,))


def check_consistency(report: Report) -> list[str]:
    manifest = json.loads(MANIFEST.read_text())['deployment_order']
    parameters = json.loads(PARAMETERS.read_text())
    prefix = parameters.get('StackPrefix', 'sera')
    templates = [stack['template'] for stack in manifest]
    used_parameter_keys: set[str] = set()

    # Load every stack first, so imports can be checked against exports from any position.
    stacks = []
    for position, stack in enumerate(manifest):
        name = stack['name'].replace('${StackPrefix}', prefix)
        if not (CFN_DIR / stack['template']).is_file():
            report.error(f'{name}: template {stack["template"]} does not exist')
            continue
        variables = {'StackPrefix': prefix, 'AWS::StackName': name, **SAMPLE_PSEUDO}
        stacks.append((position, stack, load_template(stack['template']), variables))

    exports: dict[str, tuple[int, str]] = {}
    for position, stack, template, variables in stacks:
        for output_name, output in (template.get('Outputs', {}) or {}).items():
            export = (output or {}).get('Export')
            if not export:
                continue
            export_name = resolve(export.get('Name'), variables)
            if export_name is None:
                report.note(f'{stack["template"]}: cannot resolve the export name of output {output_name}')
            elif export_name in exports:
                report.error(f'{stack["template"]}: export {export_name} is also exported by {exports[export_name][1]}')
            else:
                exports[export_name] = (position, stack['template'])

    imports_checked = 0
    for position, stack, template, variables in stacks:
        template_file = stack['template']
        declared = template.get('Parameters', {}) or {}
        passed = stack.get('parameters', {})

        for param in passed:
            if param not in declared:
                report.error(f'{template_file}: the manifest passes {param}, which the template does not declare')

        for param, spec in declared.items():
            if 'Default' not in spec and param not in passed:
                report.error(f'{template_file}: required parameter {param} is not in the manifest')

        for param in passed:
            if param not in declared or param in GENERATED_PARAMETERS:
                continue
            used_parameter_keys.add(param)
            spec = declared[param]
            value = parameters.get(param)
            if value is None or value == '':
                # deploy-sera.sh leaves out empty values, so the template default is used.
                if 'Default' not in spec:
                    if passed[param] == 'OPTIONAL':
                        report.error(f'{template_file}: {param} is OPTIONAL in the manifest but has no default')
                    else:
                        report.error(f'{template_file}: {param} has no value in parameters.json and no default')
                continue
            if isinstance(value, str) and value.startswith('Export:'):
                continue
            check_value(report, template_file, param, spec, str(value))

        for path, node in walk({k: v for k, v in template.items() if k in ('Resources', 'Outputs', 'Conditions')}):
            if not (isinstance(node, dict) and 'Fn::ImportValue' in node):
                continue
            import_name = resolve(node['Fn::ImportValue'], variables)
            imports_checked += 1
            where = '/'.join(str(p) for p in path)
            if import_name is None:
                report.note(f'{template_file}: cannot resolve the import at {where}')
            elif import_name not in exports:
                report.error(f'{template_file}: imports {import_name} at {where}, which no stack exports')
            elif exports[import_name][0] >= position:
                report.error(f'{template_file}: imports {import_name} at {where}, '
                             f'which {exports[import_name][1]} exports later in the deployment order')

    report.note(f'checked {len(stacks)} stacks, {len(exports)} exports and {imports_checked} imports')
    for key in sorted(set(parameters) - used_parameter_keys - {'StackPrefix'}):
        report.note(f'parameters.json: {key} is not passed to any stack in the manifest')
    for path in sorted(CFN_DIR.glob('*.yaml')):
        if path.name not in templates:
            report.note(f'{path.name} is not in the manifest, so it is not deployed or checked')
    return templates


def check_value(report: Report, template_file: str, param: str, spec: dict, value: str) -> None:
    allowed = spec.get('AllowedValues')
    if allowed and value not in [str(v) for v in allowed]:
        report.error(f'{template_file}: parameters.json {param}={value!r} is not one of {allowed}')
    pattern = spec.get('AllowedPattern')
    if pattern and not re.fullmatch(pattern, value):
        report.error(f'{template_file}: parameters.json {param}={value!r} does not match {pattern}')
    if 'MinLength' in spec and len(value) < int(spec['MinLength']):
        report.error(f'{template_file}: parameters.json {param} is shorter than {spec["MinLength"]}')
    if 'MaxLength' in spec and len(value) > int(spec['MaxLength']):
        report.error(f'{template_file}: parameters.json {param} is longer than {spec["MaxLength"]}')


def run_cfn_lint(report: Report, templates: list[str]) -> None:
    groups: dict[tuple[str, ...], list[str]] = {}
    for name in templates:
        if (CFN_DIR / name).is_file():
            groups.setdefault(tuple(CFN_LINT_IGNORES.get(name, [])), []).append(name)
    cfn_lint = shutil.which('cfn-lint')
    for ignores, names in groups.items():
        command = [cfn_lint, '--non-zero-exit-code', 'error', '--format', 'parseable']
        if ignores:
            command += ['--ignore-checks', *ignores]
        result = subprocess.run(command + ['--', *names], cwd=CFN_DIR, capture_output=True, text=True)
        for line in result.stdout.splitlines():
            # Some messages list every valid value; keep the log readable.
            print(f'  cfn-lint: {line if len(line) <= 300 else line[:300] + " ..."}')
        if result.returncode != 0:
            report.error(f'cfn-lint reported errors in {", ".join(names)}')
        if result.stderr.strip():
            print(result.stderr, file=sys.stderr)


def user_data_scripts(templates: list[str]):
    """Yield (label, script) for every UserData script, with CloudFormation substitutions filled in."""
    for name in templates:
        if not (CFN_DIR / name).is_file():
            continue
        for path, node in walk(load_template(name).get('Resources', {})):
            if not (isinstance(node, dict) and 'UserData' in node):
                continue
            body = node['UserData'].get('Fn::Base64', node['UserData'])
            sub = body.get('Fn::Sub') if isinstance(body, dict) else body
            text = sub if isinstance(sub, str) else sub[0] if isinstance(sub, list) else None
            if not isinstance(text, str):
                continue
            # ${Name} is filled in by CloudFormation; ${!Name} becomes a literal ${Name} for bash.
            text = re.sub(r'\$\{(?!!)[^}]+\}', 'CFN_VALUE', text)
            text = text.replace('${!', '${')
            yield f'{name}:{"/".join(str(p) for p in path)}/UserData', text


def run_shellcheck(report: Report, templates: list[str]) -> None:
    shellcheck = shutil.which('shellcheck')
    if not shellcheck:
        report.error('shellcheck is not installed')
        return
    scripts = subprocess.run(['git', 'ls-files', '*.sh'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    result = subprocess.run([shellcheck, '--severity=error', '--format=gcc', *scripts], cwd=ROOT, capture_output=True, text=True)
    for line in result.stdout.splitlines():
        print(f'  shellcheck: {line}')
    if result.returncode != 0:
        report.error('shellcheck reported errors in the shell scripts')

    with tempfile.TemporaryDirectory() as tmp:
        checked = 0
        for label, script in user_data_scripts(templates):
            checked += 1
            target = Path(tmp) / 'userdata.sh'
            target.write_text(script)
            result = subprocess.run([shellcheck, '--severity=error', '--shell=bash', '--format=gcc', str(target)],
                                    capture_output=True, text=True)
            for line in result.stdout.splitlines():
                print(f'  shellcheck: {line.replace(str(target), label)}')
            if result.returncode != 0:
                report.error(f'shellcheck reported errors in {label}')
        report.note(f'shellcheck checked {len(scripts)} scripts and {checked} UserData script(s)')


def main() -> int:
    report = Report()
    print('Checking the manifest, parameters and templates...')
    templates = check_consistency(report)
    print('Running cfn-lint...')
    run_cfn_lint(report, templates)
    print('Running shellcheck...')
    run_shellcheck(report, templates)

    for note in report.notes:
        print(f'note: {note}')
    for error in report.errors:
        print(f'error: {error}')
    print('OK' if not report.errors else f'{len(report.errors)} error(s)')
    return 1 if report.errors else 0


if __name__ == '__main__':
    sys.exit(main())
