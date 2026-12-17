import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cross_review

BUILDER = "codex-engineering-qa"
PEER = "claude-engineering"
TASK = "t_fixture"
REVIEW = "kanban_request_review"
COMPLETE = "kanban_complete"


class Context:
    def __init__(self):
        self.settings = {}
        self.comments = []
        self.reply = '{"ok": true}'

    def get_config(self, key, default):
        return self.settings.get(key, default)

    def register_hook(self, name, callback):
        if name == "pre_tool_call":
            self.callback = callback

    def register_tool(self, **kwargs):
        pass

    def dispatch_tool(self, name, args):
        assert name == "kanban_comment"
        self.comments.append(args)
        return self.reply


class WorkerTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "board #1.sqlite"
        self.env = self.enterContext(patch.dict(os.environ, {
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
        self.connect = Mock(side_effect=sqlite3.connect)
        self.get_task = Mock(side_effect=self.read_card)
        self.clear_override = Mock(side_effect=self.set_model_override)
        self.host = SimpleNamespace(get_task=self.get_task, set_model_override=self.clear_override)
        self.host_connection = SimpleNamespace(connect=self.connect)
        self.enterContext(patch.dict('sys.modules', {
            'hermes_cli.kanban_db_connect': self.host_connection,
            'hermes_cli.kanban_db': self.host,
        }))
        self.ctx = Context()
        cross_review.register(self.ctx)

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

    def test_authorized_handoff_clears_pins_before_commenting(self):
        dispatch = self.ctx.dispatch_tool

        def record(name, args):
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
                audit.assert_called_once()
                comment = self.ctx.comments[-1]
                self.assertEqual((comment['board'], comment['task_id']), ('work', TASK))
                self.assertIn(label, comment['body'])
                with self.assertRaises(sqlite3.ProgrammingError):
                    self.get_task.call_args.args[0].execute('SELECT 1')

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
            self.env['HERMES_PROFILE'] = 'unmapped'
            self.assertIsNone(self.call(COMPLETE))
        self.env['HERMES_PROFILE'] = 'operations'
        self.assertIsNone(self.call(REVIEW, reviewer=PEER))
        # Hermes can also return the default when settings disappear.
        self.ctx.settings.clear()
        self.assertBlocked(self.call(COMPLETE), 'check plugin settings')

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

    def test_bad_mapping_fails_closed_for_builders_only(self):
        for setting in (False, {BUILDER: BUILDER}, {BUILDER: ''}, {BUILDER: 1}):
            with self.subTest(setting=setting):
                self.ctx.settings['reviewers'] = setting
                self.assertBlocked(self.call(COMPLETE), 'check plugin settings')
        self.env['HERMES_PROFILE'] = 'operations'
        self.ctx.settings['reviewers'] = False
        self.assertIsNone(self.call(COMPLETE))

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
