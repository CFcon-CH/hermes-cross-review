"""Translate a review-route hold into a timed native Kanban park."""

import json
from datetime import UTC, datetime, timedelta

LIMITED = ('critical', 'exhausted')
FALLBACK = timedelta(hours=1)


def _future(stamp, now):
    if stamp is None:
        return None
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        raise ValueError('Review reset requires a timezone offset')
    return parsed.astimezone(UTC) if parsed > now else None


def _limited_reading(ctx, reviewer):
    # Budget Guard is optional. Its supported status tool is cache-only. Judge
    # the reviewer by its own profile state, which includes model windows.
    try:
        data = json.loads(ctx.dispatch_tool('budget_status', {}))
        for reading in data.get('runtimes', {}).values():
            if reading['profiles'].get(reviewer) in LIMITED:
                return reading
    except Exception:
        pass  # Unavailable data is not evidence of a closed route.
    return None


def deferral(ctx, board, reviewer, now):
    """Return the deadline to park a review request until, or None to proceed."""
    holds = ctx.get_config('review_holds', {})
    if not isinstance(holds, dict):
        raise ValueError('review_holds must map board/reviewer to a budget reset')
    rule_reset = _future(holds.get(f'{board}/{reviewer}'), now)
    reading = _limited_reading(ctx, reviewer)
    if reading is None:
        return rule_reset
    resets = [_future(window['reset_at'], now) for window in reading['windows'] if window['state'] in LIMITED]
    # Without a known future reset, retry later rather than skip or block the review.
    return max(filter(None, [rule_reset, *resets]), default=(now + FALLBACK).replace(microsecond=0))


def park(ctx, board, task, reviewer, reset):
    until = reset.isoformat()
    try:
        result = json.loads(ctx.dispatch_tool('kanban_schedule', {
            'task_id': task, 'board': board, 'until': until,
            'reason': f'Cross-review: review route for {reviewer} held; retry the review request at {until}.',
        }))
        return result.get('ok') is True and result.get('status') == 'scheduled' and result.get('task_id') == task
    except Exception:
        return False
