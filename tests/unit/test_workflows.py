"""The CI workflows work in a public repository with free runners and only its own token.

Outside contributors open pull requests from forks: the agents' rules check, which wants an
agent's branch name and rules line, runs only for this repository's own branches. Every
pull request and every push to ``main`` is scanned for secrets, and the decision records
pass the same check CI runs on them. No workflow reads a secret other than the
``GITHUB_TOKEN`` GitHub gives every run.
"""
import importlib.util
import re
import unittest

from tests.support import ROOT

WORKFLOWS = ROOT / '.github' / 'workflows'


def workflow(name):
    return (WORKFLOWS / name).read_text(encoding='utf-8')


class WorkflowTests(unittest.TestCase):
    def test_the_agents_rules_check_skips_pull_requests_from_forks(self):
        text = workflow('agent-rules.yml')
        own_branches = 'github.event.pull_request.head.repo.full_name == github.repository'
        self.assertIn(f'    if: {own_branches}\n', text)

    def test_every_pull_request_and_push_to_main_is_scanned_for_secrets(self):
        text = workflow('secrets.yml')
        self.assertIn('  pull_request:\n', text)
        self.assertIn('  push:\n    branches: [main]\n', text)
        self.assertIn('uses: gitleaks/gitleaks-action@v2\n', text)
        # A public repository shows artifacts and comments to everyone: findings stay in the log.
        self.assertIn('GITLEAKS_ENABLE_UPLOAD_ARTIFACT: false\n', text)
        self.assertIn('GITLEAKS_ENABLE_COMMENTS: false\n', text)

    def test_images_are_published_only_from_main_and_release_tags(self):
        text = workflow('session-provider.yml')
        publish = text[text.index('\n  publish:\n'):]
        gate = ("    if: >-\n"
                "      github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/gw-')\n"
                "      || startsWith(github.ref, 'refs/tags/v')\n")
        self.assertIn(gate, publish)

    def test_no_workflow_reads_a_secret_but_the_runs_own_token(self):
        # In an expression, ${{ ... }} or an if:, every form: secrets.X, secrets['X'] and all
        # of them at once, toJSON(secrets).
        expression = re.compile(r'\$\{\{(.*?)\}\}|^\s*if:(.*)$', re.M)
        secret = re.compile(r'''\bsecrets\b(?:\.(\w+)|\[\s*['"](\w+)['"]\s*\])?''')
        for path in sorted(WORKFLOWS.glob('*.yml')):
            with self.subTest(workflow=path.name):
                for match in expression.finditer(path.read_text(encoding='utf-8')):
                    for used in secret.finditer(match.group(1) or match.group(2)):
                        name = used.group(1) or used.group(2)
                        self.assertEqual(name, 'GITHUB_TOKEN', used.group(0))

    def test_the_decision_records_pass_the_check_ci_runs(self):
        script = ROOT / '.github' / 'scripts' / 'check_adr.py'
        spec = importlib.util.spec_from_file_location('check_adr', script)
        check_adr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check_adr)
        errors, notes = check_adr.check(ROOT)
        self.assertEqual(errors, [])
        self.assertEqual(notes, [])


if __name__ == '__main__':
    unittest.main()
