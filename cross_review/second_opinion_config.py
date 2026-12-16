"""Fallbacks for Hermes plugin settings (get_config does not read schema defaults)."""

DEFAULTS = {
    "second_opinion_builders": [
        "claude-engineering", "codex-engineering-qa", "basalt-local", "basalt-qwen4", "omlx-local",
    ],
    "second_opinion_primary_model": "fable",
    "second_opinion_secondary_model": "astra",
    "second_opinion_title": "Zweitmeinung zu {task_id}",
    "second_opinion_repeat_notice": (
        "Cross-review: erneute Blockade nach der Zweitmeinung; die Karte bleibt blockiert und geht an cF."
    ),
}


def setting(ctx, key):
    return ctx.get_config(key, DEFAULTS[key])
