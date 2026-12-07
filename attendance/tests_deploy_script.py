"""ops/deploy.sh, run for real against a throwaway folder.

The deploy script changes the live payroll app, and until 7 Dec 2026 it had
never been run anywhere: its first run would have been on production. These
tests run the actual script. One scratch git repository stands in for the app
folder and another for GitHub, and recording stand-ins on PATH replace the
commands that reach outside them (sudo, systemctl, pip, python, curl, sleep).

What they pin is the order of events: nothing is backed up, pulled, migrated
or restarted unless the whole deploy can finish, and what gets deployed is the
commit the tests ran on.

The script under test is the one that deploys production, so the harness does
not trust it to stay in the scratch folder. Every stand-in refuses to run
anywhere else, git included, and a refusal fails the test. Two tests at the
end check that the refusal works. It is a tripwire, not a sandbox: a script
that called /usr/bin/git by its full path, or deleted files with rm, would
not meet a stand-in at all.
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

# Every stand-in starts with this. A script that has wandered off (a hard-coded
# folder, a `cd` somewhere else) is stopped at its first command.
GUARD = '''
case "$PWD/" in
  "$SCRATCH"/*) ;;
  *) echo "GUARD: ${0##*/} was run outside the scratch folder, in $PWD" >> "$CALLS"; exit 97 ;;
esac
'''

# Each stand-in records its call in $CALLS instead of doing anything.
STUBS = {
    # `sudo -n -l` prints the rules in $SUDO_RULES, as the real one lists them.
    'sudo': '''
if [ "$1" = -n ] && [ "$2" = -l ]; then cat "$SUDO_RULES"; exit; fi
echo "sudo $*" >> "$CALLS"
case "$*" in *"${SUDO_FAILS_ON:-no such command}"*) exit 1 ;; esac
''',
    'systemctl': 'echo "systemctl $*" >> "$CALLS"; [ -z "${SERVICE_DOWN:-}" ] || { echo failed; exit 3; }; echo active',
    'pip': 'echo "pip $*" >> "$CALLS"',
    'python': 'echo "python $*" >> "$CALLS"',
    'curl': 'echo curl >> "$CALLS"; printf %s "${HTTP_CODE:-200}"; exit "${CURL_EXIT:-0}"',
    'sleep': ':',
    # The real git, but only for paths inside the scratch folder: no other
    # folder, no remote address, no repository named through the environment.
    'git': '''
if [ -n "${GIT_DIR:-}${GIT_WORK_TREE:-}" ]; then
  echo "GUARD: git was pointed elsewhere through GIT_DIR or GIT_WORK_TREE" >> "$CALLS"; exit 97
fi
for arg in "$@"; do
  path=${arg#--*=}
  case "$path" in
    *://* | *@*:*)
      echo "GUARD: git was given a remote address: $arg" >> "$CALLS"; exit 97 ;;
  esac
  case "$path" in
    */* | ..)
      case "$(realpath -m -- "$path")/" in
        "$SCRATCH"/*) ;;
        *) echo "GUARD: git was pointed outside the scratch folder: $arg" >> "$CALLS"; exit 97 ;;
      esac ;;
  esac
done
exec "$REAL_GIT" "$@"
''',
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
        self.stubs = self.tmp / 'bin'
        self.stubs.mkdir()
        for name, body in STUBS.items():
            (self.stubs / name).write_text('#!/bin/bash' + GUARD + body.strip() + '\n')
            (self.stubs / name).chmod(0o755)
        self.env = {
            'PATH': f'{self.stubs}:{os.environ["PATH"]}', 'HOME': str(self.tmp),
            'SCRATCH': str(self.tmp), 'REAL_GIT': shutil.which('git'),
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
        (self.app / 'venv' / 'bin' / 'activate').write_text('echo "source venv/bin/activate" >> "$CALLS"\n')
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

    def _run(self, script, *args, **env):
        return subprocess.run(['bash', str(script), *args], env=self._env() | self.env | env,
                              capture_output=True, text=True, timeout=120)

    def _deploy(self, *args, **env):
        # A script that ignores DEPLOY_APP is not run at all; one that leaves
        # the scratch folder some other way is stopped by the stand-ins.
        self.assertIn('APP=${DEPLOY_APP:-', SCRIPT.read_text())
        run = self._run(SCRIPT, *args, **env)
        self.assertNotIn('GUARD:', '\n'.join(self._calls()), run.stderr)
        return run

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

    WHOLE_DEPLOY = [
        'sudo -n {backup}',
        'source venv/bin/activate',
        'pip install -q -r requirements.txt',
        'python manage.py migrate --noinput',
        'python manage.py collectstatic --noinput -v0',
        'sudo -n systemctl restart attendance',
        'systemctl is-active attendance',
        'curl',
    ]

    def _whole_deploy(self):
        return [line.format(backup=self.backup) for line in self.WHOLE_DEPLOY]

    # -- the deploy --------------------------------------------------------

    def test_deploys_main_backup_first_restart_last(self):
        run = self._deploy()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self._head(), self.second)
        self.assertEqual(self._calls(), self._whole_deploy())
        self.assertIn('deploy OK', run.stdout)

    def test_deploys_the_commit_that_was_tested_not_a_later_one(self):
        self._push('third version, pushed while the tests for the second were running')
        self.assertEqual(self._deploy(GITHUB_SHA=self.second).returncode, 0)
        self.assertEqual(self._head(), self.second)

    def test_an_old_job_run_again_changes_nothing_and_restarts_nothing(self):
        self.assertEqual(self._deploy().returncode, 0)
        self.calls.unlink()
        run = self._deploy(GITHUB_SHA=self.first)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Nothing to deploy', run.stdout)
        self.assertEqual((self._calls(), self._head()), ([], self.second))

    def test_the_same_commit_again_runs_the_whole_deploy_again(self):
        # How a deploy that stopped after the pull gets finished.
        self.assertEqual(self._deploy().returncode, 0)
        self.calls.unlink()
        self.assertEqual(self._deploy(GITHUB_SHA=self.second).returncode, 0)
        self.assertEqual((self._calls(), self._head()), (self._whole_deploy(), self.second))

    def test_a_commit_that_is_not_on_main_is_refused(self):
        self._git('checkout', '-q', '-b', 'side', cwd=self.dev)
        side = self._push('not merged into main', branch='side')
        self._git('fetch', '-q', 'origin', 'side', cwd=self.app)  # the server has it; main does not
        self._assert_stopped_untouched(self._deploy(GITHUB_SHA=side), 'not on main')
        self.assertEqual(self._head(), self.first)

    def test_a_commit_the_server_cannot_reach_by_moving_forward_is_refused(self):
        # The server runs a commit that reached main through a merge. An old job
        # is run again for a commit on the other side of that merge.
        self._git('checkout', '-q', '-b', 'side', self.first, cwd=self.dev)
        (self.dev / 'side.txt').write_text('made on a branch\n')
        self._git('add', '-A', cwd=self.dev)
        self._git('commit', '-q', '-m', 'made on a branch', cwd=self.dev)
        on_the_server = self._git('rev-parse', 'HEAD', cwd=self.dev)
        self._git('checkout', '-q', 'main', cwd=self.dev)
        self._git('merge', '-q', '--no-ff', '-m', 'merge the branch', 'side', cwd=self.dev)
        self._git('push', '-q', 'origin', 'main', cwd=self.dev)
        self._git('fetch', '-q', 'origin', cwd=self.app)
        self._git('merge', '-q', '--ff-only', on_the_server, cwd=self.app)

        self._assert_stopped_untouched(self._deploy(GITHUB_SHA=self.second), 'cannot reach it')
        self.assertEqual(self._head(), on_the_server)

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

    def test_a_service_that_did_not_come_back_fails_the_deploy(self):
        run = self._deploy(SERVICE_DOWN='yes')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('deploy FAILED: attendance is not running', run.stderr)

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
        restart = '/usr/bin/systemctl restart attendance'
        for rules in (
            '    (ALL : ALL) ALL\n',                           # the server on 7 Dec 2026
            f'    (root) NOPASSWD: {self.backup}\n',           # the restart would fail, after the migration
            f'    (root) NOPASSWD: {self.backup}, {restart}-new\n',     # a different service
            f'    (root) NOPASSWD: {restart}\n',               # no backup
            f'    (root) NOPASSWD: {restart}, PASSWD: ALL\n',  # "ALL" here still asks for a password
            f'    (www-data) NOPASSWD: {self.backup}, {restart}\n',     # not as root
            f'    (rootless) NOPASSWD: {self.backup}, {restart}\n',     # nor as someone whose name starts with it
            f'    (root) NOPASSWD: {self.backup}, {restart}\n    (ALL : ALL) ALL\n',   # the last rule wins, and it asks
            f'    (root) NOPASSWD: ALL, !{restart}\n',                  # given, then taken away
            f'    (ALL) NOPASSWD: {self.backup}, /usr/bin/journalctl ALL\n',     # "ALL" as an argument is not ALL
        ):
            with self.subTest(rules=rules.strip()):
                self.rules.write_text(rules)
                self._assert_stopped_untouched(self._deploy(), 'password-free sudo')
                self.assertEqual(self._head(), self.first)

    def test_password_free_sudo_is_recognised_in_its_usual_shapes(self):
        restart = 'systemctl restart attendance'
        for rules in (
            f'    (root) NOPASSWD: {self.backup}, /usr/bin/{restart}\n',
            f'    (root) NOPASSWD: /bin/{restart}, {self.backup}\n',
            f'    (ALL : ALL) ALL\n    (root) NOPASSWD: {self.backup}\n    (root) NOPASSWD: /usr/bin/{restart}\n',
            f'    (ALL) SETENV: NOPASSWD: {self.backup}, /usr/bin/{restart}\n',
            '    (ALL : ALL) ALL\n    (ALL) NOPASSWD: ALL\n',
        ):
            with self.subTest(rules=rules.strip()):
                self.rules.write_text(rules)
                run = self._deploy('--check')
                self.assertEqual(run.returncode, 0, run.stderr)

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

    def test_git_failing_is_not_read_as_a_clean_folder(self):
        (self.app / '.git' / 'index').write_bytes(b'not an index')
        self._assert_stopped_untouched(self._deploy(), 'git cannot read')

    def test_a_mistyped_or_extra_option_does_not_deploy(self):
        for options in (['--chek'], ['--check', '--now'], ['', '--check'], ['']):
            with self.subTest(options=options):
                self._assert_stopped_untouched(self._deploy(*options), 'option')
                self.assertEqual(self._head(), self.first)

    def test_check_says_what_would_deploy_and_changes_nothing(self):
        run = self._deploy('--check')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(self.second[:7], run.stdout)
        self.assertEqual((self._calls(), self._head()), ([], self.first))

    # -- the harness itself --------------------------------------------------

    def test_a_script_that_leaves_the_scratch_folder_is_stopped_at_its_first_command(self):
        """A copy of the script with the app folder hard-coded. "Outside" here is
        the developer's clone, with the scratch folder narrowed to app/, so a
        failure of this test still touches nothing real."""
        hard_coded = self.tmp / 'deploy-hard-coded.sh'
        hard_coded.write_text(SCRIPT.read_text().replace(
            'APP=${DEPLOY_APP:-/home/ubuntu/attendance}', f'APP={self.dev}'))
        self.assertIn(f'APP={self.dev}\n', hard_coded.read_text())
        before = self._git('rev-parse', 'HEAD', cwd=self.dev)

        run = self._run(hard_coded, SCRATCH=str(self.app))

        self.assertNotEqual(run.returncode, 0, run.stdout)
        calls = self._calls()
        self.assertTrue(calls and all(line.startswith('GUARD:') for line in calls), calls)
        self.assertEqual(self._git('rev-parse', 'HEAD', cwd=self.dev), before)

    def test_the_git_stand_in_refuses_any_path_outside_the_scratch_folder(self):
        env = self._env() | self.env | {'SCRATCH': str(self.app)}
        git = str(self.stubs / 'git')
        outside = (
            ['-C', str(self.dev), 'status'],
            ['-C', '..', 'status'],
            [f'--git-dir={self.dev}/.git', 'log'],
            ['push', str(self.tmp / 'origin.git'), 'HEAD:refs/heads/from-the-server'],
            ['push', 'https://example.invalid/someone/repo.git', 'HEAD'],
            ['push', 'git@example.invalid:someone/repo.git', 'HEAD'],
        )
        for args in outside:
            with self.subTest(args=args):
                self.assertEqual(subprocess.run([git, *args], cwd=self.app, env=env, capture_output=True).returncode, 97)
        elsewhere = subprocess.run([git, 'status'], cwd=self.app, env=env | {'GIT_DIR': f'{self.dev}/.git'}, capture_output=True)
        self.assertEqual(elsewhere.returncode, 97)
        self.assertEqual(len(self._calls()), len(outside) + 1)
        inside = subprocess.run([git, 'rev-parse', 'HEAD'], cwd=self.app, env=env, capture_output=True, text=True)
        self.assertEqual(inside.stdout.strip(), self.first)
