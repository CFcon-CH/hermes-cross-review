# Hermes Cross Review

Require independent review before a Kanban code worker can complete its card.
The plugin uses Hermes Agent's native same-card review lane. For a blocked
builder it can also queue a separate second opinion. The plugin itself does
not call a model.

## Install

Requires Hermes Agent v1.0.4. After rollout approval, install and enable the
plugin in every builder, every review target (including reviewer-only profiles),
and `default`. Run the following with each of those profiles selected. Prefer
pinning an approved revision with `--ref <commit-sha>` for production.

```sh
hermes plugins install https://github.com/CFcon-CH/hermes-cross-review --enable
```

Set `plugins.isolation` to `in_process` in each participating profile:

```sh
hermes config set plugins.isolation in_process
```

This is a profile-wide setting, not a per-plugin override. Review its impact
on other Python plugins before applying it. Restart the profile's worker
runtime or start a fresh worker attempt to pick up installation or setting
changes. There are no additional Python runtime dependencies.

Before dispatching production work, verify on a disposable board that each
builder (including additions) is denied direct completion and handoffs with a
missing or wrong reviewer, but can hand off to its configured peer. For every
review target, including reviewer-only profiles, verify in a fresh review worker
that it can approve or request changes but cannot hand the card off again.
Use test cards with no skip entries. `hermes plugins validate` checks the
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
native verdicts. A configured reviewer cannot hand off the card for another
review from that review run. A reopened card needs a new review for the new
build.

## Configure

In each participating profile's `config.yaml`, use the standard plugin settings
namespace. `reviewers` adds or overrides entries in the built-in map. Use
lowercase Hermes profile IDs without surrounding whitespace for both keys and
values. A case or whitespace variant of a builder key blocks that builder's
completion and handoff, even if the canonical key is also present. A reviewer
value with invalid casing or padding, or a reviewer equal to the builder, also
blocks those actions until corrected. Set the same `reviewers` map
in every builder and every review target, and ensure each configured peer uses
a different model from its builder. A profile listed only as a reviewer is
subject to the reviewer rule on review runs but does not gain a builder review
requirement. Profiles absent from both roles are not governed.

```yaml
plugins:
  isolation: in_process
  entries:
    hermes-cross-review:
      settings:
        reviewers:
          extra-code-profile: extra-review-profile
        skip_cards:
          - default/t_example
```

`skip_cards` defaults to an empty list. An operator may add an exact
`board/task-id` for a non-code card. This permits direct `kanban_complete`
only after the plugin records the authorization with `kanban_comment`. The
comment does not imply the transition succeeded. An audit failure vetoes
completion. If the builder requests review instead, the normal reviewer mapping
still applies and no exception is audited. A worker-supplied metadata field
cannot grant an exception. Remove temporary entries once they are no longer needed.

## Enforcement scope

This is a tool policy, not board-wide access control. Builder and reviewer
profiles governed by the plugin cannot use `kanban_complete` or
`kanban_request_review` with an explicit `task_id` outside a Kanban worker,
even if their profile enables the `kanban` toolset. The wake allowlist also
counts as governed for these nonworker calls. If Hermes cannot resolve the active
profile, the hook denies explicit lifecycle calls outside a worker. The plugin does not veto
administrative CLI, API or dashboard transitions, or protect against its removal.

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
observed override, and an additional builder does not become ungoverned.
A reviewer-only profile the hook has already observed remains subject to the
reviewer rule even if its entry disappears during the worker run.
Start a fresh worker to apply an intentional removal. If Hermes returns
missing settings before the hook sees the entry, the hook cannot distinguish
that from an unconfigured start: it uses the built-in defaults and leaves
additional profiles ungoverned. Verify configuration and the disposable-board
checks above before dispatching production work with custom mappings.

## Second opinions for blocked builders

`second_opinion_builders` defaults to `claude-engineering`,
`codex-engineering-qa`, `basalt-local`, `basalt-qwen4`, and `omlx-local`.
Set it under `plugins.entries.hermes-cross-review.settings` to replace that
list (`[]` disables wakeups). Invalid entries are ignored. It is independent
of the same-card reviewer map. The same settings support
`second_opinion_primary_model` and `second_opinion_secondary_model` (delegation
option names), `second_opinion_title` (with `{task_id}`), and
`second_opinion_repeat_notice` (the text before the appended episode ID).

On the post-commit `kanban_task_blocked` hook, a block from an eligible builder's
own worker run on its pinned board gets one
board-local scratch card, **Zweitmeinung zu <id>**, assigned directly to `default`
in `ready`. The card includes the original context and the last available run
handoff. It has no dependency edges, creator-task inheritance, gateway
subscription, or origin session. The worker uses `delegate_task` with
`option: fable` (also `option: astra` for important cases), records a recommendation
with `kanban_comment`, releases the original blockade, and completes its own card.
Operator blocks, including explicit cross-board blocks, do not start a second
opinion, even when Hermes records a run ID for them. The worker may comment on
the original card but cannot target it with `kanban_complete` or
`kanban_request_review`. The completion hook archives authentic opinion cards
automatically; tenant and key alone are not sufficient without the plugin creator.

On `default`, make `delegate_task` and the `cross-review` plugin toolset available
to Kanban workers, and configure the delegation backend to offer both routes.
Hermes 1.0.4 restricts native `kanban_unblock` to orchestrator sessions. Instead,
the worker uses `cross_review_kanban_unblock` with no arguments. This calls the
same database transition but checks the active default claim and the original
blockade again inside the write; it cannot release a different or newer blockade.
The worker must not release the original card if it has no recommendation.

The archived card retains the idempotency record keyed by original task ID and
block event ID. Later blockades get one comment each routing them to cF, not a
second opinion or an external notification. Same-kind repeats that Hermes sends
to `triage` are parked as explicit `blocked` cards for cF; dependency waits are
unchanged. Do not hard-delete retained opinion cards if you want deduplication
to survive. The hooks are best effort: they log failures without undoing the
source transition. There is no backfill for missed hooks or already-blocked
cards. Hermes 1.0.4 paths that do not emit the lifecycle hooks (for example,
initially blocked creation or dispatcher failure parking) are not covered.

## Test

```sh
python -m unittest discover -s tests -v
coverage run -m unittest discover -s tests -v
coverage report
```

To check the pinned Hermes v1.0.4 contract with a disposable board and profile,
put the Hermes source checkout on `PYTHONPATH` and run
`python -B tests/native_hermes_104.py` using that checkout's Python environment.
The probe uses no model, gateway, or production board.

Licensed under Apache-2.0. Not affiliated with or endorsed by Nous Research.
