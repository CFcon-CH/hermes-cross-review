"""Cross-review plugin for Hermes Agent kanban cards."""

import json
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from . import second_opinion

__version__ = "1.0.1"
LOG = logging.getLogger(__name__)

DEFAULT_REVIEWERS = {
    "codex-engineering-qa": "claude-engineering",
    "claude-engineering": "codex-engineering-qa",
    "basalt-local": "claude-engineering",
    "omlx-local": "claude-engineering",
}
COMPLETE = "kanban_complete"
REQUEST_REVIEW = "kanban_request_review"


def _block(message):
    return {"action": "block", "message": message}


def _active_profile():
    from hermes_cli.profiles import current_profile_name

    profile = (current_profile_name() or "").strip().lower()
    if not profile:
        raise ValueError("Hermes profile is unknown")
    return profile


def _review_run(task, profile):
    # The worker owns a running card in both lanes. Read the exact claim in one
    # snapshot, rather than inferring its lane from kanban_show's last 50 events.
    uri = Path(os.environ["HERMES_KANBAN_DB"]).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
        row = conn.execute("""
            SELECT event.payload
            FROM tasks AS task JOIN task_events AS event
              ON event.task_id = task.id AND event.run_id = task.current_run_id
            WHERE task.id = ? AND task.assignee = ? AND task.status = 'running'
              AND task.current_run_id = ? AND task.claim_lock = ? AND event.kind = 'claimed'
            ORDER BY event.id DESC LIMIT 1
        """, (task, profile, int(os.environ["HERMES_KANBAN_RUN_ID"]),
              os.environ["HERMES_KANBAN_CLAIM_LOCK"])).fetchone()
    if row is None:
        raise ValueError("Current claim not found")
    return json.loads(row[0]).get("source_status", "ready") == "review"


def _configured_reviewers(ctx):
    try:
        reviewers = ctx.get_config("reviewers", {})
        if not isinstance(reviewers, dict):
            return None
        entries = {}
        for key, peer in reviewers.items():
            if not isinstance(key, str):
                continue  # Cannot name a Hermes profile.
            profile = key.strip().lower()
            # Invalid spelling poisons that profile's override regardless of
            # order, including if the canonical spelling is also present.
            if key != profile:
                entries[profile] = None
            else:
                entries.setdefault(profile, peer)
        return entries
    except Exception:
        return None


def _audit_comment(ctx, task, board, body):
    try:
        response = ctx.dispatch_tool("kanban_comment", {
            "task_id": task,
            "board": board,
            "body": body,
        })
        return json.loads(response).get("ok") is True
    except Exception:
        return False


def _prepare_review_handoff(ctx, task, board):
    try:
        from hermes_cli.kanban_db import get_task, set_model_override
        from hermes_cli.kanban_db_connect import connect

        with closing(connect(Path(os.environ["HERMES_KANBAN_DB"]))) as conn:
            card = get_task(conn, task)
            if card is None:
                raise ValueError("Current card not found")
            if not (card.model_override or card.provider_override):
                return None
            if not set_model_override(conn, task, None):
                raise RuntimeError("Hermes did not clear the override")
    except Exception:
        LOG.exception("Cannot verify or clear the Kanban model override before review")
        return _block("Cross-review could not read or clear the card's model override; "
                      "ask the operator to check the Kanban board, then retry the handoff.")

    pin = f"model {card.model_override}" if card.model_override else f"provider {card.provider_override}"
    if not _audit_comment(ctx, task, board, f"Cross-review: cleared pinned {pin} before review."):
        # The override is already cleared. Do not restore the builder's pin on an audit failure.
        LOG.warning("Cross-review could not record the cleared model override via kanban_comment")
    return None


def _wrong_scope(args, task, board):
    return args.get("task_id") not in (None, task) or args.get("board") not in (None, board)


