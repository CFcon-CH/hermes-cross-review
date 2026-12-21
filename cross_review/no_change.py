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
# A configuration key that names a filter driver's command, which Git runs on file content.
FILTER = re.compile(rb'filter\.(.+)\.(?:clean|smudge|process)', re.DOTALL)
BASELINES = 'cross_review_baselines'
PLAIN = 'plain'  # The state of an empty workspace outside Git.


def _git(workspace, *args, stdin=b''):
    # Keep the probe on the board's workspace, even when Git variables were
    # inherited. Status must not write the index or start a filesystem monitor.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    return subprocess.check_output(
        ('git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args),
        cwd=workspace, env=env, input=stdin, stderr=subprocess.DEVNULL, timeout=3,
    )


def _local_card(card):
    return (card['completion_contract'] in (None, 'local-only')
            and card['workspace_kind'] in ('dir', 'scratch')
            and not (card['branch_name'] or card['project_id']))


def _workspace(path):
    # Expand like Hermes' resolve_workspace, which also accepts only absolute
    # paths; the claim hook runs before the dispatcher stores the expanded path.
    workspace = Path(path).expanduser()
    return workspace if workspace.is_absolute() else None


def _checkouts(workspace):
    """Yield the checkout and, recursively, each submodule. Raise for a checkout whose work tree lies elsewhere."""
    # core.worktree can point Git at another folder, and Git in a submodule
    # folder that is not checked out would read the superproject instead.
    top = Path(os.fsdecode(_git(workspace, 'rev-parse', '--show-toplevel').rstrip(b'\n'))).resolve()
    if os.path.normcase(top) != os.path.normcase(workspace.resolve()):
        raise ValueError(f'The work tree of {workspace} is {top}')
    yield workspace
    for entry in _git(workspace, 'ls-files', '--stage', '-z').split(b'\0'):
        if entry.startswith(b'160000 '):  # A gitlink.
            yield from _checkouts(workspace / os.fsdecode(entry.split(b'\t', 1)[1]))


def _repository_state(checkouts):
    # Per checkout: HEAD, every ref (branches, tags, remote-tracking refs, the
    # stash) and the object store, which still holds a dropped stash or a deleted branch.
    return b'\0'.join(_git(checkout, *args) for checkout in checkouts for args in (
        ('rev-parse', 'HEAD'), ('for-each-ref',), ('count-objects', '-v'))).decode()


def _status(workspace):
    return _git(workspace, 'status', '--porcelain=v2', '--branch', '--untracked-files=all',
                '--ignored=matching', '--ignore-submodules=none').splitlines()


def _filtered(checkout):
    """Whether a configured filter driver (such as Git LFS) applies to a tracked file, without running one."""
    entries = _git(checkout, 'config', '--list', '-z').split(b'\0')
    drivers = {match[1] for entry in entries if (match := FILTER.fullmatch(entry.split(b'\n', 1)[0]))}
    # The output holds a path, the attribute and its value for each tracked path.
    values = _git(checkout, 'check-attr', '--stdin', '-z', 'filter',
                  stdin=_git(checkout, 'ls-files', '-z')).split(b'\0')[2::3]
    return not drivers.isdisjoint(values)


def _clean(checkouts):
    """Whether the checkouts have no staged, unstaged, untracked, ignored or index-hidden files."""
    # Status runs the clean filter of a tracked file whose timestamp changed, and the
    # superproject's status runs it in submodules too: check every checkout before any status.
    return not any(map(_filtered, checkouts)) and all(map(_clean_checkout, checkouts))


def _clean_checkout(checkout):
    # The superproject's status neither reports ignored files in a submodule nor sees its index flags.
    if not all(line.startswith(b'# ') for line in _status(checkout)):
        return False
    # Status reports assume-unchanged (lowercase tag) and skip-worktree (S) files as clean.
    return not any(line[:1].islower() or line[:1] == b'S' for line in _git(checkout, 'ls-files', '-v').splitlines())


