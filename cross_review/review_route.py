"""Translate a review-route hold into a timed native Kanban park."""

import json
from datetime import UTC, datetime, timedelta

from .failures import contained

LIMITED = ('critical', 'exhausted')
FALLBACK = timedelta(hours=1)


def _future(stamp, now):
    if stamp is None:
        return None
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        raise ValueError('Review reset requires a timezone offset')
    return parsed.astimezone(UTC) if parsed > now else None


def _entry(mapping, key):
    return mapping.get(key) if isinstance(mapping, dict) else None


def _budget_hold(ctx, reviewer):
    """Return whether Budget Guard holds the reviewer profile's route, and that profile's reset."""
    # Budget Guard is optional. Its status tool is cache-only and resolves each
    # profile's model and reset from its own settings; this plugin reads neither.
    try:
        readings = list(json.loads(ctx.dispatch_tool('budget_status', {})).get('runtimes', {}).values())
    except contained():
        return False, None  # Unavailable data is not evidence of a closed route.
    for reading in readings:
        # A malformed reading is no evidence either way; another reading may still hold the route.
        if _entry(_entry(reading, 'profiles'), reviewer) in LIMITED:
            # Once held, malformed or absent details (an older Budget Guard has no
            # profile_details) only make the reset unknown; they never lift the hold.
            return True, _entry(_entry(_entry(reading, 'profile_details'), reviewer), 'resets_at')
    return False, None


def deferral(ctx, board, reviewer, now):
    """Return the deadline to park a review request until, or None to proceed."""
    holds = ctx.get_config('review_holds', {})
    if not isinstance(holds, dict):
        raise ValueError('review_holds must map board/reviewer to a budget reset')
    rule_reset = _future(holds.get(f'{board}/{reviewer}'), now)
    held, stamp = _budget_hold(ctx, reviewer)
    if not held:
        return rule_reset
    try:
        budget_reset = _future(stamp, now)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: converting a timestamp near datetime.max to UTC leaves datetime's range.
        budget_reset = None
    if budget_reset is None:
        # Without a known future reset, retry later rather than skip or block the review.
        # The fallback never shortens a later operator hold.
        budget_reset = (now + FALLBACK).replace(microsecond=0)
    return budget_reset if rule_reset is None else max(rule_reset, budget_reset)


def park(ctx, board, task, reviewer, reset):
    until = reset.isoformat()
    try:
        result = json.loads(ctx.dispatch_tool('kanban_schedule', {
            'task_id': task, 'board': board, 'until': until,
            'reason': f'Cross-review: review route for {reviewer} held; retry the review request at {until}.',
        }))
        return result.get('ok') is True and result.get('status') == 'scheduled' and result.get('task_id') == task
    except contained():
        return False
