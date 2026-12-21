"""Offline integration probe; run with a v1.0.4 checkout on PYTHONPATH."""

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

CONFIG = '''
toolsets: [kanban, delegation, cross-review]
plugins:
  isolation: in_process
  enabled: [hermes-cross-review]
  entries:
    hermes-cross-review:
      settings:
        reviewers:
          probe-builder: probe-reviewer
'''


def main():
    # Do not inherit a dispatcher's board/claim, default profile, or credentials.
    for key in list(os.environ):
        if key not in {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'LANG'}:
            del os.environ[key]
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix='native-probe-', dir=repo.parent) as path:
        home = Path(path) / '.hermes'
        os.environ.update(HOME=path, USERPROFILE=path, HERMES_HOME=str(home), HERMES_KANBAN_BOARD='engineering')
        plugin = home / 'plugins' / 'hermes-cross-review'
        shutil.copytree(repo / 'cross_review', plugin / 'cross_review', ignore=shutil.ignore_patterns('__pycache__'))
        for name in ('__init__.py', 'plugin.yaml'):
            shutil.copyfile(repo / name, plugin / name)
        (home / 'config.yaml').write_text(CONFIG, encoding='utf-8')
        run_probe(home)


def run_probe(home):
    from agent.tool_executor import _pre_tool_block, _ToolCallRef
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as db
    from hermes_cli import plugins
    from hermes_cli.kanban_db_boards import create_board
    from tools import kanban_tools as tools
    from tools.registry import registry
    from tools.schemas import get_tool_definitions

    board = 'engineering'
    create_board(board)
    plugins.discover_plugins()
    release_tool = 'cross_review_kanban_unblock'
    release = registry.get_entry(release_tool)
    assert release is not None and release.check_fn is not None, 'release tool not loaded by native discovery'

    def veto(name, args):
        agent = SimpleNamespace(session_id='native-probe')
        return _pre_tool_block(agent, _ToolCallRef(name, args, 'probe', 'call', []))[0]

    with db.connect_closing(board=board) as conn:
        builder = 'codex-engineering-qa'
        marker = 'cross-review-second-opinion'

        def worker_pins(claim, profile):
            assert claim is not None and claim.claim_lock is not None
            return {
                'HERMES_PROFILE': profile, 'HERMES_KANBAN_TASK': claim.id,
                'HERMES_KANBAN_RUN_ID': str(claim.current_run_id), 'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock,
                'HERMES_KANBAN_DB': str(kb.kanban_db_path(board)),
            }

        def status(task_id):
            card = kb.get_task(conn, task_id)
            assert card is not None
            return card.status

        assert tools._check_kanban_mode()
        # Exercise native supported nonworker transitions on disposable tasks,
        # separately from running the executor's plugin veto on untouched tasks.
        for name, handler, args, target_status in (
            ('kanban_complete', tools._handle_complete, {'summary': 'Fixture'}, 'done'),
            ('kanban_request_review', tools._handle_request_review, {'summary': 'Fixture'}, 'review'),
        ):
            os.environ['HERMES_PROFILE'] = 'codex-engineering-qa'
            baseline = kb.create_task(conn, title='Baseline', assignee='codex-engineering-qa')
            outcome = json.loads(handler(args | {'task_id': baseline}))
            assert outcome['ok'] and status(baseline) == target_status, outcome
            guarded = kb.create_task(conn, title='Guarded', assignee='codex-engineering-qa')
            for profile in ('codex-engineering-qa', 'probe-reviewer'):
                os.environ['HERMES_PROFILE'] = profile
                assert 'outside a Kanban worker' in veto(name, args | {'task_id': guarded})
                assert status(guarded) == 'ready'
            os.environ['HERMES_PROFILE'] = 'default'
            assert veto(name, args | {'task_id': guarded}) is None
            print(f'{name}: native explicit call -> {target_status}; executor vetoes builder and reviewer-only profile')

        # Real worker executor, board and transition handlers; no model/account
        # calls. Register only the cache-only budget tool's response as a fixture.
        local = home.parent / 'empty-workspace'
        local.mkdir()
        reviewed = kb.create_task(conn, title='Read-only analysis', assignee=builder,
                                  workspace_kind='dir', workspace_path=str(local), completion_contract='local-only')
        claim = kb.claim_task(conn, reviewed, claimer='no-change-probe')
        with patch.dict(os.environ, worker_pins(claim, builder)):
            assert veto('kanban_complete', {'summary': 'No changes'}) is None
            assert any('no-change' in comment.body for comment in kb.list_comments(conn, reviewed))
            outcome = json.loads(tools._handle_complete({'summary': 'No changes'}))
            assert outcome['ok'] and status(reviewed) == 'done', outcome

        # The native claim fires kanban_task_claimed, which records the Git baseline before any worker runs.
        checkout = home.parent / 'git-workspace'
        checkout.mkdir()

        def git(*args):
            subprocess.run(('git', '-c', 'user.name=Probe', '-c', 'user.email=probe@example.invalid',
                            '-c', 'core.autocrlf=false', *args),
                           cwd=checkout, check=True, capture_output=True)

        git('init', '-q')
        (checkout / 'tracked.txt').write_text('base\n', encoding='utf-8')
        git('add', '.')
        git('commit', '-qm', 'base')
        git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        git('checkout', '-q', '--detach')
        # A '~/' path reaches the claim hook unexpanded; the dispatcher expands it only afterwards.
        assert Path('~/git-workspace').expanduser() == checkout
        for change, path in ((False, str(checkout)), (False, '~/git-workspace'), (True, str(checkout))):
            checked = kb.create_task(conn, title='Read-only check', assignee=builder, workspace_kind='dir',
                                     workspace_path=path, completion_contract='local-only')
            claim = kb.claim_task(conn, checked, claimer='baseline-probe')
            assert claim.workspace_path == path
            if change:
                (checkout / 'tracked.txt').write_text('changed\n', encoding='utf-8')
                git('stash', '-q')
                git('stash', 'drop', '-q')
            with patch.dict(os.environ, worker_pins(claim, builder)):
                result = veto('kanban_complete', {'summary': 'No changes'})
                assert (result is None) is not change, result
        print('Native baseline: claim hook snapshot -> clean checkout completes (also via ~/); '
              'a dropped stash needs review')

        reset = '2090-01-01T12:00:00+00:00'
        deadline = int(datetime.fromisoformat(reset).timestamp())
        reviewer = 'probe-reviewer'
        registry.register('budget_status', 'budget-guard', {'name': 'budget_status', 'parameters': {}},
                          lambda _args, **_kw: json.dumps({'runtimes': {'claude': {
                              'state': 'critical', 'stale': False, 'profiles': {reviewer: 'critical'},
                              'windows': [{'label': 'Weekly', 'scope': 'account', 'used_percent': 95.0,
                                           'reset_at': reset, 'state': 'critical', 'forecast_raised': False,
                                           'model': '', 'projected_full': False}],
                              'profile_details': {reviewer: {'model': None, 'resets_at': reset}},
                          }}}))
        code = kb.create_task(conn, title='Code with held review', assignee='probe-builder',
                              completion_contract='CFcon-CH/probe')
        claim = kb.claim_task(conn, code, claimer='schedule-probe')
        with patch.dict(os.environ, worker_pins(claim, 'probe-builder')):
            assert 'Code cards' in veto('kanban_complete', {'summary': 'Unreviewed code'})
            assert 'scheduled until' in veto('kanban_request_review', {'reviewer': reviewer, 'summary': 'Code ready'})
        parked = kb.get_task(conn, code)
        assert parked.status == 'scheduled' and parked.scheduled_until == deadline
        assert parked.assignee == 'probe-builder'
        assert kb.latest_run(conn, code).outcome == 'scheduled'
        assert not conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'blocked'", (code,)).fetchone()
        with kb.write_txn(conn):
            assert kb.wake_due_scheduled(conn, deadline - 1) == 0
            assert status(code) == 'scheduled'
            assert kb.wake_due_scheduled(conn, deadline) == 1
        assert status(code) == 'ready'
        print('Native A2: audited no-change -> done; unreviewed code vetoed; held peer -> scheduled with exact reset -> ready')

        for claim_first in (False, True):
            operator_source = kb.create_task(conn, title='Operator block', assignee=builder)
            if claim_first:
                assert kb.claim_task(conn, operator_source, claimer='operator-fixture') is not None
            assert kb.block_task(conn, operator_source, reason='Operator, not worker')
            event = conn.execute("SELECT run_id FROM task_events WHERE task_id = ? AND kind = 'blocked'",
                                 (operator_source,)).fetchone()
            assert event[0] is not None  # A non-null ID alone does not prove worker origin.
        assert not kb.list_tasks(conn, tenant=marker)
        print('Operator blocks: no opinions for either ready or claimed cards, even with a run ID')

        source = kb.create_task(conn, title='Source', assignee=builder)
        claimed = kb.claim_task(conn, source, claimer='probe:1')
        # No task_events write occurs between this create and the worker block except the create event itself.
        next_block = conn.execute('SELECT MAX(id) + 2 FROM task_events').fetchone()[0]
        key = f'{marker}:{source}:{next_block}'
        with patch.dict(os.environ, worker_pins(claimed, builder)):
            created = json.loads(tools._handle_create({'title': 'Marked fixture', 'assignee': 'default',
                                                      'tenant': marker, 'idempotency_key': key}))
            assert created['ok'], created
            result = json.loads(tools._handle_block({'reason': 'Review needed', 'kind': 'needs_input'}))
            assert result['ok'], result
        cards = kb.list_tasks(conn, assignee='default', status='ready', tenant=marker)
        assert len(cards) == 2 and {card.created_by for card in cards} == {builder, marker}, cards
        assert {card.idempotency_key for card in cards} == {key}, cards
        opinion = next(card for card in cards if card.created_by == marker)
        print('Native create: tenant and key can match an opinion; separate created_by prevents impersonation')
        assert opinion.title == f'Zweitmeinung zu {source}' and opinion.session_id is None
        assert conn.execute('SELECT COUNT(*) FROM kanban_notify_subs WHERE task_id = ?', (opinion.id,)).fetchone()[0] == 0
        claimed = kb.claim_task(conn, opinion.id, claimer='probe:2', expect_assignee='default')
        os.environ.update(worker_pins(claimed, 'default'), HERMES_TENANT=marker)
        for name in ('kanban_complete', 'kanban_request_review'):
            assert 'current second-opinion card and board' in veto(name, {'task_id': source})
        assert veto('kanban_complete', {'task_id': opinion.id, 'board': board}) is None
        assert not tools._check_kanban_orchestrator_mode()
        assert release.check_fn()
        toolsets = ['kanban', 'cross-review']
        catalog = get_tool_definitions(toolsets, quiet_mode=True, skip_tool_search_assembly=True)
        names = {item['function']['name'] for item in catalog}
        assert release_tool in names and 'kanban_unblock' not in names, names
        offered = {item['function']['name'] for item in get_tool_definitions(toolsets, quiet_mode=True)}
        assert release_tool in offered or {'tool_search', 'tool_call'} <= offered, offered
        result = json.loads(tools._handle_comment({'task_id': source, 'body': 'Recommendation: retry with evidence.'}))
        assert result['ok'], result
        raw = registry.dispatch(release_tool, {})
        result = json.loads(raw) if isinstance(raw, str) else raw
        assert result['ok'] and status(source) == 'ready', result
        # Re-block before the second opinion completes: no race-created new card.
        claimed = kb.claim_task(conn, source, claimer='probe:3')
        with patch.dict(os.environ, worker_pins(claimed, builder)):
            os.environ.pop('HERMES_TENANT')
            result = json.loads(tools._handle_block({'reason': 'Still blocked', 'kind': 'needs_input'}))
            assert result['ok'], result
        assert len(kb.list_tasks(conn, tenant=marker)) == 2
        assert conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'block_loop_detected'",
                            (source,)).fetchone()
        assert any('cF' in comment.body for comment in kb.list_comments(conn, source))
        result = json.loads(tools._handle_complete({'summary': 'Recommendation recorded; original blockade released.'}))
        assert result['ok'] and status(opinion.id) == 'archived', result
        assert status(source) == 'blocked'
        kb.recompute_ready(conn)
        assert status(source) == 'blocked'
        print('Native lifecycle: blocked -> ready opinion (no subscription/session origin) -> claim, comment, scoped release; repeat escalates; completion archives')
        print(f'Disposable root: {home.name}; board: {board}; no model calls')


if __name__ == '__main__':
    main()
