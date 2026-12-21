import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cross_review

BUILDER = "codex-engineering-qa"
PEER = "claude-engineering"
TASK = "t_fixture"
REVIEW = "kanban_request_review"
COMPLETE = "kanban_complete"


def window(state, reset, scope='account', model=''):
    """A window as Budget Guard's budget_status serializes it (dataclasses.asdict of states.Window)."""
    return {'label': f'{model.title()} week' if model else 'Weekly', 'scope': scope, 'used_percent': 95.0,
            'reset_at': reset, 'state': state, 'forecast_raised': False, 'model': model, 'projected_full': False}


def budget_status(sonnet_reset):
    """budget_status output of hermes-budget-guard with profile_details (status_tool.status_json) for the
    profiles {claude-engineering: claude, opus-advisor: claude} with profile_models {claude-engineering: Sonnet,
    opus-advisor: opus}: account windows healthy, the Sonnet week critical, the Opus week exhausted."""
    windows = [window('ok', '2090-01-01T05:00:00+00:00') | {'label': 'Session', 'used_percent': 40.0},
               window('ok', '2090-01-06T00:00:00+00:00') | {'used_percent': 50.0},
               window('critical', sonnet_reset, 'model', 'sonnet') | {'used_percent': 92.0},
               window('exhausted', '2090-01-05T00:00:00+00:00', 'model', 'opus') | {'used_percent': 100.0}]
    return json.dumps({'evaluated_at': '2090-01-01T00:00:00+00:00', 'runtimes': {'claude': {
        'state': 'ok', 'provider': 'claude-subscription', 'fetched_at': '2089-12-31T23:00:00+00:00', 'stale': False,
        'windows': windows, 'warnings': [], 'profiles': {PEER: 'critical', 'opus-advisor': 'exhausted'},
        'credits': None, 'profile_details': {
            PEER: {'model': 'sonnet', 'resets_at': sonnet_reset},
            'opus-advisor': {'model': 'opus', 'resets_at': '2090-01-05T00:00:00+00:00'}}}}, 'warnings': []})


class Context:
    def __init__(self):
        self.settings = {}
        self.comments = []
        self.reply = '{"ok": true}'
        self.hooks = {}

    def get_config(self, key, default):
        return self.settings.get(key, default)

    def register_hook(self, name, callback):
        self.hooks[name] = callback
        if name == "pre_tool_call":
            self.callback = callback

    def register_tool(self, **kwargs):
        pass

    def dispatch_tool(self, name, args):
        if name == 'budget_status':
            return '{}'
        assert name == "kanban_comment"
        self.comments.append(args)
        return self.reply


class WorkerTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "board #1.sqlite"
        self.workspace = root / 'workspace'
        self.workspace.mkdir()
        process_env = {key: os.environ[key] for key in ('PATH', 'PATHEXT', 'SYSTEMROOT') if key in os.environ}
        self.env = self.enterContext(patch.dict(os.environ, {
            **process_env,
            "HERMES_KANBAN_TASK": TASK,
            "HERMES_KANBAN_BOARD": "work",
            "HERMES_KANBAN_DB": str(self.db),
            "HERMES_KANBAN_RUN_ID": "12",
            "HERMES_KANBAN_CLAIM_LOCK": "fixture:1",
            "HERMES_PROFILE": BUILDER,
        }, clear=True))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE tasks (id, assignee, status, current_run_id, claim_lock, model_override, provider_override);
                CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id, run_id, kind, payload);
            """)
            conn.execute("INSERT INTO tasks VALUES (?, ?, 'running', 12, 'fixture:1', NULL, NULL)", (TASK, BUILDER))
            conn.execute("INSERT INTO task_events VALUES (NULL, ?, 12, 'claimed', ?)",
                         (TASK, '{}'))
            for column in ('workspace_kind', 'workspace_path', 'branch_name', 'project_id',
                           'completion_contract', 'title', 'body', 'result'):
                conn.execute(f'ALTER TABLE tasks ADD COLUMN {column} TEXT')
            conn.executescript('CREATE TABLE task_comments (task_id, body); '
                               'CREATE TABLE task_runs (task_id, summary, metadata);')
        self.connect = Mock(side_effect=sqlite3.connect)
        self.get_task = Mock(side_effect=self.read_card)
        self.clear_override = Mock(side_effect=self.set_model_override)
        self.workspaces_root = Mock(return_value=root / 'scratch-root')
        self.host = SimpleNamespace(get_task=self.get_task, set_model_override=self.clear_override,
                                    workspaces_root=self.workspaces_root)
        self.host_connection = SimpleNamespace(connect=self.connect, connect_closing=self.connect_closing,
                                               write_txn=self.write_txn)
        self.enterContext(patch.dict('sys.modules', {
            'hermes_cli.kanban_db_connect': self.host_connection,
            'hermes_cli.kanban_db': self.host,
        }))
        self.ctx = Context()
        cross_review.register(self.ctx)

    @contextmanager
    def connect_closing(self, *, board):
        self.assertEqual(board, 'work')
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    @staticmethod
    @contextmanager
    def write_txn(conn):
        with conn:
            yield

    @staticmethod
    def read_card(conn, task):
        model, provider = conn.execute(
            'SELECT model_override, provider_override FROM tasks WHERE id = ?', (task,),
        ).fetchone()
        return SimpleNamespace(model_override=model, provider_override=provider)

    @staticmethod
    def set_model_override(conn, task, model, provider=None):
        with conn:
            conn.execute('UPDATE tasks SET model_override = ?, provider_override = ? WHERE id = ?',
                         (model, provider, task))
        return True

    def pin(self, model, provider):
        with closing(sqlite3.connect(self.db)) as conn:
            self.set_model_override(conn, TASK, model, provider)

    def call(self, tool, **args):
        return self.ctx.callback(tool_name=tool, args=args, session_id="test")

    def assertBlocked(self, result, text):
        self.assertIsNotNone(result, 'expected a veto, but the hook allowed the action')
        self.assertEqual(result['action'], 'block')
        self.assertIn(text, result['message'])

    def test_builder_must_handoff_instead_of_completing(self):
        self.assertBlocked(self.call(COMPLETE), f"Code cards end with kanban_request_review(reviewer={PEER})")

    def mark_local_workspace(self, kind='scratch'):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET workspace_kind = ?, workspace_path = ?, completion_contract = 'local-only'",
                         (kind, str(self.workspace)))

    def first_run(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('INSERT INTO task_runs SELECT ?, NULL, NULL WHERE NOT EXISTS '
                         '(SELECT 1 FROM task_runs WHERE task_id = ?)', (TASK, TASK))

    def claim_local_workspace(self, kind='scratch'):
        """A local card whose first run the dispatcher has claimed, with the claim hook's baseline."""
        self.mark_local_workspace(kind)
        self.first_run()
        self.claim()

    def test_empty_local_scratch_can_complete_with_audit_against_its_claim(self):
        self.mark_local_workspace()
        self.first_run()
        # No baseline: the folder cannot show that it was already empty at the claim.
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.claim()
        self.assertIsNone(self.call(COMPLETE, summary='No change'))
        self.assertIn('no-change', self.ctx.comments[0]['body'])

    def test_workspace_emptied_during_the_card_needs_review(self):
        # The files present at the claim may have been the card's work.
        (self.workspace / 'notes.txt').touch()
        self.claim_local_workspace('dir')
        (self.workspace / 'notes.txt').unlink()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_checkout_removed_during_the_card_needs_review(self):
        self.git_workspace()
        self.claim()
        # An empty folder is not the clean checkout recorded at the claim.
        (self.workspace / '.git').rename(self.workspace.parent / 'moved.git')
        (self.workspace / 'tracked.py').unlink()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_workspace_that_hermes_creates_after_the_claim_counts_as_empty(self):
        # Hermes creates a missing workspace only after the claim hook, and stores a fresh scratch path then.
        self.mark_local_workspace()
        self.first_run()
        self.workspace.rmdir()
        scratch = self.workspaces_root.return_value / TASK
        for stored_at_claim, created in ((str(self.workspace), self.workspace), (None, scratch)):
            with self.subTest(stored_at_claim=stored_at_claim), closing(sqlite3.connect(self.db)) as conn:
                with conn:
                    conn.execute('UPDATE tasks SET workspace_path = ?', (stored_at_claim,))
                self.reclaim()
                created.mkdir(parents=True)
                with conn:
                    conn.execute('UPDATE tasks SET workspace_path = ?', (str(created),))
                self.assertIsNone(self.call(COMPLETE))
        self.workspaces_root.assert_called_once_with(board='work')

    def test_local_scratch_with_git_or_code_signal_still_needs_review(self):
        self.claim_local_workspace()
        for column, value in (
            ('branch_name', 'topic'), ('project_id', 'code'), ('completion_contract', 'OWNER/REPO'),
            ('workspace_kind', 'worktree'), ('body', 'See https://forge.example/o/r/pull/42'),
        ):
            with self.subTest(column=column), closing(sqlite3.connect(self.db)) as conn:
                old, = conn.execute(f'SELECT {column} FROM tasks').fetchone()
                with conn:
                    conn.execute(f'UPDATE tasks SET {column} = ?', (value,))
                self.assertBlocked(self.call(COMPLETE), 'Code cards')
                with conn:
                    conn.execute(f'UPDATE tasks SET {column} = ?', (old,))
        self.assertBlocked(self.call(COMPLETE, metadata={'nested': [{'published_pr': 'provider-specific'}]}),
                           'Code cards')
        (self.workspace / 'new.py').touch()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.assertEqual(self.ctx.comments, [])

    def test_history_pr_cannot_be_hidden_by_clean_workspace_or_summary(self):
        self.mark_local_workspace()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('INSERT INTO task_runs VALUES (?, ?, ?)', (TASK, 'previous attempt', '{}'))
            conn.execute('INSERT INTO task_comments VALUES (?, ?)', ('unrelated', 'https://git/a/b/pull/1'))
        self.claim()
        self.assertIsNone(self.call(COMPLETE))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('INSERT INTO task_comments VALUES (?, ?)', (TASK, 'https://git/a/b/-/merge_requests/5'))
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_no_change_audit_failure_and_missing_workspace_fail_closed(self):
        self.claim_local_workspace()
        self.ctx.reply = '{"ok": false}'
        self.assertBlocked(self.call(COMPLETE), 'record the non-code exception')
        # Unclear evidence routes the card to review, not to the operator.
        self.workspace.rmdir()
        self.assertBlocked(self.call(COMPLETE), 'needs review; request it rather than blocking')

    def test_empty_subdirectory_inside_repository_is_not_a_no_change_workspace(self):
        self.claim_local_workspace()
        (self.workspace.parent / '.git').mkdir()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def git_workspace(self):
        """A detached checkout of a published commit, with git on the worker's PATH."""
        self.mark_local_workspace('dir')
        git = shutil.which('git', path=os.defpath + os.pathsep + os.environ.get('PATH', ''))
        self.assertIsNotNone(git)

        def run(*args, env=None, cwd=self.workspace, input=None):
            # Without line-ending conversion, as Git for Windows would apply, the checked-out bytes are the blobs.
            return subprocess.run((git, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                                   '-c', 'core.autocrlf=false', *args),
                                  cwd=cwd, check=True, capture_output=True, env=env, input=input).stdout

        run('init', '-q')
        (self.workspace / 'tracked.py').write_text('value = 1\n', encoding='utf-8')
        run('add', '.')
        run('commit', '-qm', 'base')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        run('checkout', '-q', '--detach', 'HEAD')
        self.env['PATH'] = str(Path(git).parent)
        self.first_run()
        return run

    def claim(self, task=TASK):
        """Run the dispatcher's claim hook, as Hermes does before it spawns the worker."""
        self.ctx.hooks['kanban_task_claimed'](task_id=task, board='work', assignee=BUILDER, run_id=12,
                                              profile_name='default')

    def reclaim(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DROP TABLE IF EXISTS cross_review_baselines')
        self.claim()

    def test_clean_detached_published_revision_can_complete_against_its_claim_baseline(self):
        run = self.git_workspace()
        # No baseline: the checkout cannot show that the card left Git untouched.
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.claim()
        self.assertIsNone(self.call(COMPLETE))
        with patch.dict(self.env, {'GIT_DIR': str(self.workspace / 'not-the-board-repo')}):
            self.assertIsNone(self.call(COMPLETE))
        (self.workspace / 'new.py').touch()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        (self.workspace / 'new.py').unlink()
        (self.workspace / 'tracked.py').write_text('value = 2\n', encoding='utf-8')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        run('add', '.')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        run('stash', '-q')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        # The checkout and refs match the baseline again, but the object store keeps the dropped work.
        run('stash', 'drop', '-q')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_deleted_backdated_branch_still_needs_review(self):
        run = self.git_workspace()
        self.claim()
        run('checkout', '-q', '-b', 'scratch')
        (self.workspace / 'tracked.py').write_text('value = 2\n', encoding='utf-8')
        run('commit', '-qam', 'old-looking', env=os.environ | {
            'GIT_AUTHOR_DATE': '2000-01-01T00:00:00Z', 'GIT_COMMITTER_DATE': '2000-01-01T00:00:00Z'})
        run('checkout', '-q', '--detach', 'origin/main')
        run('branch', '-qD', 'scratch')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def assertIndexHiddenChangesNeedReview(self, run, checkout, name):
        """Status reports a change hidden by an index flag of this checkout as clean."""
        for flag in ('--assume-unchanged', '--skip-worktree'):
            with self.subTest(flag=flag, checkout=checkout.name):
                self.reclaim()
                run('update-index', flag, name, cwd=checkout)
                (checkout / name).write_text('value = 2\n', encoding='utf-8')
                self.assertBlocked(self.call(COMPLETE), 'Code cards')
                run('update-index', flag.replace('--', '--no-'), name, cwd=checkout)
                run('checkout', '-q', '--', name, cwd=checkout)

    def test_hidden_index_flags_and_moved_refs_need_review(self):
        run = self.git_workspace()
        self.assertIndexHiddenChangesNeedReview(run, self.workspace, 'tracked.py')
        # A flag can hide a later change, so it needs review even while the content still matches.
        self.assertWorktreeChangeNeedsReview(partial(run, 'update-index', '--skip-worktree', 'tracked.py'),
                                             partial(run, 'update-index', '--no-skip-worktree', 'tracked.py'))
        self.reclaim()
        self.assertIsNone(self.call(COMPLETE))
        run('update-ref', 'refs/remotes/origin/feature', 'HEAD')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def add_submodule(self, run, checkout, name):
        """Commit a new submodule to checkout, from a repository with lib.py that ignores *.log files."""
        source = self.workspace.parent / f'{name}-source'
        source.mkdir()
        run('init', '-q', cwd=source)
        (source / 'lib.py').write_text('value = 1\n', encoding='utf-8')
        (source / '.gitignore').write_text('*.log\n', encoding='utf-8')
        run('add', '.', cwd=source)
        run('commit', '-qm', name, cwd=source)
        run('-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', source.as_posix(), name, cwd=checkout)
        run('commit', '-qm', f'add {name}', cwd=checkout)
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        return checkout / name

    def test_hidden_changes_in_submodules_need_review(self):
        run = self.git_workspace()
        library = self.add_submodule(run, self.workspace, 'library')
        self.reclaim()
        self.assertIsNone(self.call(COMPLETE))
        # The superproject's status sees neither the submodule's index flags nor its ignored files.
        self.assertIndexHiddenChangesNeedReview(run, library, 'lib.py')
        self.reclaim()
        (library / 'debug.log').touch()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        (library / 'debug.log').unlink()
        # A submodule commit that was reset away remains in the submodule's object store.
        self.reclaim()
        run('commit', '-q', '--allow-empty', '-m', 'undone', cwd=library)
        run('reset', '-q', '--hard', 'HEAD~1', cwd=library)
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        # A clean submodule at another commit than the superproject records is a change.
        self.assertWorktreeChangeNeedsReview(partial(run, 'commit', '-q', '--allow-empty', '-m', 'ahead', cwd=library),
                                             partial(run, 'checkout', '-q', '--detach', 'HEAD~1', cwd=library))
        # Git cannot read a submodule that is not checked out.
        run('submodule', '--quiet', 'deinit', '--force', 'library')
        with self.assertLogs(cross_review.__name__, 'ERROR'):
            self.reclaim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_nested_submodules_and_their_state_at_the_claim_are_checked(self):
        run = self.git_workspace()
        library = self.add_submodule(run, self.workspace, 'library')
        inner = self.add_submodule(run, library, 'inner')
        run('commit', '-qam', 'nest inner')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.reclaim()
        self.assertIsNone(self.call(COMPLETE))
        self.assertIndexHiddenChangesNeedReview(run, inner, 'lib.py')
        # A change in a submodule at the claim, removed during the card, needs review.
        for checkout in (library, inner):
            with self.subTest(dirty_at_claim=checkout.name):
                (checkout / 'debug.log').touch()
                self.reclaim()
                self.assertBlocked(self.call(COMPLETE), 'Code cards')
                (checkout / 'debug.log').unlink()
                self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_checkout_whose_work_tree_is_elsewhere_needs_review(self):
        run = self.git_workspace()
        self.claim()
        elsewhere = self.workspace.parent / 'elsewhere'
        elsewhere.mkdir()
        shutil.copy2(self.workspace / 'tracked.py', elsewhere)
        run('config', 'core.worktree', elsewhere.as_posix())
        # Git would inspect the clean copy and miss this file in the board's workspace.
        (self.workspace / 'new.py').touch()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        with self.assertLogs(cross_review.__name__, 'ERROR'):
            self.reclaim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_configured_filters_never_run_and_raw_content_decides(self):
        run = self.git_workspace()
        library = self.add_submodule(run, self.workspace, 'library')
        root = self.workspace.parent
        script, marker, attributes = root / 'marker_filter.py', root / 'filter-ran', root / 'attributes'
        # Like a clean filter that hides a change, the driver turns any content into the indexed one.
        script.write_text('import pathlib, sys\npathlib.Path(sys.argv[1]).touch()\n'
                          'sys.stdout.write("value = 1\\n")\n', encoding='utf-8')
        command = shlex.join(Path(path).as_posix() for path in (sys.executable, script, marker))
        # A subdirectory's attributes apply a macro that the sources below may define.
        for checkout in (library, self.workspace):
            (checkout / 'pkg').mkdir()
            (checkout / 'pkg' / 'module.py').write_text('value = 1\n', encoding='utf-8')
            (checkout / 'pkg' / '.gitattributes').write_text('module.py marked\n', encoding='utf-8')
            run('add', '-A', cwd=checkout)
            run('commit', '-qm', 'pkg', cwd=checkout)
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        sources = (('core.attributesFile', '* filter={}\n', '', None),
                   ('info/attributes', '', '* filter={}\n', None),
                   ('subdirectory macro', '', '[attr]marked filter={}\n', 'pkg/module.py'))

        def rewrite(path, content):
            # The same size and a later timestamp make status compare the content through the filter.
            path.write_text(content, encoding='utf-8')
            mtime = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(mtime, mtime))

        for checkout, top in ((self.workspace, 'tracked.py'), (library, 'lib.py')):
            info = Path(os.fsdecode(run('rev-parse', '--absolute-git-dir', cwd=checkout).strip())) / 'info'
            info.mkdir(exist_ok=True)
            run('config', 'core.attributesFile', attributes.as_posix(), cwd=checkout)
            for (source, global_line, info_line, target), driver, keys in product(
                    sources, ('marker', ''), (('clean', 'smudge'), ('process',))):
                with self.subTest(checkout=checkout.name, source=source, driver=driver, keys=keys):
                    marker.unlink(missing_ok=True)
                    attributes.write_text(global_line.format(driver), encoding='utf-8')
                    (info / 'attributes').write_text(info_line.format(driver), encoding='utf-8')
                    for key in keys:
                        run('config', f'filter.{driver}.{key}', command, cwd=checkout)
                    path = checkout / (target or top)
                    # The raw content is the indexed blob: no filter is needed to show that it is unchanged.
                    rewrite(path, 'value = 1\n')
                    self.reclaim()
                    unchanged = self.call(COMPLETE)
                    # The filter would make this change look unchanged to status; the raw content differs.
                    rewrite(path, 'value = 2\n')
                    changed = self.call(COMPLETE)
                    self.reclaim()
                    changed_at_claim = self.call(COMPLETE)
                    self.assertFalse(marker.exists(), 'Git ran the filter')
                    self.assertIsNone(unchanged)
                    self.assertBlocked(changed, 'Code cards')
                    self.assertBlocked(changed_at_claim, 'Code cards')
                    path.write_text('value = 1\n', encoding='utf-8')
                    for key in keys:
                        run('config', '--unset', f'filter.{driver}.{key}', cwd=checkout)

    def test_no_change_evidence_runs_only_git_commands_that_cannot_filter(self):
        # Status, diff, checkout and hash-object without --no-filters can run a filter
        # driver; the evidence is read from one snapshot of refs, objects, index and raw files.
        run = self.git_workspace()
        self.add_submodule(run, self.workspace, 'library')
        commands = []
        check_output = subprocess.check_output

        def record(argv, **kwargs):
            commands.append(argv[4])
            return check_output(argv, **kwargs)

        with patch.object(cross_review.no_change.subprocess, 'check_output', side_effect=record):
            self.reclaim()
            self.assertIsNone(self.call(COMPLETE))
        self.assertLessEqual(set(commands), {'rev-parse', 'for-each-ref', 'count-objects', 'ls-files', 'ls-tree'})
        # Claim and completion each read HEAD once per checkout.
        self.assertEqual(commands.count('rev-parse'), 4)

    def assertWorktreeChangeNeedsReview(self, change, undo):
        """A change made during the card, or present at its claim, needs review; undone, the card can complete."""
        self.reclaim()
        change()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.reclaim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        # The claim was not clean: undoing the change before completion cannot prove that the card made none.
        undo()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.reclaim()
        self.assertIsNone(self.call(COMPLETE))

    def test_deleted_or_replaced_tracked_file_needs_review(self):
        self.git_workspace()
        tracked = self.workspace / 'tracked.py'

        def replace_with_directory():
            tracked.unlink()
            tracked.mkdir()

        def restore():
            if tracked.is_dir():
                tracked.rmdir()
            tracked.write_text('value = 1\n', encoding='utf-8')

        for change in (tracked.unlink, replace_with_directory):
            with self.subTest(change.__name__):
                self.assertWorktreeChangeNeedsReview(change, restore)

    @unittest.skipIf(os.name == 'nt', 'Git for Windows records neither symbolic links nor executable bits by default')
    def test_symbolic_links_and_executable_bits_are_compared_without_filters(self):
        run = self.git_workspace()
        link, tracked = self.workspace / 'link', self.workspace / 'tracked.py'
        link.symlink_to('tracked.py')
        run('add', 'link')
        run('commit', '-qm', 'link')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')

        def retarget():
            link.unlink()
            link.symlink_to('elsewhere.py')

        def replace_with_file():
            # A file holding the link's target is still a change of type.
            link.unlink()
            link.write_text('tracked.py', encoding='utf-8')

        def restore():
            link.unlink()
            link.symlink_to('tracked.py')
            tracked.chmod(0o644)

        for change in (retarget, replace_with_file, partial(tracked.chmod, 0o755)):
            with self.subTest(getattr(change, '__name__', 'chmod')):
                self.assertWorktreeChangeNeedsReview(change, restore)

    def test_tracked_symbolic_link_needs_review_with_git_for_windows_semantics(self):
        run = self.git_workspace()
        oid = run('hash-object', '-w', '--stdin', input=b'tracked.py').strip().decode()
        run('update-index', '--add', '--cacheinfo', f'120000,{oid},link')
        run('commit', '-qm', 'link')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        link = self.workspace / 'link'

        def complete(windows):
            with patch.object(cross_review.no_change, '_windows', return_value=windows):
                self.reclaim()
                return self.call(COMPLETE)

        # A file holding the target: Git for Windows' placeholder without core.symlinks, but with it a change
        # of type that keeps the indexed blob. Either way the plugin cannot tell, so the card needs review.
        link.write_bytes(b'tracked.py')
        for windows in (True, False):
            with self.subTest(placeholder=True, windows=windows):
                self.assertBlocked(complete(windows), 'Code cards')
        link.unlink()
        try:
            link.symlink_to('tracked.py')
        except OSError:  # Windows without the privilege to create symbolic links
            self.skipTest('Creating symbolic links needs a privilege on Windows')
        # On Windows even an unchanged symbolic link needs review; elsewhere it matches its index entry.
        self.assertBlocked(complete(True), 'Code cards')
        self.assertIsNone(complete(False))

    def test_intent_to_add_entry_needs_review_in_every_index_version(self):
        run = self.git_workspace()
        (self.workspace / 'empty').touch()
        run('add', 'empty')
        run('commit', '-qm', 'empty')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')

        def intend_to_add():
            # ls-files shows HEAD's empty blob for the entry and the file holds it, but Git counts a change.
            run('rm', '-q', '--cached', 'empty')
            run('add', '--intent-to-add', 'empty')

        # Git writes an index with an extended flag as version 3 at least; version 4 also compresses paths.
        for version in ('2', '4'):
            with self.subTest(index_version=version):
                run('update-index', '--index-version', version)
                self.assertWorktreeChangeNeedsReview(intend_to_add, partial(run, 'add', 'empty'))

    def test_split_index_needs_review(self):
        # Its index file does not hold the entries that ls-files lists, so it cannot show their flags.
        run = self.git_workspace()
        split, unsplit = partial(run, 'update-index', '--split-index'), partial(run, 'update-index', '--no-split-index')
        self.assertWorktreeChangeNeedsReview(split, unsplit)
        # Its link extension decides, even where neither the index nor HEAD lists an entry.
        run('rm', '-q', 'tracked.py')
        run('commit', '-qm', 'empty')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertWorktreeChangeNeedsReview(split, unsplit)

    def index_repository(self, run, object_format, paths):
        """A repository whose index alone lists paths, each with tracked.py's blob, and that blob's ID."""
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run('init', '-q', f'--object-format={object_format}', cwd=repo)
        oid = run('hash-object', '-w', self.workspace / 'tracked.py', cwd=repo).strip().decode()
        for path in paths:
            run('update-index', '--add', '--cacheinfo', f'100644,{oid},{path}', cwd=repo)
        return repo, oid

    def test_index_reader_matches_git_for_every_index_version_and_object_format(self):
        run = self.git_workspace()
        # Index-only paths: a long one, one that drops more than 127 bytes of it in version 4, and a conflict.
        long_path = 'd' * 300 + '/' + 'f' * 4100
        for object_format, version in product(('sha1', 'sha256'), ('2', '3', '4')):
            with self.subTest(object_format=object_format, index_version=version):
                repo, oid = self.index_repository(run, object_format, (long_path, 'e', 'g'))
                run('update-index', '--skip-worktree', 'g', cwd=repo)
                run('rm', '-q', '--cached', 'e', cwd=repo)
                for stage in (1, 2):
                    run('update-index', '--add', '--index-info', cwd=repo,
                        input=f'100755 {oid} {stage}\te\n'.encode())
                run('update-index', '--index-version', version, cwd=repo)
                listed = [(path, tuple(fields[1:])) for path, fields in (
                    (entry.split(b'\t', 1)[1], entry.split(b'\t', 1)[0].split(b' '))
                    for entry in run('ls-files', '--stage', '-v', '-z', cwd=repo).split(b'\0') if entry)]
                entries = list(cross_review.no_change._index_entries((repo / '.git' / 'index').read_bytes(),
                                                                     object_format))
                self.assertEqual([(path, entry[:3]) for path, entry in entries], listed)
                self.assertEqual([entry[3] for _path, entry in entries], [0, 0, 0, 0x4000])

    def test_index_reader_rejects_an_index_that_git_would_not_read_as_written(self):
        run = self.git_workspace()

        def index(version):
            """The index of the entries ab and cd, without its trailing checksum."""
            repo, _oid = self.index_repository(run, 'sha1', ('ab', 'cd'))
            run('update-index', '--index-version', version, cwd=repo)
            return (repo / '.git' / 'index').read_bytes()[:-20]

        def read(body, checksum=None):
            return [path for path, _entry in cross_review.no_change._index_entries(
                body + (hashlib.sha1(body).digest() if checksum is None else checksum), 'sha1')]

        v2, v4 = index('2'), index('4')
        # Git may ignore an optional extension, signed with a capital letter.
        self.assertEqual(read(v2 + b'TREE\0\0\0\0'), [b'ab', b'cd'])
        # The header, the 72 bytes of the entry ab (its path ends at 77, its padding at 84) and the entry cd.
        count = partial(struct.pack, '>L')
        for name, body, checksum in (
                ('no checksum, as with index.skipHash', v2, bytes(20)),
                ('damaged', v2[:-1] + b'x', hashlib.sha1(v2).digest()),
                ('unsupported version', b'DIRC' + count(5) + v2[8:], None),
                ('wrong signature', b'CRID' + v2[4:], None),
                ('more entries than the file holds', v2[:8] + count(3) + v2[12:], None),
                ('padding cut off', v2[:-1], None),
                ('padding that is not NUL', v2[:83] + b'x' + v2[84:], None),
                ('duplicate entry', v2[:8] + count(3) + v2[12:84] + v2[12:], None),
                ('version 4 strip longer than the previous path', v4[:74] + b'\1' + v4[75:], None),
                ('version 4 path offset cut off', v4[:8] + count(3) + v4[12:] + bytes(62), None),
                ('split index', v2 + b'link' + count(20) + bytes(20), None),
                ('sparse directories', v2 + b'sdir' + count(0), None),
                ('extension out of bounds', v2 + b'TREE' + count(1), None),
                ('extension header cut off', v2 + b'TRE', None)):
            with self.subTest(name), self.assertRaises(ValueError):
                read(body, checksum)

    @unittest.skipIf(os.name == 'nt', 'Creating symbolic links needs a privilege on Windows')
    def test_submodule_replaced_by_a_link_to_a_matching_checkout_needs_review(self):
        run = self.git_workspace()
        library = self.add_submodule(run, self.workspace, 'library')
        root = self.workspace.parent
        standalone, aside = root / 'standalone', root / 'library-aside'
        # A clean checkout of the recorded commit, outside the superproject.
        run('clone', '-q', (root / 'library-source').as_posix(), standalone.as_posix(), cwd=root)

        def link():
            library.rename(aside)
            library.symlink_to(standalone, target_is_directory=True)

        def restore():
            library.unlink()
            aside.rename(library)

        self.assertWorktreeChangeNeedsReview(link, restore)

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0, 'Needs POSIX permissions that bind the user')
    def test_untracked_directory_that_git_cannot_read_needs_review(self):
        self.git_workspace()
        locked = self.workspace / 'locked'

        def lock():
            locked.mkdir()
            (locked / 'secret.py').touch()
            locked.chmod(0)

        def remove():
            if locked.exists():
                locked.chmod(0o700)
                shutil.rmtree(locked)

        self.addCleanup(remove)
        # Git only warns that it cannot list the directory; its files may be the card's work.
        self.assertWorktreeChangeNeedsReview(lock, remove)

    def test_large_file_is_hashed_in_chunks_like_git(self):
        run = self.git_workspace()
        large = self.workspace / 'large.bin'
        content = bytes(range(256)) * 16384
        large.write_bytes(content)
        run('add', 'large.bin')
        run('commit', '-qm', 'large')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertWorktreeChangeNeedsReview(partial(large.write_bytes, content[:-1] + b'\0'),
                                             partial(large.write_bytes, content))

    def test_refs_moved_before_the_claim_do_not_need_review(self):
        run = self.git_workspace()
        (self.workspace / 'tracked.py').write_text('value = 2\n', encoding='utf-8')
        run('commit', '-qam', 'published elsewhere')
        run('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.claim()
        self.assertIsNone(self.call(COMPLETE))

    def test_change_present_at_the_claim_needs_review_after_its_removal(self):
        run = self.git_workspace()
        tracked, leftover = self.workspace / 'tracked.py', self.workspace / 'leftover.py'

        def modify(flag):
            run('update-index', flag, 'tracked.py')
            tracked.write_text('value = 2\n', encoding='utf-8')

        def stage():
            modify('--no-assume-unchanged')
            run('add', 'tracked.py')

        def restore():
            run('update-index', '--no-assume-unchanged', 'tracked.py')
            run('reset', '-q')
            run('checkout', '-q', '--', 'tracked.py')

        # Each change exists at the claim, so the run that removes it changed the workspace.
        for name, dirty, undo in (('untracked', leftover.touch, leftover.unlink),
                                  ('modified', partial(modify, '--no-assume-unchanged'), restore),
                                  ('staged', stage, restore),
                                  ('hidden', partial(modify, '--assume-unchanged'), restore)):
            with self.subTest(name):
                dirty()
                self.reclaim()
                undo()
                self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.reclaim()
        self.assertIsNone(self.call(COMPLETE))

    def test_baseline_from_an_older_plugin_never_proves_a_clean_claim(self):
        self.git_workspace()
        self.claim()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('ALTER TABLE cross_review_baselines DROP COLUMN clean')
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        # A later claim adds the column but keeps the older row without a clean claim.
        self.claim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        self.reclaim()
        self.assertIsNone(self.call(COMPLETE))

    def test_named_branch_or_unpublished_head_needs_review_despite_a_baseline(self):
        run = self.git_workspace()
        run('checkout', '-q', '-b', 'topic')
        self.claim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        (self.workspace / 'tracked.py').write_text('value = 2\n', encoding='utf-8')
        run('commit', '-qam', 'local')
        run('checkout', '-q', '--detach', 'HEAD')
        self.reclaim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_baseline_only_from_the_first_claim_of_the_recorded_workspace(self):
        self.git_workspace()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('INSERT INTO task_runs VALUES (?, ?, ?)', (TASK, 'earlier run', None))
        self.claim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM task_runs WHERE summary IS NOT NULL')
        self.claim()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE cross_review_baselines SET workspace = 'elsewhere'")
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_claim_hook_records_nothing_for_other_cards(self):
        def baselines():
            with closing(sqlite3.connect(self.db)) as conn:
                return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'cross_review_baselines'").fetchone()

        self.git_workspace()
        self.claim('t_missing')
        # Only a scratch card has a path that Hermes derives after the claim.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('UPDATE tasks SET workspace_path = NULL')
        self.claim()
        self.mark_local_workspace('dir')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET branch_name = 'topic'")
        self.claim()
        self.assertIsNone(baselines())

    def test_claim_hook_failure_is_logged_without_a_baseline(self):
        self.git_workspace()
        with (patch.object(self.host_connection, 'connect_closing', side_effect=OSError('board unavailable')),
              self.assertLogs(cross_review.__name__, 'ERROR')):
            self.claim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')
        (self.workspace / '.git' / 'HEAD').write_text('not a ref\n', encoding='utf-8')
        with self.assertLogs(cross_review.__name__, 'ERROR'):
            self.claim()
        self.assertBlocked(self.call(COMPLETE), 'Code cards')

    def test_home_relative_workspace_is_resolved_like_hermes_in_claim_and_completion(self):
        self.git_workspace()
        # Hermes stores '~/...' until the dispatcher resolves it, after the claim hook ran.
        # Path.expanduser reads HOME on POSIX and USERPROFILE on Windows.
        self.env['HOME'] = self.env['USERPROFILE'] = str(self.workspace.parent)
        for stored_after_claim in ('~/workspace', str(self.workspace)):
            with self.subTest(stored_after_claim=stored_after_claim):
                self.mark_local_workspace('dir')
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('DROP TABLE IF EXISTS cross_review_baselines')
                    conn.execute("UPDATE tasks SET workspace_path = '~/workspace'")
                self.claim()
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('UPDATE tasks SET workspace_path = ?', (stored_after_claim,))
                self.assertIsNone(self.call(COMPLETE))

    def test_relative_workspace_is_never_no_change_evidence(self):
        self.git_workspace()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET workspace_path = 'workspace'")
        self.claim()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'cross_review_baselines'").fetchone())
        self.assertBlocked(self.call(COMPLETE), 'needs review')

    def test_git_failure_routes_the_card_to_review(self):
        self.git_workspace()
        self.claim()
        with patch.object(cross_review.no_change.subprocess, 'check_output',
                          side_effect=subprocess.TimeoutExpired('git', 3)):
            self.assertBlocked(self.call(COMPLETE), 'needs review; request it rather than blocking')

    def config_outage(self):
        """Hermes' config_backend module with its SystemExit-derived outage error."""
        error = type('ConfigBackendUnavailable', (SystemExit,), {})
        return error, patch.dict('sys.modules', {'hermes_cli.config_backend': SimpleNamespace(
            ConfigBackendUnavailable=error)})

    def test_config_outage_from_a_dependency_never_escapes_the_hooks(self):
        error, backend = self.config_outage()
        with backend:
            def settings(key, default):
                if key in ('skip_cards', 'review_holds'):
                    raise error('config backend down')
                return default

            with patch.object(self.ctx, 'get_config', side_effect=settings):
                self.assertBlocked(self.call(COMPLETE), 'could not evaluate the exception')
                self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'could not evaluate the exception')
            # Budget status is optional: its outage is no hold and the review proceeds.
            with patch.object(self.ctx, 'dispatch_tool', side_effect=error('down')):
                self.assertIsNone(self.call(REVIEW, reviewer=PEER))
            self.ctx.settings['review_holds'] = {f'work/{PEER}': '2090-02-01T00:00:00Z'}
            with patch.object(self.ctx, 'dispatch_tool', side_effect=['{}', error('down')]):
                self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'did not confirm parking')
            del self.ctx.settings['review_holds']
            self.claim_local_workspace()
            with patch.object(self.ctx, 'dispatch_tool', side_effect=error('down')):
                self.assertBlocked(self.call(COMPLETE), 'record the non-code exception')
            with patch.object(self.ctx, 'get_config', side_effect=error('down')):
                self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
            with (patch.object(self.host_connection, 'connect_closing', side_effect=error('down')),
                  self.assertLogs(cross_review.__name__, 'ERROR')):
                self.claim()
            del self.env['HERMES_KANBAN_TASK']
            with (patch.dict('sys.modules', {'hermes_cli.profiles': SimpleNamespace(
                    current_profile_name=Mock(side_effect=error('down')))}),
                  self.assertLogs(cross_review.__name__, 'ERROR')):
                self.assertBlocked(self.call(COMPLETE, task_id=TASK), 'verify the active Hermes profile')

    def test_host_shutdown_is_not_contained(self):
        _, backend = self.config_outage()
        with backend, patch.object(self.ctx, 'dispatch_tool', side_effect=SystemExit(0)), \
                self.assertRaises(SystemExit):
            self.call(REVIEW, reviewer=PEER)

    def test_authorized_handoff_clears_pins_before_commenting(self):
        dispatch = self.ctx.dispatch_tool

        def record(name, args):
            if name == 'kanban_comment':
                with closing(sqlite3.connect(self.db)) as conn:
                    self.assertEqual(vars(self.read_card(conn, TASK)),
                                     {'model_override': None, 'provider_override': None})
            return dispatch(name, args)

        for model, provider, label in (
            ('builder-model', 'fixture-provider', 'builder-model'),
            ('builder-model', None, 'builder-model'),
            (None, 'fixture-provider', 'fixture-provider'),
        ):
            with self.subTest(model=model, provider=provider):
                self.pin(model, provider)
                with patch.object(self.ctx, 'dispatch_tool', side_effect=record) as audit:
                    self.assertIsNone(self.call(REVIEW, reviewer=PEER))
                self.assertEqual([call.args[0] for call in audit.call_args_list], ['budget_status', 'kanban_comment'])
                comment = self.ctx.comments[-1]
                self.assertEqual((comment['board'], comment['task_id']), ('work', TASK))
                self.assertIn(label, comment['body'])
                with self.assertRaises(sqlite3.ProgrammingError):
                    self.get_task.call_args.args[0].execute('SELECT 1')

    def review_budget(self, state, reset='2090-01-01T12:00:00+00:00'):
        return patch.object(self.ctx, 'dispatch_tool', side_effect=[json.dumps({'runtimes': {
            'codex': {'state': 'exhausted', 'profiles': {BUILDER: 'exhausted'}},
            'claude': {'state': state, 'profiles': {PEER: state}, 'stale': False,
                       'windows': [window(state, reset)],
                       'profile_details': {PEER: {'model': None, 'resets_at': reset}}},
        }}), '{"ok": true, "status": "scheduled", "task_id": "t_fixture"}'])

    def test_limited_reviewer_is_scheduled_at_its_reset_without_clearing_pins(self):
        self.pin('builder-model', 'fixture-provider')
        for state in ('critical', 'exhausted'):
            with self.subTest(state=state), self.review_budget(state) as dispatch:
                self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'scheduled until')
                status, schedule = dispatch.call_args_list
                self.assertEqual(status.args, ('budget_status', {}))
                self.assertEqual(schedule.args[0], 'kanban_schedule')
                self.assertEqual({k: schedule.args[1][k] for k in ('board', 'task_id', 'until')},
                                 {'board': 'work', 'task_id': TASK, 'until': '2090-01-01T12:00:00+00:00'})
        self.clear_override.assert_not_called()

    def test_operator_hold_parks_only_the_scoped_review_route(self):
        reset = '2090-02-01T13:30:00+01:00'
        self.ctx.settings['review_holds'] = {f'other/{PEER}': reset}
        with self.review_budget('ok') as dispatch:
            self.assertIsNone(self.call(REVIEW, reviewer=PEER))
            dispatch.assert_called_once_with('budget_status', {})
        self.ctx.settings['review_holds'][f'work/{PEER}'] = reset
        with self.review_budget('ok') as dispatch:
            self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'scheduled until')
        self.assertEqual(dispatch.call_args.args[1]['until'], '2090-02-01T12:30:00+00:00')

    def test_bad_review_hold_never_authorizes_handoff(self):
        for value in (False, {f'work/{PEER}': '2090-01-01T12:00:00'}):
            with self.subTest(value=value):
                self.ctx.settings['review_holds'] = value
                self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'check plugin settings')

    def test_expired_rule_and_unavailable_budget_keep_normal_review_path(self):
        self.ctx.settings['review_holds'] = {f'work/{PEER}': '2000-01-01T00:00:00Z'}
        with patch.object(self.ctx, 'dispatch_tool', side_effect=LookupError('budget tool unavailable')) as dispatch:
            self.assertIsNone(self.call(REVIEW, reviewer=PEER))
            dispatch.assert_called_once_with('budget_status', {})

    def park(self, status):
        """Request review with this budget_status result; assert the park and return its deadline."""
        if not isinstance(status, str):
            status = json.dumps({'runtimes': status})
        with patch.object(self.ctx, 'dispatch_tool', side_effect=[
                status, json.dumps({'ok': True, 'status': 'scheduled', 'task_id': TASK})]) as dispatch:
            self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'scheduled until')
        return dispatch.call_args.args[1]['until']

    def assertFallbackPark(self, status):
        start = datetime.now(UTC).replace(microsecond=0)
        until = datetime.fromisoformat(self.park(status))
        self.assertLessEqual(start + timedelta(hours=1), until)
        self.assertLessEqual(until, datetime.now(UTC) + timedelta(hours=1))

    def test_known_limit_without_future_reset_parks_for_the_fallback_interval(self):
        # Unknown, past, naive, malformed or out-of-range resets, and an older Budget Guard without profile_details.
        details = [{PEER: {'resets_at': reset}} for reset in (
            None, '2000-01-01T00:00:00Z', '2090-01-01T00:00:00', 7, '9999-12-31T23:59:59.999999-01:00')]
        for detail in (*details, None, {}, {PEER: None}):
            reading = {'state': 'critical', 'profiles': {PEER: 'critical'},
                       'windows': [window('critical', '2090-01-03T00:00:00Z')]}
            if detail is not None:
                reading['profile_details'] = detail
            with self.subTest(detail=detail):
                self.assertFallbackPark({'claude': reading})
        self.connect.assert_not_called()

    def test_malformed_budget_data_never_lifts_or_shortens_a_confirmed_hold(self):
        soon = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        # Malformed readings of other runtimes are skipped rather than ending the search.
        malformed = {'broken': ['profiles'], 'partial': {'profiles': None}}
        for detail in (['not a mapping'], 'critical', 7, {PEER: 'soon'}, {PEER: ['2090-01-03T00:00:00Z']},
                       {PEER: {'resets_at': {'at': '2090-01-03T00:00:00Z'}}}):
            for rule in ({}, {f'work/{PEER}': soon}):
                self.ctx.settings['review_holds'] = rule
                reading = {'state': 'critical', 'profiles': {PEER: 'critical'}, 'profile_details': detail}
                with self.subTest(detail=detail, rule=rule):
                    self.assertFallbackPark(malformed | {'claude': reading})

    def test_budget_status_profile_reset_sets_the_park_without_reading_hermes_config(self):
        # Budget Guard resolves the reviewer's model and reset; cross-review never reads Hermes config.
        with patch.dict('sys.modules', {'hermes_cli.config': None}):
            self.assertEqual(self.park(budget_status('2090-01-03T00:00:00+00:00')), '2090-01-03T00:00:00+00:00')
            self.assertFallbackPark(budget_status(None))

    def test_reviewer_profile_state_decides_over_runtime_state(self):
        model_limited = {'state': 'ok', 'profiles': {PEER: 'exhausted'}, 'windows': [
            window('ok', '2090-01-01T00:00:00Z'), window('exhausted', '2090-01-03T00:00:00Z')],
            'profile_details': {PEER: {'model': 'sonnet', 'resets_at': '2090-01-03T00:00:00Z'}}}
        self.assertEqual(self.park({'claude': model_limited}), '2090-01-03T00:00:00+00:00')
        on_credits = model_limited | {'state': 'exhausted', 'profiles': {PEER: 'on_credits'}}
        with patch.object(self.ctx, 'dispatch_tool', return_value=json.dumps({'runtimes': {'claude': on_credits}})):
            self.assertIsNone(self.call(REVIEW, reviewer=PEER))

    def test_later_of_operator_hold_and_budget_reset_applies(self):
        for rule, budget, until in (('2090-01-01T12:00:00Z', '2090-01-02T00:00:00Z', '2090-01-02T00:00:00+00:00'),
                                    ('2090-01-03T12:00:00Z', '2090-01-02T00:00:00Z', '2090-01-03T12:00:00+00:00'),
                                    ('2090-01-03T12:00:00Z', None, '2090-01-03T12:00:00+00:00'),
                                    # Out of range in UTC: an unknown reset, so the later hold applies.
                                    ('2090-01-03T12:00:00Z', '9999-12-31T23:59:59.999999-01:00',
                                     '2090-01-03T12:00:00+00:00')):
            reading = {'state': 'exhausted', 'profiles': {PEER: 'exhausted'},
                       'profile_details': {PEER: {'model': None, 'resets_at': budget}}}
            self.ctx.settings['review_holds'] = {f'work/{PEER}': rule}
            with self.subTest(rule=rule, budget=budget):
                self.assertEqual(self.park({'claude': reading}), until)

    def test_schedule_failure_or_wrong_readback_never_mutates_pins_or_allows_handoff(self):
        for schedule in ('{"ok": false}', '{"ok": true, "status": "running"}',
                         '{"ok": true, "status": "scheduled", "task_id": "other"}', OSError('dispatch failed')):
            with (self.subTest(schedule=schedule), patch.object(
                    self.ctx, 'dispatch_tool', side_effect=['{}', schedule]) as dispatch):
                self.ctx.settings['review_holds'] = {f'work/{PEER}': '2090-02-01T00:00:00Z'}
                self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'did not confirm parking')
                self.assertEqual([call.args[0] for call in dispatch.call_args_list],
                                 ['budget_status', 'kanban_schedule'])
        self.connect.assert_not_called()

    def test_unpinned_handoff_does_not_write_an_override_or_comment(self):
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))
        self.clear_override.assert_not_called()
        self.assertEqual(self.ctx.comments, [])

    def test_denied_handoffs_never_open_the_board_for_override_changes(self):
        self.pin('builder-model', 'fixture-provider')
        self.assertBlocked(self.call(REVIEW, reviewer=BUILDER), f'reviewer={PEER}')
        self.assertBlocked(self.call(REVIEW, reviewer=PEER, board='other'), 'worker card and board')
        self.claim_review()
        self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'kanban_request_changes')
        self.connect.assert_not_called()
        self.assertEqual(self.ctx.comments, [])

    def test_override_read_and_clear_errors_veto_handoff_without_a_comment(self):
        self.pin('builder-model', 'fixture-provider')
        for host, name, replacement in (
            (self.host_connection, 'connect', Mock(side_effect=OSError('unavailable'))),
            (self.host, 'get_task', Mock(return_value=None)),
            (self.host, 'get_task', Mock(side_effect=OSError('read failed'))),
            (self.host, 'set_model_override', Mock(return_value=False)),
            (self.host, 'set_model_override', Mock(side_effect=OSError('write failed'))),
        ):
            with (self.subTest(operation=name), patch.object(host, name, replacement),
                  self.assertLogs(cross_review.__name__, 'ERROR')):
                self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'ask the operator to check the Kanban board')
        self.assertEqual(self.ctx.comments, [])

    def test_override_comment_failure_warns_without_restoring_the_pin(self):
        for response in ('{"ok": false}', 'invalid JSON'):
            with self.subTest(response=response):
                self.pin('builder-model', None)
                self.ctx.reply = response
                with self.assertLogs(cross_review.__name__, 'WARNING') as logs:
                    self.assertIsNone(self.call(REVIEW, reviewer=PEER))
                self.assertIn('could not record', logs.output[0])
                with closing(sqlite3.connect(self.db)) as conn:
                    self.assertIsNone(self.read_card(conn, TASK).model_override)

    def test_missing_and_wrong_reviewer_are_vetoed_without_rewrite(self):
        for args in ({}, {'reviewer': BUILDER}):
            with self.subTest(args=args):
                original = args.copy()
                result = self.ctx.callback(tool_name=REVIEW, args=args)
                self.assertBlocked(result, f"reviewer={PEER}")
                self.assertEqual(args, original)
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))

    def claim_review(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE task_events SET payload = ?", ('{"source_status":"review"}',))
            # Recent heartbeats obscure the claim in the public history view.
            conn.executemany("INSERT INTO task_events VALUES (NULL, ?, 12, 'heartbeat', NULL)", [(TASK,)] * 60)

    def test_current_reviewer_can_issue_native_verdicts(self):
        self.claim_review()
        self.ctx.settings['reviewers'] = False
        for tool in (COMPLETE, 'kanban_request_changes'):
            self.assertIsNone(self.call(tool))

    def test_current_reviewer_cannot_request_another_review(self):
        self.claim_review()
        self.ctx.settings['skip_cards'] = [f'work/{TASK}']
        for args in ({}, {'reviewer': PEER}, {'reviewer': 'operations'}):
            with self.subTest(args=args):
                self.assertBlocked(self.call(REVIEW, **args), 'kanban_request_changes')
        self.assertEqual(self.ctx.comments, [])

    def test_reviewer_only_peer_cannot_handoff_but_can_issue_verdicts(self):
        peer = 'peer-two'
        self.ctx.settings['reviewers'] = {BUILDER: peer}
        self.assertIsNone(self.call(REVIEW, reviewer=peer))
        self.env['HERMES_PROFILE'] = peer
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('UPDATE tasks SET assignee = ?', (peer,))
        # Being a review target alone does not govern that profile's builds.
        self.assertIsNone(self.call(COMPLETE))
        self.assertIsNone(self.call(REVIEW, reviewer='operations'))

        self.claim_review()
        # A separate reviewer worker loads the same policy at startup.
        cross_review.register(self.ctx)
        for tool in (COMPLETE, 'kanban_request_changes'):
            self.assertIsNone(self.call(tool))
        self.assertBlocked(self.call(REVIEW, reviewer=BUILDER), 'kanban_request_changes')
        self.ctx.settings.clear()
        self.assertBlocked(self.call(REVIEW, reviewer=BUILDER), 'kanban_request_changes')
        self.assertIsNone(self.call(COMPLETE))

        self.env['HERMES_PROFILE'] = 'operations'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET assignee = 'operations'")
        self.assertIsNone(self.call(REVIEW, reviewer=BUILDER))

    def test_closed_older_review_is_not_an_approval_for_a_new_build(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO task_events VALUES (NULL, ?, 11, 'claimed', ?)",
                         (TASK, '{"source_status":"review"}'))
            conn.execute("INSERT INTO task_events VALUES (NULL, ?, 11, 'completed', NULL)", (TASK,))
        self.assertBlocked(self.call(COMPLETE), f"reviewer={PEER}")

    def test_wrong_scope_fails_closed(self):
        for args in ({'task_id': 'other'}, {'board': 'other'}):
            self.assertBlocked(self.call(REVIEW, reviewer=PEER, **args), 'worker card and board')
        self.assertIsNone(self.call(REVIEW, reviewer=PEER, task_id=TASK, board='work'))

    def test_unknown_worker_and_non_worker_tools_are_untouched(self):
        self.env['HERMES_PROFILE'] = 'operations'
        self.assertIsNone(self.call(COMPLETE))
        self.env['HERMES_PROFILE'] = BUILDER
        self.assertIsNone(self.call('kanban_show'))
        del self.env['HERMES_KANBAN_TASK']
        self.assertIsNone(self.call(COMPLETE))

    def test_explicit_lifecycle_calls_outside_worker_are_vetoed_for_governed_roles(self):
        del self.env['HERMES_KANBAN_TASK']
        host = SimpleNamespace(current_profile_name=lambda: self.env['HERMES_PROFILE'])
        self.enterContext(patch.dict('sys.modules', {'hermes_cli.profiles': host}))
        self.ctx.settings['reviewers'] = {'extra-code': 'review-only'}
        self.ctx.settings['second_opinion_builders'] = ['wake-only']
        for profile in (BUILDER, PEER, 'extra-code', 'review-only', 'wake-only', f' {BUILDER.upper()} '):
            with self.subTest(profile=profile):
                self.env['HERMES_PROFILE'] = profile
                for tool in (COMPLETE, REVIEW):
                    self.assertBlocked(self.call(tool, task_id=TASK), 'outside a Kanban worker')
                self.assertIsNone(self.call(COMPLETE, task_id=None))
        self.env['HERMES_PROFILE'] = 'default'
        for tool in (COMPLETE, REVIEW):
            self.assertIsNone(self.call(tool, task_id=TASK))
        del self.ctx.settings['second_opinion_builders']
        self.env['HERMES_PROFILE'] = 'basalt-qwen4'
        self.assertBlocked(self.call(COMPLETE, task_id=TASK), 'outside a Kanban worker')

    def test_outside_worker_profile_import_and_lookup_fail_closed(self):
        del self.env['HERMES_KANBAN_TASK']
        for host in (None, SimpleNamespace(current_profile_name=lambda: self.env['missing']),
                     SimpleNamespace(current_profile_name=lambda: None)):
            with (self.subTest(host=host), patch.dict('sys.modules', {'hermes_cli.profiles': host}),
                  self.assertLogs(cross_review.__name__, 'ERROR')):
                self.assertBlocked(self.call(COMPLETE, task_id=TASK), 'verify the active Hermes profile')

    def test_second_opinion_worker_cannot_target_another_card_or_board(self):
        self.env.update(HERMES_PROFILE='default', HERMES_TENANT=cross_review.second_opinion.MARKER)
        for tool in (COMPLETE, REVIEW):
            for args in ({'task_id': 'original'}, {'task_id': TASK, 'board': 'other'}):
                self.assertBlocked(self.call(tool, **args), 'current second-opinion card and board')
            self.assertIsNone(self.call(tool))
            self.assertIsNone(self.call(tool, task_id=TASK, board='work'))
        self.assertIsNone(self.call('kanban_comment', task_id='original'))

    def test_config_can_override_and_add_reviewers(self):
        self.ctx.settings['reviewers'] = {BUILDER: 'peer-two', 'operations': 'peer-three'}
        self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'reviewer=peer-two')
        self.assertIsNone(self.call(REVIEW, reviewer='peer-two'))
        self.env['HERMES_PROFILE'] = 'operations'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET assignee = 'operations'")
        self.assertBlocked(self.call(COMPLETE), 'reviewer=peer-three')

    def test_configured_worker_remains_governed_after_settings_failure(self):
        self.env['HERMES_PROFILE'] = 'operations'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET assignee = 'operations'")
        self.ctx.settings['reviewers'] = {'operations': PEER}
        cross_review.register(self.ctx)
        with patch.object(self.ctx, 'get_config', side_effect=OSError('settings unavailable')):
            self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
            self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'check plugin settings')
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))
        # Hermes can also return the default when settings disappear.
        self.ctx.settings.clear()
        self.assertBlocked(self.call(COMPLETE), 'check plugin settings')

    def assertUnusableSettingsGovernEveryProfile(self, *unusable):
        """While these patches make the reviewers setting unusable, a custom builder is governed from the first read."""
        def settings():
            stack = ExitStack()
            for patcher in unusable:
                stack.enter_context(patcher)
            return stack

        self.env['HERMES_PROFILE'] = 'operations'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET assignee = 'operations'")
        self.enterContext(patch.dict('sys.modules', {'hermes_cli.profiles': SimpleNamespace(
            current_profile_name=lambda: 'operations')}))
        with settings():
            # The worker started with unusable settings, so it never read its own reviewer mapping.
            cross_review.register(self.ctx)
            self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
            self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'check plugin settings')
        # Readable settings that do not map the profile leave it ungoverned.
        self.assertIsNone(self.call(COMPLETE))
        with settings():
            self.claim_review()
            # Reviewers still issue their verdicts.
            self.assertIsNone(self.call(COMPLETE))
        del self.env['HERMES_KANBAN_TASK']
        self.assertIsNone(self.call(COMPLETE, task_id=TASK))
        with settings():
            self.assertBlocked(self.call(COMPLETE, task_id=TASK), 'outside a Kanban worker')

    def test_unreadable_settings_govern_a_custom_builder_from_the_first_read(self):
        error, backend = self.config_outage()
        self.assertUnusableSettingsGovernEveryProfile(
            backend, patch.object(self.ctx, 'get_config', side_effect=error('config backend down')))

    def test_malformed_reviewers_setting_fails_closed_like_an_unreadable_one(self):
        self.assertUnusableSettingsGovernEveryProfile(patch.dict(self.ctx.settings, {'reviewers': ['operations']}))

    def test_lost_builtin_override_does_not_fall_back_to_default(self):
        for configured_at_start in (True, False):
            with self.subTest(configured_at_start=configured_at_start):
                self.ctx.settings.clear()
                if configured_at_start:
                    self.ctx.settings['reviewers'] = {BUILDER: 'configured-peer'}
                cross_review.register(self.ctx)
                if not configured_at_start:
                    self.assertIsNone(self.call(REVIEW, reviewer=PEER))
                    self.ctx.settings['reviewers'] = {BUILDER: 'configured-peer'}
                    self.assertIsNone(self.call(REVIEW, reviewer='configured-peer'))
                for settings in ({}, {'reviewers': {'operations': PEER}}):
                    self.ctx.settings = settings
                    for reviewer in (PEER, 'configured-peer'):
                        self.assertBlocked(self.call(REVIEW, reviewer=reviewer), 'check plugin settings')
                    self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
                self.ctx.settings['reviewers'][BUILDER] = 'configured-peer'
                self.assertIsNone(self.call(REVIEW, reviewer='configured-peer'))
        self.ctx.settings.clear()
        cross_review.register(self.ctx)
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))

    def test_bad_entry_fails_closed_for_its_builder_and_bad_mapping_for_every_profile(self):
        for setting in (False, {BUILDER: BUILDER}, {BUILDER: ''}, {BUILDER: 1}):
            with self.subTest(setting=setting):
                self.ctx.settings['reviewers'] = setting
                self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
        self.env['HERMES_PROFILE'] = 'operations'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET assignee = 'operations'")
        self.assertIsNone(self.call(COMPLETE))
        # A malformed setting cannot show that this profile is not a builder.
        self.ctx.settings['reviewers'] = False
        self.assertBlocked(self.call(COMPLETE), 'check plugin settings')

    def test_noncanonical_added_builder_key_still_governs_that_profile(self):
        self.env['HERMES_PROFILE'] = 'extra-code'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET assignee = 'extra-code'")
        self.ctx.settings['reviewers'] = {'Extra-Code': PEER, 42: PEER}
        self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
        self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'check plugin settings')
        self.ctx.settings.clear()
        self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
        self.env['HERMES_PROFILE'] = 'unmapped'
        self.assertIsNone(self.call(COMPLETE))

    def test_noncanonical_builtin_key_blocks_default_and_colliding_override(self):
        for canonical_entry in ({}, {BUILDER: PEER}):
            for alias in (BUILDER.upper(), f' {BUILDER} '):
                with self.subTest(alias=alias, canonical_entry=canonical_entry):
                    for mapping in ({**canonical_entry, alias: 'configured-peer'},
                                    {alias: 'configured-peer', **canonical_entry}):
                        self.ctx.settings['reviewers'] = mapping
                        self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'check plugin settings')
        self.ctx.settings['reviewers'] = {BUILDER: 'configured-peer'}
        self.assertIsNone(self.call(REVIEW, reviewer='configured-peer'))

    def test_case_variant_of_builder_is_not_an_independent_reviewer(self):
        reviewer = BUILDER.upper()
        self.ctx.settings['reviewers'] = {BUILDER: reviewer}
        self.assertBlocked(self.call(REVIEW, reviewer=reviewer), 'check plugin settings')

    def test_padded_builder_name_is_not_an_independent_reviewer(self):
        reviewer = f' {BUILDER} '
        self.ctx.settings['reviewers'] = {BUILDER: reviewer}
        self.assertBlocked(self.call(REVIEW, reviewer=reviewer), 'check plugin settings')

    def test_unreadable_or_stale_claim_fails_closed(self):
        with patch.dict(self.env, {'HERMES_KANBAN_RUN_ID': '11'}):
            self.assertBlocked(self.call(REVIEW, reviewer=PEER), 'verify the active Kanban claim')
        with patch.dict(self.env, {'HERMES_KANBAN_DB': str(self.db) + '.missing'}):
            self.assertBlocked(self.call(COMPLETE), 'verify the active Kanban claim')
        self.assertFalse(Path(str(self.db) + '.missing').exists())

    def test_only_operator_allowlisted_board_and_card_can_skip(self):
        self.ctx.settings['skip_cards'] = [f'other/{TASK}']
        self.assertBlocked(self.call(COMPLETE, metadata={'cross_review': 'skip'}), f'reviewer={PEER}')
        self.assertEqual(self.ctx.comments, [])
        self.ctx.settings['skip_cards'] = [f'work/{TASK}']
        self.assertIsNone(self.call(COMPLETE))
        event, = self.ctx.comments
        self.assertEqual((event['board'], event['task_id']), ('work', TASK))
        self.assertIn('kanban_complete', event['body'])
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))
        self.assertEqual(len(self.ctx.comments), 1)

    def test_allowlisted_card_still_requires_mapped_reviewer_for_handoff(self):
        self.ctx.settings['skip_cards'] = [f'work/{TASK}']
        for args in ({}, {'reviewer': 'operations'}):
            with self.subTest(args=args):
                self.assertBlocked(self.call(REVIEW, **args), f'reviewer={PEER}')
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))
        self.assertEqual(self.ctx.comments, [])

    def test_failed_exception_audit_prevents_completion(self):
        self.ctx.settings['skip_cards'] = [f'work/{TASK}']
        self.ctx.reply = '{"ok": false}'
        self.assertBlocked(self.call(COMPLETE), 'record the non-code exception')
        self.ctx.reply = 'not JSON'
        self.assertBlocked(self.call(COMPLETE), 'record the non-code exception')

    def test_malformed_exception_setting_prevents_completion(self):
        self.ctx.settings['skip_cards'] = f'work/{TASK}'
        self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
        self.assertEqual(self.ctx.comments, [])

    def test_config_lookup_exception_does_not_allow_completion(self):
        def read_setting(key, default):
            if key == 'skip_cards':
                raise OSError('settings unavailable')
            return default

        with patch.object(self.ctx, 'get_config', side_effect=read_setting):
            self.assertBlocked(self.call(COMPLETE), 'could not evaluate the exception')
