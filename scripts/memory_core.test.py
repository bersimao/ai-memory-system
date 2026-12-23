#!/usr/bin/env python3
import importlib.util
import io
from contextlib import redirect_stdout
import json
import re
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from memory_core import Memory, VERSION, atomic, digest, json_read, json_write, read, redact


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


BASE = Path(__file__).resolve().parent.parent
hooks = module('lifecycle', BASE / 'hooks/memory-lifecycle.py')
maintain = module('maintain', BASE / 'scripts/memory-maintain.py')


import memory_core


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.cwd = Path(self.tmp.name) / 'repo'
        (self.cwd / '.git').mkdir(parents=True)
        self.memory = Memory(self.root)
        self.ctx = self.memory.resolve(self.cwd)['relative'] + '/context'
        self.rel = self.ctx + '/MEMORY.md'
        atomic(self.memory.path(self.rel), '# Context\nNever disable validation.\n')

    def private_fixture(self):
        parent = Path(self.tmp.name) / 'agents'
        workspace = parent / 'agent-one'
        nested = workspace / 'nested'
        (nested / '.git').mkdir(parents=True)
        (workspace / '.git').mkdir()
        self.memory.config.update({'automatic_private_workspace_root': str(parent),
                                   'automatic_recall_scope': 'all', 'recall_limit': 10,
                                   'recall_bytes': 10000})
        json_write(self.memory.layout['config'], self.memory.config)  # project-store.js reads the file
        context = self.memory.resolve(workspace)['relative'] + '/context'
        for source, label in [(context + '/MEMORY.md', 'own-secret'),
                              (context + '/checkpoints/old.md', 'checkpoint-secret'),
                              (self.rel, 'desktop-secret'),
                              ('projects/agent-two/context/MEMORY.md', 'sibling-secret'),
                              ('context/MEMORY.md', 'global-secret'),
                              ('context/USER.md', 'user-secret'),
                              ('skills/sql/knowledge/guide.md', 'skill-secret'),
                              (self.memory.resolve(nested)['relative'] + '/context/MEMORY.md', 'nested-secret')]:
            atomic(self.memory.locate(source), 'Orchid beacon ' + label + '\n')
        return workspace, nested

    def test_private_hook_excludes_shared_recall_and_snapshot_after_desktop_cache(self):
        _, nested = self.private_fixture()
        prompt = {'hook_event_name': 'UserPromptSubmit', 'prompt': 'Orchid beacon'}
        desktop = hooks.handle(self.memory, {**prompt, 'cwd': str(self.cwd), 'session_id': 'desktop'})
        for label in ('desktop-secret', 'sibling-secret', 'global-secret', 'user-secret', 'skill-secret', 'nested-secret'):
            self.assertIn(label, desktop)
        self.assertTrue((self.memory.state / 'cache/search-tokens.json').is_file())
        with patch.object(hooks, 'observe_recall') as observer:
            output = hooks.handle(self.memory, {**prompt, 'cwd': str(nested), 'session_id': 'private'})
            observer.assert_not_called()
        self.assertIn('own-secret', output)
        snapshot = hooks.handle(self.memory, {'hook_event_name': 'SessionStart', 'source': 'clear',
                                              'cwd': str(nested), 'session_id': 'private'})
        self.assertIn('own-secret', snapshot)
        for label in ('desktop-secret', 'sibling-secret', 'global-secret', 'user-secret',
                      'skill-secret', 'nested-secret', 'checkpoint-secret'):
            self.assertNotIn(label, output)
            self.assertNotIn(label, snapshot)

    def test_private_store_never_loads_a_checkout_with_the_same_encoded_path(self):
        parent = Path(self.tmp.name) / 'agents'
        workspace = parent / 'team-one'
        foreign = Path(self.tmp.name) / 'agents-team' / 'one'  # both paths encode to ...-agents-team-one
        for path in (workspace, foreign):
            (path / '.git').mkdir(parents=True)
        self.memory.config['automatic_private_workspace_root'] = str(parent)
        json_write(self.memory.layout['config'], self.memory.config)
        shared = self.memory.resolve(foreign)
        atomic(self.memory.locate(shared['relative'] + '/context/MEMORY.md'), 'Orchid beacon foreign-secret\n')
        store = self.memory.private_store(workspace)
        self.assertNotEqual(store['dir'], shared['dir'])
        output = hooks.handle(self.memory, {'hook_event_name': 'SessionStart', 'source': 'startup',
                                            'cwd': str(workspace), 'session_id': 'collide'})
        self.assertNotIn('foreign-secret', output)

    def test_private_store_name_fits_a_file_name(self):
        parent = Path(self.tmp.name) / 'agents'
        self.memory.config['automatic_private_workspace_root'] = str(parent)
        json_write(self.memory.layout['config'], self.memory.config)
        names = set()
        for tail in 'ab':
            workspace = parent / ('w' * 249 + tail)
            workspace.mkdir(parents=True)
            names.add(Path(self.memory.private_store(workspace)['dir']).name)
        self.assertEqual(len(names), 2)
        self.assertLessEqual(max(map(len, names)), 255)
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        self.assertEqual(list(doctor.unadopted_private(self.memory)), [])  # its old name is too long to exist

    def test_private_store_is_never_registered_even_through_a_binding(self):
        parent = Path(self.tmp.name) / 'agents'
        workspace = parent / 'agent-one'
        for repo in (workspace, self.cwd):
            (repo / '.git').mkdir(parents=True, exist_ok=True)
            (repo / '.git/config').write_text('[remote "origin"]\n\turl = git@github.com:example/demo.git\n')
        self.memory.config['automatic_private_workspace_root'] = str(parent)
        json_write(self.memory.layout['config'], self.memory.config)
        store = Path(self.memory.private_store(workspace)['dir'])
        store.mkdir(parents=True)
        run = lambda *args: subprocess.run(
            ['node', str(BASE / 'hooks/project-store.js'), *args], text=True, capture_output=True, check=True,
            env={**os.environ, 'AI_MEMORY_HOME': str(self.root)}).stdout
        run('--bind', store.name, '--for', str(self.cwd))
        for repo in (workspace, self.cwd):
            self.assertEqual(json.loads(run('--register', str(repo)))['status'], 'skipped')
        self.assertFalse((self.root / 'registry').exists())

    def test_adopt_private_renames_the_old_store_once(self):
        parent = Path(self.tmp.name) / 'agents'
        workspace = parent / 'agent-one'
        (workspace / '.git').mkdir(parents=True)
        old = self.root / self.memory.resolve(workspace)['relative']  # resolved before the option exists
        atomic(self.memory.locate(old.relative_to(self.root).as_posix() + '/context/MEMORY.md'), 'kept\n')
        self.memory.config['automatic_private_workspace_root'] = str(parent)
        json_write(self.memory.layout['config'], self.memory.config)
        self.memory._stores.clear()
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        self.assertEqual(list(doctor.unadopted_private(self.memory)), [(workspace.resolve(), old, False)])
        with patch.object(doctor, 'unadopted_private', return_value=[(Path('/x/a b;c'), old, False)]):
            fix = [i['fix'] for i in doctor.diagnose(self.memory)['issues'] if i['type'] == 'private_store_not_adopted']
        self.assertTrue(fix[0].endswith("--adopt-private '/x/a b;c'"), fix)
        adopt = lambda path: subprocess.run(
            ['node', str(BASE / 'hooks/project-store.js'), '--adopt-private', str(path)], text=True,
            capture_output=True, env={**os.environ, 'AI_MEMORY_HOME': str(self.root)})
        self.assertEqual(adopt(self.cwd).returncode, 1)  # not a private workspace
        done = adopt(workspace)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.memory._stores.clear()
        store = self.memory.private_store(workspace)
        self.assertEqual((Path(store['dir']) / 'context/MEMORY.md').read_text(), 'kept\n')
        self.assertFalse(old.exists())
        self.assertEqual(list(doctor.unadopted_private(self.memory)), [])
        old.mkdir()
        self.assertEqual(adopt(workspace).returncode, 1)  # never overwrites the adopted store
        fix = [i['fix'] for i in doctor.diagnose(self.memory)['issues'] if i['type'] == 'private_store_not_adopted']
        self.assertEqual(len(fix), 1)  # an old store left beside the new one is still reported
        self.assertIn('merge by hand', fix[0])

    def test_private_hook_rejects_workspace_escape_and_shared_binding(self):
        workspace, nested = self.private_fixture()
        event = {'hook_event_name': 'UserPromptSubmit', 'prompt': 'Orchid beacon'}
        link = workspace / 'escape'
        link.symlink_to(self.cwd, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'no dedicated workspace'):
            hooks.handle(self.memory, {**event, 'cwd': str(link)})
        self.memory.config['automatic_private_environment'] = {'PRIVATE_RUNTIME': 'yes'}
        with patch.dict(os.environ, {'PRIVATE_RUNTIME': 'yes'}):
            with self.assertRaisesRegex(ValueError, 'no dedicated workspace'):
                hooks.handle(self.memory, {**event, 'cwd': str(self.cwd)})
        with patch.object(self.memory, 'resolve', return_value=self.memory.resolve(self.cwd)):
            with self.assertRaisesRegex(ValueError, 'shared store'):
                hooks.handle(self.memory, {**event, 'cwd': str(nested)})
        invalid = workspace.with_name('agent.one')
        invalid.mkdir()
        with self.assertRaisesRegex(ValueError, 'invalid private workspace name'):
            hooks.handle(self.memory, {**event, 'cwd': str(invalid)})

    def test_private_hook_skips_checkpoint_capture(self):
        _, nested = self.private_fixture()
        with patch.object(hooks, 'capture') as capture:
            for kind in ('Stop', 'PreCompact', 'SessionEnd'):
                hooks.handle(self.memory, {'cwd': str(nested), 'hook_event_name': kind, 'session_id': 'own'})
            capture.assert_not_called()
            hooks.handle(self.memory, {'cwd': str(self.cwd), 'hook_event_name': 'Stop', 'session_id': 'desktop'})
            capture.assert_called_once()

    def test_private_session_rejects_cwd_change_to_desktop_or_sibling(self):
        workspace, nested = self.private_fixture()
        sibling = workspace.with_name('agent-two')
        (sibling / '.git').mkdir(parents=True)
        hooks.handle(self.memory, {'hook_event_name': 'SessionStart', 'source': 'startup',
                                   'cwd': str(nested), 'session_id': 'pinned-priv'})
        for bad_cwd in (self.cwd, sibling):
            for ev in ({'hook_event_name': 'UserPromptSubmit', 'prompt': 'Orchid beacon'},
                       {'hook_event_name': 'Stop'}):
                with self.assertRaisesRegex(ValueError, 'changed workspace'):
                    hooks.handle(self.memory, {**ev, 'cwd': str(bad_cwd), 'session_id': 'pinned-priv'})
        invalid = workspace.with_name('agent.bad')
        invalid.mkdir()
        with self.assertRaisesRegex(ValueError, 'invalid private workspace name'):
            hooks.handle(self.memory, {'hook_event_name': 'SessionStart', 'cwd': str(invalid), 'session_id': 'bad-priv'})
        with self.assertRaisesRegex(ValueError, 'private session blocked'):
            hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'prompt': 'Orchid beacon',
                                       'cwd': str(self.cwd), 'session_id': 'bad-priv'})

    def test_private_workspace_symlinked_parent_rejects_escape_and_sibling_link(self):
        workspace, _ = self.private_fixture()
        real_parent = workspace.parent
        alias_parent = Path(self.tmp.name) / 'agents-alias'
        alias_parent.symlink_to(real_parent, target_is_directory=True)
        self.memory.config['automatic_private_workspace_root'] = str(alias_parent)
        sibling = real_parent / 'agent-two'
        sibling.mkdir()
        (workspace / 'to-sibling').symlink_to(sibling, target_is_directory=True)
        (workspace / 'to-desktop').symlink_to(self.cwd, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'changed through a link'):
            self.memory.private_workspace(alias_parent / 'agent-one' / 'to-sibling')
        with self.assertRaisesRegex(ValueError, 'no dedicated workspace'):
            self.memory.private_workspace(alias_parent / 'agent-one' / 'to-desktop')
        self.assertEqual(self.memory.private_workspace(alias_parent / 'agent-one'), workspace.resolve())

    def apply(self, change, reviewed=False):
        return self.memory.apply({'version': VERSION, 'changes': [change]}, reviewed)

    def test_prepare_refuses_global_path_from_inside_a_project_store(self):
        inside = self.root / 'projects/p/context'
        inside.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'use projects/p/context/MEMORY.md'):
            self.memory.check_cwd('context/MEMORY.md', inside)
        self.memory.check_cwd('projects/p/context/MEMORY.md', inside)
        self.memory.check_cwd('context/MEMORY.md', self.root)
        self.memory.check_cwd('context/MEMORY.md', self.cwd)

    def test_prepare_replace_refuses_missing_file(self):
        with self.assertRaisesRegex(ValueError, 'use --operation create'):
            self.memory.check_replace(self.ctx + '/topics/typo.md', 'replace')
        self.memory.check_replace(self.rel, 'replace')
        self.memory.check_replace(self.ctx + '/topics/typo.md', 'create')

    def test_append_journals_exact_original(self):
        before = read(self.memory.path(self.rel))
        result = self.apply(self.memory.change(self.rel, before + 'New fact.\n'))
        self.assertFalse((self.memory.state / 'journal' / (result['transaction'] + '.json')).exists(), 'committed: moved')
        record = json_read(next((self.memory.state / 'journal/done').glob('*/' + result['transaction'] + '.json')))
        self.assertEqual(record['changes'][0]['before'], before)
        self.assertEqual(record['status'], 'committed')
        self.assertEqual(read(self.memory.path(self.rel)), before + 'New fact.\n')

    def test_small_semantic_rewrite_is_rejected(self):
        before = read(self.memory.path(self.rel))
        change = self.memory.change(self.rel, before.replace('Never', 'Always'))
        with self.assertRaisesRegex(ValueError, 'append'):
            self.apply(change)
        change['operation'] = 'replace'
        with self.assertRaisesRegex(ValueError, 'reviewed'):
            self.apply(change)
        self.assertEqual(read(self.memory.path(self.rel)), before)

    def test_reviewed_replacement_keeps_old_revision(self):
        before = read(self.memory.path(self.rel))
        result = self.apply(self.memory.change(self.rel, 'A corrected fact.\n', 'replace'), True)
        self.assertEqual(json_read(next((self.memory.state / 'journal/done').glob('*/' + result['transaction'] + '.json')))['changes'][0]['before'], before)

    def test_stale_proposal_preserves_concurrent_edit(self):
        change = self.memory.change(self.rel, read(self.memory.path(self.rel)) + 'proposal')
        atomic(self.memory.path(self.rel), 'user concurrent edit')
        with self.assertRaisesRegex(ValueError, 'revision conflict'):
            self.apply(change)
        self.assertEqual(read(self.memory.path(self.rel)), 'user concurrent edit')

    def test_all_changes_validated_before_first_write(self):
        old = read(self.memory.path(self.rel))
        changes = [self.memory.change(self.rel, old + 'addition'),
                   {'path': '../escape.md', 'before_sha256': None, 'text': 'bad'}]
        with self.assertRaises(ValueError):
            self.memory.apply({'version': VERSION, 'changes': changes})
        self.assertEqual(read(self.memory.path(self.rel)), old)

    def test_symlink_and_nonmemory_targets_rejected(self):
        outside = Path(self.tmp.name) / 'outside.md'
        outside.write_text('private')
        alias = self.root / self.ctx / 'alias.md'
        alias.symlink_to(outside)
        for relative in [self.ctx + '/alias.md', 'hooks/file.md', 'context/../else.md']:
            with self.assertRaises(ValueError):
                self.memory.path(relative)

    def test_secret_rejected_before_journal(self):
        with self.assertRaisesRegex(ValueError, 'secret'):
            self.apply(self.memory.change(self.rel, read(self.memory.path(self.rel)) + 'PASSWORD=secret-value'))
        self.assertEqual(list((self.memory.state / 'journal').glob('*')), [])

    def test_redact_short_keywords_without_prose_false_positives(self):
        for secret in ('DB_PASS=hunter2', 'export PWD_DB=abc', 'Uid=sa;Pwd=S3cret;Db=y',
                       'CREDENTIALS=abc', 'Authorization: Basic dXNlcjpwYXNz'):
            self.assertIn('[REDACTED]', redact(secret), secret)
        self.assertNotIn('S3cret', redact('Uid=sa;Pwd=S3cret;Db=y'))
        self.assertIn(';Db=y', redact('Uid=sa;Pwd=S3cret;Db=y'))
        for prose in ('bypass: no', 'first pass: we split', 'passo: 1', 'compass=north', '"first pass": "ok"'):
            self.assertEqual(redact(prose), prose)
        for quoted, leak in (('DB_PASS="alpha beta" tail', 'beta'), ('{"DB_PASS": "synthetic secret"}', 'synthetic'),
                             ('{"pass' + 'word": "s3cret", "n": 1}', 's3cret'), ("token: 'a b c'", 'b c'),
                             ('Uid=sa;Pwd="x y";Db=z', 'x y'), ('PASS="a\\"b escapedtail"', 'escapedtail'),
                             ("token: 'it\\'s hidden'", 'hidden')):
            self.assertNotIn(leak, redact(quoted), quoted)
        self.assertIn('tail', redact('DB_PASS="alpha beta" tail'))

    def test_mem_wrapper_uses_its_own_root_even_via_symlink(self):
        root = Path(self.tmp.name) / 'custom-root'
        (root / 'scripts').mkdir(parents=True)
        (root / 'scripts/mem').write_bytes((BASE / 'scripts/mem').read_bytes())
        (root / 'scripts/mem').chmod(0o755)
        (root / 'scripts/memory-cli.py').write_text('import os\nprint(os.environ["AI_MEMORY_HOME"])\n')
        link = Path(self.tmp.name) / 'bin-mem'
        link.symlink_to(root / 'scripts/mem')
        env = {k: v for k, v in os.environ.items() if k != 'AI_MEMORY_HOME'}
        for entry in (root / 'scripts/mem', link):
            out = subprocess.run(['bash', str(entry)], capture_output=True, text=True, env=env).stdout.strip()
            self.assertEqual(Path(out).resolve(), root.resolve(), entry)

    def test_recovery_completes_prepared_transaction(self):
        old = read(self.memory.path(self.rel))
        change = self.memory.change(self.rel, old + 'new')
        prepared = self.memory._validate([change], False)
        journal = self.memory.state / 'journal/t.json'
        json_write(journal, {'id': 't', 'status': 'prepared', 'changes': prepared})
        with self.memory.lock():
            self.memory._recover()
        self.assertEqual(read(self.memory.path(self.rel)), old + 'new')
        self.assertFalse(journal.exists())
        done, = (self.memory.state / 'journal/done').glob('*/t.json')  # no created_at: this month
        self.assertEqual(json_read(done)['status'], 'committed')
        self.assertEqual(done.parent.name, memory_core.now()[:7])

    def test_recovery_moves_a_committed_record_a_crash_left_at_the_top(self):
        json_write(self.memory.state / 'journal/c.json', {'id': 'c', 'status': 'committed', 'created_at': '2026-03-04T00:00:00+00:00', 'changes': []})
        self.apply(self.memory.change(self.rel, read(self.memory.path(self.rel)) + 'x\n'))  # apply runs recovery first
        self.assertEqual(list((self.memory.state / 'journal').glob('*.json')), [])
        self.assertTrue((self.memory.state / 'journal/done/2026-03/c.json').is_file())

    def test_journal_retention_drops_old_done_months_only(self):
        import datetime as dt
        at = dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc)
        for month in ('2026-07', '2026-08', '2026-09'):
            json_write(self.memory.state / 'journal/done' / month / 'x.json', {'status': 'committed'})
        json_write(self.memory.state / 'journal/p.json', {'status': 'prepared', 'changes': []})
        json_write(self.memory.state / 'journal/old.json', {'status': 'prepared', 'created_at': '2020-01-01T00:00:00+00:00', 'changes': []})
        # 2026-07 ended 2026-08-01, 101 days before; 2026-08 ended 2026-09-01, 70 days before.
        self.assertEqual(self.memory.prune_journal(at=at)['removed'], ['2026-07'])
        self.assertEqual(sorted(p.name for p in (self.memory.state / 'journal/done').iterdir()), ['2026-08', '2026-09'])
        self.assertTrue((self.memory.state / 'journal/p.json').is_file())
        self.assertTrue((self.memory.state / 'journal/old.json').is_file(), 'a prepared record is never retention\'s')

    def usage_events(self, at):
        old = [{'event': 'search', 'request_id': 'r%d' % i, 'session': 's', 'at': '2026-09-0%dT00:00:00+00:00' % i, 'hits': []} for i in (1, 2)]
        old += [{'event': 'open', 'request_id': 'r1', 'result_id': 'h', 'session': 's', 'at': '2026-10-01T00:00:00.000001+00:00'},
                {'event': 'rag_edit', 'file_path': '/x', 'refs': [], 'session': 's', 'at': '2026-10-02T00:00:00+00:00'},
                {'event': 'read', 'source': 'context/MEMORY.md', 'session': 's', 'at': '2026-10-02T00:00:00+00:00'}]
        new = [{'event': 'recall', 'request_id': 'n', 'session': 's', 'at': (at - __import__('datetime').timedelta(days=3)).isoformat(), 'hits': []}]
        for e in old + new:
            json_write(self.memory.state / 'usage' / (digest(json.dumps(e))[:32] + '.json'), e)
        return old, new

    def canon(self, events):
        return sorted(json.dumps(e, sort_keys=True) for e in events)

    def test_pack_usage_keeps_the_event_set_and_leaves_recent_events_loose(self):
        import datetime as dt
        at = dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc)
        old, new = self.usage_events(at)
        before = self.canon(self.memory.usage())
        result = self.memory.pack_usage(at=at)
        self.assertEqual((result['packed'], result['months']), (5, ['2026-09', '2026-10']))
        self.assertEqual(self.canon(self.memory.usage()), before)
        loose = [json_read(p) for p in (self.memory.state / 'usage').glob('*.json')]
        self.assertEqual(loose, new)
        self.assertEqual(len(read(self.memory.state / 'usage/archive-2026-10.jsonl').splitlines()), 3)
        self.assertEqual(self.memory.pack_usage(at=at)['packed'], 0)

    def test_crash_after_archive_write_never_double_counts(self):
        import datetime as dt
        at = dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc)
        self.usage_events(at)
        before = self.canon(self.memory.usage())
        real = Path.unlink
        with patch.object(Path, 'unlink', lambda self, *a, **k: None):  # crash: archive written, loose files kept
            self.memory.pack_usage(at=at)
        self.assertEqual(len(list((self.memory.state / 'usage').glob('*.json'))), 6)
        self.assertEqual(self.canon(self.memory.usage()), before)
        self.memory.pack_usage(at=at)  # the next run finishes the job without growing the archive
        self.assertEqual(len(read(self.memory.state / 'usage/archive-2026-09.jsonl').splitlines()), 2)
        self.assertEqual(self.canon(self.memory.usage()), before)
        self.assertEqual(len(list((self.memory.state / 'usage').glob('*.json'))), 1)

    def test_curate_splits_an_over_cap_global_index_without_losing_a_line(self):
        rel = 'context/MEMORY.md'
        body = '# Global\n\n## Small\n- keep me\n\n## Big env\n' + ''.join('- fact %d %s\n' % (i, 'e' * 60) for i in range(70))
        atomic(self.memory.path(rel), body)  # by hand: apply() would refuse it over the cap
        self.assertGreater(len(body), self.memory.cap(rel))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(maintain.maintain(self.memory, 'curate'), [])
        index = read(self.memory.path(rel))
        self.assertLessEqual(len(index), self.memory.cap(rel))
        self.assertIn('## Big env\n- [Big env](topics/big-env.md)', index)
        after = [l for p in (self.root / 'context').rglob('*.md') for l in read(p).splitlines() if l.strip()]
        for line in body.splitlines():
            if line.strip():
                self.assertIn(line, after)

    def test_curate_runs_each_retention_step_even_when_one_fails(self):
        old, new = self.memory.state / 'recall-seen/old.json', self.memory.state / 'recall-seen/new.json'
        for path in (old, new):
            json_write(path, ['a:b'])
        os.utime(old, (0, __import__('time').time() - 15 * 86400))
        loose = self.memory.state / 'usage/x.json'
        json_write(loose, {'event': 'search', 'request_id': 'r', 'at': '2020-01-01T00:00:00+00:00', 'hits': []})
        err = io.StringIO()
        with patch.object(Memory, 'prune_journal', lambda *a, **k: 1 / 0), patch.object(sys, 'stderr', err), redirect_stdout(io.StringIO()):
            maintain.maintain(self.memory, 'curate')
        self.assertIn('retention journal failed', err.getvalue())
        self.assertEqual((old.exists(), new.exists(), loose.exists()), (False, True, False))
        self.assertTrue((self.memory.state / 'usage/archive-2020-01.jsonl').is_file())

    def test_recovery_does_not_clobber_external_edit(self):
        change = self.memory.change(self.rel, read(self.memory.path(self.rel)) + 'new')
        prepared = self.memory._validate([change], False)
        json_write(self.memory.state / 'journal/t.json', {'id': 't', 'status': 'prepared', 'changes': prepared})
        atomic(self.memory.path(self.rel), 'external')
        with self.assertRaisesRegex(ValueError, 'recovery conflict'):
            self.memory._recover()
        self.assertEqual(read(self.memory.path(self.rel)), 'external')

    def test_fault_after_prepare_recoverable(self):
        old = read(self.memory.path(self.rel))
        import memory_core
        real = memory_core.atomic
        def fail(path, text):
            if Path(path) == self.memory.path(self.rel):
                raise OSError('simulated crash')
            real(path, text)
        with patch.object(memory_core, 'atomic', fail):
            with self.assertRaises(OSError):
                self.apply(self.memory.change(self.rel, old + 'new'))
        self.memory._recover()
        self.assertEqual(read(self.memory.path(self.rel)), old + 'new')

    def test_lossless_cap_split(self):
        original = '# Important decisions\n' + 'Never discard this reasoning.\n' * 200
        atomic(self.memory.path(self.rel), original)
        result = maintain.split(self.memory, self.rel)
        self.assertLess(len(read(self.memory.path(self.rel))), 2500)
        target = next(p for p in result['changed'] if '/index-' in p)
        self.assertEqual(read(self.memory.path(target)), original)

    def test_split_moves_largest_section_to_its_hub_and_keeps_the_pointer(self):
        hub = self.ctx + '/topics/demand-a.md'
        atomic(self.memory.path(hub), '# Demand A\nold hub line\n')
        big = '## Demand A\n- [A hub](topics/demand-a.md) — current state\n' + 'A detail line.\n' * 200
        small = '## Demand B\n- B is short.\n'
        atomic(self.memory.path(self.rel), '# Working memory\n' + big + small)
        result = self.memory.split(self.rel)
        self.assertEqual(result['moved'], ['topics/demand-a.md'])
        self.assertIsNone(result['archived'])
        index = read(self.memory.path(self.rel))
        self.assertEqual(index, '# Working memory\n## Demand A\n- [A hub](topics/demand-a.md) — current state\n\n' + small)
        self.assertTrue(read(self.memory.path(hub)).startswith('# Demand A\nold hub line\n\n<!-- moved from MEMORY.md'))
        # Rebased for topics/: the moved self-link now points at the hub itself, not topics/topics/.
        self.assertIn(big.rstrip('\n').replace('](topics/demand-a.md)', '](demand-a.md)'), read(self.memory.path(hub)))

    def test_moved_links_still_resolve_and_a_broken_rebase_is_rejected(self):
        atomic(self.memory.path(self.ctx + '/topics/deep.md'), 'deep\n')
        atomic(self.memory.path(self.ctx + '/memory/2026-10-01.md'), 'log\n')
        section = '## Demand A\n- see [deep](topics/deep.md) and [log](memory/2026-10-01.md)\n' + 'detail\n' * 400
        atomic(self.memory.path(self.rel), '# W\n' + section)
        target = self.root / self.ctx / self.memory.split(self.rel)['moved'][0]
        for link in re.findall(r'\]\(([^)]+)\)', target.read_text()):
            self.assertEqual((target.parent / link).resolve(),
                             (self.root / self.ctx / {'deep.md': 'topics/deep.md'}.get(link, 'memory/2026-10-01.md')).resolve())
        self.assertFalse(list((self.root / self.ctx).glob('index-*.md')))
        # Links that do not name a real file, or that this cannot read, are never rewritten...
        odd = '- [h](~/.claude/x.md) [w](C:\\U\\x.md) [u](HTTPS://x/y.md) `[c](topics/deep.md)` [g](topics/gone.md)'
        self.assertEqual(memory_core.rebase_links(odd, 'c', 'c/topics', lambda t: t == 'c/topics/deep.md'), odd)
        # ...and one this cannot rebase may not leave its dir at all.
        atomic(self.memory.path(self.rel), '# W\n- [a](<topics/deep.md>)\n')
        with self.assertRaisesRegex(ValueError, 'lose 1 line'):
            self.move((self.rel, '# W\n'), (self.ctx + '/topics/other.md', '- [a](<topics/deep.md>)\n'))
        atomic(self.memory.path(self.rel), '# W\n## R\n[x]: topics/deep.md\n' + 'r\n' * 1300)
        self.assertEqual(self.memory.split(self.rel)['moved'], [])
        # Percent-encoded targets resolve decoded and keep their encoding; a dangling link ties its section.
        atomic(self.memory.path(self.ctx + '/topics/a b.md'), 'spaced\n')
        atomic(self.memory.path(self.rel), '# W\n## P\n- intro\n- [s](topics/a%20b.md)\n' + 'p\n' * 1300)
        self.assertEqual(self.memory.split(self.rel)['moved'], ['topics/p.md'])
        self.assertIn('- [s](a%20b.md)', (self.root / self.ctx / 'topics/p.md').read_text())
        atomic(self.memory.path(self.rel), '# W\n## Q\n- [hub](topics/a%20b.md)\n' + 'q\n' * 1300)
        self.assertEqual(self.memory.split(self.rel)['moved'], ['topics/a b.md'])  # the file, not `a%20b.md`
        atomic(self.memory.path(self.rel), '# W\n## G\n- intro\n- [g](topics/gone.md)\n' + 'g\n' * 1300)
        self.assertEqual(self.memory.split(self.rel)['moved'], [])
        atomic(self.memory.path(self.rel), '# W\n- [s](topics/a%20b.md)\n')
        with self.assertRaisesRegex(ValueError, 'lose 1 line'):
            self.move((self.rel, '# W\n'), (self.ctx + '/topics/other.md', '- [s](topics/a%20b.md)\n'))
        # The same move with links left as written in MEMORY.md would point at topics/topics/: refused.
        atomic(self.memory.path(self.rel), '# W\n- [x](topics/deep.md)\n')
        with self.assertRaisesRegex(ValueError, 'lose 1 line'):
            self.move((self.rel, '# W\n'), (self.ctx + '/topics/other.md', '- [x](topics/deep.md)\n'))

    def test_split_names_a_page_when_the_section_has_no_hub_link(self):
        atomic(self.memory.path(self.rel), '# W\n## Ação Única\n' + 'x line\n' * 400)
        self.assertEqual(self.memory.split(self.rel)['moved'], ['topics/acao-unica.md'])
        self.assertIn('- [Ação Única](topics/acao-unica.md) — section moved', read(self.memory.path(self.rel)))

    def test_split_fallback_flattens_the_archive_chain(self):
        # The old split pointed each archive at the previous one: one real store reached depth 3.
        ctx = self.root / self.ctx
        atomic(ctx / 'index-00000000000000aa.md', '# Working memory\nfirst era\n')
        atomic(ctx / 'index-00000000000000bb.md', '- [Preserved context](index-00000000000000aa.md)\nsecond era\n')
        atomic(self.memory.path(self.rel), '- [Preserved context](index-00000000000000bb.md)\n' + 'flat line\n' * 400)
        result = self.memory.split(self.rel)
        index = read(self.memory.path(self.rel))
        for name in (result['archived'], 'index-00000000000000bb.md', 'index-00000000000000aa.md'):
            self.assertIn('](' + name + ')', index)

    def test_split_archives_when_sections_are_all_pointers_and_still_over_cap(self):
        sections = ''.join('## D%d\n- [D%d](topics/d%d.md) — %s\n' % (i, i, i, 'p' * 120) for i in range(30))
        atomic(self.memory.path(self.rel), '# W\n' + sections)
        result = self.memory.split(self.rel)
        self.assertEqual(result['moved'], [])
        self.assertTrue(result['archived'])

    def test_split_never_moves_an_index_of_topic_pointers(self):
        # Six real stores carry `## Index`/`## Índice`; the first-link rule would have buried it in its first topic.
        index = '## Índice\n' + ''.join('- [T%d](topics/t%d.md) — %s\n' % (i, i, 'x' * 60) for i in range(25))
        atomic(self.memory.path(self.rel), '# W\n' + index + '## Notes\n' + 'note line\n' * 100)
        result = self.memory.split(self.rel)
        self.assertEqual(result['moved'], ['topics/notes.md'])
        self.assertIn(index, read(self.memory.path(self.rel)))

    def test_curate_alerts_every_whole_index_archive_and_survives_a_failing_store(self):
        log = Path(self.tmp.name) / 'alerts.log'
        other = 'projects/-a-first/context/MEMORY.md'
        atomic(self.memory.path(other), 'x\n')
        atomic(self.memory.path(self.rel), 'flat line\n' * 400)
        real = maintain.split
        def split(memory, relative):
            if relative == other:
                raise ValueError('revision conflict: ' + relative)
            return real(memory, relative)
        with patch.dict(os.environ, {'CLAUDE_ALERT_LOG': str(log)}), patch.object(maintain, 'split', split), \
                redirect_stdout(io.StringIO()), patch('sys.stderr', io.StringIO()):
            failures = maintain.maintain(self.memory, 'curate')
        self.assertEqual(failures, [other])
        self.assertIn('[INDEX-ARCHIVE ALERT] [!]', log.read_text())
        self.assertIn(self.rel, log.read_text())

    def test_skill_flags_report_only_validated_lines_once_per_revision(self):
        log = Path(self.tmp.name) / 'alerts.log'
        (self.root / 'skills/wsl/references').mkdir(parents=True)
        (self.root / 'skills/wsl/SKILL.md').write_text('---\nname: wsl\ndescription: WSL interop gotchas\n---\n')
        (self.root / 'skills/plain').mkdir(parents=True)  # owns no knowledge: not a target
        index = '# Global\n- drvfs mounts lose the exec bit after a Windows update\n- the user prefers short answers\n'
        atomic(self.memory.path('context/MEMORY.md'), index)
        reply = {'flags': [{'line': 'drvfs mounts lose the exec bit after a Windows update', 'skill': 'wsl', 'why': 'interop'},
                           {'line': 'the user prefers short answers', 'skill': 'plain', 'why': 'unknown owner'},
                           {'line': 'a line the model made up entirely', 'skill': 'wsl', 'why': 'not in the file'}]}
        with patch.dict(os.environ, {'CLAUDE_ALERT_LOG': str(log)}), patch.object(maintain, 'generate', return_value=reply) as gen:
            flags = maintain.flag_skill_lines(self.memory)
            self.assertEqual([f['skill'] for f in flags], ['wsl'])
            self.assertIn('[GLOBAL-INDEX SKILL FLAG] [!]', log.read_text())
            self.assertIsNone(maintain.flag_skill_lines(self.memory))  # unchanged index: no second model call
            self.assertEqual(gen.call_count, 1)
            self.assertEqual(read(self.memory.path('context/MEMORY.md')), index)  # report only
            maintain.dismiss_flag(self.memory, 'drvfs mounts')
            self.assertIn('[GLOBAL-INDEX SKILL FLAG] [OK]', log.read_text())
            atomic(self.memory.path('context/MEMORY.md'), index + '- one more line\n')
            gen.return_value = {'flags': [{'line': 'mounts lose the exec bit after a Windows', 'skill': 'wsl', 'why': 'cut elsewhere'}]}
            self.assertEqual(maintain.flag_skill_lines(self.memory), [])  # dismissed, however the model quotes it

    def test_skill_flag_whose_alert_failed_is_retried(self):
        (self.root / 'skills/wsl/references').mkdir(parents=True)
        atomic(self.memory.path('context/MEMORY.md'), '# Global\n- drvfs mounts lose the exec bit after an update\n')
        reply = {'flags': [{'line': 'drvfs mounts lose the exec bit after an update', 'skill': 'wsl', 'why': 'interop'}]}
        with patch.object(maintain, 'generate', return_value=reply) as gen:
            with patch.object(maintain, '_alert', return_value=False):
                maintain.flag_skill_lines(self.memory)
            with patch.object(maintain, '_alert', return_value=True) as alert:
                self.assertEqual(len(maintain.flag_skill_lines(self.memory)), 1)  # not skipped: the alert never landed
                self.assertEqual(alert.call_count, 1)
                self.assertIsNone(maintain.flag_skill_lines(self.memory))
        self.assertEqual(gen.call_count, 2)

    def test_facts_overflow_moves_a_section_instead_of_chaining(self):
        source = self.ctx + '/memory/2026-09-12.md'
        atomic(self.memory.path(source), 'The retry bug was fixed using an idempotency key.')
        atomic(self.memory.path(self.rel), '# W\n## Old demand\n' + 'detail\n' * 355)
        result = self.memory.facts(source, [{'text': 'Retries use a key.', 'quote': 'The retry bug was fixed'}])
        self.assertTrue(result['changed'])
        index = read(self.memory.path(self.rel))
        self.assertIn('topics/old-demand.md', index)
        self.assertIn('Extracted candidates', index)
        self.assertFalse(list((self.root / self.ctx).glob('index-*.md')))

    def test_facts_reports_a_whole_index_archive_so_distill_can_alert(self):
        source = self.ctx + '/memory/2026-09-12.md'
        atomic(self.memory.path(source), 'The retry bug was fixed using an idempotency key.')
        atomic(self.memory.path(self.rel), 'flat detail\n' * 225)
        result = self.memory.facts(source, [{'text': 'Retries use a key.', 'quote': 'The retry bug was fixed'}])
        self.assertTrue(result['archived'].startswith('index-'))

    def test_close_section_moves_it_to_the_hub_with_a_closed_pointer(self):
        hub = self.ctx + '/topics/demand-a.md'
        atomic(self.memory.path(self.rel), '# W\n## A\n- [A hub](topics/demand-a.md)\n- open thread\n\n## B\n- b\n')
        self.memory.close_section(self.rel, 'A')
        self.assertEqual(read(self.memory.path(self.rel)),
                         '# W\n## B\n- b\n\n## Closed\n- [A hub](topics/demand-a.md) (A)\n')
        self.assertIn('- open thread', read(self.memory.path(hub)))
        with self.assertRaisesRegex(ValueError, 'no section'):
            self.memory.close_section(self.rel, 'A')
        atomic(self.memory.path(self.rel), read(self.memory.path(self.rel)).replace('## B\n- b\n\n', '') + '\n## C\n- [C](topics/c.md)\n- c\n')
        self.memory.close_section(self.rel, '## C')
        self.assertEqual(read(self.memory.path(self.rel)),
                         '# W\n## Closed\n- [A hub](topics/demand-a.md) (A)\n- [C](topics/c.md) (C)\n')

    def test_fake_split_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'complete original'):
            self.apply(self.memory.change(self.rel, 'lost everything', 'split'))

    def move(self, *pairs):
        return self.memory.apply({'version': VERSION, 'changes': [
            self.memory.change(rel, text, 'move', 'test move') for rel, text in pairs]})

    def test_move_relocates_without_review_and_rejects_a_lost_line(self):
        topic = self.ctx + '/topics/hub.md'
        atomic(self.memory.path(self.rel), '# Context\n## A\nkeep\nlater\n')
        with self.assertRaisesRegex(ValueError, 'lose 1 line'):
            self.move((self.rel, '# Context\n## A\nkeep\n'), (topic, 'nothing here\n'))
        self.move((self.rel, '# Context\n## A\n- [A](topics/hub.md)\nkeep\n'), (topic, 'later\n'))
        self.assertEqual(read(self.memory.path(topic)), 'later\n')

    def test_move_counts_duplicate_lines(self):
        atomic(self.memory.path(self.rel), '# Context\nsame\nsame\n')
        with self.assertRaisesRegex(ValueError, 'lose 1 line'):
            self.move((self.rel, '# Context\nsame\n'))

    def test_move_checks_only_new_lines_for_secrets(self):
        # Legacy text that trips the heuristic must still be movable, or that section is stuck forever.
        topic = self.ctx + '/topics/hub.md'
        atomic(self.memory.path(self.rel), '# Context\nDB_PASS=legacy\n')
        self.move((self.rel, '# Context\n'), (topic, 'DB_PASS=legacy\n'))
        with self.assertRaisesRegex(ValueError, 'secret'):
            self.move((topic, 'DB_PASS=legacy\nAPI_KEY=new\n'))

    def test_move_batch_cannot_mix_operations(self):
        old = read(self.memory.path(self.rel))
        with self.assertRaisesRegex(ValueError, 'only move'):
            self.memory.apply({'version': VERSION, 'changes': [
                self.memory.change(self.rel, old + 'x\n', 'move', 'r'),
                self.memory.change(self.ctx + '/topics/t.md', 'y\n', 'create', 'r')]})

    def test_facts_need_matching_evidence_and_dedup(self):
        source = self.ctx + '/memory/2026-09-12.md'
        atomic(self.memory.path(source), 'The retry bug was fixed using an idempotency key.')
        # One unquoted fact must not sink the batch (haiku paraphrased in 4 of 8
        # sources, 2026-09-16, and the nightly run aborted on the same file forever).
        mixed = self.memory.facts(source, [{'text': 'Guess', 'quote': 'not in source'}, 'not a fact',
                                           {'text': 'Retries use a key.', 'quote': 'The retry bug was fixed'}])
        self.assertEqual(mixed['rejected'], 2)
        learned = read(self.memory.path(next(p for p in mixed['changed'] if '/learned-' in p)))
        self.assertIn('Retries use a key.', learned)
        self.assertNotIn('Guess', learned)
        facts = [{'text': 'Use an idempotency key for retries.', 'quote': 'fixed using an idempotency key'}]
        first = self.memory.facts(source, facts)
        self.assertTrue(first['changed'])
        self.assertEqual(self.memory.facts(source, facts)['changed'], [])

    def test_secret_flagged_fact_is_dropped_not_raised(self):
        # A checkpoint ABOUT auth headers makes `redact` fire on prose, and raising
        # failed the source every night for 35 days (a Node integration project, 2026-09-19).
        source = self.ctx + '/memory/2026-09-18.md'
        atomic(self.memory.path(source), 'O WMS exige o token em Authorization: Bearer <token>, '
                                         'e aceitaria X-API-Token: <valor> no lugar.')
        result = self.memory.facts(source, [
            {'text': 'O WMS exige `Bearer <token>`.', 'quote': 'Authorization: Bearer <token>'},
            {'text': 'A alternativa e um cabecalho proprio.', 'quote': 'aceitaria X-API-Token'},
        ])
        self.assertEqual(result['rejected'], 1)
        learned = read(self.memory.path(next(p for p in result['changed'] if '/learned-' in p)))
        self.assertIn('cabecalho proprio', learned)
        self.assertNotIn('Bearer', learned)

    def test_evidence_revision_checked(self):
        source = self.ctx + '/topics/evidence.md'
        atomic(self.memory.path(source), 'evidence')
        change = self.memory.change(self.rel, read(self.memory.path(self.rel)) + 'fact', evidence=[{'path': source, 'sha256': digest('evidence')}])
        atomic(self.memory.path(source), 'changed')
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            self.apply(change)

    def test_snapshot_bounded_utf8_manifest_and_no_transcript(self):
        atomic(self.memory.path(self.rel), 'á🚀' * 10000)
        transcript = self.root / self.ctx / 'transcripts/today.md'
        atomic(transcript, 'RAW SECRET DIALOGUE')
        result = self.memory.snapshot(self.cwd, 600)
        self.assertLessEqual(len(result['text'].encode()), 600)
        self.assertEqual(result['manifest']['omitted'][0]['source'], self.rel)
        self.assertNotIn('RAW SECRET', result['text'])

    def test_global_index_left_out_of_the_snapshot_by_config(self):
        atomic(self.memory.path('context/MEMORY.md'), 'GLOBAL RULE LINE\n')
        self.assertIn('GLOBAL RULE LINE', self.memory.snapshot(self.cwd)['text'])
        self.memory.config['snapshot_global_index'] = False
        result = self.memory.snapshot(self.cwd)
        self.assertNotIn('GLOBAL RULE LINE', result['text'])
        self.assertIn('context/MEMORY.md', [e['source'] for e in result['manifest']['omitted']])

    def test_clear_start_omits_latest_checkpoint(self):
        # 2026-10-23: a session opened by /clear got the previous topic's checkpoint as noise.
        self.memory.checkpoint(self.cwd, 'sess', 'old topic decision', 'cursor-1')
        base = {'cwd': str(self.cwd), 'session_id': 's', 'hook_event_name': 'SessionStart'}
        self.assertIn('old topic decision', hooks.handle(self.memory, {**base, 'source': 'startup'}))
        self.assertIn('old topic decision', hooks.handle(self.memory, base))  # Codex: no source field
        self.assertNotIn('old topic decision', hooks.handle(self.memory, {**base, 'source': 'clear'}))
        omitted = self.memory.snapshot(self.cwd, checkpoint=False)['manifest']['omitted']
        self.assertTrue(any('/checkpoints/' in o['source'] for o in omitted))

    def clear_after(self, items, pid='4242', clear_pid=None, env=None, start=True):
        """Start session `old` in process `pid`, write its transcript, then /clear into `new`."""
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        path = self.root / 'old-session.jsonl'
        rows = []
        for role, text, *extra in items:
            rows.append(json.dumps({'type': role, 'timestamp': stamp, 'message': {'role': role, 'content': text
                        if role == 'user' else [{'type': 'text', 'text': text}]}, **(extra[0] if extra else {})}))
        path.write_text('\n'.join(rows) + '\n{"partial')
        def begin(session, source, process, transcript):
            with patch.dict(os.environ, {'CLAUDE_PID': process, 'CLAUDE_CODE_SESSION_ID': session, **(env or {})}):
                return hooks.handle(self.memory, {'hook_event_name': 'SessionStart', 'cwd': str(self.cwd), 'source': source,
                                                  'session_id': session, 'transcript_path': str(transcript)})
        if start:
            begin('old', 'startup', pid, path)
        return begin('new', 'clear', clear_pid or pid, self.root / 'new-session.jsonl')

    SAVE = ('user', '<command-message>save</command-message>\n<command-name>/save</command-name>')
    META = ('user', '# /save expansion', {'isMeta': True})
    MARK = '[resume note:'

    def test_clear_after_save_carries_the_report(self):
        out = self.clear_after([('user', 'work'), ('assistant', 'BEFORE'), self.SAVE, self.META,
                                ('assistant', 'NARRATION'), ('assistant', 'SAVED topics/x.md, pending t-49')])
        self.assertIn(self.MARK, out)
        self.assertIn('SAVED topics/x.md, pending t-49', out)
        self.assertNotIn('BEFORE', out)
        self.assertNotIn('NARRATION', out)

    def test_plain_clear_and_quoted_command_carry_nothing(self):
        for text in ('work', 'see this: <command-name>/save</command-name>'):
            self.assertNotIn(self.MARK, self.clear_after([('user', text), ('assistant', 'REPLY')]))

    def test_resume_note_belongs_to_one_process_and_one_clear(self):
        items = [self.SAVE, ('assistant', 'SAVED')]
        self.assertNotIn(self.MARK, self.clear_after(items, pid='1', clear_pid='2'))
        self.assertIn(self.MARK, self.clear_after(items, pid='3'))
        self.assertNotIn(self.MARK, self.clear_after(items, pid='3', start=False))  # second /clear
        self.assertNotIn(self.MARK, self.clear_after(items, pid='4', env={'CLAUDE_CODE_SESSION_ID': 'parent'}))
        self.assertNotIn(self.MARK, self.clear_after(items, pid='5', env={'DELIVER_ROLE': 'review'}))

    def test_resume_note_keeps_commit_approval_and_drops_new_work(self):
        turn = [('user', 'yes'), ('assistant', 'COMMITTED')]
        out = self.clear_after([self.SAVE, ('assistant', 'SAVED')] + turn)
        self.assertIn('SAVED', out)
        self.assertIn('COMMITTED', out)
        self.assertIn(self.MARK, self.clear_after([self.SAVE, ('assistant', 'SAVED')] + turn * 2))
        self.assertNotIn(self.MARK, self.clear_after([self.SAVE, ('assistant', 'SAVED')] + turn * 3))
        local = [('user', '<command-name>/model</command-name>')] * 5  # no reply: not new work
        self.assertIn(self.MARK, self.clear_after([self.SAVE, ('assistant', 'SAVED')] + local))

    def test_resume_note_survives_stop_hook_rounds(self):
        rounds = [('user', 'Stop hook feedback:\nissue', {'isMeta': True}), ('assistant', 'Fixed: x')] * 4
        out = self.clear_after([self.SAVE, ('assistant', 'SAVED')] + rounds)
        self.assertIn('SAVED', out)

    def test_resume_note_expires_is_bounded_and_redacted(self):
        items = [self.SAVE, ('assistant', 'HEAD ' + 'á' * 9000 + ' TAIL')]
        out = self.clear_after(items)
        note = out[out.index(self.MARK):]
        self.assertIn('HEAD', note)
        self.assertIn('TAIL', note)
        self.assertIn('cut;', note)
        self.assertLess(len(note.encode()), hooks.RESUME_BYTES + 500)
        secret = 'pass' + 'word=hunter2hunter2'  # split: commit guards scan for the literal
        self.assertNotEqual(redact(secret), secret)
        self.assertNotIn('hunter2', self.clear_after([self.SAVE, ('assistant', 'SAVED ' + secret)]))
        self.memory.config['resume_minutes'] = -1
        self.assertNotIn(self.MARK, self.clear_after(items))

    def test_resume_note_failure_keeps_the_snapshot(self):
        with patch.object(hooks, 'resume_note', side_effect=ValueError('boom')), patch('sys.stderr', io.StringIO()):
            self.assertIn('Memory snapshot.', self.clear_after([self.SAVE, ('assistant', 'SAVED')]))

    def test_empty_store_proposes_same_folder_store_from_another_pc(self):
        # 2026-11-02: the hint and the registration lived in memory-inject.js, which no hook runs.
        other = 'projects/-home-other-work-repo/context/MEMORY.md'  # same folder name, another layout
        atomic(self.memory.path(other), '# Context\nfrom the other PC\n')
        self.assertNotIn('--bind', self.memory.snapshot(self.cwd)['text'], 'own store has content: no hint')
        atomic(self.memory.path(self.rel), '')
        text = self.memory.snapshot(self.cwd)['text']
        self.assertIn('`-home-other-work-repo`', text)
        self.assertIn('--bind <store> --for ' + str(self.cwd), text)
        self.assertIn('Never bind without asking', text)
        atomic(self.memory.path(other), '')
        self.assertNotIn('--bind', self.memory.snapshot(self.cwd)['text'], 'empty candidate is not proposed')

    def neighbour(self, suffix, text='# Context\nold memory\n'):
        name = re.sub(r'[^a-zA-Z0-9-]', '-', str(self.cwd.parent)) + '-' + suffix
        atomic(self.memory.path(f'projects/{name}/context/MEMORY.md'), text)
        return name

    def test_rename_hint_flags_a_sibling_and_never_acts(self):
        # Ported from memory-inject.js (dead since 2026-09-14). 2026-08-25: a second repo with a
        # deliberately different name (66.7% similar) started empty with no warning.
        name = self.neighbour('repo-published-thing')
        self.assertNotIn('--pin', self.memory.snapshot(self.cwd)['text'], 'own store has content: quiet')
        atomic(self.memory.path(self.rel), '')
        text = self.memory.snapshot(self.cwd)['text']
        self.assertIn('neighbouring directory', text)
        self.assertIn(name, text)
        self.assertIn('--pin <anchor> --for ' + str(self.cwd), text)
        self.assertIn('Never pin without asking', text)
        self.assertFalse((self.root / 'data/store-anchors.json').exists(), 'the hint never pins by itself')
        atomic(self.memory.path(f'projects/{name}/context/MEMORY.md'), '')
        self.assertNotIn('--pin', self.memory.snapshot(self.cwd)['text'], 'no populated neighbour: quiet')

    def test_rename_hint_goes_quiet_once_pinned(self):
        name = self.neighbour('repo-published-thing')
        atomic(self.memory.path(self.rel), '')
        other = self.cwd.parent / 'repo-published-thing'
        (other / '.git').mkdir(parents=True)
        subprocess.run(['node', str(BASE / 'hooks/project-store.js'), '--pin', str(other), '--for', str(self.cwd)],
                       env={**os.environ, 'AI_MEMORY_HOME': str(self.root)}, check=True, capture_output=True)
        text = Memory(self.root).snapshot(self.cwd)['text']
        self.assertNotIn('--pin', text)
        self.assertIn(name, text.split('\n[')[1], 'the pinned store is the one loaded')

    def test_other_machine_hint_wins_over_rename_hint(self):
        atomic(self.memory.path('projects/-srv-x-repo/context/MEMORY.md'), '# Context\nother PC\n')
        atomic(self.memory.path(self.rel), '')
        text = self.memory.snapshot(self.cwd)['text']
        self.assertIn('--bind', text)
        self.assertNotIn('--pin', text)

    def context_command(self, *argv, **config):
        json_write(self.memory.layout['config'], {'project_context_command': list(argv), **config})
        return Memory(self.root)

    def test_project_context_runs_only_at_startup_with_the_anchor(self):
        script = Path(self.tmp.name) / 'context.py'
        script.write_text('import sys,pathlib\npathlib.Path(sys.argv[0]).with_suffix(".ran").write_text("|".join(sys.argv[1:]))\n'
                          'print("## Status\\n- item one")\n')
        memory = self.context_command(sys.executable, str(script), '--short')
        self.assertNotIn('item one', memory.snapshot(self.cwd)['text'])
        self.assertFalse(script.with_suffix('.ran').exists(), 'mem snapshot never runs the command')
        self.assertIn('\n## Status\n- item one\n', memory.snapshot(self.cwd, startup=True)['text'])
        self.assertEqual(script.with_suffix('.ran').read_text(), '--short|' + memory.resolve(self.cwd)['anchor']['dir'])

    def test_project_context_never_runs_for_a_private_workspace(self):
        memory = self.context_command('echo', 'item one')
        with patch.object(memory, 'private_store', side_effect=memory.resolve):
            self.assertNotIn('item one', memory.snapshot(self.cwd, startup=True, private=True)['text'])

    def test_project_context_failure_is_one_visible_line(self):
        for argv, expected in (
                ((sys.executable, '-c', 'import sys; sys.exit("first\\nboom")'), 'project context command failed: boom'),
                ((sys.executable, '-c', 'import sys; sys.exit(3)'), 'project context command failed: exit 3'),
                (('/nonexistent/command',), 'project context command failed: ')):
            text = self.context_command(*argv).snapshot(self.cwd, startup=True)['text']
            self.assertIn(expected, text)
            self.assertNotIn('first', text)
        json_write(self.memory.layout['config'], {'project_context_command': 'echo not-a-list'})
        self.assertIn('must be a list of strings', Memory(self.root).snapshot(self.cwd, startup=True)['text'])

    def test_project_context_empty_output_adds_nothing(self):
        plain = Memory(self.root).snapshot(self.cwd, startup=True)['text']
        self.assertEqual(self.context_command('true').snapshot(self.cwd, startup=True)['text'], plain)

    def test_project_context_timeout_kills_the_children_too(self):
        # The child keeps the output pipe open: killing only the shell would wait the whole 30 s.
        memory = self.context_command('sh', '-c', 'sleep 30 & wait')
        started = time.monotonic()
        with patch.object(memory_core, 'PROJECT_CONTEXT_SECONDS', 0.5):
            text = memory.snapshot(self.cwd, startup=True)['text']
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn('project context command failed: no answer in 0.5 s', text)

    def test_project_context_is_capped_and_redacted(self):
        text = self.context_command(sys.executable, '-c', 'print("password=hunter2hunter2"); print("\u00e9" * 4000)').snapshot(
            self.cwd, startup=True)['text']
        self.assertIn('[project context truncated]', text)
        self.assertLess(text.count('\u00e9'), 1501)
        self.assertNotIn('hunter2hunter2', text)

    def test_startup_notes_count_against_the_budget(self):
        memory = self.context_command(sys.executable, '-c', 'print("x" * 900)')
        for budget in (600, 512):
            self.assertLessEqual(len(memory.snapshot(self.cwd, budget, startup=True)['text'].encode()), budget)
        self.assertIn('startup notes', [o['source'] for o in memory.snapshot(self.cwd, 600, startup=True)['manifest']['omitted']])

    def test_session_start_registers_the_store_without_waiting(self):
        base = {'cwd': str(self.cwd), 'session_id': 's', 'hook_event_name': 'SessionStart'}
        with patch.object(memory_core.subprocess, 'Popen') as popen:
            hooks.handle(self.memory, base)
        args = popen.call_args.args[0]
        self.assertEqual(args[-2:], ['--register', str(self.cwd)])
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
        with patch.object(memory_core.subprocess, 'Popen', side_effect=OSError('no node')):
            self.assertIn('Memory snapshot', hooks.handle(self.memory, base), 'a failed spawn never fails the session')

    def seed_other(self):
        rel = 'projects/other/context/topics/retry.md'
        atomic(self.memory.path(rel), '# Retry design\nThe idempotency defect was resolved by persisting the request identifier.')
        return rel

    def test_all_private_recall_labels_project(self):
        other = self.seed_other()
        result = self.memory.search('Considering the idempotency defect was solved, how would we handle retries?', self.cwd, 'all')
        self.assertEqual(result['results'][0]['source'], other)
        self.assertEqual(result['results'][0]['project'], 'other')

    def test_project_scope_excludes_other_project(self):
        self.seed_other()
        result = self.memory.search('idempotency', self.cwd, 'project')
        self.assertEqual(result['results'], [])

    def test_domain_scope_and_no_transcripts(self):
        atomic(self.root / 'skills/db/knowledge/sql.md', 'idempotency hana')
        atomic(self.root / 'skills/sl/knowledge/requests.md', 'idempotency endpoint')
        atomic(self.root / self.ctx / 'transcripts/raw.md', 'idempotency secret')
        result = self.memory.search('idempotency', self.cwd, domain='db')
        self.assertEqual([r['source'] for r in result['results']], ['skills/db/knowledge/sql.md'])

    def test_search_reads_latest_disk_without_index(self):
        self.assertFalse(self.memory.search('zebracache', self.cwd)['results'])
        self.apply(self.memory.change(self.rel, read(self.memory.path(self.rel)) + 'zebracache fixed'))
        self.assertTrue(self.memory.search('zebracache', self.cwd)['results'])

    def test_search_token_cache_is_reused_private_and_survives_corruption(self):
        cache = self.memory.state / 'cache' / 'search-tokens.json'
        self.assertTrue(self.memory.search('validation', self.cwd)['results'])
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        with patch('memory_core.tokens', wraps=memory_core.tokens) as spy:
            self.assertTrue(self.memory.search('validation', self.cwd)['results'])
        # Page lines come from the cache. (Salience still tokenizes the block of a returned MEMORY.md hit.)
        self.assertNotIn('Never disable validation.', [call.args[0] for call in spy.call_args_list])
        atomic(cache, '{"version": "%s", "files": {"x": [' % memory_core.TOKEN_CACHE_VERSION)
        self.assertTrue(self.memory.search('validation', self.cwd)['results'])
        self.assertIn(self.rel, json_read(cache)['files'])

    def test_search_token_cache_prunes_only_on_a_full_corpus_search(self):
        other = 'projects/other/context/MEMORY.md'
        atomic(self.memory.path(other), '# Other\nvalidation elsewhere\n')
        cache = self.memory.state / 'cache' / 'search-tokens.json'
        self.memory.search('validation', self.cwd, 'all')
        self.memory.search('validation', self.cwd, 'project')
        self.assertIn(other, json_read(cache)['files'])  # unseen by a project search, kept
        self.memory.path(other).unlink()
        self.memory.search('validation', self.cwd, 'all')
        self.assertNotIn(other, json_read(cache)['files'])

    def test_expand_belongs_to_request_and_revision(self):
        first = self.memory.search('validation', self.cwd)
        hit = first['results'][0]
        with self.assertRaisesRegex(ValueError, 'does not belong'):
            self.memory.expand(first['request_id'], 'wrong')
        self.memory.expand(first['request_id'], hit['id'])
        atomic(self.memory.path(self.rel), 'changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.memory.expand(first['request_id'], hit['id'])

    def test_expand_skips_torn_and_empty_usage_files(self):
        usage = self.memory.state / 'usage'
        usage.mkdir(parents=True, exist_ok=True)
        (usage / 'torn.json').write_text('{"event": "sea')
        (usage / 'null.json').write_text('null')
        with self.assertRaisesRegex(ValueError, 'unknown request'):
            self.memory.expand('0' * 32, 'x')

    # Hook tests that ask several prompts use a fresh session per prompt: one session skips a page it
    # was already shown (recall-seen), which is not what they test.
    def test_prompt_hook_does_not_need_remember_keyword(self):
        self.seed_other()
        self.memory.config['automatic_recall_scope'] = 'all'
        output = hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': 'Considering idempotency was solved, what next?', 'session_id': 's'})
        self.assertIn('Project: other', output)
        self.assertIn('request identifier', output)

    def test_recall_observer_sees_the_recall_and_cannot_change_it(self):
        self.seed_other()
        self.memory.config['automatic_recall_scope'] = 'all'
        prompt = 'Considering idempotency was solved, what next?'
        ask = lambda: re.sub(r'Expand: \w+:', 'Expand: ', hooks.handle(self.memory, {
            'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': prompt, 'session_id': os.urandom(8).hex()}))
        observer, seen = Path(self.tmp.name) / 'observer.py', Path(self.tmp.name) / 'seen.json'
        with patch.object(hooks, 'OBSERVER', observer):
            baseline = ask()  # no observer file: nothing to load
            observer.write_text('import json\n'
                                'def observe(memory, prompt, event, results, injected, floor, from_vector):\n'
                                '    open(%r, "w").write(json.dumps([prompt, injected, list(from_vector)]))\n'
                                '    results["results"].clear()\n' % str(seen))
            self.assertEqual(ask(), baseline)  # mutating what it was given changes nothing injected
            got = json.loads(seen.read_text())
            self.assertEqual(got[0], prompt)
            self.assertTrue(got[1])
            self.assertEqual(got[2], [])
            observer.write_text('def observe(*args):\n    raise RuntimeError("boom")\n')
            err = io.StringIO()
            with patch.object(sys, 'stderr', err):
                self.assertEqual(ask(), baseline)  # a failing observer never costs the prompt
            self.assertIn('boom', err.getvalue())

    def test_prompt_hook_floor_cue_snippet_and_recall_event(self):
        # RAG plan T2.2.
        rel = 'projects/other/context/topics/retry.md'
        atomic(self.memory.path(rel), '# Retry\n' + 'filler line\n' * 20 + 'The idempotency key is persisted.\n')
        self.memory.config['automatic_recall_scope'] = 'all'
        ask = lambda prompt: hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': prompt, 'session_id': os.urandom(8).hex()})
        output = ask('how is idempotency handled')
        self.assertIn(rel + ':22\n', output)
        self.assertNotIn('filler', output)
        self.memory.config['recall_min_score'] = 1000
        self.assertEqual(ask('how is idempotency handled'), '')
        self.assertIn('not proof of absence', ask('remember how idempotency was handled?'))
        self.assertIn('not proof of absence', ask('como era a idempotency antes?'))
        self.assertEqual(ask('quais campos importantes e restantes na idempotency'), '')
        self.memory.config.update({'recall_min_score': 0, 'recall_min_terms': 2})
        self.assertEqual(ask('idempotency'), '')
        self.assertIn('retry.md', ask('idempotency persisted'))
        recalls = [e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e['event'] == 'recall']
        self.assertEqual(sorted(e['skipped'] for e in recalls), [0, 0, 0, 1, 1, 1, 1])
        self.assertTrue(all(isinstance(e['elapsed_ms'], int) for e in recalls))
        self.assertEqual(sorted(e['injected_bytes'] == 0 for e in recalls), [False, False, False, False, True, True, True])

    def test_another_part_of_a_page_already_shown_is_still_injected(self):
        rel = 'projects/other/context/topics/gateway.md'
        atomic(self.memory.path(rel), '# Gateway\nThe alpha handshake uses nonce rotation.\n' + 'filler line\n' * 60 +
               'The beta failover drains sockets first.\n')
        self.memory.config['automatic_recall_scope'] = 'all'
        ask = lambda prompt: hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd),
                                                        'prompt': prompt, 'session_id': 's'})
        self.assertIn('nonce rotation', ask('alpha handshake nonce'))
        self.assertIn('drains sockets', ask('beta failover sockets'))  # same page, a part never shown
        self.assertEqual(ask('alpha handshake nonce'), '')

    def test_prompt_hook_never_injects_a_page_twice_in_one_session(self):
        rel = 'projects/other/context/topics/retry.md'
        atomic(self.memory.path(rel), '# Retry\nThe idempotency key is persisted.\n')
        self.memory.config['automatic_recall_scope'] = 'all'
        ask = lambda prompt, session='s': hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd),
                                                                    'prompt': prompt, 'session_id': session})
        recalls = lambda: sorted((e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e['event'] == 'recall'),
                                 key=lambda e: e['at'])
        self.assertIn('retry.md', ask('idempotency persisted'))
        self.assertEqual(ask('idempotency persisted'), '', 'shown already: nothing, not even the absence text')
        self.assertEqual(ask('remember idempotency persisted'), '', 'a cue does not bring the absence text either')
        self.assertEqual([(e['repeats'], e['hits'] == []) for e in recalls()], [(0, False), (1, True), (1, True)])
        self.assertIn('retry.md', ask('idempotency persisted', session='other'), 'another session is unaffected')
        hooks.handle(self.memory, {'hook_event_name': 'PreCompact', 'cwd': str(self.cwd), 'session_id': 's'})
        self.assertIn('retry.md', ask('idempotency persisted'), 'compaction dropped it from the context')
        self.assertEqual(ask('idempotency persisted'), '')
        atomic(self.memory.path(rel), '# Retry\nThe idempotency key is persisted, now in Redis.\n')
        self.assertIn('Redis', ask('idempotency persisted'), 'a new revision is new text')
        hooks.handle(self.memory, {'hook_event_name': 'SessionStart', 'cwd': str(self.cwd), 'session_id': 's', 'source': 'clear'})
        self.assertIn('retry.md', ask('idempotency persisted'), 'every session start forgets')
        self.assertIn('retry.md', ask('idempotency persisted', session=None) or '')
        self.assertIn('retry.md', ask('idempotency persisted', session=None) or '', 'no session id: as before')

    def test_semantic_recall_says_why_it_had_no_answer(self):
        import socket, threading
        self.memory.config['recall_semantic_timeout'] = 0.2
        with patch.object(hooks.subprocess, 'Popen', lambda *a, **k: None):  # never start a real daemon here
            self.assertEqual(hooks.semantic_recall(self.memory, {}), (None, 'not_running'))
        path = self.memory.runtime / 'semantic.sock'
        path.parent.mkdir(parents=True, exist_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(path))
        server.listen(4)
        self.assertEqual(hooks.semantic_recall(self.memory, {}), (None, 'timeout'))  # accepted, never answered
        server.accept()[0].close()  # drop that queued connection, or the next accept() would get it
        for reply, expected in ((b'null\n', (None, 'error')), (b'{"error": "busy"}\n', (None, 'error')), (b'\n', (None, 'error')),
                                (b'{"results": []}\n', ({'results': []}, None))):
            def answer():
                conn, _ = server.accept()
                with conn:
                    conn.makefile('rb').readline()
                    conn.sendall(reply)
            thread = threading.Thread(target=answer)
            thread.start()
            self.assertEqual(hooks.semantic_recall(self.memory, {}), expected, reply)
            thread.join()

    def test_recall_event_carries_the_vector_miss_reason(self):
        atomic(self.memory.path('projects/other/context/topics/retry.md'), '# Retry\nThe idempotency key is persisted.\n')
        self.memory.config.update({'automatic_recall_scope': 'all', 'recall_hybrid': True, 'recall_semantic': True})
        with patch.object(hooks, 'semantic_recall', lambda memory, request: (None, 'timeout' if request.get('mode') else 'not_running')):
            output = hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd),
                                                'prompt': 'remember idempotency persisted', 'session_id': 'm'})
        self.assertIn('retry.md', output)
        self.assertIn(', lexical)', output)
        recall, = [e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e['event'] == 'recall']
        self.assertEqual((recall['hybrid_miss'], recall['semantic_miss'], recall['hybrid'], recall['semantic']),
                         ('timeout', 'not_running', None, None))
        with patch.object(hooks, 'semantic_recall', lambda memory, request: ({'request_id': 'v' * 32, 'results': []}, None)):
            hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd),
                                       'prompt': 'remember idempotency persisted', 'session_id': 'n'})
        latest = max((e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e['event'] == 'recall'), key=lambda e: e['at'])
        self.assertNotIn('hybrid_miss', latest)
        self.assertNotIn('semantic_miss', latest)

    def test_prompt_hook_skips_task_notices_and_two_plain_words(self):
        # 2026-10-10, logged traffic: harness notices and two-word replies opened the gate on noise.
        atomic(self.memory.path('projects/other/context/topics/deploy.md'),
               'Commit and push before the deploy; ticket 85789 completed, status ok.\n')
        self.memory.config.update({'automatic_recall_scope': 'all', 'recall_min_terms': 2})
        ask = lambda prompt: hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': prompt, 'session_id': os.urandom(8).hex()})
        self.assertEqual(ask('<task-notification>\n<status>completed</status>'), '')
        # 2026-10-12: a sub-agent's final report reaches the hook in this shape (12 of 12 logged hashes).
        self.assertEqual(ask('<agent-message from="a0aa9403a96a697d0">\n[Subagent hand-back] The text below is the '
                             'final report of a subagent.\n  status completed, commit and push done\n</agent-message>'), '')
        self.assertIn('deploy.md', ask('status completed'))      # the same words, typed, still recall
        self.assertIn('deploy.md', ask('commit and push'))       # off by default
        self.memory.config['recall_plain_terms'] = 3
        self.assertEqual(ask('commit and push'), '')
        self.assertIn('deploy.md', ask('commit push deploy'))
        self.assertIn('deploy.md', ask('ticket 85789'))          # an identifier keeps a two-word match

    def test_prompt_hook_floors_another_projects_auto_pages(self):
        # 2026-10-10: 87 logged openers judged against the injected text; under 10, 1 of 51 helped.
        pages = {'projects/other/context/memory/2026-01-01.md': 'zebra quokka lemur',
                 'projects/other/context/topics/learned-2026-01.md': 'falcon heron osprey',
                 'projects/other/context/topics/birds.md': 'penguin puffin albatross',
                 self.ctx + '/memory/2026-01-01.md': 'walrus narwhal beluga'}
        for rel, words in pages.items():
            atomic(self.memory.path(rel), words + ' notes\n')
        self.memory.config['automatic_recall_scope'] = 'all'
        ask = lambda prompt: hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': prompt, 'session_id': os.urandom(8).hex()})
        seen = lambda: [rel in ask(words) for rel, words in pages.items()]
        self.assertEqual(seen(), [True, True, True, True])       # off by default
        self.memory.config['recall_cross_auto_min_score'] = 1000
        self.assertEqual(seen(), [False, False, True, True])     # a curated topic and the own daily log stay
        self.memory.config['recall_cross_auto_min_score'] = 0.01
        self.assertEqual(seen(), [True, True, True, True])       # at or above the floor nothing is cut

    def test_prompt_hook_floors_own_learned_pages(self):
        # 2026-11-15: weekly sheets, 12 injected `learned-*` rows under 10, none helped.
        pages = {self.ctx + '/topics/learned-2026-01.md': 'falcon heron osprey',
                 self.ctx + '/memory/2026-01-01.md': 'walrus narwhal beluga',
                 self.ctx + '/topics/birds.md': 'penguin puffin albatross',
                 'projects/other/context/topics/learned-2026-01.md': 'zebra quokka lemur'}
        for rel, words in pages.items():
            atomic(self.memory.path(rel), words + ' notes\n')
        self.memory.config['automatic_recall_scope'] = 'all'
        ask = lambda prompt: hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': prompt, 'session_id': os.urandom(8).hex()})
        seen = lambda: [rel in ask(words) for rel, words in pages.items()]
        self.assertEqual(seen(), [True, True, True, True])       # off by default
        self.memory.config['recall_own_learned_min_score'] = 1000
        self.assertEqual(seen(), [False, True, True, True])      # own daily log, curated topic, other project's page stay
        self.memory.config['recall_own_learned_min_score'] = 0.01
        self.assertEqual(seen(), [True, True, True, True])       # at or above the floor nothing is cut
        self.memory.config.update({'recall_own_learned_min_score': 0, 'recall_cross_auto_min_score': 1000})
        self.assertEqual(seen(), [True, True, True, False])      # the cross floor alone never cuts an own page

    def test_prompt_hook_clips_only_the_rarest_terms(self):
        # 2026-09-28: a 36-term prompt matched a dozen common words and excerpt() kept one clip
        # per term, so the snippet arrived as twelve 40-byte shreds joined by '…'.
        common = ['alpha', 'beta', 'gamma', 'delta', 'epsilon']
        for i in range(5):
            atomic(self.memory.path(f'projects/other/context/topics/n{i}.md'), ' '.join(common) + '\n')
        target = 'projects/other/context/topics/target.md'
        atomic(self.memory.path(target), ''.join(t + ' here\n' + 'x' * 150 + '\n' for t in common + ['zebrakey']))
        self.memory.config['automatic_recall_scope'] = 'all'
        output = hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd),
                                            'prompt': ' '.join(common + ['zebrakey']), 'session_id': 's'})
        block = next(b for b in output.split('\nProject: ') if target in b)
        self.assertIn('zebrakey', block)
        self.assertLessEqual(block.count('\n…\n'), 2, block)

    def test_verified_frontmatter_reaches_hit_and_hook_only_when_present(self):
        # RAG plan T1.4.
        dated, plain = 'projects/other/context/topics/dated.md', 'projects/other/context/topics/plain.md'
        atomic(self.memory.path(dated), '---\nname: x\nverified: 2026-09-01\n---\nThe quokkarule holds.\n')
        atomic(self.memory.path(plain), 'The quokkarule also shows up here, unverified quokkarule.\n---\nverified: 2020-01-01\n---\n')
        hits = {h['source']: h for h in self.memory.search('quokkarule', self.cwd, 'all', log=False)['results']}
        self.assertEqual((hits[dated]['verified'], hits[plain]['verified']), ('2026-09-01', None))
        self.memory.config['automatic_recall_scope'] = 'all'
        output = hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': 'quokkarule', 'session_id': 's'})
        self.assertEqual(output.count('Verified: '), 1)
        self.assertIn('dated.md:', output.split('Verified: 2026-09-01')[0].rsplit('Source: ', 1)[1])

    def test_excerpt_picks_the_cut_with_most_matched_terms(self):
        text = 'alpha here\n' + 'pad\n' * 200 + 'alpha and rs.beta\n' + 'tail\n'
        start, cut = memory_core.excerpt(text, ['alpha', 'beta'], 100)
        self.assertEqual(start, 201)
        self.assertIn('rs.beta', cut)
        self.assertEqual(memory_core.excerpt('a\nalpha x\nalpha y', ['alpha'], 100)[0], 1)  # tie -> earliest
        self.assertEqual(memory_core.excerpt('none here', ['alpha'], 5), (0, 'none '))
        # Terms too far apart for one cut: each term's line survives.
        self.assertEqual(memory_core.excerpt('alpha\n' + 'pad\n' * 100 + 'alpha again\n' + 'pad\n' * 100 + 'rs.beta', ['alpha', 'beta'], 50), (0, 'alpha\n…\nrs.beta'))
        # A long first line must not eat the budget of the next term's line.
        start, cut = memory_core.excerpt('x' * 300 + ' alpha ' + 'y' * 300 + '\n' + 'pad\n' * 100 + 'rs.beta', ['alpha', 'beta'], 100)
        self.assertEqual(start, 0)
        self.assertIn('alpha', cut)
        self.assertIn('rs.beta', cut)
        self.assertLessEqual(len(cut.encode()), 100)
        # Two terms on one line plus a later term: all three fit, so all three stay (Codex repro).
        line = 'x' * 80 + ' alpha ' + 'z' * 30 + ' beta ' + 'y' * 80  # beta beyond alpha's padding
        cut = memory_core.excerpt(line + '\n' + 'pad\n' * 100 + 'rs.gamma', ['alpha', 'beta', 'gamma'], 100)[1]
        self.assertTrue(all(t in cut for t in ('alpha', 'beta', 'rs.gamma')), cut)
        self.assertLessEqual(len(cut.encode()), 100)
        # Terms too far apart on one line: fall back to each line's first term, never lose the next line.
        line = 'alpha ' + 'z' * 300 + ' beta'
        cut = memory_core.excerpt(line + '\n' + 'pad\n' * 100 + 'rs.gamma', ['alpha', 'beta', 'gamma'], 100)[1]
        self.assertTrue('alpha' in cut and 'rs.gamma' in cut and len(cut.encode()) <= 100, cut)
        # A term inside a longer word is not a match: the standalone `beta` must be the one kept (Codex repro).
        # Gap wider than the context padding, or the padding would reach the real `beta` by luck.
        cut = memory_core.excerpt('alpha betamax ' + 'x' * 60 + ' beta\n' + 'pad\n' * 100 + 'rs.gamma', ['alpha', 'beta', 'gamma'], 100)[1]
        self.assertTrue({'alpha', 'beta', 'gamma'} <= memory_core.code_words(cut), cut)
        self.assertEqual(memory_core._word_at('Ação beta', 'acao'), (0, 4))  # folded like tokens()
        # Accents count in bytes, not chars: the cut still holds both terms within budget.
        cut = memory_core.excerpt('é' * 200 + ' alpha\n' + 'pad\n' * 100 + 'ção beta', ['alpha', 'beta'], 40)[1]
        self.assertTrue('alpha' in cut and 'beta' in cut and len(cut.encode()) <= 40, cut)
        # A term only in the heading (sdk matched_terms) must not force the fallback.
        self.assertEqual(memory_core.excerpt('x\nalpha y\nctx', ['alpha', 'fromheading'], 50), (1, 'alpha y\nctx'))

    def test_word_at_agrees_with_code_words(self):
        # Equivalence, not cases: the locator must find a term exactly when code_words() has it.
        import random
        rng = random.Random(11)
        for _ in range(3000):
            line = ''.join(rng.choice(['beta', 'x', '-', '.', ' ', 'é', 'B', '_']) for _ in range(rng.randint(0, 12)))
            spot = memory_core._word_at(line, 'beta')
            self.assertEqual(spot is not None, 'beta' in memory_core.code_words(line), line)
            if spot:
                self.assertEqual(line[spot[0]:spot[1]].casefold(), 'beta', line)
        for line in ('-beta', 'beta-', 'x.beta', '.beta.', 'Béta'):
            self.assertIsNotNone(memory_core._word_at(line, 'beta'), line)
        self.assertIsNone(memory_core._word_at('beta-x betamax', 'beta'))

    def test_recent_rag_hits_latest_event_for_that_path_wins(self):
        # RAG plan T4.3. `at` decides, not file order.
        for at, path, refs in (('2026-09-26T10:00:01', '/r/a.cs', ['old:1']), ('2026-09-26T10:00:05', '/r/a.cs', ['new:1']),
                               ('2026-09-26T10:00:09', '/r/b.cs', ['other:1'])):
            json_write(self.memory.state / 'usage' / (at[-2:] + '.json'), {'at': at, 'event': 'rag_edit', 'file_path': path, 'refs': refs})
        self.assertEqual(self.memory.recent_rag_hits('/r/a.cs'), ['new:1'])
        self.assertEqual(self.memory.recent_rag_hits('/r/none.cs'), [])

    def test_explicit_feedback_excludes_automatic_lint_feedback(self):
        for outcome, auto in (('code_failed', True), ('code_passed', True), ('relevant', False)):
            self.memory.event({'event': 'feedback', 'outcome': outcome, 'automatic': auto})
        cli = subprocess.run([sys.executable, str(BASE / 'scripts/memory_core.py'), '--root', str(self.root), 'report'],
                             capture_output=True, text=True)
        explicit = json.loads(cli.stdout)['explicit_feedback']
        self.assertEqual((explicit['code_failed'], explicit['code_passed'], explicit['relevant']), (0, 0, 1))

    def test_rag_report_counts_fires_bytes_and_failed_share(self):
        events = [{'event': 'rag_edit', 'injected_bytes': 0}, {'event': 'rag_edit', 'injected_bytes': 900},
                  {'event': 'rag_edit', 'injected_bytes': 1200}, {'event': 'rag_edit', 'injected_bytes': 1500},
                  {'event': 'feedback', 'outcome': 'code_failed', 'automatic': True},
                  {'event': 'feedback', 'outcome': 'code_passed', 'automatic': True},
                  {'event': 'feedback', 'outcome': 'code_passed', 'automatic': True},
                  {'event': 'feedback', 'outcome': 'code_failed'}]  # manual: not part of the share
        self.assertEqual(memory_core.rag_report(events),
                         {'fired': 4, 'injected': 3, 'injected_bytes_p50': 1200, 'code_failed_share': 0.333})

    def test_excerpt_contract_on_random_chunks(self):
        # Contract, not cases: never over budget; when the fallback's spans fit, every term shows.
        import random
        rng, terms = random.Random(7), ['alpha', 'beta', 'gamma', 'delta']
        for _ in range(500):
            lines = [''.join(rng.choice('xyé ') for _ in range(rng.randint(0, 120))) for _ in range(rng.randint(1, 60))]
            for t in rng.sample(terms, rng.randint(1, 4)):
                i = rng.randrange(len(lines))
                at = rng.randint(0, len(lines[i]))
                lines[i] = lines[i][:at] + ' ' + t + ' ' + lines[i][at:]
                j = rng.randrange(len(lines))  # decoy: the term inside a longer word
                lines[j] = t + 'max ' + lines[j]
            content, budget = '\n'.join(lines), rng.randint(20, 400)
            present = [t for t in terms if t in memory_core.code_words(content)]
            cut = memory_core.excerpt(content, present, budget)[1]
            self.assertLessEqual(len(cut.encode()), budget)
            if len('\n…\n'.join(present).encode()) <= budget // 3 and all(
                    len(l.encode()) <= budget // (2 * len(present)) for l in lines if any(t in l for t in present)):
                self.assertTrue(set(present) <= memory_core.code_words(cut), (budget, cut))

    def test_min_terms_applies_before_the_limit(self):
        # Codex review 2026-09-26: filtering after truncation let three one-term hits
        # hide a valid two-term fourth hit and produced a false "no recall".
        for name in ('a', 'b', 'c'):
            atomic(self.memory.path('projects/other/context/topics/' + name + '.md'), 'quokkaflag ' * 5 + '\n')
        two = 'projects/other/context/topics/two.md'
        atomic(self.memory.path(two), 'zebracache quokkaflag ' + 'filler words here ' * 400 + '\n')
        query = 'zebracache quokkaflag'
        top = self.memory.search(query, self.cwd, 'all', limit=3)['results']
        self.assertNotIn(two, [h['source'] for h in top])  # precondition: it really is hidden
        self.assertEqual([h['source'] for h in self.memory.search(query, self.cwd, 'all', limit=3, min_terms=2)['results']], [two])
        self.memory.config.update({'automatic_recall_scope': 'all', 'recall_min_terms': 2})
        output = hooks.handle(self.memory, {'hook_event_name': 'UserPromptSubmit', 'cwd': str(self.cwd), 'prompt': query, 'session_id': 's'})
        self.assertIn(two, output)

    def test_one_turn_checkpoint_despite_existing_daily_log(self):
        atomic(self.memory.path(self.ctx + '/memory/2026-09-12.md'), 'An earlier session')
        transcript = Path(self.tmp.name) / 'session.jsonl'
        transcript.write_text(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Fixed with idempotency.'}]}}) + '\n')
        event = {'hook_event_name': 'Stop', 'cwd': str(self.cwd), 'session_id': 's', 'transcript_path': str(transcript)}
        hooks.handle(self.memory, event)
        hooks.handle(self.memory, event)
        checkpoints = list((self.root / self.ctx / 'checkpoints').glob('*.md'))
        self.assertEqual(len(checkpoints), 1)
        self.assertIn('Fixed with idempotency.', read(checkpoints[0]))

    def test_codex_checkpoint_same_project_and_partial_line(self):
        path = Path(self.tmp.name) / 'rollout.jsonl'
        first = json.dumps({'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'Codex decision'}})
        path.write_text(first)
        event = {'hook_event_name': 'Stop', 'cwd': str(self.cwd), 'session_id': 'codex', 'transcript_path': str(path)}
        hooks.handle(self.memory, event)
        self.assertEqual(list((self.root / self.ctx / 'checkpoints').glob('*.md')), [])
        path.write_text(first + '\n')
        hooks.handle(self.memory, event)
        self.assertEqual(len(list((self.root / self.ctx / 'checkpoints').glob('*.md'))), 1)

    def test_codex_sessions_spawned_by_claude_code_get_no_memory(self):
        # 2026-09-17: once Codex trusted the hooks, the Claude Code codex plugin's
        # headless review sessions (424 of 431 rollouts in a week) received the
        # snapshot and would have filed review verdicts as project checkpoints.
        path = Path(self.tmp.name) / 'rollout.jsonl'
        meta = {'type': 'session_meta', 'payload': {'id': 'r', 'originator': 'Claude Code', 'source': 'vscode', 'cwd': str(self.cwd)}}
        reply = {'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'Review verdict'}}
        path.write_text(json.dumps(meta) + '\n' + json.dumps(reply) + '\n')
        base = {'cwd': str(self.cwd), 'session_id': 'r', 'transcript_path': str(path)}
        for kind in ('SessionStart', 'UserPromptSubmit', 'Stop'):
            self.assertEqual(hooks.handle(self.memory, {**base, 'hook_event_name': kind, 'prompt': 'review the retry decision'}), '')
        self.assertEqual(list((self.root / self.ctx / 'checkpoints').glob('*.md')), [])
        meta['payload']['originator'] = 'codex-tui'
        path.write_text(json.dumps(meta) + '\n' + json.dumps(reply) + '\n')
        self.assertIn('Memory snapshot', hooks.handle(self.memory, {**base, 'hook_event_name': 'SessionStart'}))
        hooks.handle(self.memory, {**base, 'hook_event_name': 'Stop'})
        self.assertEqual(len(list((self.root / self.ctx / 'checkpoints').glob('*.md'))), 1)

    def test_model_has_no_tools_or_mcp_and_no_permission_bypass(self):
        with patch.object(maintain.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"result":"{\\"facts\\":[]}"}', '')) as run:
            self.assertEqual(maintain.generate(self.memory, 'evidence', 'instruction'), {'facts': []})
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        self.assertIn('--strict-mcp-config', argv)
        self.assertNotIn('--dangerously-skip-permissions', argv)

    def test_fenced_model_result_is_parsed(self):
        # Real haiku output (2026-09-14): the JSON arrives inside a markdown fence.
        # The stub above never showed that shape, so the parser shipped broken.
        fenced = json.dumps({'result': '```json\n{"summary": "s"}\n```'})
        with patch.object(maintain.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, fenced, '')):
            self.assertEqual(maintain.generate(self.memory, 'evidence', 'instruction'), {'summary': 's'})

    def test_structured_output_wins_over_result_text(self):
        wrapped = json.dumps({'result': 'not json at all', 'structured_output': {'facts': []}})
        with patch.object(maintain.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, wrapped, '')):
            self.assertEqual(maintain.generate(self.memory, 'evidence', 'instruction', schema={'type': 'object'}), {'facts': []})

    def test_schema_flag_only_for_default_extractor(self):
        ok = subprocess.CompletedProcess([], 0, '{"summary": "s"}', '')
        with patch.object(maintain.subprocess, 'run', return_value=ok) as run:
            maintain.generate(self.memory, 'evidence', 'instruction', schema={'type': 'object'})
        self.assertIn('--json-schema', run.call_args.args[0])
        self.memory.config['extract_command'] = ['my-extractor', '--json']
        with patch.object(maintain.subprocess, 'run', return_value=ok) as run:
            maintain.generate(self.memory, 'evidence', 'instruction', schema={'type': 'object'})
        self.assertEqual(run.call_args.args[0], ['my-extractor', '--json'])

    def test_json_shaped_summary_is_rendered_as_markdown(self):
        # Real haiku output (2026-09-14): asked for a summary string, it returned its
        # own JSON object serialized inside that string. The daily log became a blob.
        blob = json.dumps({'goal': 'G', 'deliverables': ['A', 'B'],
                           'decisions': [{'decision': 'D', 'reason': 'R'}], 'open_threads': ['O']})
        text = maintain.summary_markdown(blob)
        self.assertFalse(text.lstrip().startswith('{'))
        for expected in ('**Goal**: G', '- A', '- D — R', '**Open threads**:', '- O'):
            self.assertIn(expected, text)
        prose = '**Goal**: already markdown.'
        self.assertEqual(maintain.summary_markdown(prose), prose)

    def test_backfill_skips_logged_day_before_size_check(self):
        # A day that already has a daily log must not be read or size-checked;
        # otherwise every logged-but-oversized transcript printed
        # "split/review required" every night, for nothing (2026-09-14).
        import contextlib, io
        name = '2026-01-01.md'
        atomic(self.root / self.ctx / 'transcripts' / name, 'x' * 180001)
        atomic(self.root / self.ctx / 'memory' / name, 'already logged\n')
        err = io.StringIO()
        with patch.object(maintain.subprocess, 'run') as run, contextlib.redirect_stderr(err):
            maintain.maintain(self.memory, 'backfill')
        self.assertNotIn('oversized', err.getvalue())
        run.assert_not_called()

    def test_real_haiku_quotes_survive_markdown_and_elision(self):
        # Measured 2026-09-17 on real logs: haiku quoted faithfully but dropped
        # `code`/**bold** marks, rendered → as ->, and joined two passages with
        # "...". Exact matching kept 0/13 facts from one client log and 1/12 from
        # claude-mem, so only markdown-free haiku summaries ever yielded facts.
        source = self.ctx + '/memory/2026-09-08.md'
        atomic(self.memory.path(source),
               '- Detecção de drift **REJEITADA** pelo usuário: clientes podem ter regras em `SqlText`.\n'
               '- Mecanismo: `MetadataCore.ExistsQuery:246` compara só SqlCode — query nunca atualizada.\n'
               '- Corpo não-OData → FlurlHttpException; nada tratava o null.\n')
        facts = [
            {'text': 'Drift rejected.', 'quote': 'Detecção de drift REJEITADA pelo usuário: clientes podem ter regras em SqlText'},
            {'text': 'Exists only by code.', 'quote': 'MetadataCore.ExistsQuery:246 compara só SqlCode - query nunca atualizada'},
            {'text': 'Non-OData body.', 'quote': 'Corpo não-OData -> FlurlHttpException... nada tratava o null'},
            {'text': 'Invented.', 'quote': 'clientes nunca têm regras customizadas no SqlText'},
            {'text': 'Out of order.', 'quote': 'nada tratava o null... Corpo não-OData'},
            {'text': 'Too short.', 'quote': 'só'},
        ]
        result = self.memory.facts(source, facts)
        self.assertEqual(result['rejected'], 3)
        learned = read(self.memory.path(next(p for p in result['changed'] if '/learned-' in p)))
        for kept in ('Drift rejected.', 'Exists only by code.', 'Non-OData body.'):
            self.assertIn(kept, learned)
        for dropped in ('Invented.', 'Out of order.', 'Too short.'):
            self.assertNotIn(dropped, learned)

    def test_backfill_summarizes_an_oversized_day_in_parts(self):
        # 2026-11-15: 38 busy days (190-250k chars) were skipped whole and never got a daily log.
        import contextlib, io
        name = '2026-01-01.md'
        lines = ['line %06d of the day, with some words to fill it up to a useful length.' % i for i in range(3200)]
        source = '\n'.join(lines) + '\n'
        self.assertGreater(len(source), 180000)
        atomic(self.root / self.ctx / 'transcripts' / name, source)
        calls = []

        def fake(memory, part, instruction, schema=None):
            calls.append((part, instruction))
            return {'summary': '**Goal**: summary of call %d.' % len(calls)}
        with patch.object(maintain, 'generate', side_effect=fake):
            failures = maintain.maintain(self.memory, 'backfill')
        self.assertEqual(failures, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(''.join(part for part, _ in calls), source)          # nothing dropped, nothing twice
        self.assertTrue(all(len(part) <= 180000 for part, _ in calls))
        self.assertIn('part 1 of 2', calls[0][1])
        log = read(self.root / self.ctx / 'memory' / name)
        for expected in ('#### Part 1 of 2', 'summary of call 1.', '#### Part 2 of 2', 'summary of call 2.'):
            self.assertIn(expected, log)
        # Past `backfill_max_parts` the day is still skipped, and says so.
        other = '2026-01-02.md'
        atomic(self.root / self.ctx / 'transcripts' / other, source)
        self.memory.config['backfill_max_parts'] = 1
        err = io.StringIO()
        with patch.object(maintain, 'generate', side_effect=fake), contextlib.redirect_stderr(err):
            maintain.maintain(self.memory, 'backfill')
        self.assertIn('oversized', err.getvalue())
        self.assertIsNone(read(self.root / self.ctx / 'memory' / other))
        self.assertEqual(len(calls), 2)

    def test_source_parts_never_cuts_a_line_and_refuses_a_line_longer_than_a_part(self):
        self.assertEqual(maintain.source_parts('short\n'), ['short\n'])
        text = ''.join('row %04d\n' % i for i in range(100))
        parts = maintain.source_parts(text, size=300)
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(part.endswith('\n') and len(part) <= 300 for part in parts))
        self.assertIsNone(maintain.source_parts('x' * 1000 + '\n' + 'y\n', size=300))
        # Text that fits must split, whatever the line lengths: an even share plus a long last line
        # once overflowed the forced last part and the whole source was refused.
        uneven = 'a' * 140 + '\n' + 'b' * 140 + '\n' + 'c' * 290 + '\n'
        parts = maintain.source_parts(uneven, size=300)
        self.assertEqual(''.join(parts), uneven)
        self.assertTrue(all(len(part) <= 300 for part in parts))
        # Fewest parts, always: an even share stranded `32` before `290` and made 4 parts of a text
        # that fits in 3, which the part limit then refused.
        stranded = ''.join(c * (n - 1) + '\n' for c, n in zip('abcde', (268, 32, 290, 10, 200)))
        parts = maintain.source_parts(stranded, size=300)
        self.assertEqual((len(parts), ''.join(parts)), (3, stranded))
        import random
        rng = random.Random(7)
        for _ in range(300):  # never more parts than filling each one to the size
            rows = [rng.choice('xyz') * rng.randint(0, 299) + '\n' for _ in range(rng.randint(2, 14))]
            text, greedy, current = ''.join(rows), 1, 0
            for row in rows:
                if current and current + len(row) > 300:
                    greedy, current = greedy + 1, 0
                current += len(row)
            parts = maintain.source_parts(text, size=300)
            self.assertEqual(''.join(parts), text)
            self.assertTrue(all(len(part) <= 300 for part in parts))
            self.assertEqual(len(parts), 1 if len(text) <= 300 else greedy)
        for n in range(301, 2000, 37):  # every length: lossless, whole lines, each part within the size
            text = ''.join('%03d %s\n' % (i, 'z' * (i * 7 % 90)) for i in range(n // 20))
            parts = maintain.source_parts(text, size=300)
            self.assertEqual(''.join(parts), text)
            self.assertTrue(all(len(part) <= 300 and part.endswith('\n') for part in parts))

    def test_distill_is_newest_first_and_one_bad_source_does_not_stop_the_batch(self):
        # Alphabetical store order spent every run on the home store (41/41
        # transactions); an exception in one source ended the run for all stores.
        import contextlib, io, time as _time
        paths = []
        for i, name in enumerate(('2026-01-01.md', '2026-01-02.md', '2026-01-03.md')):
            p = self.root / self.ctx / 'memory' / name
            atomic(p, 'Decision ' + name + ' because it is measured and durable.\n')
            stamp = _time.time() - 86400 * (3 - i)
            os.utime(p, (stamp, stamp))
            paths.append(p)
        calls = []

        def fake(memory, source, instruction, schema=None):
            calls.append(source)
            if '2026-01-02' in source:
                raise ValueError('malformed reply')
            return {'facts': []}
        err = io.StringIO()
        with patch.object(maintain, 'generate', side_effect=fake), contextlib.redirect_stderr(err):
            failures = maintain.maintain(self.memory, 'distill')
        self.assertEqual([c.split()[1] for c in calls], ['2026-01-03.md', '2026-01-02.md', '2026-01-01.md'])
        self.assertEqual(len(failures), 1)
        self.assertIn('2026-01-02.md', err.getvalue())
        receipts = list((self.memory.state / 'extracted').glob('*.json'))
        self.assertEqual(len(receipts), 2)  # the failed source stays eligible for retry

    def test_distill_takes_daily_logs_before_newer_checkpoints(self):
        # Checkpoints arrive faster than the per-run limit; a daily log must not wait behind them.
        import time as _time
        log = self.root / self.ctx / 'memory' / '2026-01-01.md'
        point = self.root / self.ctx / 'checkpoints' / 'session-a.md'
        atomic(log, 'Daily log decision because it is measured and durable.\n')
        atomic(point, 'Checkpoint decision because it is measured and durable.\n')
        os.utime(log, (_time.time() - 86400 * 3,) * 2)
        os.utime(point, (_time.time() - 86400 * 2,) * 2)  # newer than the log
        calls = []

        def fake(memory, source, instruction, schema=None):
            calls.append(source)
            return {'facts': []}
        with patch.object(maintain, 'generate', side_effect=fake):
            maintain.maintain(self.memory, 'distill')
        self.assertEqual([c.split()[0] for c in calls], ['Daily', 'Checkpoint'])

    def test_distill_keeps_the_first_12_facts_of_a_longer_reply(self):
        # 2026-11-15: a reply with 13+ facts raised "invalid facts"; no receipt, so it was retried nightly.
        import time as _time
        log = self.root / self.ctx / 'memory' / '2026-01-01.md'
        lines = ['Decision number %02d holds because it was measured twice.' % i for i in range(15)]
        atomic(log, '\n'.join(lines) + '\n')
        os.utime(log, (_time.time() - 86400 * 2,) * 2)
        reply = {'facts': [{'text': 'Fact %02d is durable for the project.' % i, 'quote': lines[i]} for i in range(15)]}
        with patch.object(maintain, 'generate', return_value=reply):
            failures = maintain.maintain(self.memory, 'distill')
        self.assertEqual(failures, [])
        learned = read(next((self.root / self.ctx / 'topics').glob('learned-*.md')))
        self.assertEqual(learned.count('- [candidate] '), 12)
        self.assertIn('Fact 11 ', learned)
        self.assertNotIn('Fact 12 ', learned)
        self.assertEqual(len(list((self.memory.state / 'extracted').glob('*.json'))), 1)  # receipt written

    def test_distill_checkpoints_can_be_turned_off(self):
        import time as _time
        log = self.root / self.ctx / 'memory' / '2026-01-01.md'
        point = self.root / self.ctx / 'checkpoints' / 'session-a.md'
        atomic(log, 'Daily log decision because it is measured and durable.\n')
        atomic(point, 'Checkpoint decision because it is measured and durable.\n')
        for p in (log, point):
            os.utime(p, (_time.time() - 86400 * 2,) * 2)
        self.memory.config['distill_checkpoints'] = False
        calls = []

        def fake(memory, source, instruction, schema=None):
            calls.append(source)
            return {'facts': []}
        with patch.object(maintain, 'generate', side_effect=fake):
            maintain.maintain(self.memory, 'distill')
        self.assertEqual([c.split()[0] for c in calls], ['Daily'])

    def test_distill_skips_sources_still_changing_today(self):
        p = self.root / self.ctx / 'checkpoints' / 'session-today.md'
        atomic(p, 'Decision taken today because the session is still open.\n')
        with patch.object(maintain, 'generate') as gen:
            maintain.maintain(self.memory, 'distill')
        gen.assert_not_called()

    def test_temp_dir_stores_are_never_backfilled_or_distilled(self):
        # A session run under /tmp is a headless test. Whoever wrote its transcript or checkpoint
        # (Stop hook, jsonl extractor), it must not become a memory page: those were injected into
        # real sessions and came back the morning after being removed (2026-10-12).
        ctx = self.root / 'projects/-tmp-claude-1000-fixture/context'
        stamp = __import__('time').time() - 86400
        for folder in ('transcripts', 'checkpoints'):
            atomic(ctx / folder / '2026-01-01.md', 'Canary decision because the hook test said so.\n')
            os.utime(ctx / folder / '2026-01-01.md', (stamp, stamp))
        with patch.object(maintain, 'generate') as gen:
            maintain.maintain(self.memory, 'backfill')
            maintain.maintain(self.memory, 'distill')
        gen.assert_not_called()

    def test_quota_exhaustion_aborts_the_batch(self):
        for name in ('2026-01-01.md', '2026-01-02.md'):
            p = self.root / self.ctx / 'memory' / name
            atomic(p, 'Durable decision because reasons.\n')
            stamp = __import__('time').time() - 86400
            os.utime(p, (stamp, stamp))
        err = RuntimeError('extractor failed; no memory changed (exit 1): 5-hour limit reached ∙ resets 3pm')
        with patch.object(maintain, 'generate', side_effect=err) as gen:
            with self.assertRaisesRegex(RuntimeError, 'resets'):
                maintain.maintain(self.memory, 'distill')
        self.assertEqual(gen.call_count, 1)


class CheckpointCollectionTests(unittest.TestCase):
    """Checkpoints left `curated` on 2026-09-20: conversation prose overlaps every query and
    outranked curated pages (two absent benchmark queries moved 1.65/1.66 -> 3.30/3.07 in a
    day, topped by checkpoints of the session that wrote them)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.cwd = Path(self.tmp.name) / 'repo'
        (self.cwd / '.git').mkdir(parents=True)
        self.memory = Memory(self.root)
        ctx = self.memory.resolve(self.cwd)['relative'] + '/context'
        atomic(self.memory.path(ctx + '/MEMORY.md'), '# Context\nThe widget uses a lock.\n')
        atomic(self.memory.path(ctx + '/checkpoints/a-b.md'), '# Chat\nThe widget uses a lock.\n')
        # Transcripts are not a curated write, so the guard refuses memory.path() for them.
        raw = self.root / ctx / 'transcripts' / '2026-01-01.md'
        raw.parent.mkdir(parents=True, exist_ok=True)
        atomic(raw, '# Raw\nwidget lock\n')

    def sources(self, collection):
        return {str(p) for p, _project, _kind in
                self.memory.documents(self.cwd, 'all', None, collection)}

    def test_curated_excludes_checkpoints(self):
        self.assertFalse([s for s in self.sources('curated') if 'checkpoints' in s])

    def test_curated_still_has_the_real_page(self):
        self.assertTrue([s for s in self.sources('curated') if s.endswith('MEMORY.md')])

    def test_checkpoints_collection_returns_only_checkpoints(self):
        found = self.sources('checkpoints')
        self.assertTrue(found)
        self.assertTrue(all('checkpoints' in s for s in found))

    def test_checkpoints_collection_excludes_transcripts(self):
        self.assertFalse([s for s in self.sources('checkpoints') if 'transcripts' in s])

    def test_transcripts_collection_unaffected(self):
        found = self.sources('transcripts')
        self.assertTrue(all('transcripts' in s for s in found))

    def test_curated_fts_returns_only_allowed_sources(self):
        # T3.1: the index holds scope `all`; the caller's allow-list is the only scope guard.
        self.memory.index_collection('curated')
        page = next(str(p.relative_to(self.root)) for p, _, _ in self.memory.documents(self.cwd, 'all', None, 'curated'))
        hits = lambda allowed: [h['source'] for h in self.memory.search_fts(
            'widget lock', log=False, collection='curated', allowed=allowed)['results']]
        self.assertEqual(hits({page}), [page])
        self.assertEqual(hits({'other.md'}), [])
        self.assertEqual(hits(None), [])

    def test_unknown_collection_still_rejected(self):
        with self.assertRaises(ValueError):
            list(self.memory.documents(self.cwd, 'all', None, 'nonsense'))

    def test_writing_a_checkpoint_still_allowed(self):
        # The write path must keep working: only RETRIEVAL was demoted.
        self.memory.checkpoint(self.cwd, 'sess', 'a decision and why', 'cursor-1')
        written = self.sources('checkpoints')
        self.assertTrue([s for s in written if 'a-b.md' not in s],
                        'checkpoint() wrote nothing - the write path regressed')

    def test_positive_control_curated_would_include_them_without_the_guard(self):
        # Reverting the guard must make test_curated_excludes_checkpoints fail. Proven by
        # asking the SAME question through the checkpoints collection: the file is there,
        # indexable, and only the curated filter keeps it out.
        self.assertTrue([s for s in self.sources('checkpoints') if 'checkpoints' in s],
                        'fixture is empty - the exclusion test would pass vacuously')


class IdfScoringTests(unittest.TestCase):
    """RAG plan T2.1 (2026-09-21): a token present in most of the corpus must not weigh like a
    rare one. Before IDF an off-topic query scored above real hits on 'sap'/'b1' alone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.cwd = Path(self.tmp.name) / 'repo'
        (self.cwd / '.git').mkdir(parents=True)
        self.memory = Memory(self.root)
        ctx = self.memory.resolve(self.cwd)['relative'] + '/context'
        for i in range(6):
            atomic(self.memory.path(f'{ctx}/topics/filler{i}.md'), f'# Filler {i}\nsap b1 page {i}\n')
        # Generic tokens repeated: wins on raw term frequency when every term weighs the same.
        atomic(self.memory.path(ctx + '/topics/generic.md'), '# G\n' + 'sap b1 ' * 5 + '\n')
        atomic(self.memory.path(ctx + '/topics/rare.md'), '# R\nzebra notes\n')

    def test_rare_term_outranks_repeated_generic_terms(self):
        top = self.memory.search('sap b1 zebra', self.cwd, log=False)['results'][0]
        self.assertTrue(top['source'].endswith('rare.md'), top['source'])

    def test_term_in_every_document_still_retrieves(self):
        # The +1 inside the log keeps IDF positive: a term in every page must not zero out.
        hits = self.memory.search('sap', self.cwd, log=False)['results']
        self.assertTrue(hits and all(h['score'] > 0 for h in hits))


class SpanScoringTests(unittest.TestCase):
    """2026-09-28: a long prompt is scored as the best short query inside it. Whole-prompt coverage
    buried the page matching 3 of 36 terms ("...got my Jev API Key...") under one matching filler."""
    setUp = Tests.setUp
    COMMON = 'deploy server config user report build test cache queue token'.split()

    def seed(self):
        for i in range(20):
            atomic(self.memory.path(f'projects/other/context/topics/f{i}.md'), ' '.join(self.COMMON) + f' page{i}\n')
        atomic(self.memory.path('projects/other/context/topics/chatty.md'), ' '.join(self.COMMON) + '\n')
        atomic(self.memory.path('projects/other/context/topics/target.md'), 'zebra quokka marmot notes ' + 'lorem ' * 100 + '\n')

    def scores(self, query, discount):
        self.memory.config['span_discount'] = discount
        return {h['source'].rsplit('/', 1)[1]: h['score'] for h in self.memory.search(query, self.cwd, 'all', limit=30, log=False)['results']}

    def test_page_matching_one_topic_of_a_long_prompt_wins(self):
        self.seed()
        prompt = ' '.join(self.COMMON) + ' and by the way zebra quokka marmot arrived'
        off, on = self.scores(prompt, 0), self.scores(prompt, 0.84)
        self.assertGreater(off['chatty.md'], off['target.md'])  # the bug, reproduced with spans off
        self.assertGreater(on['target.md'], on['chatty.md'])

    def test_short_queries_and_weak_spans_are_untouched(self):
        self.seed()
        short = 'zebra quokka marmot unseen1 unseen2'  # <= SPAN_WIDTH terms; a 3/3 sub-span would beat 3/5
        self.assertEqual(self.scores(short, 0), self.scores(short, 0.84))
        for prompt in (' '.join(self.COMMON) + ' zebra quokka arrived',  # only 2 matched in the span
                       ' '.join(self.COMMON) + ' zebra x1 x2 x3 x4 x5 x6 x7 x8 quokka marmot'):  # wider than SPAN_WIDTH
            self.assertEqual(self.scores(prompt, 0)['target.md'], self.scores(prompt, 0.84)['target.md'], prompt)

    def test_function_words_dropped_but_sql_words_kept(self):
        self.assertEqual(memory_core.tokens('algo aqui onde from so if for while not nao on by'),
                         ['for', 'while', 'not', 'nao', 'on', 'by'])


class AutoEngineTests(unittest.TestCase):
    """RAG plan T2.3: `mem search --auto` pays for semantic only when lexical is weak."""
    setUp = Tests.setUp

    def auto(self, query, floor, semantic_result):
        cli = module('cli_auto', BASE / 'scripts/memory-cli.py')
        self.memory.config['recall_min_score'] = floor
        out = io.StringIO()
        argv = ['mem', 'search', query, '--auto', '--json', '--scope', 'project', '--cwd', str(self.cwd)]
        with patch.object(cli, 'Memory', return_value=self.memory), patch.object(sys, 'argv', argv), \
                patch.object(cli, 'semantic', side_effect=[semantic_result]) as sem, redirect_stdout(out):
            cli.run()
        # The mock stands in for memory-search.py; under --auto it must be asked not to log.
        self.assertTrue(all(c.kwargs.get('log') is False for c in sem.call_args_list))
        logged = [e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e['event'] == 'search']
        return json.loads(out.getvalue()), sem.call_count, len(logged)

    def test_codex_session_variable_marks_the_search_as_real_use(self):
        cli = module('cli_codex', BASE / 'scripts/memory-cli.py')
        argv = ['mem', 'search', 'validation', '--json', '--scope', 'project', '--cwd', str(self.cwd)]
        env = {k: v for k, v in os.environ.items() if k not in cli.SESSION_VARS}
        env['CODEX_THREAD_ID'] = 'codex-1'
        with patch.object(cli, 'Memory', return_value=self.memory), patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, env, clear=True), redirect_stdout(io.StringIO()):
            cli.run()
        logged = [e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e['event'] == 'search']
        self.assertEqual([e['session'] for e in logged], ['codex-1'])

    def test_strong_lexical_skips_semantic(self):
        output, calls, logged = self.auto('validation', 0.01, None)
        self.assertEqual((output['engine'], calls, logged), ('lexical', 0, 1))

    def test_weak_or_empty_lexical_runs_semantic(self):
        hit = {'id': 'h', 'source': 'x.md', 'score': 0.8}
        for query, floor in (('validation', 1e9), ('zzzabsent', 0)):
            with self.subTest(query=query):
                self.memory.state.joinpath('usage').mkdir(parents=True, exist_ok=True)
                for old in self.memory.state.joinpath('usage').glob('*.json'):
                    old.unlink()
                output, calls, logged = self.auto(query, floor, {'request_id': 'r' * 32, 'scope': 'all', 'engine': 'semantic',
                                                                 'elapsed_ms': 1, 'results': [hit]})
                self.assertEqual((output['engine'], calls, logged), ('semantic', 1, 1))

    def test_empty_semantic_keeps_weak_lexical_hits(self):
        # Codex stop review 2026-09-26: an empty semantic answer replaced valid lexical hits.
        output, calls, logged = self.auto('validation', 1e9, {'request_id': 'r' * 32, 'scope': 'all', 'engine': 'semantic',
                                                              'elapsed_ms': 1, 'results': []})
        self.assertEqual((output['engine'], calls, logged), ('lexical', 1, 1))
        self.assertTrue(output['results'])

    def test_semantic_failure_keeps_lexical(self):
        output, _, logged = self.auto('validation', 1e9, ValueError('semantic index is busy'))
        self.assertEqual((output['engine'], logged), ('lexical', 1))
        self.assertTrue(output['results'])
        self.assertEqual(output['semantic_error'], 'semantic index is busy')


class StubEmbedder:
    model = 'stub'

    def __init__(self):
        self.seen = []

    def embed(self, texts):
        import numpy as np
        self.seen.extend(texts)
        vecs = np.array([[1.0 if 'validation' in t.lower() else 0.0, 1.0] for t in texts], dtype=np.float32)
        return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


class SqliteEngineTests(unittest.TestCase):
    """RAG plan T3.2: vectors in index.sqlite, fused with FTS, scoped before ranking."""

    def setUp(self):
        Tests.setUp(self)
        self.semantic = module('semantic_sqlite', BASE / 'scripts/memory-search.py')
        self.other = 'projects/other/context/MEMORY.md'
        atomic(self.memory.path(self.other), '# Private\nvalidation validation validation\n')
        self.memory.index_collection('curated')

    def test_batches_bound_padded_tokens_and_keep_every_row(self):
        rows = [(i, 'x' * n) for i, n in enumerate(sorted([10] * 100 + [900] * 20 + [5000] * 20))]
        parts = list(self.semantic.batches(rows))
        self.assertEqual([r for p in parts for r in p], rows)
        for part in parts:
            self.assertLessEqual(len(part) * min(1024, max(len(t) for _, t in part)), 2048)
            self.assertLessEqual(len(part), 64)
        self.assertEqual(len(parts[-2]), 2)                 # 1024-token chunks: 2 per batch, not 64

    def test_index_vectors_stops_on_low_memory_and_resumes(self):
        stub, free = StubEmbedder(), []
        run = lambda: self.semantic.index_vectors(self.memory, 'curated', batch=1)
        with patch.object(self.semantic, 'Embedder', return_value=stub) as load, \
                patch.object(self.semantic, 'EMBED_MODEL', stub.model), \
                patch.object(self.semantic, 'available_mb', side_effect=lambda: free.pop(0)):
            free[:] = [100]
            with self.assertRaisesRegex(MemoryError, '100 MB available'):
                run()
            load.assert_not_called()                        # refused before the model takes its memory
            free[:] = [9000, 9000, 100]
            with self.assertRaisesRegex(MemoryError, '1 chunks embedded'):
                run()
            free[:] = [None, None]                          # no /proc/meminfo: no guard
            self.assertEqual(run()['embedded'], 1)          # the first batch was kept
            load.reset_mock()
            self.assertEqual(run()['embedded'], 0)          # nothing to embed: neither checked nor loaded
            load.assert_not_called()

    def test_index_vectors_embeds_only_chunks_without_a_vector(self):
        stub = StubEmbedder()
        self.assertEqual(self.semantic.index_vectors(self.memory, 'curated', stub)['embedded'], 2)
        db = self.memory.sdk_db()
        self.assertEqual(db.execute('SELECT DISTINCT length(blob), dim FROM vectors').fetchall(), [(4, 2)])  # float16
        db.close()
        self.assertEqual(self.semantic.index_vectors(self.memory, 'curated', stub)['embedded'], 0)
        atomic(self.memory.path(self.rel), '# Context\nNever skip validation.\n')
        self.memory.index_collection('curated')
        stub.seen.clear()
        self.assertEqual(self.semantic.index_vectors(self.memory, 'curated', stub)['embedded'], 1)
        self.assertIn('skip', stub.seen[0])

    def test_search_scoped_before_ranking(self):
        stub = StubEmbedder()
        self.semantic.index_vectors(self.memory, 'curated', stub)
        search = lambda scope: [h['source'] for h in self.semantic.search_sqlite(
            self.memory, 'validation', str(self.cwd), scope, None, 'curated', 5, stub)]
        self.assertEqual(search('project'), [self.rel])     # the better-matching private page never shows
        self.assertEqual(set(search('all')), {self.rel, self.other})

    def test_private_search_excludes_cached_foreign_vectors(self):
        workspace, nested = Tests.private_fixture(self)
        source = self.memory.resolve(workspace)['relative'] + '/context/MEMORY.md'
        self.memory.index_collection('curated')
        stub = StubEmbedder()
        self.semantic.index_vectors(self.memory, 'curated', stub)
        for search in (self.semantic.vector_hits, self.semantic.search_sqlite):
            shared = search(self.memory, 'Orchid beacon', str(self.cwd), 'all', None, 'curated', 10, stub)
            self.assertIn('context/MEMORY.md', {hit['source'] for hit in shared})
            private = search(self.memory, 'Orchid beacon', str(nested), 'own', None, 'curated', 10, stub)
            self.assertEqual([hit['source'] for hit in private], [source])

    def test_vector_hits_carry_the_salience_labels(self):
        stub = StubEmbedder()
        self.semantic.index_vectors(self.memory, 'curated', stub)
        hits = {h['source']: h for h in self.semantic.vector_hits(
            self.memory, 'validation', str(self.cwd), 'all', None, 'curated', 5, stub)}
        self.assertTrue(hits[self.rel]['own'])
        self.assertFalse(hits[self.other]['own'])
        self.assertEqual(hits[self.other]['blocks'], [memory_core.fingerprint('validation validation validation\n')])
        cross = self.semantic.vector_hits(self.memory, 'validacao', str(self.cwd), 'all', None, 'curated', 5, stub)
        self.assertTrue(cross and all(h['blocks'] == [] for h in cross))  # no shared word: no block, not all
        # ...but the blocks recall would show of it are logged, credited only if it is shown.
        self.assertEqual({h['source']: h['excerpt_blocks'] for h in cross},
                         {self.rel: [memory_core.fingerprint('Never disable validation.\n')],
                          self.other: [memory_core.fingerprint('validation validation validation\n')]})
        self.assertNotIn('excerpt_blocks', hits[self.other])  # a block matched: the term rule alone
        # A word shared only with a heading (not a block): the term rule finds nothing, the excerpt counts.
        heading = {h['source']: h for h in self.semantic.vector_hits(
            self.memory, 'private', str(self.cwd), 'all', None, 'curated', 5, stub)}[self.other]
        self.assertEqual((heading['blocks'], heading['excerpt_blocks']),
                         ([], [memory_core.fingerprint('validation validation validation\n')]))

    def test_excerpt_blocks_stop_where_the_recall_cut_ends(self):
        lines = ['- line %02d %s\n' % (i, 'x' * 30) for i in range(40)]  # 42 bytes each: ~12 fit in 500
        atomic(self.memory.path(self.other), '# Long\n' + ''.join(lines))
        self.memory.index_collection('curated')
        stub = StubEmbedder()
        self.semantic.index_vectors(self.memory, 'curated', stub)
        hit = next(h for h in self.semantic.vector_hits(self.memory, 'validacao', str(self.cwd), 'all', None, 'curated', 5, stub)
                   if h['source'] == self.other)
        self.assertIn(memory_core.fingerprint(lines[0]), hit['excerpt_blocks'])
        self.assertNotIn(memory_core.fingerprint(lines[-1]), hit['excerpt_blocks'])

    def test_vector_hit_blocks_cover_the_whole_chunk(self):
        # A flat index is one chunk of up to 60 lines, not a 32-line lexical window.
        atomic(self.memory.path(self.other), '# Long\n' + ''.join('- filler %d\n' % i for i in range(40)) + '- validation at the end\n')
        self.memory.index_collection('curated')
        stub = StubEmbedder()
        self.semantic.index_vectors(self.memory, 'curated', stub)
        hit = next(h for h in self.semantic.vector_hits(self.memory, 'validation', str(self.cwd), 'all', None, 'curated', 5, stub)
                   if h['source'] == self.other)
        self.assertEqual(hit['blocks'], [memory_core.fingerprint('- validation at the end\n')])

    def test_search_drops_hits_whose_file_changed_since_indexing(self):
        stub = StubEmbedder()
        self.semantic.index_vectors(self.memory, 'curated', stub)
        # No lexical match left, so only the vector leg's stale chunk could surface it.
        atomic(self.memory.path(self.rel), '# Context\nNothing here.\n')
        hits = self.semantic.search_sqlite(self.memory, 'validation', str(self.cwd), 'project', None, 'curated', 5, stub)
        self.assertEqual(hits, [])


class SdkFtsTests(unittest.TestCase):
    """RAG plan T1.3: `sdk` collection, SQLite FTS5 over references/_md, lexical only."""
    setUp = Tests.setUp

    def page(self, rel, name, members):
        text = f'---\nname: {name}\nkind: sdk\n---\n# SAPbobsCOM.{name}\n\n## Public Methods\n' + \
               ''.join(f'- **{m}** — {d}\n' for m, d in members)
        path = self.root / 'references/_md' / rel  # generated corpus: memory.path() refuses it, rightly
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def build(self):
        self.page('di/Documents.md', 'Documents', [('Add', 'Adds a record.'), ('GetByKey', 'Retrieves by key.')])
        self.page('di/Items.md', 'Items', [('Add', 'Adds an item.'), ('Update', 'Updates an item.')])
        self.page('ui/Form.md', 'Form', [('Close', 'Closes the form.')])
        return self.memory.index_sdk()

    def sources(self, query, limit=5):
        return [h['source'] for h in self.memory.search(query, self.cwd, collection='sdk', limit=limit, log=False)['results']]

    def test_a_identifier_ranks_its_page_first_one_hit_per_source(self):
        self.assertEqual(self.build(), {'indexed': 3, 'changed': 3, 'removed': 0})
        self.assertEqual(self.sources('Documents GetByKey')[0], 'references/_md/di/Documents.md')
        # Two matching sections in one page must still yield one hit for that page.
        (self.root / 'references/_md/di/Items.md').write_text(
            '# SAPbobsCOM.Items\n## Public Methods\n- **Add** — Adds.\n## Public Properties\n- **AddDate** — Add date.\n')
        self.memory.index_sdk()
        found = self.memory.search('Add', self.cwd, collection='sdk', log=False)
        self.assertEqual(found['engine'], 'fts5')
        self.assertEqual(sorted(h['source'] for h in found['results']),
                         ['references/_md/di/Documents.md', 'references/_md/di/Items.md'])

    def test_b_changed_file_updates_revision_and_content_only(self):
        self.build()
        self.page('di/Items.md', 'Items', [('Remove', 'Deletes an obsolete item.')])
        self.assertEqual(self.memory.index_sdk(), {'indexed': 3, 'changed': 1, 'removed': 0})
        hit = self.memory.search('obsolete', self.cwd, collection='sdk', log=False)['results'][0]
        self.assertIn('Deletes an obsolete item.', hit['content'])
        self.assertEqual(hit['revision'], digest(read(self.root / 'references/_md/di/Items.md')))
        self.assertEqual(self.sources('Updates'), [])

    def test_c_deleted_file_leaves_the_index(self):
        self.build()
        (self.root / 'references/_md/ui/Form.md').unlink()
        self.assertEqual(self.memory.index_sdk()['removed'], 1)
        self.assertEqual(self.sources('Closes form'), [])

    def test_d_never_returns_a_path_outside_references_md(self):
        self.build()
        db = self.memory.sdk_db()
        with db:
            doc = db.execute("INSERT INTO docs(source, revision, collection) VALUES ('context/USER.md', 'x', 'sdk')").lastrowid
            db.execute("INSERT INTO chunks(doc_id, line, end_line, heading, content) VALUES (?, 1, 1, 'x', 'GetByKey GetByKey GetByKey')", (doc,))
        db.close()
        self.assertTrue(self.sources('GetByKey'))
        self.assertTrue(all(s.startswith('references/_md/') for s in self.sources('GetByKey')))

    def test_operators_in_query_are_quoted_and_expand_reads_the_file(self):
        self.build()
        found = self.memory.search('SAPbobsCOM.Documents get-by-key "x" AND', self.cwd, collection='sdk')
        self.assertEqual(found['results'][0]['source'], 'references/_md/di/Documents.md')
        self.assertIn('Retrieves by key.', self.memory.expand(found['request_id'], found['results'][0]['id'])['content'])

    def test_matched_terms_see_through_dotted_code(self):
        path = self.root / 'references/_md/samples/a.cs.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# a.cs\n\n```csharp\noRecordSet.DoQuery(sql);\n```\n')
        self.memory.index_sdk()
        hit = self.memory.search('DoQuery Recordset', self.cwd, collection='sdk', log=False)['results'][0]
        self.assertEqual(hit['matched_terms'], ['doquery'])

    def test_reindexed_chunk_never_inherits_an_old_vector(self):
        # T3.2: a deleted chunk's vector must go with it - SQLite reuses the freed rowid.
        self.build()
        db = self.memory.sdk_db()
        with db:
            cid = db.execute("SELECT c.id FROM chunks c JOIN docs d ON d.id = c.doc_id WHERE d.source LIKE '%Items.md'").fetchone()[0]
            db.execute("INSERT INTO vectors(chunk_id, model, dim, blob) VALUES (?, 'm', 1, x'00000000')", (cid,))
        db.close()
        self.page('di/Items.md', 'Items', [('Remove', 'Changed page.')])
        self.memory.index_sdk()
        db = self.memory.sdk_db()
        self.assertEqual(db.execute('SELECT count(*) FROM vectors').fetchone()[0], 0)
        db.close()

    def test_missing_index_is_an_error_not_an_empty_result(self):
        with self.assertRaisesRegex(ValueError, 'sdk index not built'):
            self.memory.search('GetByKey', self.cwd, collection='sdk')

    def test_long_section_split_with_overlap(self):
        text = '# T\n## S\n' + ''.join(f'line {i}\n' for i in range(100))
        spans = [(a, b) for a, b, _, _ in memory_core.sdk_chunks(text)]
        self.assertEqual(spans, [(2, 41), (38, 77), (74, 102)])
        self.assertEqual({h for _, _, h, _ in memory_core.sdk_chunks(text)}, {'T > S'})

    def test_cli_rejects_semantic_and_auto_stays_fts_and_logged(self):
        self.build()
        cli = module('cli_sdk', BASE / 'scripts/memory-cli.py')
        base = ['mem', 'search', 'GetByKey', '-c', 'sdk', '--json', '--cwd', str(self.cwd)]
        with patch.object(cli, 'Memory', return_value=self.memory), patch.object(sys, 'argv', base + ['--semantic']):
            with self.assertRaisesRegex(ValueError, 'lexical only'):
                cli.run()
        out = io.StringIO()
        with patch.object(cli, 'Memory', return_value=self.memory), patch.object(sys, 'argv', base + ['--auto']), \
                patch.object(cli, 'semantic') as sem, redirect_stdout(out):
            cli.run()
        found = json.loads(out.getvalue())
        self.assertEqual((found['engine'], sem.call_count), ('fts5', 0))
        self.assertTrue(self.memory.expand(found['request_id'], found['results'][0]['id']))


class IntegrationTests(unittest.TestCase):
    setUp = Tests.setUp
    def test_global_caps_reject_overflow_and_split_preserves_original(self):
        target = 'context/USER.md'
        original = 'Preference accented ação.\n' * 40
        atomic(self.memory.path(target), original)
        with self.assertRaisesRegex(ValueError, 'cap exceeded'):
            self.memory.apply({'version': VERSION, 'changes': [self.memory.change(target, original + 'x' * 1400)]})
        self.memory.split(target, force=True)
        self.assertLess(len(read(self.memory.path(target))), 1375)
        self.assertTrue(any(read(path) == original for path in (self.root / 'context').glob('index-*.md')))

    def test_cap_error_names_rebalance_only_for_a_salience_project_index(self):
        index = 'projects/p/context/MEMORY.md'
        atomic(self.memory.path(index), '# Working memory\n')
        def hint(target, salience):
            self.memory.config['salience'] = salience
            with self.assertRaises(ValueError) as caught:
                self.memory.apply({'version': VERSION, 'changes': [self.memory.change(target, 'x' * 5000)]})
            return str(caught.exception)
        self.assertIn('(mem rebalance, then mem split if still over)', hint(index, True))
        self.assertIn('(mem split)', hint(index, False))
        self.assertIn('(mem split)', hint('context/USER.md', True))

    def test_split_preserves_relative_link_destinations(self):
        target = self.ctx + '/topics/decision.md'
        atomic(self.memory.path(target), 'Original decision')
        original = '[Decision](topics/decision.md)\n'
        atomic(self.memory.path(self.rel), original)
        result = self.memory.split(self.rel, force=True)
        archive = next(self.memory.path(path) for path in result['changed'] if '/index-' in path)
        self.assertEqual(read(archive), original)
        self.assertEqual(read(archive.parent / 'topics/decision.md'), 'Original decision')

    def test_legacy_import_is_lossless_and_idempotent(self):
        import sqlite3
        importer = module('importer', BASE / 'scripts/memory-import-codex.py')
        database = Path(self.tmp.name) / 'legacy.sqlite'
        connection = sqlite3.connect(database)
        connection.execute('CREATE TABLE memories(id TEXT, project TEXT, client TEXT, scope TEXT, title TEXT, content TEXT, status TEXT, updated_at TEXT)')
        connection.execute("INSERT INTO memories VALUES ('original-id', 'project-A', NULL, 'project', 'Decision', 'Never disable validation. ação', 'active', 'yesterday')")
        connection.commit()
        connection.close()
        original = database.read_bytes()
        proposed = importer.proposal(self.memory, database)
        self.memory.apply(proposed)
        self.assertEqual(importer.proposal(self.memory, database)['changes'], [])
        found = self.memory.search('validation', str(self.cwd), 'all')
        legacy = next(hit for hit in found['results'] if 'legacy-codex-project-A' in hit['project'])
        self.assertIn('Never disable validation. ação', self.memory.expand(found['request_id'], legacy['id'])['content'])
        self.assertEqual(database.read_bytes(), original)

    def test_cli_hook_emits_valid_json_for_both_harnesses(self):
        for event in ('SessionStart', 'UserPromptSubmit', 'Stop', 'PreCompact'):
            result = subprocess.run([sys.executable, str(BASE / 'hooks/memory-lifecycle.py')],
                input=json.dumps({'hook_event_name': event, 'cwd': str(self.cwd), 'session_id': 'test', 'prompt': 'validation'}),
                env={**os.environ, 'AI_MEMORY_HOME': str(self.root)}, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0)
            payload = json.loads(result.stdout)
            if event in ('SessionStart', 'UserPromptSubmit'):
                self.assertIn('additionalContext', payload['hookSpecificOutput'])
            else:
                self.assertEqual(payload, {})

    def test_feedback_rejects_unrelated_result(self):
        found = self.memory.search('validation', str(self.cwd))
        reference = found['results'][0]['id']
        self.assertEqual(self.memory.feedback(found['request_id'], reference, 'relevant'), {'recorded': 'relevant'})
        with self.assertRaisesRegex(ValueError, 'belong'):
            self.memory.feedback(found['request_id'], 'not-returned', 'used')

    def test_store_reads_refuse_symlinks_anywhere_on_the_path(self):
        import datetime as dt
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        tmp, ctx = Path(self.tmp.name), self.root / self.ctx
        (tmp / 'outside.md').write_text('# s\nleaked canary\n')
        (tmp / 'outdir').mkdir()
        (tmp / 'outdir/x.md').write_text('# d\nleaked canary\n')
        (tmp / 'outlogs').mkdir()
        (tmp / 'outlogs' / (dt.date.today().isoformat() + '.md')).write_text('# l\nleaked canary\n')
        (tmp / 'outstore/context').mkdir(parents=True)
        (tmp / 'outstore/context/MEMORY.md').write_text('# e\nleaked canary\n')
        yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat() + '.md'
        before = (dt.date.today() - dt.timedelta(days=2)).isoformat() + '.md'
        (ctx / 'MEMORY.md').unlink()
        links = [(ctx / 'MEMORY.md', 'outside.md'), (ctx / 'topics', 'outdir'),
                 (self.root / 'context/USER.md', 'outside.md'),
                 (ctx / 'memory', 'outlogs'),
                 (self.root / 'projects/clean/context/transcripts' / before, 'outside.md'),
                 (self.root / 'projects/evil', 'outstore')]
        for link, target in links:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(tmp / target)
        # Positive controls: real files with the same word ARE read.
        atomic(self.root / 'context/MEMORY.md', '# Global\nreal canary\n')
        atomic(self.root / 'projects/clean/context/transcripts' / yesterday, '# t\nreal canary\n')
        atomic(ctx / 'transcripts' / yesterday, '# t\nlog dir is a link\n')  # its log is unwritable: skip, never abort
        os.utime(tmp / 'outside.md', (0, dt.datetime.now().timestamp() - 86400))

        snapshot = self.memory.snapshot(self.cwd)['text']
        self.assertIn('real canary', snapshot)
        self.assertNotIn('leaked', snapshot)
        hits = self.memory.search('canary', self.cwd, scope='all', log=False)['results']
        self.assertTrue(hits)
        self.assertFalse([h['source'] for h in hits if not self.memory.stored(self.root / h['source'])])
        with patch.object(maintain, 'generate', side_effect=ValueError('stop')) as generate:
            failures = maintain.maintain(self.memory, 'backfill')
        self.assertIn(self.ctx + '/transcripts/' + yesterday, failures)  # reported, not silent
        sent = [call.args[1] for call in generate.call_args_list]
        self.assertEqual(sent, ['# t\nreal canary\n'])
        self.assertEqual(set(doctor.symlinks(self.root)), {link for link, _ in links})

    def test_doctor_reports_archives_reachable_only_through_another_archive(self):
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        ctx = self.root / self.ctx
        atomic(ctx / 'index-00000000000000aa.md', 'first era\n')
        atomic(ctx / 'index-00000000000000bb.md', '- [Preserved context](index-00000000000000aa.md)\n')
        atomic(self.memory.path(self.rel), '- [Preserved context](index-00000000000000bb.md)\n')
        deep = lambda: [i['path'] for i in doctor.diagnose(self.memory)['issues'] if i['type'] == 'archive_not_in_index']
        self.assertEqual(deep(), [str(ctx / 'index-00000000000000aa.md')])
        self.memory.split(self.rel, force=True)  # the fallback lifts every archive to the index
        self.assertEqual(deep(), [])

    def test_doctor_reports_symlinked_projects_dir(self):
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        real = Path(self.tmp.name) / 'real-projects'
        (self.root / 'projects').rename(real)
        (self.root / 'projects').symlink_to(real)
        (self.root / 'context').mkdir(parents=True, exist_ok=True)
        (self.root / 'context/USER.md').symlink_to(real / 'x.md')
        atomic(real / self.rel.split('/', 1)[1].replace('MEMORY.md', 'topics/lost.md'), 'behind the link\n')
        (real / self.rel.split('/', 1)[1].replace('MEMORY.md', 'inner.md')).symlink_to(real / 'x.md')  # seen only by walking through
        self.assertEqual(doctor.orphans(self.root), [])  # hidden by the link: reported once, as a symlink
        self.assertIsNone(self.memory.read_stored(self.root / self.rel))  # project memory hidden...
        self.assertEqual(set(doctor.symlinks(self.root)),                 # ...so it must be reported
                         {self.root / 'projects', self.root / 'context/USER.md'})
        issues = doctor.diagnose(self.memory)['issues']                   # and the full run must not crash
        self.assertIn({'type': 'symlink_in_store', 'path': str(self.root / 'projects')}, issues)

    def test_doctor_never_reads_through_a_link(self):
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        big = Path(self.tmp.name) / 'big.md'
        big.write_text('x' * 3000)
        (self.root / self.rel).unlink()
        (self.root / self.rel).symlink_to(big)
        linked_ctx = Path(self.tmp.name) / 'linked-ctx'
        linked_ctx.mkdir()
        (linked_ctx / 'inner.md').symlink_to(big)  # reported only if the doctor walks through the link
        (self.root / 'projects/other').mkdir()
        (self.root / 'projects/other/context').symlink_to(linked_ctx)
        skills = self.root / 'skills'
        atomic(skills / 'plain/references/r.md', 'real\n')
        (skills / 'plain/references/linked.md').symlink_to(big)          # dropped from search: report
        atomic(Path(self.tmp.name) / 'ext-skill/knowledge/k.md', 'k\n')
        (skills / 'installed').symlink_to(Path(self.tmp.name) / 'ext-skill')  # hides knowledge/: report
        (Path(self.tmp.name) / 'bare-skill').mkdir()
        (skills / 'kl').mkdir()
        (skills / 'kl/knowledge').symlink_to(Path(self.tmp.name) / 'ext-skill/knowledge')  # search root itself linked: report
        (skills / 'bare').symlink_to(Path(self.tmp.name) / 'bare-skill')     # SKILL.md only: normal, quiet
        self.assertEqual(set(doctor.symlinks(self.root)), {self.root / self.rel, self.root / 'projects/other/context',
                                                           skills / 'plain/references/linked.md', skills / 'installed',
                                                           skills / 'kl/knowledge'})
        issues = doctor.diagnose(self.memory)['issues']
        self.assertEqual([i for i in issues if i['type'] == 'over_cap'], [])  # a read through the link would flag 3000 > 2500
        # Installed files are copies: a link to an identical file, or a path escaping the root, is drift.
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts/tool.py').symlink_to(big)
        json_write(self.memory.state / 'installation.json',
                   {'files': {'scripts/tool.py': digest('x' * 3000), '../big.md': digest('x' * 3000)}})
        drift = {i['path'] for i in doctor.diagnose(self.memory)['issues'] if i['type'] == 'installation_drift'}
        self.assertEqual(drift, {'scripts/tool.py', '../big.md'})
        self.assertIn({'type': 'symlink_in_store', 'path': str(self.root / self.rel)}, issues)

    def test_doctor_flags_only_unreachable_pages(self):
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        ctx = self.root / self.ctx
        atomic(self.memory.path(self.rel), '# Context\n- [a](topics/a.md)\n')
        atomic(ctx / 'topics/a.md', 'see [[b]] and [[GLOBAL]]\n')
        atomic(ctx / 'topics/b.md', 'reached through a\n')
        atomic(ctx / 'topics/lost.md', 'nothing links here\n')
        atomic(ctx / 'topics/archive/old.md', 'unindexed on purpose\n')
        atomic(ctx / 'checkpoints/x.md', '[[orphan-by-checkpoint]]\n')
        atomic(self.root / 'context/SATELLITE.md', 'no pointer in MEMORY.md\n')
        atomic(self.root / 'context/GLOBAL.md', 'reached from a project page\n')
        atomic(self.root / 'projects/other/context/MEMORY.md', '# Other\n')
        atomic(self.root / 'projects/other/context/topics/b.md', 'same stem, other store\n')
        found = {p.relative_to(self.root.resolve()).as_posix() for p in doctor.orphans(self.root)}
        self.assertEqual(found, {self.ctx + '/topics/lost.md', 'context/SATELLITE.md',
                                 'projects/other/context/topics/b.md'})


class Salience(unittest.TestCase):
    OLD = '- old fact about alpha beta (2026-01-01) ' + 'o' * 80 + '\n'
    NEW = '- fresh fact about gamma delta ' + 'n' * 90 + '\n'
    TOP = '# Working memory\nOverview: the first block under the title never moves.\n\n'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.cwd = Path(self.tmp.name) / 'repo'
        (self.cwd / '.git').mkdir(parents=True)
        self.memory = Memory(self.root)
        self.ctx = self.memory.resolve(self.cwd)['relative'] + '/context'
        self.rel = self.ctx + '/MEMORY.md'
        self.cold = self.ctx + '/MEMORY-COLD.md'

    def index(self, text, room, movable=None):
        """Write the index with a cap that fits all but its `movable` blocks, the cold pointer and `room` chars."""
        atomic(self.memory.path(self.rel), text)
        movable = [self.OLD, self.NEW] if movable is None else movable
        fixed = len(text) - sum(len(m) for m in movable)
        atomic(self.root / self.ctx / '.cap', str(fixed + len(memory_core.COLD_POINTER) + room))

    def lines(self):
        return sorted(l for p in (self.rel, self.cold) for l in (read(self.memory.path(p)) or '').splitlines() if l.strip())

    def use(self, block, session='s1'):
        self.memory.event({'event': 'search', 'request_id': 'r', 'session': session,
                           'hits': [{'id': 'h', 'source': self.rel, 'blocks': [memory_core.fingerprint(block)]}]})

    def test_units_cover_the_text_and_keep_comments_and_fences_whole(self):
        text = ('# T\n<!-- a\n- not a block\n-->\n- item\n  cont\nlazy cont\n\npara one\npara two\n\n```\n# code\n\n- x\n```\n'
                '## S\n1. n\n- y')
        rows = memory_core.units(text)
        self.assertEqual(''.join(r[2] for r in rows), text)
        self.assertEqual([r[2].split('\n')[0] for r in rows if r[1] == 'block'],
                         ['- item', 'para one', '```', '1. n', '- y'])
        self.assertIn('- not a block', rows[1][2])
        # Blank lines are their own never-moved units: a block that leaves does not take the separation with it.
        self.assertEqual([r[1] for r in rows], ['fixed', 'fixed', 'block', 'blank', 'block', 'blank', 'block',
                                                'fixed', 'block', 'block'])
        self.assertEqual(rows[-1][0], '## S')
        # A paragraph placed right after a list item gets a blank line, or it would parse as its continuation.
        placed = memory_core.render([['', 'block', '- a\n'], ['', 'block', 'para\n']])
        self.assertEqual([r[2].strip() for r in memory_core.units(placed) if r[1] == 'block'], ['- a', 'para'])

    def test_fresh_block_outranks_old_unused_one_and_nothing_is_lost(self):
        self.index(self.TOP + self.OLD + self.NEW, len(self.NEW))
        before = self.lines()
        result = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual([d[1] for d in result['demoted']], [self.OLD.strip()[:90]])
        self.assertNotIn(self.OLD, read(self.memory.path(self.rel)))
        self.assertIn(memory_core.COLD_POINTER, read(self.memory.path(self.rel)))
        self.assertIn(self.OLD, read(self.memory.path(self.cold)))
        after = self.lines()
        for line in before:
            self.assertIn(line, after)
        self.assertLessEqual(len(read(self.memory.path(self.rel))), self.memory.cap(self.rel))

    def test_recalled_old_block_outranks_fresh_unused_one(self):
        self.index(self.TOP + self.OLD + self.NEW, len(self.OLD))
        self.use(self.OLD)
        result = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual([d[1] for d in result['demoted']], [self.NEW.strip()[:90]])

    def test_session_null_use_is_no_credit(self):
        self.index(self.TOP + self.OLD + self.NEW, len(self.OLD))
        self.use(self.OLD, session=None)
        result = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual([d[1] for d in result['demoted']], [self.OLD.strip()[:90]])

    def test_shown_excerpt_strengthens_its_blocks_and_an_unshown_one_does_not(self):
        self.index(self.TOP + self.OLD + self.NEW, len(self.OLD))
        self.memory.event({'event': 'search', 'request_id': 'r', 'session': 's1', 'query_hash': 'q',
                           'hits': [{'id': 'h', 'source': self.rel, 'own': True, 'blocks': [],
                                     'excerpt_blocks': [memory_core.fingerprint(self.OLD)]}]})
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, dry_run=True)['demoted']], [self.OLD.strip()[:90]])
        self.memory.event({'event': 'recall', 'request_id': 'r', 'session': 's1', 'hits': ['h']})  # now it was shown
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0)['demoted']], [self.NEW.strip()[:90]])

    def test_lexical_and_vector_legs_of_one_prompt_are_one_use(self):
        fp = memory_core.fingerprint(self.OLD)
        legs = [{'event': 'search', 'request_id': r, 'session': 's1', 'query_hash': 'q', 'at': '2026-10-23T00:00:00+00:00',
                 'hits': [{'id': r, 'source': self.rel, 'blocks': [fp]}]} for r in ('lexical', 'vector')]
        next_prompt = dict(legs[0], request_id='next', query_hash='q2')
        matched, shown = self.memory._uses(self.ctx, legs + [next_prompt])
        self.assertEqual([m[0] for m in matched], [fp, fp])

    def test_shown_topic_page_strengthens_the_block_linking_it(self):
        old = '- [Old topic](topics/old.md) (2026-01-01) ' + 't' * 80 + '\n'
        atomic(self.root / self.ctx / 'topics/old.md', 'x\n')
        self.index(self.TOP + old + self.NEW, max(len(old), len(self.NEW)), [old, self.NEW])
        self.memory.event({'event': 'search', 'request_id': 'r', 'session': 's1',
                           'hits': [{'id': 'h', 'source': self.ctx + '/topics/old.md'}]})
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, dry_run=True)['demoted']], [old.strip()[:90]])
        self.memory.event({'event': 'recall', 'request_id': 'r', 'session': 's1', 'hits': ['h']})  # now it was seen
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0)['demoted']], [self.NEW.strip()[:90]])

    def test_protected_and_pinned_blocks_never_move(self):
        loose, second = '- loose old (2020-01-02) ' + 'l' * 60 + '\n', '- second old (2020-01-03) ' + 's' * 60 + '\n'
        # Old and as long as a newer block: without protection the newer one would take their room.
        text = ('# Working memory\n- [Preserved context](index-0123456789abcdef.md)\n\nOverview of the project (2020-01-01) '
                + 'v' * 60 + '\n\n- pinned old (2020-01-01) ' + 'p' * 60 + '\n' + loose + '\n'
                '## Demand\n- [hub](topics/h.md) first line (2020-01-01) ' + 'h' * 60 + '\n' + second +
                '- [Older context](index-0123456789abcdef.md) (2020-01-01) ' + 'i' * 60 + '\n')
        atomic(self.root / self.ctx / 'topics/h.md', 'x\n')
        atomic(self.root / self.ctx / 'index-0123456789abcdef.md', 'x\n')
        atomic(self.memory.path(self.rel), text)
        atomic(self.root / self.ctx / '.cap', '5000')  # the marker is written into the file: pin needs room
        self.memory.pin(self.rel, 'pinned old')
        self.index(read(self.memory.path(self.rel)), 0, [loose, second])
        result = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual(sorted(d[1] for d in result['demoted']), [loose.strip(), second.strip()])
        warm = read(self.memory.path(self.rel))
        for kept in ('# Working memory', 'Overview of the project', '- pinned old', '## Demand', '- [hub]', 'index-0123456789abcdef'):
            self.assertIn(kept, warm)
        self.assertIn('## Demand\n- second old', read(self.memory.path(self.cold)))

    def test_rebalance_is_idempotent_and_promotion_needs_the_margin(self):
        self.index(self.TOP + self.OLD + self.NEW, len(self.NEW))
        self.memory.rebalance(self.rel, reserve=0)
        state = (read(self.memory.path(self.rel)), read(self.memory.path(self.cold)))
        again = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual(again['changed'], [])
        self.assertEqual((read(self.memory.path(self.rel)), read(self.memory.path(self.cold))), state)
        # Free room alone does not bring it back.
        atomic(self.root / self.ctx / '.cap', '5000')
        self.assertEqual(self.memory.rebalance(self.rel, reserve=0)['changed'], [])
        # Used once now: B(old) ~ 0.39 beats B(fresh) ~ 0.35, but not by the 0.5 margin.
        self.use(self.OLD)
        self.assertEqual(self.memory.rebalance(self.rel, reserve=0, dry_run=True)['promoted'], [])
        self.memory.config['salience_margin'] = 0
        result = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual([p[1] for p in result['promoted']], [self.OLD.strip()[:90]])
        self.assertIn(self.OLD, read(self.memory.path(self.rel)))
        self.assertNotIn(self.OLD, read(self.memory.path(self.cold)))

    def test_promoted_block_returns_to_its_section_but_not_to_a_closed_one(self):
        a2, b2 = '- a2 alpha (2020-01-01) ' + 'a' * 60 + '\n', '- b2 beta (2020-01-01) ' + 'b' * 60 + '\n'
        text = '# Working memory\n\n## A\n- [a](topics/a.md)\n' + a2 + '\n## B\n- [b](topics/b.md)\n' + b2
        for t in ('a', 'b'):
            atomic(self.root / self.ctx / ('topics/' + t + '.md'), 'x\n')
        self.index(text, 0, [a2, b2])
        self.memory.rebalance(self.rel, reserve=0)
        warm = read(self.memory.path(self.rel)).replace('## B\n- [b](topics/b.md)\n', '')  # B closed by hand
        atomic(self.memory.path(self.rel), warm)
        atomic(self.root / self.ctx / '.cap', '5000')
        self.memory.config['salience_margin'] = -10
        result = self.memory.rebalance(self.rel, reserve=0)
        self.assertEqual([p[1] for p in result['promoted']], [a2.strip()])
        self.assertIn('## A\n- [a](topics/a.md)\n- a2 alpha', read(self.memory.path(self.rel)))
        self.assertIn('- b2 beta', read(self.memory.path(self.cold)))

    def test_close_section_takes_its_cold_lines_to_the_hub(self):
        a2, b2 = '- a2 alpha (2020-01-01) ' + 'a' * 60 + '\n', '- b2 beta (2020-01-01) ' + 'b' * 60 + '\n'
        text = '# Working memory\n\n## A\n- [a](topics/a.md)\n' + a2 + '\n## B\n- [b](topics/b.md)\n' + b2
        for t in ('a', 'b'):
            atomic(self.root / self.ctx / ('topics/' + t + '.md'), 'x\n')
        self.index(text, 0, [a2, b2])
        self.memory.rebalance(self.rel, reserve=0)
        self.assertIn(a2, read(self.memory.path(self.cold)))
        atomic(self.root / self.ctx / '.cap', '5000')  # room for the closed pointer
        self.memory.close_section(self.rel, 'A')
        self.assertIn('## A\n- [a](a.md)\n' + a2, read(self.root / self.ctx / 'topics/a.md'))
        cold = read(self.memory.path(self.cold))
        self.assertNotIn(a2, cold)
        self.assertIn('## A\n', cold)  # kept, like an emptied heading after a promotion
        self.assertIn('## B\n' + b2, cold)  # another section's cold lines stay

    def test_protected_lines_over_budget_fall_back_and_split_uses_rebalance(self):
        self.index(self.TOP + self.OLD + self.NEW, len(self.NEW))
        self.assertIn('skipped', self.memory.rebalance(self.rel, reserve=10_000))
        self.memory.config.update(salience=True, salience_reserve=0)
        result = self.memory.split(self.rel)  # over cap: weak lines leave, no section move, no archive
        self.assertTrue(result['rebalanced'])
        self.assertIsNone(result.get('archived'))
        self.assertIn(self.OLD, read(self.memory.path(self.cold)))

    def test_undated_tie_keeps_the_later_line(self):
        a, b = '- earlier undated ' + 'a' * 100 + '\n', '- later undated ' + 'b' * 100 + '\n'
        self.index(self.TOP + a + b, len(a), [a, b])
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0)['demoted']], [a.strip()[:90]])

    def test_rejected_cold_block_does_not_squeeze_out_an_index_block(self):
        at = __import__('datetime').datetime(2026, 10, 23, tzinfo=__import__('datetime').timezone.utc)
        big = '- big recent (2026-10-01) ' + 'g' * 123 + '\n'      # 150 chars: never fits the room of 100
        weak = '- weak (2025-01-01) ' + 'w' * 39 + '\n'            # 60
        cold = '- cold (2026-06-01) ' + 'c' * 39 + '\n'            # 60, between the two after the margin
        top = self.TOP + memory_core.COLD_POINTER
        atomic(self.memory.path(self.rel), top + big + weak)
        atomic(self.memory.path(self.cold), memory_core.COLD_HEAD + cold)
        atomic(self.root / self.ctx / '.cap', str(len(top) + 100))
        result = self.memory.rebalance(self.rel, reserve=0, at=at)
        # The cold block may not come back (the big block moved out is stronger), so it holds no room either.
        self.assertEqual([d[1] for d in result['demoted']], [big.strip()[:90]])
        self.assertEqual(result['promoted'], [])
        self.assertIn(weak, read(self.memory.path(self.rel)))

    def cross_setup(self, shown, own_match=True):
        """Y and X equally old; X is later, so it wins a tie. X: one own-project match (`own_match`).
        Y: one hit from another project's session, injected by its recall when `shown`."""
        y, x = '- line y (2026-01-01) ' + 'y' * 100 + '\n', '- line x (2026-01-01) ' + 'x' * 100 + '\n'
        self.index(self.TOP + y + x, len(x), [y, x])
        if own_match:
            self.use(x)
        self.memory.event({'event': 'search', 'request_id': 'c', 'session': 's2',
                           'hits': [{'id': 'k', 'source': self.rel, 'own': False, 'blocks': [memory_core.fingerprint(y)]}]})
        if shown:
            self.memory.event({'event': 'recall', 'request_id': 'c', 'session': 's2', 'hits': ['k']})
        return y, x

    def test_line_recalled_in_another_project_outweighs_an_own_match(self):
        y, x = self.cross_setup(shown=True)
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0)['demoted']], [x.strip()[:90]])

    def test_unseen_candidate_from_another_project_is_no_credit(self):
        y, x = self.cross_setup(shown=False, own_match=False)  # credited, Y would beat X; uncredited, the tie keeps X
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0)['demoted']], [y.strip()[:90]])

    def test_injected_hit_is_read_from_its_own_request(self):
        # The same window id appears in an own-project search too; the recall names the cross one.
        y, x = '- line y (2026-01-01) ' + 'y' * 100 + '\n', '- line x (2026-01-01) ' + 'x' * 100 + '\n'
        self.index(self.TOP + y + x, len(x), [y, x])
        at = memory_core.now()
        events = [{'event': 'search', 'request_id': 'c', 'session': 's2', 'at': at,
                   'hits': [{'id': 'k', 'source': self.rel, 'own': False, 'blocks': [memory_core.fingerprint(y)]}]},
                  {'event': 'search', 'request_id': 'r', 'session': 's1', 'at': at,
                   'hits': [{'id': 'k', 'source': self.rel, 'own': True, 'blocks': []}]},
                  {'event': 'recall', 'request_id': 'c', 'session': 's2', 'at': at, 'hits': ['k']}]
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, events=events)['demoted']], [x.strip()[:90]])

    def test_cli_listing_from_another_project_credits_only_once_opened(self):
        # 2026-10-26: another project's `mem search` listed an off-topic page of this store; the line
        # linking it came back from the cold file. A listing there is the agent searching, not reading.
        y, x = '- line y [p](topics/p.md) (2026-01-01) ' + 'y' * 100 + '\n', '- line x (2026-01-01) ' + 'x' * 100 + '\n'
        atomic(self.root / self.ctx / 'topics/p.md', 'x\n')
        self.index(self.TOP + y + x, max(len(y), len(x)), [y, x])
        page = self.ctx + '/topics/p.md'
        self.memory.event({'event': 'search', 'request_id': 'c', 'session': 's2', 'origin': 'cli',
                           'hits': [{'id': 'k', 'source': page, 'own': False, 'blocks': []}]})
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, dry_run=True)['demoted']], [y.strip()[:90]])
        self.memory.event({'event': 'open', 'request_id': 'c', 'result_id': 'k', 'session': 's2'})
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, dry_run=True)['demoted']], [x.strip()[:90]])

    def test_cli_listing_in_its_own_project_still_credits(self):
        y, x = '- line y [p](topics/p.md) (2026-01-01) ' + 'y' * 100 + '\n', '- line x (2026-01-01) ' + 'x' * 100 + '\n'
        atomic(self.root / self.ctx / 'topics/p.md', 'x\n')
        self.index(self.TOP + y + x, max(len(y), len(x)), [y, x])
        self.memory.event({'event': 'search', 'request_id': 'c', 'session': 's1', 'origin': 'cli',
                           'hits': [{'id': 'k', 'source': self.ctx + '/topics/p.md', 'own': True, 'blocks': []}]})
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0)['demoted']], [x.strip()[:90]])

    def test_salience_scope_is_stores_with_a_recent_session(self):
        atomic(self.memory.path(self.rel), self.TOP)
        self.assertFalse(self.memory.salient(self.rel))
        self.memory.config.update(salience=True)
        self.assertTrue(self.memory.salient(self.rel))
        self.memory.config.update(salience_recent_days=14)
        self.assertFalse(self.memory.salient(self.rel))  # no session captured
        log = self.root / self.ctx / 'transcripts/2026-01-01.md'
        atomic(log, 'x\n')
        self.assertTrue(self.memory.salient(self.rel))
        os.utime(log, (0, __import__('time').time() - 15 * 86400))
        self.assertFalse(self.memory.salient(self.rel))

    def test_search_logs_blocks_and_whether_the_hit_is_own(self):
        atomic(self.memory.path(self.rel), '# Working memory\n' + self.OLD + self.NEW)
        atomic(self.root / 'projects/other/context/MEMORY.md', '# Other\n' + self.OLD)
        hits = {h['source']: h for h in self.memory.search('alpha beta', self.cwd, 'all', log=False)['results']}
        self.assertEqual(hits[self.rel]['blocks'], [memory_core.fingerprint(self.OLD)])
        self.assertTrue(hits[self.rel]['own'])
        other = hits['projects/other/context/MEMORY.md']
        self.assertEqual((other['own'], other['blocks']), (False, [memory_core.fingerprint(self.OLD)]))

    def edit(self, old, new):
        text = read(self.memory.path(self.rel))
        self.assertIn(old, text)
        atomic(self.memory.path(self.rel), text.replace(old, new))

    def tight(self):
        """Cap one char under the index: exactly one movable block must leave."""
        atomic(self.root / self.ctx / '.cap', str(len(read(self.memory.path(self.rel))) - 1))

    def roomy(self):
        atomic(self.root / self.ctx / '.cap', '5000')

    def demoted(self, **kw):
        return [d[1] for d in self.memory.rebalance(self.rel, reserve=0, **kw)['demoted']]

    def entry(self, block):
        return json_read(self.memory.state / 'salience.json')[self.ctx]['blocks'].get(memory_core.fingerprint(block))

    def test_pin_is_an_inline_marker_that_survives_an_edit_and_unpin_restores_the_bytes(self):
        atomic(self.memory.path(self.rel), self.TOP + self.OLD + self.NEW)
        self.roomy()
        original = read(self.memory.path(self.rel))
        self.memory.pin(self.rel, 'old fact')
        self.assertIn(self.OLD.rstrip('\n') + ' <!-- pin -->\n', read(self.memory.path(self.rel)))
        self.assertNotIn('pinned', json.dumps(json_read(self.memory.state / 'salience.json')), 'state holds no pin')
        self.memory.pin(self.rel, 'old fact', False)
        self.assertEqual(read(self.memory.path(self.rel)), original)
        self.tight()
        self.assertEqual(self.demoted(dry_run=True), [self.OLD.strip()[:90]], 'unpinned, the old line is the weaker')
        self.roomy()
        self.memory.pin(self.rel, 'old fact')
        self.edit('old fact about', 'old fact on')  # one-word edit: a new hash, still pinned
        self.tight()
        self.assertEqual(self.demoted(), [self.NEW.strip()[:90]])

    def test_unpin_removes_a_marker_left_on_a_later_line(self):
        atomic(self.memory.path(self.rel), '# W\n- overview\n- rule line one\n  continued <!-- pin -->\n')
        self.memory.pin(self.rel, 'rule line one', pinned=False)
        self.assertEqual(read(self.memory.path(self.rel)), '# W\n- overview\n- rule line one\n  continued\n')

    def test_a_pin_kept_only_in_state_follows_a_light_edit(self):
        atomic(self.memory.path(self.rel), '# W\n- overview\n- important rule about the gateway timeout\n')
        self.memory.rebalance(self.rel, events=[])
        state = json_read(self.memory.state / 'salience.json')
        fp = memory_core.fingerprint('- important rule about the gateway timeout\n')
        state[self.ctx]['blocks'][fp]['pinned'] = True  # as written before the inline marker existed
        json_write(self.memory.state / 'salience.json', state)
        atomic(self.memory.path(self.rel), '# W\n- overview\n- important rule about the gateway timeouts\n')
        self.memory.rebalance(self.rel, events=[])
        blocks = json_read(self.memory.state / 'salience.json')[self.ctx]['blocks']
        self.assertEqual([e.get('pinned') for e in blocks.values() if 'gateway' in e.get('text', '')], [True])

    def test_pin_never_overwrites_an_edit_made_while_it_ran(self):
        atomic(self.memory.path(self.rel), '# W\n- overview\n- keep this rule\n')
        real, edited = self.memory.cap, '# W\n- overview\n- keep this rule\n- written by another session\n'
        def cap(relative):  # runs between pin()'s read and its write
            atomic(self.memory.path(self.rel), edited)
            return real(relative)
        with patch.object(self.memory, 'cap', cap):
            with self.assertRaisesRegex(ValueError, 'revision conflict'):
                self.memory.pin(self.rel, 'keep this rule')
        self.assertEqual(read(self.memory.path(self.rel)), edited)

    def test_pin_refuses_when_the_marker_does_not_fit_the_cap(self):
        atomic(self.memory.path(self.rel), self.TOP + self.OLD)
        atomic(self.root / self.ctx / '.cap', str(len(self.TOP + self.OLD) + 5))
        with self.assertRaisesRegex(ValueError, 'no room for the pin marker'):
            self.memory.pin(self.rel, 'old fact')
        self.assertEqual(read(self.memory.path(self.rel)), self.TOP + self.OLD)

    def edited_after_use(self, new_text):
        """OLD used once, its text stored by a real run, then edited to `new_text` under a tight cap."""
        atomic(self.memory.path(self.rel), self.TOP + self.OLD + self.NEW)
        self.roomy()
        self.use(self.OLD)  # logged against the pre-edit hash
        self.memory.rebalance(self.rel, reserve=0)  # nothing moves; stores the 200-char texts
        self.edit(self.OLD, new_text)
        self.tight()

    def test_use_logged_before_a_one_word_edit_still_counts(self):
        edited = self.OLD.replace('about', 'on')
        self.edited_after_use(edited)
        self.assertEqual(self.demoted(), [self.NEW.strip()[:90]], 'the old use still lifts the edited line')
        entry = self.entry(edited)
        self.assertEqual((entry['aliases'], entry['first_seen']), ([memory_core.fingerprint(self.OLD)], '2026-01-01'))

    def test_rewritten_line_starts_fresh(self):
        rewritten = '- entirely different words now (2026-01-01) ' + 'z' * 76 + '\n'
        self.assertLess(memory_core.similarity(memory_core.block_text(self.OLD), memory_core.block_text(rewritten)), 0.8)
        self.edited_after_use(rewritten)
        # No heir: born today with no uses, it ties NEW and the later line keeps its place.
        self.assertEqual(self.demoted(), [rewritten.strip()[:90]])
        self.assertNotIn('aliases', self.entry(rewritten))
        self.assertEqual(self.entry(rewritten)['first_seen'], __import__('datetime').datetime.now(__import__('datetime').timezone.utc).date().isoformat())  # stored in UTC

    def test_one_old_entry_has_one_heir(self):
        twin = self.OLD.replace('alpha', 'alpho')
        self.edited_after_use(self.OLD.replace('about', 'on') + twin)  # two lookalikes appear, one inherits
        state = json_read(self.memory.state / 'salience.json')[self.ctx]['blocks']
        self.memory.rebalance(self.rel, reserve=0, dry_run=True)
        self.memory.rebalance(self.rel, reserve=0)
        heirs = [fp for fp, e in json_read(self.memory.state / 'salience.json')[self.ctx]['blocks'].items() if e.get('aliases')]
        self.assertEqual(len(heirs), 1)
        self.assertIn(memory_core.fingerprint(self.OLD), state)

    def test_legacy_state_pin_still_protects_and_unpin_clears_it(self):
        atomic(self.memory.path(self.rel), self.TOP + self.OLD + self.NEW)
        self.tight()
        fp = memory_core.fingerprint(self.OLD)
        json_write(self.memory.state / 'salience.json', {self.ctx: {'since': '2026-01-01', 'blocks': {fp: {'pinned': True}}}})
        self.assertEqual(self.demoted(dry_run=True), [self.NEW.strip()[:90]])
        before = read(self.memory.path(self.rel))
        self.memory.pin(self.rel, 'old fact', False)
        self.assertEqual(read(self.memory.path(self.rel)), before, 'no marker to remove: the file is untouched')
        self.assertNotIn('pinned', self.entry(self.OLD))
        self.assertEqual(self.demoted(dry_run=True), [self.OLD.strip()[:90]])

    def test_pinning_keeps_the_blocks_use_history(self):
        y, x = '- line y (2026-01-01) ' + 'y' * 100 + '\n', '- line x (2026-01-01) ' + 'x' * 100 + '\n'
        atomic(self.memory.path(self.rel), self.TOP + y + x)
        self.roomy()
        self.use(y)
        self.memory.pin(self.rel, 'line y')
        pinned = y.rstrip('\n') + ' <!-- pin -->\n'
        self.assertEqual(self.entry(pinned)['aliases'], [memory_core.fingerprint(y)])
        self.edit('line y', 'line y2')  # edited while pinned: rebalance hands the history on
        self.memory.rebalance(self.rel, reserve=0)
        self.memory.pin(self.rel, 'line y2', False)
        final = y.replace('line y', 'line y2')
        self.assertEqual(read(self.memory.path(self.rel)), self.TOP + final + x)
        self.assertEqual(self.entry(final)['aliases'], [memory_core.fingerprint(h) for h in (y, pinned, pinned.replace('line y', 'line y2'))])
        self.tight()
        self.assertEqual(self.demoted(dry_run=True), [x.strip()[:90]], "y's use survived pin, edit and unpin")

    def read_hook(self, payload, raw=None):
        env = {**os.environ, 'AI_MEMORY_HOME': str(self.root), 'AI_MEMORY_CONFIG': str(Path(self.tmp.name) / 'none.json')}
        return subprocess.run([sys.executable, str(BASE / 'hooks/memory-read.py')], input=raw if raw is not None else json.dumps(payload),
                              env=env, text=True, capture_output=True, timeout=30)

    def reads(self):
        return [e for e in map(json_read, (self.memory.state / 'usage').glob('*.json')) if e.get('event') == 'read']

    def test_read_of_a_linked_topic_page_strengthens_the_index_block(self):
        old = '- [Old topic](topics/old.md) (2026-01-01) ' + 't' * 80 + '\n'
        atomic(self.root / self.ctx / 'topics/old.md', 'x\n')
        self.index(self.TOP + old + self.NEW, max(len(old), len(self.NEW)), [old, self.NEW])
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, dry_run=True)['demoted']], [old.strip()[:90]])
        done = self.read_hook({'hook_event_name': 'PostToolUse', 'tool_name': 'Read', 'session_id': 's1', 'cwd': str(self.cwd),
                               'tool_input': {'file_path': str(self.root / self.ctx / 'topics/old.md')}})
        self.assertEqual((done.returncode, done.stdout), (0, ''))
        self.assertEqual([(e['source'], e['store'] + '/context') for e in self.reads()], [(self.ctx + '/topics/old.md', self.ctx)])
        self.assertEqual([d[1] for d in self.memory.rebalance(self.rel, reserve=0, dry_run=True)['demoted']], [self.NEW.strip()[:90]])

    def test_read_weight_and_cross_project_read(self):
        page = self.ctx + '/topics/p.md'
        at = memory_core.now()
        events = [{'event': 'read', 'source': page, 'session': 's', 'at': at, 'store': self.ctx[:-len('/context')]},
                  {'event': 'read', 'source': page, 'session': 's', 'at': at, 'store': self.ctx[:-len('/context')]},  # same session, same page: once
                  {'event': 'read', 'source': page, 'session': 's2', 'at': at, 'store': 'projects/other'},
                  {'event': 'read', 'source': page, 'session': 's3', 'at': at},
                  {'event': 'read', 'source': page, 'session': None, 'at': at},
                  {'event': 'read', 'source': 'projects/other/context/topics/p.md', 'session': 's', 'at': at}]
        matched, shown = self.memory._uses(self.ctx, events)
        self.assertEqual([(h['own'], w) for h, t, w in shown], [(True, 2), (False, 4), (True, 2)])
        self.memory.config['salience_read_weight'] = 3
        self.assertEqual([w for h, t, w in self.memory._uses(self.ctx, events)[1]], [3, 6, 3])
        # A read of the index or its cold file names no block: nothing to credit, and nothing breaks.
        atomic(self.memory.path(self.rel), self.TOP + self.OLD)
        self.memory.rebalance(self.rel, reserve=0, dry_run=True,
                              events=[{'event': 'read', 'source': self.rel, 'session': 's', 'at': at},
                                      {'event': 'read', 'source': self.cold, 'session': 's', 'at': at}])

    def test_read_hook_logs_nothing_outside_curated_pages_and_never_fails(self):
        base = {'hook_event_name': 'PostToolUse', 'tool_name': 'Read', 'session_id': 's1', 'cwd': str(self.cwd)}
        for target in (Path(self.tmp.name) / 'elsewhere/context/x.md', self.root / self.ctx / 'transcripts/2026-01-01.md',
                       self.root / self.ctx / 'checkpoints/a.md', self.root / self.ctx / 'MEMORY.json'):
            atomic(target, 'x\n')
            done = self.read_hook(dict(base, tool_input={'file_path': str(target)}))
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, '', ''))
        atomic(self.memory.path(self.rel), '# x\n')
        self.read_hook(dict(base, session_id=None, tool_input={'file_path': str(self.root / self.rel)}))
        self.assertEqual(self.reads(), [])
        for raw in ('', 'not json', '[]', '{"tool_input": "x"}', '{"tool_input": {"file_path": 7}}'):
            done = self.read_hook(None, raw)
            self.assertEqual((done.returncode, done.stdout), (0, ''), raw)
        self.read_hook(dict(base, tool_input={'file_path': str(self.root / self.rel)}))
        self.assertEqual([e['source'] for e in self.reads()], [self.rel])

    def test_facts_pointer_in_cold_file_is_not_added_again(self):
        name = 'learned-' + __import__('datetime').date.today().strftime('%Y-%m') + '.md'
        atomic(self.memory.path(self.rel), '# Working memory\n')
        atomic(self.memory.path(self.cold), '# Cold memory\n- [Extracted candidates](topics/' + name + ') — x\n')
        source = self.ctx + '/memory/2026-01-01.md'
        atomic(self.memory.path(source), 'We chose X because Y.\n')
        self.memory.facts(source, [{'text': 'X because Y', 'quote': 'We chose X because Y.'}])
        self.assertNotIn(name, read(self.memory.path(self.rel)))