def _snapshot(workspace):
    """Return the workspace's kind and state, and whether it is clean enough to prove no change."""
    if (workspace / '.git').exists():
        checkouts = list(_checkouts(workspace))
        return _repository_state(checkouts), _clean(checkouts)
    # A plain workspace must be empty and not be a subdirectory of Git. Hermes
    # creates a missing workspace, empty, after the claim.
    empty = not workspace.exists() or next(workspace.iterdir(), None) is None
    return PLAIN, empty and not any((parent / '.git').exists() for parent in workspace.parents)


def record_baseline(conn, task_id, board, write_txn):
    """Record the workspace's kind and state when its card's first run is claimed, before the worker starts."""
    card = conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
    runs, = conn.execute('SELECT COUNT(*) FROM task_runs WHERE task_id = ?', (task_id,)).fetchone()
    # A later run cannot vouch for work done before it.
    if card is None or runs != 1 or not _local_card(card):
        return
    path = card['workspace_path']
    if not path:
        if card['workspace_kind'] != 'scratch':
            return
        # Hermes creates a fresh scratch workspace here after the claim, and stores its path.
        from hermes_cli.kanban_db import workspaces_root

        path = str(workspaces_root(board=board) / task_id)
    workspace = _workspace(path)
    if workspace is None:
        return
    workspace = workspace.resolve()
    # A change present at the claim could be removed during the card; only a clean start can prove no change.
    state, clean = _snapshot(workspace)
    with write_txn(conn):
        conn.execute(f'CREATE TABLE IF NOT EXISTS {BASELINES} '
                     '(task_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, state TEXT NOT NULL, clean INTEGER)')
        if 'clean' not in (column[1] for column in conn.execute(f'PRAGMA table_info({BASELINES})')):
            # Rows from an older plugin keep NULL: they never proved a clean claim.
            conn.execute(f'ALTER TABLE {BASELINES} ADD COLUMN clean INTEGER')
        conn.execute(f'INSERT OR IGNORE INTO {BASELINES} (task_id, workspace, state, clean) VALUES (?, ?, ?, ?)',
                     (task_id, str(workspace), state, int(clean)))


def _baseline(conn, task_id):
    try:
        return conn.execute(f'SELECT workspace, state, clean FROM {BASELINES} WHERE task_id = ?',
                            (task_id,)).fetchone()
    except sqlite3.OperationalError:
        return None  # No card on this board has a (current) baseline yet.


def _unchanged_workspace(conn, task_id, path):
    workspace = _workspace(path)
    if workspace is None:
        return False
    workspace = workspace.resolve(strict=True)
    baseline = _baseline(conn, task_id)
    if baseline is None or baseline[0] != str(workspace) or baseline[2] != 1:
        return False
    # The same kind and state as at the claim: a folder emptied or a checkout removed during the card changed it.
    state, clean = _snapshot(workspace)
    if not clean or state != baseline[1]:
        return False
    if state == PLAIN:
        return True
    # Prove that a locally known remote branch contains a detached HEAD, without a network request.
    return b'# branch.head (detached)' in _status(workspace) and bool(
        _git(workspace, 'for-each-ref', '--contains=HEAD', '--count=1', 'refs/remotes/'))


def eligible(conn, card, args):
    """Return True only for proven no-change work. Unclear evidence means the card needs review."""
    try:
        return _eligible(conn, card, args)
    except contained():
        return False


def _eligible(conn, card, args):
    if not (_local_card(card) and card['workspace_path']):
        return False
    if PR.search(json.dumps([args, card['title'], card['body'], card['result']])):
        return False
    history = conn.execute('''SELECT body, NULL FROM task_comments WHERE task_id = ?
                              UNION ALL SELECT summary, metadata FROM task_runs WHERE task_id = ?''',
                           (card['id'], card['id']))
    if any(PR.search(' '.join(filter(None, row))) for row in history):
        return False
    return _unchanged_workspace(conn, card['id'], card['workspace_path'])
