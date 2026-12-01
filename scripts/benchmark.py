"""Generate and measure fresh direct publications of two roots and one consumer."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import quote

REPOSITORY = 'releaseway/npm-actions-fixture'
NAMES = [f'@releaseway/npm-actions-bench-{suffix}' for suffix in ('a', 'b', 'app')]


def prepare(root, version, npm_version='12.2.3'):
    if not re.fullmatch(r'0\.0\.0(?:-bench\.[1-9][0-9]*\.[1-9][0-9]*\.[1-5]\.(?:serial|parallel))?', version):
        raise ValueError('invalid benchmark version')
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / 'package.json').write_text(json.dumps({'private': True, 'packageManager': f'npm@{npm_version}', 'workspaces': ['benchmark/packages/*']}) + '\n')
    policy = root / '.github/npm/packages.yml'
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text('schema: 1\npublish:\n  mode: direct\n  channels:\n    prerelease: benchmark\n')
    for name in NAMES:
        directory = root / 'benchmark/packages' / name.rsplit('-', 1)[1]
        directory.mkdir(parents=True, exist_ok=True)
        manifest = {'name': name, 'version': version, 'description': 'Releaseway publication benchmark; not for production use.',
                    'repository': {'type': 'git', 'url': f'git+https://github.com/{REPOSITORY}.git'},
                    'exports': './index.js', 'files': ['index.js'], 'publishConfig': {'access': 'public'}}
        if name == NAMES[-1]:
            manifest['dependencies'] = {dependency: version for dependency in NAMES[:2]}
        (directory / 'package.json').write_text(json.dumps(manifest, indent=2) + '\n')
        (directory / 'index.js').write_text('module.exports = "npm-actions-benchmark";\n')


def metadata(name):
    with urlopen(Request('https://registry.npmjs.org/' + quote(name, safe=''),
                         headers={'Accept': 'application/json'}), timeout=30) as response:
        return json.load(response)


def require_fresh(version, read=metadata):
    for name in NAMES:
        try:
            document = read(name)
        except HTTPError as error:
            if error.code == 404:
                raise ValueError(f'{name} is not publicly available; bootstrap and configure benchmark.yml first') from None
            raise
        if document.get('name') != name or not isinstance(document.get('versions'), dict):
            raise ValueError(f'invalid public metadata for {name}; bootstrap and configure benchmark.yml first')
        if version in document['versions']:
            raise ValueError(f'{name}@{version} is already public; benchmark trials must be fresh')


def collect(execution, legacy, version, concurrency):
    if execution.get('schema') != 1 or execution.get('concurrency') != concurrency:
        raise ValueError('candidate does not expose the expected execution contract')
    rows = execution.get('packages', [])
    expected = [(name, version, 'completed', 'published') for name in NAMES]
    if sorted((row['name'], row['version'], row['status'], row['publication']) for row in rows) != sorted(expected):
        raise ValueError('trial did not freshly publish every benchmark package')
    if execution.get('status') != 'success' or legacy.get('status') != 'success':
        raise ValueError('trial did not complete successfully')
    if sorted((row['name'], row['version'], row['state']) for row in legacy['results']) != sorted((name, version, 'published') for name in NAMES):
        raise ValueError('legacy publication results disagree with execution report')
    durations = {}
    for row in rows:
        timings = row['timings']
        for phase in ('npm-command', 'public-check'):
            selected = [timing for timing in timings if timing['phase'] == phase]
            if not selected or any(timing['status'] != 'completed' or timing['elapsedMs'] < 0 for timing in selected):
                raise ValueError(f'missing completed {phase} timing for {row["name"]}')
        durations[row['name']] = {
            'npmCommandMs': sum(item['elapsedMs'] for item in timings if item['phase'] == 'npm-command'),
            'publicCheckMs': sum(item['elapsedMs'] for item in timings if item['phase'] == 'public-check'),
        }
    return {'version': version, 'concurrency': concurrency, 'totalMs': execution['elapsedMs'], 'packages': durations}


def campaign(root, action, destination, rounds, identity, read=metadata, run=subprocess.run):
    if not 1 <= rounds <= 5:
        raise ValueError('rounds must be between 1 and 5')
    if not all(re.fullmatch(r'[1-9][0-9]*', identity[key]) for key in ('run', 'attempt')):
        raise ValueError('benchmark requires a GitHub run ID and attempt')
    toolchain = json.loads((action / 'toolchain.lock.json').read_text())
    npm_version = toolchain['npm']['version']
    destination.mkdir(parents=True, exist_ok=True)
    result = {'schema': 1, 'status': 'failed', 'candidate': identity['candidate'], 'fixtureCommit': identity['fixture'], 'nodeVersion': identity.get('node'),
              'runner': {key: os.environ.get(key) for key in ('RUNNER_OS', 'RUNNER_ARCH', 'ImageOS', 'ImageVersion')},
              'toolchain': toolchain, 'trials': []}
    (destination / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
    for round_index in range(1, rounds + 1):
        for concurrency in ([1, 2] if round_index % 2 else [2, 1]):
            label = 'serial' if concurrency == 1 else 'parallel'
            version = f'0.0.0-bench.{identity["run"]}.{identity["attempt"]}.{round_index}.{label}'
            result['activeTrial'] = {'version': version, 'concurrency': concurrency}
            (destination / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
            require_fresh(version, read)
            prepare(root, version, npm_version)
            trial = destination / f'{round_index}-{label}'
            trial.mkdir()
            env = {**os.environ, 'GITHUB_OUTPUT': str(trial / 'outputs'),
                   'GITHUB_STEP_SUMMARY': str(trial / 'summary.md'), 'GITHUB_WORKSPACE': str(root),
                   'GITHUB_ACTION_PATH': str(action), 'INPUT_PUBLISH-CONCURRENCY': str(concurrency)}
            # Scope this manual invocation to the benchmark; never inherit another action's selectors.
            for key in ('INPUT_RELEASE-COMMIT', 'INPUT_RELEASE-TAG', 'INPUT_ARTIFACTS-MANIFEST'):
                env.pop(key, None)
            completed = run(['node', str(action / 'dist/main.js')], cwd=root, env=env)
            outputs = {}
            if (trial / 'outputs').exists():
                outputs = dict(line.split('=', 1) for line in (trial / 'outputs').read_text().splitlines() if '=' in line)
            for name in ('execution-report-path', 'report-path', 'diagnostics-path'):
                if outputs.get(name):
                    shutil.copyfile(outputs[name], trial / f'{name}.json')
            if completed.returncode != 0:
                result['failedTrial'] = result.pop('activeTrial')
                (destination / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
                raise RuntimeError('benchmark publication failed; inspect preserved reports before any retry')
            measured = collect(json.loads((trial / 'execution-report-path.json').read_text()),
                               json.loads((trial / 'report-path.json').read_text()), version, concurrency)
            result['trials'].append(measured)
            result.pop('activeTrial', None)
            (destination / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
    result['status'] = 'success'
    (destination / 'benchmark.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    if len(sys.argv) == 4 and sys.argv[1] == 'prepare':
        prepare(Path(sys.argv[2]).resolve(), sys.argv[3])
        return
    if sys.argv[1:] != ['run']:
        raise ValueError('usage: benchmark.py prepare DIRECTORY VERSION | run')
    candidate = os.environ.get('ACTION_REF', '').lower()
    if not re.fullmatch('[a-f0-9]{40}', candidate):
        raise ValueError('action-ref must be a full candidate SHA')
    root = Path(os.environ['GITHUB_WORKSPACE']).resolve()
    action = (root / 'npm-action').resolve()
    if subprocess.check_output(['git', '-C', str(action), 'rev-parse', 'HEAD'], text=True).strip() != candidate:
        raise ValueError('checked-out candidate SHA mismatch')
    if '  publish-concurrency:' not in (action / 'action.yml').read_text() or '  execution-report-path:' not in (action / 'action.yml').read_text():
        raise ValueError('candidate must implement concurrency and execution reports')
    campaign(root, action, Path(os.environ['RUNNER_TEMP']) / 'npm-publication-benchmark',
             int(os.environ.get('BENCHMARK_ROUNDS', '3')),
             {'run': os.environ['GITHUB_RUN_ID'], 'attempt': os.environ['GITHUB_RUN_ATTEMPT'],
              'candidate': candidate, 'fixture': os.environ['GITHUB_SHA'],
              'node': subprocess.check_output(['node', '--version'], text=True).strip()})


if __name__ == '__main__':
    main()