def _builder_decision(ctx, tool_name, args, task, reviewer):
    board = os.environ["HERMES_KANBAN_BOARD"]
    if _wrong_scope(args, task, board):
        return _block("Cross-review can only authorize the current worker card and board.")
    handoff = f"kanban_request_review(reviewer={reviewer})"
    if tool_name == REQUEST_REVIEW:
        if args.get("reviewer") != reviewer:
            return _block(f"Request review with {handoff}.")
        return _prepare_review_handoff(ctx, task, board)
    skip_cards = ctx.get_config("skip_cards", [])
    if not isinstance(skip_cards, list):
        return _block("Cross-review could not read skip_cards; ask the operator to check plugin settings.")
    if f"{board}/{task}" in skip_cards:
        if _audit_comment(ctx, task, board,
                          "Cross-review: operator-configured non-code exception authorizes an attempt at kanban_complete."):
            return None
        return _block("Cross-review could not record the non-code exception via kanban_comment.")
    return _block(f"Code cards end with {handoff}")


def register(ctx):
    """Register the Hermes worker policy hook."""
    # Keep observed roles when settings disappear mid-worker. Builders must
    # not fall back to defaults, and reviewer-only peers still cannot re-route.
    configured_builders = set()
    review_targets = set(DEFAULT_REVIEWERS.values())

    def read_reviewers():
        reviewers = _configured_reviewers(ctx)
        entries = reviewers or {}
        configured_builders.update(entries)
        review_targets.update(peer for peer in entries.values() if isinstance(peer, str) and peer)
        return reviewers

    read_reviewers()

    def outside_worker(args):
        if args.get("task_id") is None:
            return None
        try:
            profile = _active_profile()
        except Exception:
            LOG.exception("Cannot verify Hermes profile for explicit lifecycle call outside Kanban")
            return _block("Cross-review could not verify the active Hermes profile; explicit lifecycle call denied.")
        read_reviewers()
        governed = configured_builders | DEFAULT_REVIEWERS.keys() | review_targets
        governed |= second_opinion.configured_builders(ctx)
        if profile in governed:
            return _block("Cross-review denies explicit lifecycle calls outside a Kanban worker for this profile.")
        return None

    def guard(tool_name, args, **_context):
        if tool_name not in (COMPLETE, REQUEST_REVIEW):
            return None
        task = os.environ.get("HERMES_KANBAN_TASK")
        if not task:
            return outside_worker(args)
        if (os.environ.get("HERMES_TENANT") == second_opinion.MARKER
                and _wrong_scope(args, task, os.environ.get("HERMES_KANBAN_BOARD"))):
            return _block("Cross-review can only authorize the current second-opinion card and board.")
        profile = os.environ.get("HERMES_PROFILE", "")
        reviewers = read_reviewers()
        builder = profile in configured_builders or profile in DEFAULT_REVIEWERS
        if not builder and profile not in review_targets:
            return None
        try:
            review_run = _review_run(task, profile)
        except Exception:
            return _block("Cross-review could not verify the active Kanban claim; ask the operator to check worker state.")
        if review_run:
            if tool_name == COMPLETE:
                return None
            return _block("Reviewers must use kanban_complete or kanban_request_changes, not kanban_request_review.")
        if not builder:
            return None
        reviewer = None
        if reviewers is not None:
            mapping = reviewers if profile in configured_builders else DEFAULT_REVIEWERS
            reviewer = mapping.get(profile)
        # Hermes canonicalizes Kanban assignees. Require the configured spelling
        # to be canonical too, so a case or whitespace variant cannot self-review.
        if not isinstance(reviewer, str) or not reviewer or reviewer != reviewer.strip().lower() or reviewer == profile:
            return _block("Cross-review requires canonical builder and reviewer profile IDs "
                          "(lowercase without surrounding whitespace) and a different reviewer; "
                          "ask the operator to check plugin settings.")
        try:
            return _builder_decision(ctx, tool_name, args, task, reviewer)
        except Exception:
            return _block("Cross-review could not evaluate the exception or tool arguments; ask the operator to check plugin settings.")

    ctx.register_hook("pre_tool_call", guard)
    second_opinion.register(ctx)
