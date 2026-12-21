"""Translate a review-route hold into a timed native Kanban park."""

import json
from datetime import UTC, datetime

LIMITED = ('critical', 'exhausted')


def _future(stamp, now):
    if stamp is None:
        return None
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        raise ValueError('Review reset requires a timezone offset')
    return parsed.astimezone(UTC) if parsed > now else None


def _budget(ctx, reviewer):
    # Budget Guard is optional. Its supported status tool is cache-only and
    # exposes the runtime mapping under each runtime's profiles field.
    try:
        data = json.loads(ctx.dispatch_tool('budget_status', {}))
        for reading in data.get('runtimes', {}).values():
            if reviewer in reading['profiles']:
                return reading
    except Exception:
        pass  # Unavailable data is not evidence of a closed route.
    return {}


def deferral(ctx, board, reviewer, now):
    holds = ctx.get_config('review_holds', {})
    if not isinstance(holds, dict):
        raise ValueError('review_holds must map board/reviewer to a budget reset')
    rule_reset = _future(holds.get(f'{board}/{reviewer}'), now)
    reading = _budget(ctx, reviewer)
    if reading.get('state') not in LIMITED:
        return bool(rule_reset), rule_reset

    resets = [rule_reset] if rule_reset is not None else []
    if not reading.get('stale'):
        for window in reading['windows']:
            if window['state'] in LIMITED:
                reset = _future(window['reset_at'], now)
                if reset is not None:
                    resets.append(reset)
    return True, max(resets, default=None)


def park(ctx, board, task, reviewer, reset):
    until = reset.isoformat()
    try:
        result = json.loads(ctx.dispatch_tool('kanban_schedule', {
            'task_id': task, 'board': board, 'until': until,
            'reason': f'Cross-review: review route for {reviewer} held until budget reset {until}.',
        }))
        return result.get('ok') is True and result.get('status') == 'scheduled' and result.get('task_id') == task
    except Exception:
        return False
