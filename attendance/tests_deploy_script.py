"""ops/deploy.sh, run for real against a throwaway folder.

The deploy script changes the live payroll app, and until 7 Dec 2026 it had
never been run anywhere: its first run would have been on production. These
tests run the actual script. One scratch git repository stands in for the app
folder and another for GitHub, and recording stand-ins on PATH replace the
commands that reach outside them (sudo, systemctl, pip, python, curl, sleep).

What they pin is the order of events: nothing is backed up, pulled, migrated
or restarted unless the whole deploy can finish, and what gets deployed is the
commit the tests ran on.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from django.test import SimpleTestCase

SCRIPT = Path(__file__).resolve().parent.parent / 'ops' / 'deploy.sh'

# Each stand-in records its call in $CALLS instead of doing anything.
STUBS = {
    # `sudo -n -l` prints the rules in $SUDO_RULES, as the real one lists them.
    'sudo': '''
if [ "$1" = -n ] && [ "$2" = -l ]; then cat "$SUDO_RULES"; exit; fi
echo "sudo $*" >> "$CALLS"
case "$*" in *"${SUDO_FAILS_ON:-no such command}"*) exit 1 ;; esac
''',
    'systemctl': 'echo "systemctl $*" >> "$CALLS"; echo active',
    'pip': 'echo "pip $*" >> "$CALLS"',
    'python': 'echo "python $*" >> "$CALLS"',
    'curl': 'echo curl >> "$CALLS"; printf %s "${HTTP_CODE:-200}"; exit "${CURL_EXIT:-0}"',
    'sleep': ':',
}


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('bash') and shutil.which('git'),
                     'the deploy script is written for the Linux server')
class DeployScriptTests(SimpleTestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='deploy-test-')).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.app = self.tmp / 'app'
        self.dev = self.tmp / 'dev'
        self.calls = self.tmp / 'calls.log'
        self.rules = self.tmp / 'sudo-rules'
        stubs = self.tmp / 'bin'
        stubs.mkdir()
        for name, body in STUBS.items():
            (stubs / name).write_text('#!/bin/bash\n' + body.strip() + '\n')
            (stubs / name).chmod(0o755)
        self.env = {
            'PATH': f'{stubs}:{os.environ["PATH"]}', 'HOME': str(self.tmp),
            'DEPLOY_APP': str(self.app), 'CALLS': str(self.calls), 'SUDO_RULES': str(self.rules),
        }

        # GitHub (origin.git), a developer's clone (dev) and the server's app folder (app).
        self._git('init', '-q', '--bare', '-b', 'main', 'origin.git')
        self._git('init', '-q', '-b', 'main', 'dev')
        self._git('remote', 'add', 'origin', str(self.tmp / 'origin.git'), cwd=self.dev)
        (self.dev / 'ops').mkdir()
        (self.dev / 'ops' / 'backup_db.sh').write_text('#!/bin/bash\n')
        self.first = self._push('first version')
        self._git('clone', '-q', 'origin.git', 'app')
        (self.app / 'venv' / 'bin').mkdir(parents=True)
        (self.app / 'venv' / 'bin' / 'activate').write_text('')
        self.second = self._push('second version')  # on GitHub, not yet on the server

        self.backup = f'{self.app}/ops/backup_db.sh'
        self.rules.write_text(f'    (root) NOPASSWD: {self.backup}, /usr/bin/systemctl restart attendance\n')

    # -- helpers -----------------------------------------------------------

    def _env(self):
        """The caller's environment without anything that would point git or
        the script somewhere else. Under GitHub Actions GITHUB_SHA is set to
        the real repository's commit."""
        return {k: v for k, v in os.environ.items()
                if not k.startswith(('GIT_', 'GITHUB_', 'DEPLOY_'))} | {'HOME': str(self.tmp)}

    def _git(self, *args, cwd=None):
        cwd = Path(cwd or self.tmp).resolve()
        # A test never writes to a repository it did not make.
        self.assertTrue(cwd == self.tmp or self.tmp in cwd.parents, cwd)
        return subprocess.run(
            ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', *args],
            cwd=cwd, env=self._env(), check=True, capture_output=True, text=True).stdout.strip()

    def _push(self, message, branch='main'):
        (self.dev / 'version.txt').write_text(message + '\n')
        self._git('add', '-A', cwd=self.dev)
        self._git('commit', '-q', '-m', message, cwd=self.dev)
        self._git('push', '-q', 'origin', f'HEAD:{branch}', cwd=self.dev)
        return self._git('rev-parse', 'HEAD', cwd=self.dev)

    def _deploy(self, *args, **env):
        # A script that ignores DEPLOY_APP would act on the real app folder.
        self.assertIn('APP=${DEPLOY_APP:-', SCRIPT.read_text())
        return subprocess.run(['bash', str(SCRIPT), *args], env=self._env() | self.env | env,
                              capture_output=True, text=True, timeout=120)

    def _head(self):
        return self._git('rev-parse', 'HEAD', cwd=self.app)

    def _calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def _assert_stopped_untouched(self, run, *said):
        """Stopped, said why, and nothing was backed up, pulled or restarted."""
        self.assertNotEqual(run.returncode, 0, run.stdout)
        for text in said:
            self.assertIn(text, run.stderr)
        self.assertEqual(self._calls(), [])

    # -- the deploy --------------------------------------------------------

    def test_deploys_main_backup_first_restart_last(self):
        run = self._deploy()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self._head(), self.second)
        self.assertEqual(self._calls(), [
            f'sudo -n {self.backup}',
            'pip install -q -r requirements.txt',
            'python manage.py migrate --noinput',
            'python manage.py collectstatic --noinput -v0',
            'sudo -n systemctl restart attendance',
            'systemctl is-active attendance',
            'curl',
        ])
        self.assertIn('deploy OK', run.stdout)

    def test_deploys_the_commit_that_was_tested_not_a_later_one(self):
        self._push('third version, pushed while the tests for the second were running')
        self.assertEqual(self._deploy(GITHUB_SHA=self.second).returncode, 0)
        self.assertEqual(self._head(), self.second)

    def test_an_older_run_never_moves_the_server_backwards(self):
        self.assertEqual(self._deploy().returncode, 0)
        self.assertEqual(self._deploy(GITHUB_SHA=self.first).returncode, 0)  # an old job run again
        self.assertEqual(self._head(), self.second)

    def test_a_commit_that_is_not_on_main_is_refused(self):
        self._git('checkout', '-q', '-b', 'side', cwd=self.dev)
        side = self._push('not merged into main', branch='side')
        self._git('fetch', '-q', 'origin', 'side', cwd=self.app)  # the server has it; main does not
        self._assert_stopped_untouched(self._deploy(GITHUB_SHA=side), 'not on main')
        self.assertEqual(self._head(), self.first)

    def test_a_failed_backup_stops_it_before_the_pull(self):
        run = self._deploy(SUDO_FAILS_ON='backup_db.sh')
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self._calls(), [f'sudo -n {self.backup}'])
        self.assertEqual(self._head(), self.first)

    def test_a_dead_login_page_fails_the_deploy(self):
        for answer in ({'HTTP_CODE': '502'}, {'HTTP_CODE': '000', 'CURL_EXIT': '7'}):  # an error page; no answer at all
            with self.subTest(answer):
                run = self._deploy(**answer)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn('deploy FAILED', run.stderr)

    # -- the checks that come before anything is changed --------------------

    @unittest.skipIf(os.geteuid() == 0, 'root can write anywhere')
    def test_a_folder_it_cannot_write_stops_it_before_the_backup(self):
        locked = self.app / 'ops'
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        self._assert_stopped_untouched(self._deploy(), 'cannot write', str(locked))
        self.assertEqual(self._head(), self.first)

    @unittest.skipUnless(os.geteuid() == 0, 'only root can run it as someone other than the owner')
    def test_run_by_someone_other_than_the_folders_owner_it_stops(self):
        os.chown(self.app, 65534, 65534)  # nobody owns the app folder; root runs the deploy
        self._assert_stopped_untouched(self._deploy(), 'run this as nobody')

    @unittest.skipUnless(os.geteuid() == 0, 'only root can make a file belong to someone else')
    def test_a_file_that_belongs_to_someone_else_stops_it_before_the_backup(self):
        stray = self.app / 'left-by-another-user.txt'
        stray.write_text('')
        os.chown(stray, 65534, 65534)  # nobody
        self._assert_stopped_untouched(self._deploy(), 'do not belong', str(stray))
        self.assertEqual(self._head(), self.first)

    def test_sudo_that_would_ask_for_a_password_stops_it_before_the_backup(self):
        for rules in (
            '    (ALL : ALL) ALL\n',                         # the server on 7 Dec 2026
            f'    (root) NOPASSWD: {self.backup}\n',         # the restart would fail, after the migration
            f'    (root) NOPASSWD: {self.backup}, /usr/bin/systemctl restart attendance-new\n',
            '    (root) NOPASSWD: /usr/bin/systemctl restart attendance\n',
        ):
            with self.subTest(rules=rules.strip()):
                self.rules.write_text(rules)
                self._assert_stopped_untouched(self._deploy(), 'password-free sudo')
                self.assertEqual(self._head(), self.first)

    def test_password_free_sudo_for_everything_is_enough(self):
        self.rules.write_text('    (ALL : ALL) ALL\n    (ALL) NOPASSWD: ALL\n')
        self.assertEqual(self._deploy().returncode, 0)
        self.assertEqual(self._head(), self.second)

    def test_commits_made_on_the_server_stop_it_before_the_backup(self):
        (self.app / 'hotfix.txt').write_text('made on the server\n')
        self._git('add', '-A', cwd=self.app)
        self._git('commit', '-q', '-m', 'hotfix made on the server', cwd=self.app)
        hotfix = self._head()
        self._assert_stopped_untouched(self._deploy(), 'does not have', 'hotfix made on the server')
        self.assertEqual(self._head(), hotfix)

    def test_uncommitted_changes_on_the_server_stop_it(self):
        (self.app / 'version.txt').write_text('edited on the server\n')
        self._assert_stopped_untouched(self._deploy(), 'uncommitted changes', 'version.txt')

    def test_a_mistyped_option_does_not_deploy(self):
        self._assert_stopped_untouched(self._deploy('--chek'), 'unknown option')
        self.assertEqual(self._head(), self.first)

    def test_check_says_what_would_deploy_and_changes_nothing(self):
        run = self._deploy('--check')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(self.second[:7], run.stdout)
        self.assertEqual((self._calls(), self._head()), ([], self.first))
