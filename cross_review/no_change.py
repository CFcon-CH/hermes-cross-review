"""Conservative, local evidence for direct Kanban completion."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import subprocess
from functools import partial
from pathlib import Path

from .failures import contained

PR = re.compile(
    r'https?://[^\s<>"\']+/(?:pulls?|pull-requests|pullrequest|merge_requests)/\d+\b'
    r'|"(?:pr_url|published_pr|pull_request_url|merge_request_url)"\s*:\s*"[^\s"]',
    re.IGNORECASE,
)
BASELINES = 'cross_review_baselines'
PLAIN = 'plain'  # The state of an empty workspace outside Git.


def _git(workspace, *args, stderr=subprocess.DEVNULL):
    # Keep the probe on the board's workspace, even when Git variables were
    # inherited. Only commands that read refs, objects and the index run here:
    # none of them runs a clean, smudge or process filter, writes the index or
    # starts a filesystem monitor.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    return subprocess.check_output(
        ('git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args),
        cwd=workspace, env=env, stderr=stderr, timeout=3,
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


def _windows():
    """Whether Git for Windows decides the checkout: it records no executable bits and, without core.symlinks,
    no symbolic links, and with core.symlinks it counts a regular file in a link's place as a change of type."""
    return os.name == 'nt'


def _worktree_entry(path, mode, algorithm):
    """Return the mode and object ID of a tracked path's raw content as Git would stage it without filters, or None."""
    if mode == b'120000' and _windows():
        # Whether a placeholder file holding the target is the link depends on core.symlinks, which is not read here.
        return None
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            mode, target = b'120000', os.fsencode(os.readlink(path))
            digest = hashlib.new(algorithm, b'blob %d\0' % len(target) + target)
        elif stat.S_ISREG(info.st_mode):
            # Git for Windows records no executable bits: keep the index's mode.
            mode = mode if _windows() else b'100755' if info.st_mode & stat.S_IXUSR else b'100644'
            # Hash in chunks. A file that changes size after lstat cannot match any blob of this header.
            with path.open('rb') as file:
                digest = hashlib.file_digest(file, partial(hashlib.new, algorithm, b'blob %d\0' % info.st_size))
        else:  # A directory, FIFO or device is not the indexed file, and reading a FIFO could block.
            return None
    except OSError:  # Deleted or unreadable: not the indexed content.
        return None
    return mode, digest.hexdigest().encode()


def _unpack(layout, data, offset):
    """struct.unpack_from that reports data too short for the layout as a ValueError."""
    try:
        return struct.unpack_from(layout, data, offset)
    except struct.error as error:
        raise ValueError(f'Truncated Git index: {error}') from None


def _varint(data, offset):
    """Decode the offset varint of an index version 4 entry; return it and the offset after it."""
    byte, = _unpack('B', data, offset)
    value = byte & 0x7F
    while byte & 0x80:
        offset += 1
        byte, = _unpack('B', data, offset)
        value = ((value + 1) << 7) | (byte & 0x7F)
    return value, offset + 1


def _index_entries(data, algorithm):
    """Read a Git index file (versions 2 to 4) without Git.

    Yield each entry's path and its mode, object ID, stage and extended flags,
    which hold the intent-to-add bit that ls-files does not show. Raise
    ValueError for an index that Git would not read as written or whose entries
    it does not hold itself: a wrong checksum, an entry or extension out of
    bounds, padding that is not NUL, a duplicate entry or a required extension,
    such as the link of a split index or the sparse directories of a sparse one.
    """
    size = hashlib.new(algorithm).digest_size
    data, checksum = data[:-size], data[-size:]
    if hashlib.new(algorithm, data).digest() != checksum:
        raise ValueError('Git index checksum mismatch')
    signature, version, count = _unpack('>4sLL', data, 0)
    if signature != b'DIRC' or version not in (2, 3, 4):
        raise ValueError(f'Unsupported Git index version {version}')
    offset, path, seen = 12, b'', set()
    for _ in range(count):
        # 40 bytes of times, device, inode, mode, owner and size, the object ID and 16 bits of flags.
        mode, = _unpack('>L', data, offset + 24)
        flags, = _unpack('>H', data, offset + 40 + size)
        oid = data[offset + 40:offset + 40 + size].hex().encode()
        start, extended = offset + 42 + size, 0
        if flags & 0x4000:
            extended, = _unpack('>H', data, start)
            start += 2
        if version == 4:  # The path drops a number of bytes from the end of the previous path and adds a suffix.
            strip, start = _varint(data, start)
            end = data.index(b'\0', start)
            if strip > len(path):
                raise ValueError('Git index path strips more than the previous path')
            path = path[:len(path) - strip] + data[start:end]
            offset = end + 1
        else:  # One to eight NUL bytes end the path and pad the entry to a multiple of eight bytes.
            end = data.index(b'\0', start)
            path = data[start:end]
            offset += (end - offset + 8) & ~7
            if data[end:offset] != bytes(offset - end):
                raise ValueError('Git index entry padding is not NUL')
        stage = flags >> 12 & 3
        if (path, stage) in seen:
            raise ValueError('Duplicate Git index entry')
        seen.add((path, stage))
        yield path, (b'%06o' % mode, oid, b'%d' % stage, extended)
    while offset < len(data):
        # Git may ignore an optional extension, signed with a capital letter, but needs a required one.
        name, length = _unpack('>4sL', data, offset)
        offset += 8 + length
        if not name[:1].isupper() or offset > len(data):
            raise ValueError(f'Git index extension {name!r} is required or out of bounds')


