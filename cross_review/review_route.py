"""Translate a review-route hold into a timed native Kanban park."""

import json
from datetime import UTC, datetime, timedelta

LIMITED = ('critical', 'exhausted')
FALLBACK = timedelta(hours=1)
BUDGET_GUARD = 'hermes-budget-guard'


def _future(stamp, now):
    if stamp is None:
        return None
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        raise ValueError('Review reset requires a timezone offset')
    return parsed.astimezone(UTC) if parsed > now else None


def _reviewer_model(reviewer):
    # Budget Guard's status tool reports each profile's state, not the model
    # it derived that state from. Read the profile's model from its settings.
    try:
        from hermes_cli.config import load_config_readonly

        settings = load_config_readonly()['plugins']['entries'][BUDGET_GUARD]['settings']
        return settings['profile_models'][reviewer].strip().lower()
    except Exception:
        return ''  # Like Budget Guard without a mapping: account windows only.


def _limiting_windows(ctx, reviewer):
    """Return the reviewer profile's limiting windows, or None if its route is not held."""
    # Budget Guard is optional. Its supported status tool is cache-only.
    try:
        data = json.loads(ctx.dispatch_tool('budget_status', {}))
        for reading in data.get('runtimes', {}).values():
            if reading['profiles'].get(reviewer) in LIMITED:
                model = _reviewer_model(reviewer)
                # The windows Reading.for_model judges the profile by: account
                # windows and those of the profile's own model.
                return [window for window in reading['windows'] if window['state'] in LIMITED
                        and (window['scope'] == 'account' or (model and window['model'] == model))]
    except Exception:
        pass  # Unavailable data is not evidence of a closed route.
    return None


def deferral(ctx, board, reviewer, now):
    """Return the deadline to park a review request until, or None to proceed."""
    holds = ctx.get_config('review_holds', {})
    if not isinstance(holds, dict):
        raise ValueError('review_holds must map board/reviewer to a budget reset')
    rule_reset = _future(holds.get(f'{board}/{reviewer}'), now)
    windows = _limiting_windows(ctx, reviewer)
    if windows is None:
        return rule_reset
    resets = [_future(window['reset_at'], now) for window in windows]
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
