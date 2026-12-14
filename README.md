# Hermes Cross Review

Require independent review before a Kanban code worker can complete its card.
The plugin uses Hermes Agent's native same-card review lane. It does not
create a second card or call a model itself.

## Install

Requires Hermes Agent v1.0.4. After rollout approval, run the following with
each governed profile selected. Prefer pinning an approved revision with
`--ref <commit-sha>` for production.

```sh
hermes plugins install https://github.com/CFcon-CH/hermes-cross-review --enable
```

Use the in-process Python plugin runtime. Restart the profile's worker runtime
or start a fresh worker attempt to pick up installation or setting changes.
There are no additional Python runtime dependencies.

## Review workflow

| Builder profile | Required reviewer profile |
| --- | --- |
| `codex-engineering-qa` | `claude-engineering` |
| `claude-engineering` | `codex-engineering-qa` |
| `basalt-local` | `claude-engineering` |
| `omlx-local` | `claude-engineering` |

A builder submits `kanban_request_review` with the mapped `reviewer`, a summary
and verification evidence. Missing or different reviewers are rejected without
rewriting the request. In review, the peer looks for defects and opportunities
to simplify the implementation, then approves with `kanban_complete` or sends
it back with `kanban_request_changes`. The reviewer is not subject to the
builder rule. A reopened card needs a new review for the new build.

## Configure

In each governed profile's `config.yaml`, use the standard plugin settings
namespace. `reviewers` adds or overrides entries in the built-in map. Set the
same policy across governed profiles and ensure each configured peer actually
uses a different model. Unmapped profiles are not governed.

```yaml
plugins:
  entries:
    hermes-cross-review:
      settings:
        reviewers:
          extra-code-profile: claude-engineering
        skip_cards:
          - default/t_example
```

`skip_cards` defaults to an empty list. An operator may add an exact
`board/task-id` for a non-code card. If an action uses that exception, the
plugin records it with `kanban_comment` before allowing the action. An audit
failure vetoes the action. A worker-supplied metadata field cannot grant an
exception. Remove temporary entries once they are no longer needed.

## Enforcement scope

This is a worker tool policy, not a board-wide access control system. It
applies to `kanban_complete` and `kanban_request_review` in configured workers
where the plugin is enabled. It does not intercept administrative CLI, API
or dashboard transitions, or protect against removal of the plugin.

Hermes sets a claimed card to `running` in both lanes. The plugin uses the
worker's pinned database, task, run and claim identifiers to read the exact
claim event in read-only mode. This SQLite schema is specific to Hermes
v1.0.4; re-run the contract checks before upgrading Hermes. An unverifiable
claim or a policy error yields a veto for a governed worker.

## Test

```sh
python -m unittest discover -s tests -v
coverage run -m unittest discover -s tests -v
coverage report
```

Licensed under Apache-2.0. Not affiliated with or endorsed by Nous Research.
