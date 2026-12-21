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


def _budget_hold(ctx, reviewer):
    """Return whether Budget Guard holds the reviewer profile's route, and that profile's reset."""
    # Budget Guard is optional. Its status tool is cache-only and resolves each
    # profile's model and reset from its own settings; this plugin reads neither.
    try:
        data = json.loads(ctx.dispatch_tool('budget_status', {}))
        for reading in data.get('runtimes', {}).values():
            if reading['profiles'].get(reviewer) in LIMITED:
                # An older Budget Guard reports no profile_details: the reset is unknown.
                detail = (reading.get('profile_details') or {}).get(reviewer) or {}
                return True, detail.get('resets_at')
    except contained():
        pass  # Unavailable data is not evidence of a closed route.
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
    except (TypeError, ValueError):
        budget_reset = None
    # Without a known future reset, retry later rather than skip or block the review.
    return max(filter(None, [rule_reset, budget_reset]), default=(now + FALLBACK).replace(microsecond=0))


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
