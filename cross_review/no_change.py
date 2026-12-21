"""Conservative, local evidence for direct Kanban completion."""

import json
import os
import re
import subprocess
from pathlib import Path

PR = re.compile(
    r'https?://[^\s<>"\']+/(?:pulls?|pull-requests|pullrequest|merge_requests)/\d+\b'
    r'|"(?:pr_url|published_pr|pull_request_url|merge_request_url)"\s*:\s*"[^\s"]',
    re.IGNORECASE,
)


def _git(workspace, *args):
    # Keep the probe on the board's workspace, even when Git variables were
    # inherited. Status must not write the index or start a filesystem monitor.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    return subprocess.check_output(
        ('git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args),
        cwd=workspace, env=env, stderr=subprocess.DEVNULL, timeout=3,
    )


def _clean_workspace(path, since):
    workspace = Path(path).resolve(strict=True)
    if not (workspace / '.git').exists():
        # A plain workspace must be empty and not be a subdirectory of Git.
        return next(workspace.iterdir(), None) is None and not any(
            (parent / '.git').exists() for parent in workspace.parents
        )
    status = _git(workspace, 'status', '--porcelain=v2', '--branch', '--untracked-files=all',
                  '--ignored=matching', '--ignore-submodules=none').splitlines()
    if b'# branch.head (detached)' not in status or not all(line.startswith(b'# ') for line in status):
        return False
    # A clean checkout can hide work in commits made since the card was
    # created: a stash, a local branch or a pushed branch. Any such commit is a
    # change. Otherwise prove that a locally known remote branch contains HEAD,
    # without a network request.
    return not _git(workspace, 'rev-list', '--all', f'--max-age={since}', '--max-count=1') and bool(
        _git(workspace, 'for-each-ref', '--contains=HEAD', '--count=1', 'refs/remotes/'))


def eligible(conn, card, args):
    if (card['completion_contract'] not in (None, 'local-only')
            or card['workspace_kind'] not in ('dir', 'scratch')
            or card['branch_name'] or card['project_id'] or not card['workspace_path']):
        return False
    if PR.search(json.dumps([args, card['title'], card['body'], card['result']])):
        return False
    history = conn.execute('''SELECT body, NULL FROM task_comments WHERE task_id = ?
                              UNION ALL SELECT summary, metadata FROM task_runs WHERE task_id = ?''',
                           (card['id'], card['id']))
    if any(PR.search(' '.join(filter(None, row))) for row in history):
        return False
    return _clean_workspace(card['workspace_path'], int(card['created_at']))
