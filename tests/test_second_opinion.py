import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cross_review import second_opinion as opinion

BUILDER = 'codex-engineering-qa'
SOURCE = 't_source'
BOARD = 'engineering'


class Board:
    """SQLite contract fixture; the native Hermes probe checks the host helpers."""

    def __init__(self, path):
        self.path = path
        self.archive_race = False
        self.release_race = False
        with self.connect() as conn:
            conn.executescript('''
                CREATE TABLE tasks (id TEXT PRIMARY KEY, title, assignee, status, tenant,
                                    idempotency_key, result, current_run_id INTEGER, claim_lock, body,
                                    claim_expires, worker_pid, worker_started_at, created_by);
                CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id, summary, outcome);
                CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id, run_id, kind,
                                          payload DEFAULT '{}', created_at DEFAULT 0);
                CREATE TABLE task_comments (task_id, author, body);
                INSERT INTO tasks VALUES ('t_source', 'Example', 'codex-engineering-qa',
                    'blocked', NULL, NULL, 'Old result', NULL, NULL, NULL, NULL, NULL, NULL, 'user');
                INSERT INTO task_runs VALUES (1, 't_source', 'Last handoff', 'review_requested');
                INSERT INTO task_runs VALUES (2, 't_source', 'Current block reason', 'blocked');
                INSERT INTO task_events (task_id, run_id, kind) VALUES ('t_source', 2, 'blocked');
            ''')

    @contextmanager
    def connect(self, *, board=BOARD):
        assert board == BOARD
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    @contextmanager
    def write_txn(self, conn):
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            yield

    connect_closing = connect

    def create_task(self, conn, *, title, body, assignee, created_by, workspace_kind,
                    tenant, board, idempotency_key=None):
        assert conn.in_transaction and board == BOARD and workspace_kind == 'scratch'
        assert created_by == opinion.MARKER
        if idempotency_key:
            prior = conn.execute("SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived'",
                                 (idempotency_key,)).fetchone()
            if prior:
                return prior[0]
        conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, idempotency_key, body, created_by) "
                     "VALUES ('t_opinion', ?, ?, 'ready', ?, ?, ?, ?)",
                     (title, assignee, tenant, idempotency_key, body, created_by))
        return 't_opinion'

    def add_comment(self, conn, task_id, author, body):
        assert conn.in_transaction
        conn.execute('INSERT INTO task_comments VALUES (?, ?, ?)', (task_id, author, body))

    def archive_task(self, conn, task_id):
        if self.archive_race:
            self.execute("UPDATE tasks SET status = 'ready' WHERE id = 't_opinion'")
        with self.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (task_id,))
        return True

    def unblock_task(self, conn, task_id):
        if self.release_race:
            self.repeat_block()
        with self.write_txn(conn):
            count = conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ? AND status = 'blocked'",
                                 (task_id,)).rowcount
            if count:
                conn.execute("INSERT INTO task_events (task_id, kind) VALUES (?, 'unblocked')", (task_id,))
            return bool(count)

    redact_review_value = staticmethod(lambda value: value)

    def execute(self, statement, params=()):
        with self.connect() as conn:
            return conn.execute(statement, params).fetchall()

    def repeat_block(self):
        self.execute("INSERT INTO task_events (task_id, run_id, kind) VALUES ('t_source', 3, 'blocked')")


class Context:
    def __init__(self):
        self.settings = {}
        self.hooks = {}

    def get_config(self, key, default):
        return self.settings.get(key, default)

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_tool(self, **tool):
        self.tool = tool


class SecondOpinionTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.board = Board(Path(root) / 'board.sqlite')
        self.ctx = Context()
        self.env = self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.dict('sys.modules', {
            'hermes_cli': SimpleNamespace(kanban_db=self.board, kanban_db_connect=self.board),
            'agent.delegation_context': SimpleNamespace(owned_kanban_task=lambda: self.env.get('HERMES_KANBAN_TASK')),
        }))
        opinion.register(self.ctx)

    def block(self, *, operator=False, **kw):
        fields = {'task_id': SOURCE, 'board': BOARD, 'assignee': BUILDER, 'run_id': 2,
                  'profile_name': 'different-launcher', 'reason': 'No source'} | kw
        pins = {} if operator else {
            'HERMES_KANBAN_TASK': fields['task_id'], 'HERMES_KANBAN_BOARD': fields['board'],
            'HERMES_KANBAN_RUN_ID': str(fields['run_id']), 'HERMES_PROFILE': fields['assignee'],
        }
        with patch.dict(self.env, pins):
            self.ctx.hooks['kanban_task_blocked'](**fields)

    def complete(self, task_id='t_opinion'):
        self.ctx.hooks['kanban_task_completed'](task_id=task_id, board=BOARD, assignee='default',
                                               run_id=4, profile_name='default', summary='Done')

    def claim_opinion(self):
        self.block()
        self.board.execute("UPDATE tasks SET status = 'running', current_run_id = 4, claim_lock = 'claim' "
                           "WHERE id = 't_opinion'")
        self.env.update(HERMES_PROFILE='default', HERMES_KANBAN_TASK='t_opinion',
                        HERMES_KANBAN_BOARD=BOARD, HERMES_KANBAN_RUN_ID='4', HERMES_KANBAN_CLAIM_LOCK='claim')

    def release(self):
        return json.loads(self.ctx.tool['handler']({}))

    def test_ready_no_origin_duplicate_callback_and_context(self):
        self.block()
        self.block()
        self.block(run_id=999)
        tasks = self.board.execute("SELECT * FROM tasks WHERE id != 't_source'")
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual((task['title'], task['assignee'], task['status'], task['tenant']),
                         (f'Zweitmeinung zu {SOURCE}', 'default', 'ready', opinion.MARKER))
        self.assertTrue(task['idempotency_key'].endswith(f':{SOURCE}:1'))
        for value in ('Do not decompose.', SOURCE, BUILDER, BOARD, 'Example', 'No source', 'Last handoff',
                      'delegate_task', 'fable', 'astra', 'kanban_comment', 'kanban_unblock', 'kanban_complete'):
            self.assertIn(value, task['body'])

    def test_foreign_creator_cannot_poison_dedup_even_with_exact_key(self):
        key = f'{opinion.MARKER}:{SOURCE}:1'
        self.board.execute("INSERT INTO tasks (id, tenant, idempotency_key, status, created_by) "
                           "VALUES ('lookalike', ?, ?, 'ready', ?)", (opinion.MARKER, key, BUILDER))
        self.block()
        self.assertEqual(self.board.execute("SELECT idempotency_key FROM tasks WHERE id = 't_opinion'")[0][0], key)

    def test_foreign_creator_cannot_release_or_be_archived(self):
        self.claim_opinion()
        self.board.execute("UPDATE tasks SET created_by = ? WHERE id = 't_opinion'", (BUILDER,))
        self.assertFalse(self.ctx.tool['check_fn']())
        self.assertFalse(self.release()['ok'])
        self.board.execute("UPDATE tasks SET status = 'done' WHERE id = 't_opinion'")
        self.complete()
        self.assertEqual(self.board.execute("SELECT status FROM tasks WHERE id = 't_opinion'")[0][0], 'done')

    def test_filters_nonbuilders_stale_rows_and_marked_cards(self):
        self.block(assignee='default')
        self.block(task_id='missing')
        self.board.execute("UPDATE tasks SET status = 'todo'")
        self.block()
        self.board.execute("UPDATE tasks SET status = 'blocked', tenant = ?, created_by = ?",
                           (opinion.MARKER, opinion.MARKER))
        self.block()
        self.board.execute("UPDATE tasks SET tenant = NULL, assignee = 'another'")
        self.block()
        self.assertEqual(len(self.board.execute('SELECT id FROM tasks')), 1)

    def test_builder_config_and_handoff_fallback(self):
        self.ctx.settings['second_opinion_builders'] = [None, 8, '   ', ' Other-Code ']
        self.block()
        self.board.execute("DELETE FROM task_runs")
        self.board.execute("UPDATE tasks SET assignee = 'other-code'")
        self.block(assignee='other-code', reason=None)
        self.assertIn('Old result', self.board.execute("SELECT body FROM tasks WHERE id = 't_opinion'")[0][0])

    def test_missing_handoff_is_explicit(self):
        self.board.execute('DELETE FROM task_runs')
        self.board.execute('UPDATE tasks SET result = NULL')
        self.block()
        self.assertIn('No previous handoff', self.board.execute("SELECT body FROM tasks WHERE id = 't_opinion'")[0][0])

    def test_handoff_with_null_outcome_is_available(self):
        self.board.execute("UPDATE task_runs SET outcome = NULL WHERE id = 1")
        self.block()
        self.assertIn('Last handoff', self.board.execute("SELECT body FROM tasks WHERE id = 't_opinion'")[0][0])

    def test_model_routes_title_and_repeat_notice_are_configurable(self):
        self.ctx.settings.update(second_opinion_primary_model='primary-route', second_opinion_secondary_model='extra-route',
                                 second_opinion_title='Opinion on {task_id}', second_opinion_repeat_notice='Escalate')
        self.block()
        self.board.repeat_block()
        self.block(run_id=3)
        self.ctx.settings['second_opinion_repeat_notice'] = 'Changed notice'
        self.block(run_id=3)
        row, = self.board.execute("SELECT title, body FROM tasks WHERE id = 't_opinion'")
        self.assertEqual(row['title'], f'Opinion on {SOURCE}')
        self.assertIn('option: primary-route', row['body'])
        self.assertIn('option: extra-route', row['body'])
        comment, = self.board.execute('SELECT body FROM task_comments')
        self.assertTrue(comment[0].startswith('Escalate ('))

    def test_release_parses_task_id_containing_a_colon(self):
        self.claim_opinion()
        source = f'{SOURCE}:suffix'
        self.board.execute('UPDATE tasks SET id = ? WHERE id = ?', (source, SOURCE))
        self.board.execute('UPDATE task_events SET task_id = ?', (source,))
        self.board.execute("UPDATE tasks SET idempotency_key = ? WHERE id = 't_opinion'",
                           (f'{opinion.MARKER}:{source}:1',))
        self.assertTrue(self.release()['ok'])

    def test_archive_and_escalate_once_per_later_blockade(self):
        self.block()
        self.complete(task_id=SOURCE)
        self.complete(task_id='missing')
        self.complete()
        self.assertEqual(self.board.execute("SELECT status FROM tasks WHERE id = 't_opinion'")[0][0], 'ready')
        self.board.execute("UPDATE tasks SET status = 'done' WHERE id = 't_opinion'")
        self.complete()
        self.complete()
        self.block()
        self.assertEqual(self.board.execute('SELECT * FROM task_comments'), [])
        self.board.repeat_block()
        self.block(run_id=2)
        self.block(run_id=3)
        self.block(run_id=3)
        rows = self.board.execute("SELECT status FROM tasks ORDER BY id")
        self.assertEqual([row[0] for row in rows], ['archived', 'blocked'])
        comments = self.board.execute('SELECT * FROM task_comments')
        self.assertEqual(len(comments), 1)
        self.assertIn('cF', comments[0]['body'])

    def test_native_repeat_triage_is_parked_for_cf_only_after_an_opinion(self):
        self.board.execute("UPDATE tasks SET status = 'triage'")
        self.board.execute("UPDATE task_events SET kind = 'block_loop_detected'")
        self.block()
        self.assertEqual(len(self.board.execute('SELECT id FROM tasks')), 1)
        self.board.execute("UPDATE tasks SET status = 'blocked'")
        self.board.execute("UPDATE task_events SET kind = 'blocked'")
        self.block()
        self.board.execute("UPDATE tasks SET status = 'triage', current_run_id = 3, claim_lock = 'old', "
                           "claim_expires = 1, worker_pid = 5, worker_started_at = 'old' WHERE id = 't_source'")
        self.board.execute("INSERT INTO task_events (task_id, run_id, kind) VALUES ('t_source', 3, 'block_loop_detected')")
        self.block(run_id=3)
        self.block(run_id=3)
        row, = self.board.execute("SELECT status, current_run_id, claim_lock, claim_expires, worker_pid, "
                                  "worker_started_at FROM tasks WHERE id = 't_source'")
        self.assertEqual(tuple(row), ('blocked', None, None, None, None, None))
        self.assertEqual(len(self.board.execute('SELECT * FROM task_comments')), 1)

    def test_hook_errors_log_without_propagation(self):
        with patch.object(opinion, '_host', side_effect=OSError('fixture failure')):
            with self.assertLogs(opinion.__name__, 'ERROR') as logs:
                self.block()
                self.complete()
        self.assertEqual(len(logs.records), 2)
        self.ctx.settings['second_opinion_builders'] = 'invalid'
        with self.assertLogs(opinion.__name__, 'ERROR'):
            self.block()
        self.assertEqual(len(self.board.execute('SELECT id FROM tasks')), 1)

    def test_release_only_for_active_marked_default_worker(self):
        self.assertFalse(self.ctx.tool['check_fn']())
        self.assertFalse(self.release()['ok'])
        self.claim_opinion()
        self.env['HERMES_KANBAN_TASK'] = SOURCE
        self.assertFalse(self.ctx.tool['check_fn']())
        self.assertFalse(self.release()['ok'])
        self.env['HERMES_KANBAN_TASK'] = 't_opinion'
        self.env['HERMES_KANBAN_CLAIM_LOCK'] = 'stale'
        self.assertFalse(self.ctx.tool['check_fn']())
        self.env['HERMES_KANBAN_CLAIM_LOCK'] = 'claim'
        self.assertTrue(self.ctx.tool['check_fn']())
        self.assertTrue(self.release()['ok'])
        self.assertEqual(self.board.execute("SELECT status FROM tasks WHERE id = 't_source'")[0][0], 'ready')
        self.assertFalse(self.release()['ok'])

    def test_release_does_not_undo_a_newer_block_at_write_time(self):
        self.claim_opinion()
        self.board.release_race = True
        with self.assertLogs(opinion.__name__, 'ERROR'):
            self.assertFalse(self.release()['ok'])
        self.assertEqual(self.board.execute("SELECT status FROM tasks WHERE id = 't_source'")[0][0], 'blocked')

    def test_archive_does_not_race_a_reopened_opinion(self):
        self.block()
        self.board.execute("UPDATE tasks SET status = 'done' WHERE id = 't_opinion'")
        self.board.archive_race = True
        with self.assertLogs(opinion.__name__, 'ERROR'):
            self.complete()
        self.assertEqual(self.board.execute("SELECT status FROM tasks WHERE id = 't_opinion'")[0][0], 'ready')

    def test_temporary_triggers_removed_even_when_native_transitions_abort(self):
        self.claim_opinion()
        self.board.release_race = self.board.archive_race = True
        with self.board.connect() as conn, patch.object(self.board, 'connect_closing', return_value=nullcontext(conn)):
            self.board.execute("UPDATE tasks SET status = 'done' WHERE id = 't_opinion'")
            with self.assertLogs(opinion.__name__, 'ERROR'):
                self.complete()
            self.assertEqual(conn.execute("SELECT name FROM sqlite_temp_master WHERE type = 'trigger'").fetchall(), [])
            self.board.execute("UPDATE tasks SET status = 'running' WHERE id = 't_opinion'")
            with self.assertLogs(opinion.__name__, 'ERROR'):
                self.assertFalse(self.release()['ok'])
            self.assertEqual(conn.execute("SELECT name FROM sqlite_temp_master WHERE type = 'trigger'").fetchall(), [])

    def test_release_fails_closed_on_unavailable_board_and_rejects_target_override(self):
        self.claim_opinion()
        handler = self.ctx.tool['handler']
        self.assertFalse(json.loads(handler({'task_id': SOURCE}))['ok'])
        with patch.object(opinion, '_host', side_effect=OSError('board unavailable')):
            with self.assertLogs(opinion.__name__, 'ERROR'):
                self.assertFalse(self.ctx.tool['check_fn']())
        self.board.execute("UPDATE tasks SET idempotency_key = 'foreign:t_source:1' WHERE id = 't_opinion'")
        with self.assertLogs(opinion.__name__, 'ERROR'):
            self.assertFalse(self.release()['ok'])

    def test_block_event_missing(self):
        self.board.execute('DELETE FROM task_events')
        self.block()
        self.assertEqual(len(self.board.execute('SELECT id FROM tasks')), 1)

    def test_operator_blocks_do_not_wake_even_with_a_synthesized_run(self):
        self.block(operator=True)
        self.board.execute('UPDATE task_events SET run_id = NULL')
        self.block(operator=True, run_id=None)
        self.assertEqual(len(self.board.execute('SELECT id FROM tasks')), 1)
