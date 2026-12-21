"""Cross-review plugin for Hermes Agent kanban cards."""

import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from . import no_change, review_route, second_opinion
from .failures import contained

__version__ = "1.1.0"
LOG = logging.getLogger(__name__)

DEFAULT_REVIEWERS = {
    "codex-engineering-qa": "claude-engineering",
    "claude-engineering": "codex-engineering-qa",
    "basalt-local": "claude-engineering",
    "omlx-local": "claude-engineering",
}
CLAIM_UNVERIFIED = "Cross-review could not verify the active Kanban claim; ask the operator to check worker state."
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


def _claim(conn, task, profile):
    # The worker owns a running card in both lanes. Read the exact claim in one
    # snapshot, rather than inferring its lane from kanban_show's last 50 events.
    row = conn.execute("""
            SELECT task.*, event.payload AS claim_payload
            FROM tasks AS task JOIN task_events AS event
              ON event.task_id = task.id AND event.run_id = task.current_run_id
            WHERE task.id = ? AND task.assignee = ? AND task.status = 'running'
              AND task.current_run_id = ? AND task.claim_lock = ? AND event.kind = 'claimed'
            ORDER BY event.id DESC LIMIT 1
        """, (task, profile, int(os.environ["HERMES_KANBAN_RUN_ID"]),
              os.environ["HERMES_KANBAN_CLAIM_LOCK"])).fetchone()
    if row is None:
        raise ValueError("Current claim not found")
    return row


def _configured_reviewers(ctx):
    """Return the reviewer entries. Raise if the setting is unreadable or malformed."""
    reviewers = ctx.get_config("reviewers", {})
    if not isinstance(reviewers, dict):
        raise TypeError("reviewers must map builder to reviewer profile IDs")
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


def _audit_comment(ctx, task, board, body):
    try:
        response = ctx.dispatch_tool("kanban_comment", {
            "task_id": task,
            "board": board,
            "body": body,
        })
        return json.loads(response).get("ok") is True
    except contained():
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
    except contained():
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


def _review_handoff(ctx, task, board, reviewer):
    reset = review_route.deferral(ctx, board, reviewer, datetime.now(UTC))
    if reset is None:
        return _prepare_review_handoff(ctx, task, board)
    if not review_route.park(ctx, board, task, reviewer, reset):
        return _block("Cross-review route is held; kanban_schedule did not confirm parking. Check the card and retry.")
    # Veto the original handoff after Hermes has ended this run as scheduled.
    return _block(f"Cross-review: card scheduled until {reset.isoformat()} (held review route).")


def _builder_decision(ctx, tool_name, args, task, reviewer, conn, card):
    board = os.environ["HERMES_KANBAN_BOARD"]
    if _wrong_scope(args, task, board):
        return _block("Cross-review can only authorize the current worker card and board.")
    handoff = f"kanban_request_review(reviewer={reviewer})"
    if tool_name == REQUEST_REVIEW:
        if args.get("reviewer") != reviewer:
            return _block(f"Request review with {handoff}.")
        return _review_handoff(ctx, task, board, reviewer)
    skip_cards = ctx.get_config("skip_cards", [])
    if not isinstance(skip_cards, list):
        return _block("Cross-review could not read skip_cards; ask the operator to check plugin settings.")
    if f"{board}/{task}" in skip_cards:
        evidence = "operator-configured non-code exception"
    elif no_change.eligible(conn, card, args):
        evidence = "verified local no-change evidence"
    else:
        # Unclear no-change evidence routes the card to the normal review handoff, never to a block.
        return _block(f"Code cards end with {handoff}. Without verified no-change evidence this card "
                      "needs review; request it rather than blocking the card.")
    if _audit_comment(ctx, task, board, f"Cross-review: {evidence} authorizes an attempt at kanban_complete."):
        return None
    return _block("Cross-review could not record the non-code exception via kanban_comment.")


def register(ctx):
    """Register the Hermes worker policy hook."""
    # Keep observed roles when settings disappear mid-worker. Builders must
    # not fall back to defaults, and reviewer-only peers still cannot re-route.
    configured_builders = set()
    review_targets = set(DEFAULT_REVIEWERS.values())

    def read_reviewers():
        """Return the reviewer entries (None if unusable) and whether the setting was usable."""
        try:
            reviewers = _configured_reviewers(ctx)
        except contained():
            # Unreadable or malformed settings cannot show that a profile is ungoverned.
            return None, False
        configured_builders.update(reviewers)
        review_targets.update(peer for peer in reviewers.values() if isinstance(peer, str) and peer)
        return reviewers, True

    read_reviewers()

    def outside_worker(args):
        if args.get("task_id") is None:
            return None
        try:
            profile = _active_profile()
        except contained():
            LOG.exception("Cannot verify Hermes profile for explicit lifecycle call outside Kanban")
            return _block("Cross-review could not verify the active Hermes profile; explicit lifecycle call denied.")
        _, readable = read_reviewers()
        governed = configured_builders | DEFAULT_REVIEWERS.keys() | review_targets
        if not readable or profile in governed or profile in second_opinion.configured_builders(ctx):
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
        reviewers, readable = read_reviewers()
        # Fail closed: an unreadable or malformed setting may map this profile as a builder.
        builder = not readable or profile in configured_builders or profile in DEFAULT_REVIEWERS
        if not builder and profile not in review_targets:
            return None
        try:
            uri = Path(os.environ["HERMES_KANBAN_DB"]).resolve().as_uri() + "?mode=ro"
            board_db = closing(sqlite3.connect(uri, uri=True, timeout=1))
        except contained():
            return _block(CLAIM_UNVERIFIED)
        with board_db as conn:
            return decide(conn, tool_name, args, task, profile, builder, reviewers)

    def decide(conn, tool_name, args, task, profile, builder, reviewers):
        try:
            conn.row_factory = sqlite3.Row
            card = _claim(conn, task, profile)
            review_run = json.loads(card['claim_payload']).get('source_status', 'ready') == 'review'
        except contained():
            return _block(CLAIM_UNVERIFIED)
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
            return _builder_decision(ctx, tool_name, args, task, reviewer, conn, card)
        except contained():
            return _block("Cross-review could not evaluate the exception or tool arguments; ask the operator to check plugin settings.")

    def claimed(task_id, board, **_context):
        # Fires in the dispatcher after the claim commits, before the worker starts.
        try:
            from hermes_cli.kanban_db_connect import connect_closing, write_txn

            with connect_closing(board=board) as conn:
                no_change.record_baseline(conn, task_id, board, write_txn)
        except contained():
            LOG.exception("Cannot record the no-change baseline for %s/%s", board, task_id)

    ctx.register_hook("pre_tool_call", guard)
    ctx.register_hook("kanban_task_claimed", claimed)
    second_opinion.register(ctx)
