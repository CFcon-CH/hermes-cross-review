"""Conservative, local evidence for direct Kanban completion."""

import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

from .failures import contained

PR = re.compile(
    r'https?://[^\s<>"\']+/(?:pulls?|pull-requests|pullrequest|merge_requests)/\d+\b'
    r'|"(?:pr_url|published_pr|pull_request_url|merge_request_url)"\s*:\s*"[^\s"]',
    re.IGNORECASE,
)
BASELINES = 'cross_review_baselines'


def _git(workspace, *args):
    # Keep the probe on the board's workspace, even when Git variables were
    # inherited. Status must not write the index or start a filesystem monitor.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    return subprocess.check_output(
        ('git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args),
        cwd=workspace, env=env, stderr=subprocess.DEVNULL, timeout=3,
    )


def _local_card(card):
    return (card['completion_contract'] in (None, 'local-only')
            and card['workspace_kind'] in ('dir', 'scratch')
            and not (card['branch_name'] or card['project_id']) and bool(card['workspace_path']))


def _workspace(path):
    # Expand like Hermes' resolve_workspace, which also accepts only absolute
    # paths; the claim hook runs before the dispatcher stores the expanded path.
    workspace = Path(path).expanduser()
    return workspace if workspace.is_absolute() else None


def _repository_state(workspace):
    # HEAD, every ref (branches, tags, remote-tracking refs, the stash) and the
    # object store, which still holds a dropped stash or a deleted branch.
    return b'\0'.join(_git(workspace, *args) for args in (
        ('rev-parse', 'HEAD'), ('for-each-ref',), ('count-objects', '-v'))).decode()


def _status(workspace):
    return _git(workspace, 'status', '--porcelain=v2', '--branch', '--untracked-files=all',
                '--ignored=matching', '--ignore-submodules=none').splitlines()


def _clean(workspace, status):
    """Whether the checkout has no staged, unstaged, untracked, ignored or index-hidden files."""
    if not all(line.startswith(b'# ') for line in status):
        return False
    # Status reports assume-unchanged (lowercase tag) and skip-worktree (S) files as clean.
    return not any(line[:1].islower() or line[:1] == b'S' for line in _git(workspace, 'ls-files', '-v').splitlines())


def record_baseline(conn, task_id, write_txn):
    """Record a Git workspace's state when its card's first run is claimed, before the worker starts."""
    card = conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
    runs, = conn.execute('SELECT COUNT(*) FROM task_runs WHERE task_id = ?', (task_id,)).fetchone()
    # A later run cannot vouch for work done before it.
    if card is None or runs != 1 or not _local_card(card):
        return
    workspace = _workspace(card['workspace_path'])
    if workspace is None or not (workspace / '.git').exists():
        return
    workspace = workspace.resolve(strict=True)
    state = _repository_state(workspace)
    # A change present at the claim could be removed during the card; only a clean start can prove no change.
    clean = int(_clean(workspace, _status(workspace)))
    with write_txn(conn):
        conn.execute(f'CREATE TABLE IF NOT EXISTS {BASELINES} '
                     '(task_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, state TEXT NOT NULL, clean INTEGER)')
        if 'clean' not in (column[1] for column in conn.execute(f'PRAGMA table_info({BASELINES})')):
            # Rows from an older plugin keep NULL: they never proved a clean claim.
            conn.execute(f'ALTER TABLE {BASELINES} ADD COLUMN clean INTEGER')
        conn.execute(f'INSERT OR IGNORE INTO {BASELINES} (task_id, workspace, state, clean) VALUES (?, ?, ?, ?)',
                     (task_id, str(workspace), state, clean))


def _baseline(conn, task_id):
    try:
        return conn.execute(f'SELECT workspace, state, clean FROM {BASELINES} WHERE task_id = ?',
                            (task_id,)).fetchone()
    except sqlite3.OperationalError:
        return None  # No card on this board has a (current) baseline yet.


def _unchanged_checkout(conn, task_id, workspace):
    baseline = _baseline(conn, task_id)
    if baseline is None or baseline[0] != str(workspace) or baseline[2] != 1:
        return False
    status = _status(workspace)
    if b'# branch.head (detached)' not in status or not _clean(workspace, status):
        return False
    # Prove that a locally known remote branch contains HEAD, without a network request.
    return _repository_state(workspace) == baseline[1] and bool(
        _git(workspace, 'for-each-ref', '--contains=HEAD', '--count=1', 'refs/remotes/'))


def _clean_workspace(conn, task_id, path):
    workspace = _workspace(path)
    if workspace is None:
        return False
    workspace = workspace.resolve(strict=True)
    if not (workspace / '.git').exists():
        # A plain workspace must be empty and not be a subdirectory of Git.
        return next(workspace.iterdir(), None) is None and not any(
            (parent / '.git').exists() for parent in workspace.parents
        )
    return _unchanged_checkout(conn, task_id, workspace)


def eligible(conn, card, args):
    """Return True only for proven no-change work. Unclear evidence means the card needs review."""
    try:
        return _eligible(conn, card, args)
    except contained():
        return False


def _eligible(conn, card, args):
    if not _local_card(card):
        return False
    if PR.search(json.dumps([args, card['title'], card['body'], card['result']])):
        return False
    history = conn.execute('''SELECT body, NULL FROM task_comments WHERE task_id = ?
                              UNION ALL SELECT summary, metadata FROM task_runs WHERE task_id = ?''',
                           (card['id'], card['id']))
    if any(PR.search(' '.join(filter(None, row))) for row in history):
        return False
    return _clean_workspace(conn, card['id'], card['workspace_path'])