def _real_directory(path):
    """Whether path is a directory itself, not a symbolic link, junction or other reparse point to one."""
    info = os.lstat(path)
    reparse_point = getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISDIR(info.st_mode) and not reparse_point


def _checkout(checkout):
    """Read a checkout and, recursively, its submodules without running a Git filter.

    Return the state (HEAD and every ref and the object store, which still
    holds a dropped stash or a deleted branch, per checkout), whether the
    checkout and its submodules are clean, and HEAD's commit and symbolic name.
    Raise for a checkout whose work tree lies elsewhere.
    """
    top, algorithm, head, branch, index_file = _git(
        checkout, 'rev-parse', '--show-toplevel', '--show-object-format', 'HEAD', '--symbolic-full-name', 'HEAD',
        '--git-path', 'index').splitlines()
    # core.worktree can point Git at another folder, and Git in a submodule
    # folder that is not checked out would read the superproject instead.
    top = Path(os.fsdecode(top)).resolve()
    if os.path.normcase(top) != os.path.normcase(checkout.resolve()):
        raise ValueError(f'The work tree of {checkout} is {top}')
    state = [head, branch, _git(checkout, 'for-each-ref'), _git(checkout, 'count-objects', '-v')]
    algorithm = algorithm.decode()
    # The tag is lowercase for assume-unchanged and S for skip-worktree entries; a stage other than 0 is a conflict.
    index = _entries(_git(checkout, 'ls-files', '--stage', '-v', '-z'))
    tree = _entries(_git(checkout, 'ls-tree', '-r', '-z', '--full-tree', head.decode()))
    # The index file must hold exactly the listed entries, none with an extended flag such as intent-to-add,
    # which Git counts as a change though ls-files shows the indexed blob. An index that is damaged, split or
    # sparse, or that needs another extension, is no evidence: the checkout is not clean.
    try:
        entries = dict(_index_entries((checkout / os.fsdecode(index_file)).read_bytes(), algorithm))
    except ValueError:
        entries = None
    # Nothing staged, and no untracked or ignored file. Git warns about a directory it cannot read: that is no
    # evidence, so the warning counts like an untracked file.
    clean = (entries is not None
             and {path: (mode, oid, stage) for path, (_tag, mode, oid, stage) in index.items()}
             == {path: entry[:3] for path, entry in entries.items()}
             and not any(entry[3] for entry in entries.values())
             and {path: (mode, oid) for path, (_tag, mode, oid, _stage) in index.items()}
             == {path: (mode, oid) for path, (mode, _kind, oid) in tree.items()}
             and not _git(checkout, 'ls-files', '--others', '-z', stderr=subprocess.STDOUT))
    for path, (tag, mode, oid, stage) in index.items():
        clean = clean and tag == b'H' and stage == b'0'
        if mode != b'160000':
            # Hash the raw content: a file that would need a filter to match its index entry is a change.
            clean = clean and _worktree_entry(checkout / os.fsdecode(path), mode, algorithm) == (mode, oid)
        elif _real_directory(checkout / os.fsdecode(path)):
            # A gitlink: the submodule must be clean at the recorded commit.
            substate, subclean, subhead, _branch = _checkout(checkout / os.fsdecode(path))
            state.append(substate)
            clean = clean and subclean and subhead == oid
        else:  # A link to another checkout is not the submodule, even if that checkout matches.
            clean = False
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
