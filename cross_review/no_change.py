"""Conservative, local evidence for direct Kanban completion."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
from pathlib import Path

from .failures import contained

PR = re.compile(
    r'https?://[^\s<>"\']+/(?:pulls?|pull-requests|pullrequest|merge_requests)/\d+\b'
    r'|"(?:pr_url|published_pr|pull_request_url|merge_request_url)"\s*:\s*"[^\s"]',
    re.IGNORECASE,
)
BASELINES = 'cross_review_baselines'
PLAIN = 'plain'  # The state of an empty workspace outside Git.


def _git(workspace, *args):
    # Keep the probe on the board's workspace, even when Git variables were
    # inherited. Only commands that read refs, objects and the index run here:
    # none of them runs a clean, smudge or process filter, writes the index or
    # starts a filesystem monitor.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    return subprocess.check_output(
        ('git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args),
        cwd=workspace, env=env, stderr=subprocess.DEVNULL, timeout=3,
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


def _entries(output):
    """Map each path of NUL-separated ls-files or ls-tree output to its space-separated fields."""
    records = (entry.split(b'\t', 1) for entry in output.split(b'\0') if entry)
    return {path: fields.split(b' ') for fields, path in records}


def _worktree_entry(path, mode, algorithm):
    """Return the mode and object ID of a tracked path's raw content as Git would stage it without filters, or None."""
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            mode, data = b'120000', os.fsencode(os.readlink(path))
        elif stat.S_ISREG(info.st_mode):
            # Git for Windows records neither executable bits nor, by default, symbolic links: keep the index's mode.
            mode = mode if os.name == 'nt' else b'100755' if info.st_mode & stat.S_IXUSR else b'100644'
            data = path.read_bytes()
        else:  # A directory, FIFO or device is not the indexed file, and reading a FIFO could block.
            return None
    except OSError:  # Deleted or unreadable: not the indexed content.
        return None
    return mode, hashlib.new(algorithm, b'blob %d\0' % len(data) + data).hexdigest().encode()


def _checkout(checkout):
    """Read a checkout and, recursively, its submodules without running a Git filter.

    Return the state (HEAD and every ref and the object store, which still
    holds a dropped stash or a deleted branch, per checkout), whether the
    checkout and its submodules are clean, and HEAD's commit and symbolic name.
    Raise for a checkout whose work tree lies elsewhere.
    """
    top, algorithm, head, branch = _git(checkout, 'rev-parse', '--show-toplevel', '--show-object-format',
                                        'HEAD', '--symbolic-full-name', 'HEAD').splitlines()
    # core.worktree can point Git at another folder, and Git in a submodule
    # folder that is not checked out would read the superproject instead.
    top = Path(os.fsdecode(top)).resolve()
    if os.path.normcase(top) != os.path.normcase(checkout.resolve()):
        raise ValueError(f'The work tree of {checkout} is {top}')
    state = [head, branch, _git(checkout, 'for-each-ref'), _git(checkout, 'count-objects', '-v')]
    # The tag is lowercase for assume-unchanged and S for skip-worktree entries; a stage other than 0 is a conflict.
    index = _entries(_git(checkout, 'ls-files', '--stage', '-v', '-z'))
    tree = _entries(_git(checkout, 'ls-tree', '-r', '-z', '--full-tree', head.decode()))
    # Nothing staged, and no untracked or ignored file.
    clean = ({path: (mode, oid) for path, (_tag, mode, oid, _stage) in index.items()}
             == {path: (mode, oid) for path, (mode, _kind, oid) in tree.items()}
             and not _git(checkout, 'ls-files', '--others', '-z'))
    for path, (tag, mode, oid, stage) in index.items():
        clean = clean and tag == b'H' and stage == b'0'
        if mode == b'160000':  # A gitlink: the submodule must be clean at the recorded commit.
            substate, subclean, subhead, _branch = _checkout(checkout / os.fsdecode(path))
            state.append(substate)
            clean = clean and subclean and subhead == oid
        else:
            # Hash the raw content: a file that would need a filter to match its index entry is a change.
            clean = clean and _worktree_entry(checkout / os.fsdecode(path), mode, algorithm.decode()) == (mode, oid)
    return b'\0'.join(state), clean, head, branch


def _snapshot(workspace):
    """Return the workspace's kind and state, and whether it can prove no change."""
    if (workspace / '.git').exists():
        state, clean, head, branch = _checkout(workspace)
        # A clean, detached HEAD that a locally known remote branch contains, proven without a network request.
        return state.decode(), clean and branch == b'HEAD' and bool(
            _git(workspace, 'for-each-ref', f'--contains={head.decode()}', '--count=1', 'refs/remotes/'))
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
    state, proven = _snapshot(workspace)
    with write_txn(conn):
        conn.execute(f'CREATE TABLE IF NOT EXISTS {BASELINES} '
                     '(task_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, state TEXT NOT NULL, clean INTEGER)')
        if 'clean' not in (column[1] for column in conn.execute(f'PRAGMA table_info({BASELINES})')):
            # Rows from an older plugin keep NULL: they never proved a clean claim.
            conn.execute(f'ALTER TABLE {BASELINES} ADD COLUMN clean INTEGER')
        conn.execute(f'INSERT OR IGNORE INTO {BASELINES} (task_id, workspace, state, clean) VALUES (?, ?, ?, ?)',
                     (task_id, str(workspace), state, int(proven)))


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
    # The same kind and state as at the claim, read from one snapshot: a folder
    # emptied or a checkout removed during the card changed it.
    state, proven = _snapshot(workspace)
    return proven and state == baseline[1]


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