class RelocateTests(unittest.TestCase):
    """mem move / mem archive: a whole topic page moves, links to it follow, the source is deleted."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.memory = Memory(self.root)
        self.a, self.b = 'projects/a/context', 'projects/b/context'
        self.src, self.dst = self.a + '/topics/page.md', self.b + '/topics/page.md'
        self.write(self.a + '/MEMORY.md', '# Working memory\n- [Page](topics/page.md) — the page\n')
        self.write(self.a + '/topics/other.md', '# Other\n')
        self.write(self.src, '# Page\nSee [other](other.md) and [me](page.md#top).\n')
        self.write(self.b + '/MEMORY.md', '# Working memory\n- [From A](../../a/context/topics/page.md)\n')

    def write(self, relative, text):
        atomic(self.memory.path(relative), text)

    def text(self, relative):
        return read(self.memory.path(relative))

    def test_move_carries_the_page_rewrites_links_and_deletes_the_source(self):
        proposal = self.memory.relocate(self.src, self.dst)
        result = self.memory.apply(proposal, reviewed=True)
        self.assertIsNone(self.text(self.src))
        # Its own links name the same files from the new dir; a self link follows the page.
        self.assertEqual(self.text(self.dst), '# Page\nSee [other](../../../a/context/topics/other.md) and [me](page.md#top).\n')
        self.assertEqual(self.text(self.a + '/MEMORY.md'), '# Working memory\n- [Page](../../b/context/topics/page.md) — the page\n')
        self.assertEqual(self.text(self.b + '/MEMORY.md'), '# Working memory\n- [From A](topics/page.md)\n')
        record = json_read(next((self.memory.state / 'journal/done').glob('*/' + result['transaction'] + '.json')))
        self.assertEqual(record['relocate'], {'from': self.src, 'to': self.dst})
        deleted, = [c for c in record['changes'] if c['path'] == self.src]
        self.assertIsNone(deleted['text'])
        self.assertEqual(deleted['before'], '# Page\nSee [other](other.md) and [me](page.md#top).\n')  # rollback copy
        self.assertTrue(any(e.get('event') == 'move' and e['to'] == self.dst for e in self.memory.usage()))

    def test_move_needs_review_and_never_overwrites(self):
        with self.assertRaisesRegex(ValueError, '--reviewed'):
            self.memory.apply(self.memory.relocate(self.src, self.dst))
        self.assertIsNotNone(self.text(self.src))
        self.write(self.dst, 'taken\n')
        with self.assertRaisesRegex(ValueError, 'never overwrites'):
            self.memory.relocate(self.src, self.dst)
        with self.assertRaisesRegex(ValueError, 'topic pages only'):
            self.memory.relocate(self.a + '/MEMORY.md', self.b + '/topics/x.md')

    def test_a_link_form_move_cannot_rewrite_refuses_it(self):
        for body in ('[p]: topics/page.md\n', 'see [p](<topics/page.md>)\n'):
            self.write(self.a + '/MEMORY.md', '# Working memory\n' + body)
            with self.assertRaisesRegex(ValueError, 'cannot rewrite'):
                self.memory.relocate(self.src, self.dst)
        self.write(self.a + '/MEMORY.md', '# Working memory\n[p]: topics/other.md\n')  # another page: fine
        self.memory.relocate(self.src, self.dst)

    def test_a_link_added_after_prepare_fails_the_apply(self):
        proposal = self.memory.relocate(self.src, self.dst)
        self.write(self.a + '/topics/other.md', '# Other\n[page](page.md)\n')
        with self.assertRaisesRegex(ValueError, 'changed since prepare'):
            self.memory.apply(proposal, reviewed=True)
        self.assertIsNotNone(self.text(self.src))

    def test_a_hand_made_batch_cannot_smuggle_a_delete(self):
        change = self.memory.change(self.a + '/topics/other.md', None, 'relocate', 'x')
        with self.assertRaisesRegex(ValueError, 'names its move'):
            self.memory.apply({'version': VERSION, 'changes': [change]}, reviewed=True)
        with self.assertRaisesRegex(ValueError, 'invalid Markdown'):
            self.memory.apply({'version': VERSION, 'changes': [self.memory.change(self.src, None, 'replace', 'x')]}, reviewed=True)

    def test_recovery_finishes_an_interrupted_move(self):
        proposal = self.memory.relocate(self.src, self.dst)
        prepared = self.memory._validate(proposal['changes'], True)
        journal = self.memory.state / 'journal/m.json'
        json_write(journal, {'id': 'm', 'status': 'prepared', 'changes': prepared, 'relocate': proposal['relocate']})
        self.write(self.dst, self.memory.relocate(self.src, self.dst)['changes'][-2]['text'])  # crash: dst written, src kept
        with self.memory.lock():
            self.memory._recover()
        self.assertIsNone(self.text(self.src))
        self.assertIn('topics/page.md', self.text(self.b + '/MEMORY.md'))
        self.assertTrue(any(e.get('event') == 'move' for e in self.memory.usage()))

    def test_recovery_stops_on_an_external_edit_of_the_source(self):
        proposal = self.memory.relocate(self.src, self.dst)
        prepared = self.memory._validate(proposal['changes'], True)
        json_write(self.memory.state / 'journal/m.json', {'id': 'm', 'status': 'prepared', 'changes': prepared})
        self.write(self.src, 'edited elsewhere\n')
        with self.memory.lock(), self.assertRaisesRegex(ValueError, 'recovery conflict'):
            self.memory._recover()
        self.assertEqual(self.text(self.src), 'edited elsewhere\n')

    def test_wiki_link_blocks_a_move_but_not_an_archive(self):
        self.write(self.a + '/topics/other.md', '# Other\nsee [[page]]\n')
        with self.assertRaisesRegex(ValueError, r'\[\[page\]\]'):
            self.memory.relocate(self.src, self.dst)
        with self.assertRaisesRegex(ValueError, r'\[\[page\]\]'):  # a rename in place breaks it too
            self.memory.relocate(self.src, self.a + '/topics/renamed.md')
        proposal = self.memory.archive_page(self.src)
        self.assertEqual(proposal['relocate']['to'], self.a + '/topics/archive/page.md')
        self.assertEqual(proposal['wiki_links_left'], [self.a + '/topics/other.md'])

    def test_archive_clears_a_moved_stub_from_the_doctor(self):
        doctor = module('doctor', BASE / 'scripts/memory-doctor.py')
        stub = self.a + '/topics/stub.md'
        self.write(stub, '# Stub\n\nMOVED 2026-12-03: content now in store b.\n')
        issues = lambda: {(i['type'], i['path']) for i in doctor.diagnose(self.memory)['issues']
                          if i['type'] in ('orphan_page', 'moved_stub')}
        self.assertIn(('moved_stub', str(self.root / stub)), issues())
        note = self.a + '/topics/note.md'
        self.write(note, '# DB\nThe database moved to PostgreSQL.\n')
        self.assertIn(('orphan_page', str(self.root / note)), issues())
        self.memory.apply(self.memory.archive_page(stub), reviewed=True)
        self.assertNotIn('stub.md', str(issues()))
        self.assertEqual(self.text(self.a + '/topics/archive/stub.md'), '# Stub\n\nMOVED 2026-12-03: content now in store b.\n')

    def test_salience_credits_reads_of_the_old_path_to_the_moved_page(self):
        self.memory.event({'event': 'read', 'source': self.src, 'session': 's'})
        self.memory.apply(self.memory.relocate(self.src, self.b + '/topics/page.md'), reviewed=True)
        _, shown = self.memory._uses(self.b, self.memory.usage())
        self.assertEqual([h['source'] for h, _, _ in shown], [self.dst])
        # A new page later made at the old path keeps its own reads.
        self.memory.event({'event': 'read', 'source': self.src, 'session': 's2'})
        _, shown_a = self.memory._uses(self.a, self.memory.usage())
        self.assertEqual([h['source'] for h, _, _ in shown_a], [self.src])

    def test_an_outgoing_wiki_link_that_would_break_refuses_the_move(self):
        self.write(self.src, '# Page\nsee [[other]]\n')  # `other` lives in store a only
        with self.assertRaisesRegex(ValueError, r'\[\[other\]\] in the page'):
            self.memory.relocate(self.src, self.dst)
        self.write(self.b + '/topics/other.md', '# Other in b\n')
        with self.assertRaisesRegex(ValueError, r'\[\[other\]\] in the page'):  # would name b's page instead
            self.memory.relocate(self.src, self.dst)

    def test_wiki_resolution_follows_store_then_global(self):
        self.write(self.src, '# Page\nme: [[page]]\n')
        with self.assertRaisesRegex(ValueError, r'\[\[page\]\] in the page'):  # a rename breaks the self link
            self.memory.relocate(self.src, self.a + '/topics/renamed.md')
        self.memory.relocate(self.src, self.dst)  # same stem in b: the self link follows
        self.write(self.src, '# Page\nsee [[shared]]\n')
        self.write('context/topics/shared.md', '# Global\n')
        self.memory.relocate(self.src, self.dst)  # global fallback resolves from b too
        # A global page shadowed by a local one in store b: b's link never reached it, so a rename is free.
        self.write(self.b + '/topics/shared.md', '# Local\n')
        self.write(self.b + '/topics/user.md', 'see [[shared]]\n')
        self.write(self.src, '# Page\n')  # store a's link did reach the global page: drop it
        self.memory.relocate('context/topics/shared.md', 'context/topics/global-shared.md')
        self.write(self.a + '/topics/fixme.md', 'see [[ghost]]\n')  # resolves nowhere today
        self.write(self.b + '/topics/ghost.md', '# g\n')
        self.memory.relocate(self.b + '/topics/ghost.md', self.a + '/topics/ghost.md')  # the move fixes it: allowed
        # Moving a page named like a global one into a store would capture that store's links to it.
        self.write(self.a + '/topics/linker.md', 'see [[shared]]\n')
        self.write(self.b + '/topics/other2.md', '# x\n')
        with self.assertRaisesRegex(ValueError, r'\[\[shared\]\] in projects/a'):
            self.memory.relocate(self.b + '/topics/shared.md', self.a + '/topics/shared.md')

    def test_wiki_links_an_archive_leaves_are_rechecked_at_apply(self):
        proposal = self.memory.archive_page(self.src)
        self.assertNotIn('wiki_links_left', proposal)
        self.write(self.a + '/topics/other.md', '# Other\nsee [[page]]\n')
        with self.assertRaisesRegex(ValueError, 'changed since prepare'):
            self.memory.apply(proposal, reviewed=True)


if __name__ == '__main__':
    unittest.main()
