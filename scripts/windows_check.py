"""Fixed offline Windows checks. Run with the existing .venv-app Python."""
import argparse
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
# Whole modules except GroqSessionTests: that module also has socket tests.
CHECKS = (
    ('test_qt_window', ('test_qt_window',)),
    ('test_desktop_materials', ('test_desktop_materials',)),
    ('test_pdf_file_import', ('test_pdf_file_import',)),
    ('test_qt_pdf_materials', ('test_qt_pdf_materials',)),
    ('test_pdf_reference_cards', ('test_pdf_reference_cards',)),
    ('test_windows_job_observation', ('test_windows_job_observation',)),
    ('test_pdf_resource_job', ('test_pdf_resource_job',)),
    ('test_network_pairing_tls', ('test_network_pairing_tls',)),
    ('test_groq_session', tuple('test_groq_session.GroqSessionTests.' + name for name in (
        'test_default_without_key_consent_has_no_socket_or_local_fallback',
        'test_key_mask_no_repr_exception_or_traceback_leak_and_replacement_revokes',
        'test_key_load_delete_use_only_injected_store'))),
)
CHILD = '''import sys, unittest
class Counts(unittest.TextTestResult):
    passed = 0
    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1
suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:])
r = unittest.TextTestRunner(resultclass=Counts, verbosity=1).run(suite)
print('WINDOWS_CHECK_RESULT', r.passed, len(r.failures)+len(r.errors), len(r.skipped))
sys.exit(0 if r.wasSuccessful() else 1)
'''


def _app_environment():
    try:return importlib.util.find_spec('PySide6') is not None
    except Exception:return False


def refusal():
    # Unknown nonempty values fail closed; these variables must not enable hooks.
    if any(name.upper().startswith('LIVECUE_CLOUD_TEST_') and
           value.strip().lower() not in ('', '0', 'false', 'off', 'no')
           for name, value in os.environ.items()):
        return 'Refused: enabled LIVECUE_CLOUD_TEST_* bypass. Disable it before running.'
    if sys.platform != 'win32' or os.name != 'nt':
        return 'Refused: Windows is required; no checks were run.'
    if not _app_environment():
        return 'Refused: app environment required (PySide6 is not available); use .venv-app\\Scripts\\python.exe.'
    return None


def main(argv=None):
    reason = refusal()
    if reason:
        print(reason, file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='Opt-in UTF-8 report; an existing file is never overwritten')
    args = parser.parse_args(argv)
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(str(ROOT / part) for part in ('', 'tests', 'scripts'))
    env['QT_QPA_PLATFORM'] = 'offscreen'
    env['PYTHONIOENCODING'] = 'utf-8'
    (ROOT / '.work').mkdir(exist_ok=True)
    rows = ['Windows offline checks (.venv-app; no cloud bypass)',
            'MODULE | PASS | FAIL/ERROR | SKIP']
    details = []
    failed = False
    total_passed = 0
    for module, names in CHECKS:
        try:
            child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', CHILD, *names],
                                   cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   encoding='utf-8', errors='replace', timeout=300)
            counts = re.search(r'^WINDOWS_CHECK_RESULT (\d+) (\d+) (\d+)$', child.stdout, re.M)
            if counts and child.returncode in (0, 1):
                passed, errors, skipped = map(int, counts.groups())
                errors = max(errors, int(child.returncode != 0))
            else:
                passed, errors, skipped = 0, 1, 0
            if errors:
                details.append(module + '\n' + child.stdout + child.stderr)
        except (OSError, subprocess.TimeoutExpired):
            passed, errors, skipped = 0, 1, 0
            details.append(module + ': process unavailable or 300-second deadline exceeded')
        rows.append(f'{module} | {passed} | {errors} | {skipped}')
        total_passed += passed
        failed |= bool(errors)
    rows.extend(['', 'SKIP means unverified, not passed. Native Credential Manager reads are excluded.'])
    report = '\n'.join(rows + details) + '\n'
    print(report, end='')
    if args.output is not None:
        try:
            with args.output.open('x', encoding='utf-8', newline='\n') as output:
                output.write(report)
        except OSError:
            print('Report was not saved: choose a new writable file.', file=sys.stderr)
            return 2
    return 1 if failed else 0 if total_passed else 3


if __name__ == '__main__':
    raise SystemExit(main())
