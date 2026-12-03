"""The trusted channel admits only main's own head or the commit a toolchain tag names."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
PUBLISHER = yaml.safe_load((ROOT / '.github/workflows/publish-lake-cache.yml').read_text())
STEP = next(s for s in PUBLISHER['jobs']['publish']['steps']
            if s.get('name') == 'Admit trusted-channel publication')


class TrustedAdmission(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # A local stand-in for https://github.com/<repo>, reached through git's URL rewriting.
        origin = self.root / 'origin'
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-C', str(origin)]
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(origin)], check=True)
        subprocess.run([*git, 'commit', '-q', '--allow-empty', '-m', 'one'], check=True)
        self.tagged = subprocess.run([*git, 'rev-parse', 'HEAD'], check=True,
                                     capture_output=True, text=True).stdout.strip()
        subprocess.run([*git, 'tag', '-a', '-m', 'release', 'v4.36.0'], check=True)
        subprocess.run([*git, 'tag', 'v4.35.0+patch1'], check=True)
        subprocess.run([*git, 'commit', '-q', '--allow-empty', '-m', 'two'], check=True)
        self.head = subprocess.run([*git, 'rev-parse', 'HEAD'], check=True,
                                   capture_output=True, text=True).stdout.strip()
        config = self.root / 'gitconfig'
        config.write_text(f'[url "{origin}"]\n\tinsteadOf = https://github.com/TauCetiProject/TauCeti\n'
                          '[protocol "file"]\n\tallow = always\n')
        self.env = {**os.environ, 'GIT_CONFIG_GLOBAL': str(config), 'GIT_CONFIG_NOSYSTEM': '1',
                    'TAUCETI_REPO': 'TauCetiProject/TauCeti', 'SOURCE_CANDIDATE': 'false',
                    'GITHUB_REF': 'refs/heads/main', 'GITHUB_SHA': self.head, 'EVENT': 'schedule'}

    def admit(self, **values):
        result = subprocess.run(['bash', '-c', STEP['run']], env={**self.env, **values},
                                capture_output=True, text=True)
        return result.returncode == 0

    def test_main_runs_publish_only_their_own_head(self):
        self.assertTrue(self.admit(REVISION=self.head, TAG=''))
        self.assertTrue(self.admit(REVISION=self.head, TAG='', EVENT='workflow_dispatch'))
        self.assertFalse(self.admit(REVISION=self.tagged, TAG=''))
        self.assertFalse(self.admit(REVISION=self.head, TAG='', EVENT='push'))
        self.assertFalse(self.admit(REVISION=self.head, TAG='', GITHUB_REF='refs/heads/Main'))
        self.assertFalse(self.admit(REVISION=self.head, TAG='', SOURCE_CANDIDATE='true'))

    def test_a_tag_run_publishes_exactly_the_commit_the_tag_names(self):
        for tag in ('v4.36.0', 'v4.35.0+patch1'):
            self.assertTrue(self.admit(REVISION=self.tagged, TAG=tag, EVENT='workflow_dispatch'), tag)
            self.assertFalse(self.admit(REVISION=self.head, TAG=tag, EVENT='workflow_dispatch'), tag)
        self.assertFalse(self.admit(REVISION=self.tagged, TAG='v4.37.0', EVENT='workflow_dispatch'))
        self.assertFalse(self.admit(REVISION=self.tagged, TAG='main-2026-11-28', EVENT='workflow_dispatch'))
        self.assertFalse(self.admit(REVISION=self.tagged, TAG='v4.36.0 x', EVENT='workflow_dispatch'))


if __name__ == '__main__':
    unittest.main()
