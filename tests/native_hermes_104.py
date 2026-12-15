"""Offline integration probe; run with a v1.0.4 checkout on PYTHONPATH."""

import json
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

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
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, plugins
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

        source = kb.create_task(conn, title='Source', assignee='codex-engineering-qa')
        claimed = kb.claim_task(conn, source, claimer='probe:1')
        assert claimed is not None
        assert kb.block_task(conn, source, reason='Review needed', expected_run_id=claimed.current_run_id)
        cards = kb.list_tasks(conn, assignee='default', status='ready', tenant='cross-review-second-opinion')
        assert len(cards) == 1
        opinion = cards[0]
        assert opinion.title == f'Zweitmeinung zu {source}' and opinion.session_id is None
        assert conn.execute('SELECT COUNT(*) FROM kanban_notify_subs WHERE task_id = ?', (opinion.id,)).fetchone()[0] == 0
        claimed = kb.claim_task(conn, opinion.id, claimer='probe:2', expect_assignee='default')
        assert claimed is not None and claimed.claim_lock is not None
        os.environ.update(HERMES_KANBAN_TASK=opinion.id, HERMES_KANBAN_CLAIM_LOCK=claimed.claim_lock,
                          HERMES_KANBAN_RUN_ID=str(claimed.current_run_id), HERMES_KANBAN_DB=str(kb.kanban_db_path(board)))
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
        assert kb.block_task(conn, source, reason='Still blocked')
        assert len(kb.list_tasks(conn, tenant='cross-review-second-opinion')) == 1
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
