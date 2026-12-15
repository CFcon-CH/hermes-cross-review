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

Set `plugins.isolation` to `in_process` in each governed profile:

```sh
hermes config set plugins.isolation in_process
```

This is a profile-wide setting, not a per-plugin override. Review its impact
on other Python plugins before applying it. Restart the profile's worker
runtime or start a fresh worker attempt to pick up installation or setting
changes. There are no additional Python runtime dependencies.

Before relying on the policy, use a disposable board to verify each governed
profile (including additions): its worker must be denied direct completion and
a wrong or omitted reviewer, and must be able to hand off to the configured
peer. Verify that the peer can approve or request changes. A governed peer
must also be denied a second handoff from its review run. Use unused test
cards with no skip entries. `hermes plugins validate` checks the plugin
package, but does not prove that a Kanban worker enforces the policy.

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
it back with `kanban_request_changes`. The builder rule does not apply to those
native verdicts. A governed reviewer cannot hand off the card for another
review from that review run. A reopened card needs a new review for the new
build.

## Configure

In each governed profile's `config.yaml`, use the standard plugin settings
namespace. `reviewers` adds or overrides entries in the built-in map. Use
lowercase Hermes profile IDs without surrounding whitespace. An invalid casing
or padding in the reviewer value, or a reviewer equal to the builder, blocks
builder completion and handoff until corrected. Set the same policy across
governed profiles and ensure each configured peer actually uses a different
model. Unmapped profiles are not governed.

```yaml
plugins:
  isolation: in_process
  entries:
    hermes-cross-review:
      settings:
        reviewers:
          extra-code-profile: claude-engineering
        skip_cards:
          - default/t_example
```

`skip_cards` defaults to an empty list. An operator may add an exact
`board/task-id` for a non-code card. Before allowing an attempt under that
exception, the plugin records the authorization with `kanban_comment`. The
comment does not imply the transition succeeded. An audit failure vetoes the
action. A worker-supplied metadata field cannot grant an exception. Remove
temporary entries once they are no longer needed.

## Enforcement scope

This is a worker tool policy, not a board-wide access control system. It
applies to `kanban_complete` and `kanban_request_review` in configured workers
where the plugin is enabled. It does not intercept administrative CLI, API
or dashboard transitions, or protect against removal of the plugin.

Hermes sets a claimed card to `running` in both lanes. The plugin uses the
worker's pinned database, task, run and claim identifiers to read the exact
claim event in read-only mode. This SQLite schema is specific to Hermes
v1.0.4; re-run the contract checks before upgrading Hermes. Fail-closed behavior
is limited to policy errors handled by the active hook for governed workers.
Hermes itself does not veto on an unhandled hook exception or a missing hook.

Once the hook has read an explicit reviewer entry, it requires that entry
for the lifetime of the hook. If a later read fails or the entry disappears,
the builder cannot finish or hand off until a valid entry is readable again.
A built-in profile does not fall back to its default peer after losing an
observed override, and an additional profile does not become ungoverned.
Start a fresh worker to apply an intentional removal. If Hermes returns
missing settings before the hook sees the entry, the hook cannot distinguish
that from an unconfigured start: it uses the built-in defaults and leaves
additional profiles ungoverned. Verify configuration and the disposable-board
checks above before dispatching production work with custom mappings.

## Test

```sh
python -m unittest discover -s tests -v
coverage run -m unittest discover -s tests -v
coverage report
```

Licensed under Apache-2.0. Not affiliated with or endorsed by Nous Research.
