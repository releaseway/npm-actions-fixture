"""Offline checks for workload identity, fresh versions, and measurement validity."""
import json
from pathlib import Path
import runpy
import tempfile
import types
import unittest
from unittest.mock import patch
from io import BytesIO

ROOT = Path(__file__).resolve().parents[1]
benchmark = types.SimpleNamespace(**runpy.run_path(str(ROOT / 'scripts/benchmark.py')))


class BenchmarkTests(unittest.TestCase):
    def test_registry_request_matches_action_package_url_encoding(self):
        namespace = benchmark.metadata.__globals__
        payload = {'name': benchmark.NAMES[0], 'versions': {}}
        def read(request, timeout):
            self.assertEqual(request.full_url, 'https://registry.npmjs.org/%40releaseway%2Fnpm-actions-bench-a')
            self.assertEqual(timeout, 30)
            return BytesIO(json.dumps(payload).encode())

        with patch.dict(namespace, {'urlopen': read}):
            self.assertEqual(benchmark.metadata(benchmark.NAMES[0]), payload)

    def test_independent_roots_and_exact_consumer_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            version = '0.0.0-bench.123.1.1.serial'
            benchmark.prepare(root, version)
            manifests = [json.loads((root / 'benchmark/packages' / suffix / 'package.json').read_text()) for suffix in ('a', 'b', 'app')]
            self.assertNotIn('dependencies', manifests[0])
            self.assertNotIn('dependencies', manifests[1])
            self.assertEqual(manifests[2]['dependencies'], {manifest['name']: version for manifest in manifests[:2]})
            manifest = json.loads((root / 'package.json').read_text())
            self.assertEqual(manifest['workspaces'], ['benchmark/packages/*'])
            self.assertEqual(manifest['packageManager'], 'npm@12.2.3')

    def test_paired_trials_alternate_and_never_reuse_public_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            action = root / 'npm-action'
            action.mkdir()
            (action / 'toolchain.lock.json').write_text('{"npm":{"version":"12.2.0"}}')
            seen, counts, live = [], [], {name: {} for name in benchmark.NAMES}

            def read(name):
                return {'name': name, 'versions': live[name]}

            def run(args, cwd, env):
                workspace = json.loads((root / 'package.json').read_text())
                self.assertEqual(workspace['packageManager'], 'npm@12.2.0')
                manifest = json.loads((root / 'benchmark/packages/a/package.json').read_text())
                version, concurrency = manifest['version'], int(env['INPUT_PUBLISH-CONCURRENCY'])
                self.assertNotIn(version, seen)
                seen.append(version)
                counts.append(concurrency)
                rows = [{'name': name, 'version': version, 'status': 'completed', 'publication': 'published',
                         'timings': [{'phase': phase, 'status': 'completed', 'elapsedMs': duration} for phase, duration in [('npm-command', 100), ('public-check', 200)]]} for name in benchmark.NAMES]
                trial = Path(env['GITHUB_OUTPUT']).parent
                execution = trial / 'execution.json'
                legacy = trial / 'legacy.json'
                execution.write_text(json.dumps({'schema': 1, 'status': 'success', 'concurrency': concurrency, 'elapsedMs': 500, 'packages': rows}))
                legacy.write_text(json.dumps({'status': 'success', 'results': [{'name': name, 'version': version, 'state': 'published'} for name in benchmark.NAMES]}))
                Path(env['GITHUB_OUTPUT']).write_text(f'execution-report-path={execution}\nreport-path={legacy}\n')
                for name in benchmark.NAMES:
                    live[name][version] = {}
                return types.SimpleNamespace(returncode=0)

            result = benchmark.campaign(root, action, root / 'results', 2, {'run': '123', 'attempt': '1', 'candidate': 'a' * 40, 'fixture': 'b' * 40}, read, run)
            self.assertEqual(counts, [1, 2, 2, 1])
            self.assertEqual(len(set(seen)), 4)
            self.assertEqual(len(result['trials']), 4)
            self.assertEqual(result['trials'][0]['packages'][benchmark.NAMES[0]], {'npmCommandMs': 100, 'publicCheckMs': 200})
            with self.assertRaisesRegex(ValueError, 'already public'):
                benchmark.require_fresh(seen[0], read)

    def test_missing_or_noop_results_cannot_be_measured_as_fast_publication(self):
        with self.assertRaises(ValueError):
            benchmark.collect({'schema': 1, 'concurrency': 2, 'status': 'success', 'packages': []}, {'status': 'success'}, '0.0.0', 2)
        with self.assertRaises(ValueError):
            benchmark.require_fresh('0.0.0', lambda name: {'name': name, 'versions': None})

    def test_failure_preserves_partial_reports_and_stops_the_campaign(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            action = root / 'npm-action'
            action.mkdir()
            (action / 'toolchain.lock.json').write_text('{"npm":{"version":"12.2.0"}}')
            calls = []

            def run(args, cwd, env):
                calls.append(args)
                trial = Path(env['GITHUB_OUTPUT']).parent
                execution = trial / 'execution.json'
                execution.write_text('{"schema":1,"status":"failed"}')
                Path(env['GITHUB_OUTPUT']).write_text(f'execution-report-path={execution}\n')
                return types.SimpleNamespace(returncode=1)

            with self.assertRaisesRegex(RuntimeError, 'inspect preserved reports'):
                benchmark.campaign(root, action, root / 'results', 3,
                                   {'run': '123', 'attempt': '1', 'candidate': 'a' * 40, 'fixture': 'b' * 40},
                                   lambda name: {'name': name, 'versions': {}}, run)
            self.assertEqual(len(calls), 1)
            journal = json.loads((root / 'results/benchmark.json').read_text())
            self.assertEqual(journal['status'], 'failed')
            self.assertEqual(journal['failedTrial']['concurrency'], 1)
            self.assertEqual(journal['trials'], [])
            self.assertTrue((root / 'results/1-serial/execution-report-path.json').is_file())
            self.assertFalse((root / 'results/1-parallel').exists())


if __name__ == '__main__':
    unittest.main()
