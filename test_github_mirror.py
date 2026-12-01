import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import github_mirror


def git(repo, *args):
    return subprocess.check_output(
        ['git', '-C', str(repo), *args], text=True, stderr=subprocess.PIPE,
    ).strip()


class MirrorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.upstream = self.root / 'upstream'
        self.upstream.mkdir()
        self.mirror = self.root / 'github.com' / 'owner' / 'repo'
        git(self.upstream, 'init', '-b', 'main')
        git(
            self.upstream, '-c', 'commit.gpgsign=false', '-c', 'user.name=Mirror Test',
            '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-m', 'Initial',
        )

    def sync(self, clone_url=None, *, prune=True):
        github_mirror.sync_bare_repo(
            self.root, 'owner', 'repo', clone_url or str(self.upstream), None, prune,
        )

    def test_initial_clone_mirrors_non_branch_refs(self):
        git(self.upstream, 'update-ref', 'refs/notes/mirror-test', 'HEAD')
        self.sync()
        self.assertEqual(
            git(self.mirror, 'rev-parse', 'refs/notes/mirror-test'),
            git(self.upstream, 'rev-parse', 'HEAD'),
        )

    def test_existing_bare_clone_updates_head_and_cleans_origin(self):
        self.mirror.parent.mkdir(parents=True)
        git(self.root, 'clone', '--bare', str(self.upstream), str(self.mirror))
        git(self.mirror, 'remote', 'set-url', 'origin',
            'https://x-access-token:old-test-token@github.com/owner/repo.git')
        git(self.upstream, 'branch', '-m', 'main', 'renamed')

        self.sync()

        self.assertEqual(git(self.mirror, 'remote', 'get-url', 'origin'), str(self.upstream))
        self.assertEqual(git(self.mirror, 'symbolic-ref', 'HEAD'), 'refs/heads/renamed')
        self.assertEqual(git(self.mirror, 'for-each-ref', '--format=%(refname)'), 'refs/heads/renamed')

    def test_failed_first_clone_leaves_no_destination_and_can_retry(self):
        with self.assertRaises(RuntimeError):
            self.sync(str(self.root / 'missing'))
        self.assertFalse(self.mirror.exists())
        self.assertEqual(list(self.mirror.parent.iterdir()), [])
        self.sync()
        self.assertTrue((self.mirror / 'HEAD').exists())

    def test_prune_false_preserves_deleted_ref(self):
        git(self.upstream, 'branch', 'extra')
        self.sync()
        git(self.mirror, 'config', 'fetch.prune', 'true')
        git(self.upstream, 'branch', '-D', 'extra')
        self.sync(prune=False)
        self.assertTrue(git(self.mirror, 'rev-parse', '--verify', 'refs/heads/extra'))


class GitCommandTests(unittest.TestCase):
    def test_auth_is_supplied_in_scoped_environment_only(self):
        command = ['git', 'ls-remote', 'https://github.com/owner/repo.git']
        with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1'}, clear=True):
            with patch.object(github_mirror.subprocess, 'Popen') as popen:
                process = popen.return_value.__enter__.return_value
                process.communicate.return_value = (None, None)
                process.returncode = 1
                with self.assertLogs(level='INFO') as logs:
                    with self.assertRaisesRegex(RuntimeError, 'Git command failed') as failure:
                        github_mirror.run_git(command, token='test-token')

        self.assertEqual(popen.call_args.args[0], command)
        env = popen.call_args.kwargs['env']
        self.assertEqual(env['GIT_CONFIG_COUNT'], '2')
        self.assertEqual(env['GIT_CONFIG_KEY_1'], 'http.https://github.com/.extraHeader')
        scheme, _, encoded = env['GIT_CONFIG_VALUE_1'].rpartition(' ')
        self.assertEqual(scheme, 'Authorization: Basic')
        self.assertEqual(base64.b64decode(encoded), b'x-access-token:test-token')
        self.assertNotIn('test-token', str(failure.exception))
        self.assertNotIn(env['GIT_CONFIG_VALUE_1'], str(failure.exception))
        self.assertNotIn('test-token', '\n'.join(logs.output))
        self.assertNotIn(env['GIT_CONFIG_VALUE_1'], '\n'.join(logs.output))

    def test_timed_out_command_is_terminated(self):
        with patch.object(github_mirror, 'GIT_TIMEOUT', 0.1):
            with self.assertRaisesRegex(RuntimeError, 'Git timed out'):
                github_mirror.run_git([sys.executable, '-c', 'import time; time.sleep(20)'])


class GitHubRequestTests(unittest.TestCase):
    def test_api_calls_set_a_socket_timeout(self):
        requests = [
            (github_mirror.github_request, ('https://api.github.com/example', None)),
            (github_mirror.detect_owner_type, ('owner', None)),
            (github_mirror.get_repo, ('owner', 'repo', None)),
        ]
        for request, args in requests:
            with self.subTest(request=request.__name__):
                with patch.object(github_mirror.urllib.request, 'urlopen',
                                  side_effect=TimeoutError) as urlopen:
                    with self.assertRaises(TimeoutError):
                        request(*args)
                self.assertEqual(urlopen.call_args.kwargs['timeout'], github_mirror.HTTP_TIMEOUT)
