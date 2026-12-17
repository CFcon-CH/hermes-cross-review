# Hermes Cross Review

The agent that builds a change should not be the one that signs it off. Hermes Cross Review routes configured Kanban builders to a named peer on the **same card**. It can also queue a separate, board-local second opinion when an eligible builder gets stuck. Neither feature publishes a code review to a repository.

## Before you install

- The tested Hermes Agent version and minimum declared version are **1.0.4**. The plugin uses that version's internal Kanban APIs and reads and writes its local SQLite board. Retest before upgrading; the version floor is not a promise that every later release works.
- Use Hermes Kanban with separate builder and reviewer profiles. Configure the peers to use different models yourself: the plugin verifies profile routing, not model independence.
- The guard needs **in-process** plugin execution in participating profiles. There are no extra Python dependencies. The second-opinion workflow additionally needs a `default` Kanban worker with `delegate_task`, Kanban comment access, the `cross-review` toolset and the configured delegation options.

## Set it up

This is a source install, not a Hermes Market listing. Select each participating builder and reviewer profile (including reviewer-only profiles) and, if using second opinions, `default`. In each selected profile, replace the pin below with an approved full commit SHA before running the commands:

```sh
hermes plugins install https://github.com/CFcon-CH/hermes-cross-review --ref '<approved-commit-sha>' --enable
hermes config set plugins.isolation in_process
```

`plugins.isolation` applies to the entire profile, not just this plugin. Review the impact on the other loaded plugins before changing it. Start a fresh worker after installing or changing settings. Verify on a disposable board that the builder cannot complete directly or hand off to the wrong reviewer, the mapped peer can approve or request changes but cannot hand off again, and any enabled second-opinion worker has only the intended release scope. Package validation does not test worker enforcement.

## Same-card review

A builder ends code work with `kanban_request_review`, naming its configured `reviewer` and supplying the summary and verification evidence. Hermes rejects a missing or incorrect reviewer rather than silently substituting one. The peer uses `kanban_complete` to approve or `kanban_request_changes` to return the work. A reopened build needs a fresh review. A profile used only as a reviewer does not acquire a builder requirement.

At review handoff, the plugin clears any model and provider pinned to the card and records the change in a board comment. The reviewer runs on its own profile model instead of inheriting the builder's pin.

Use the following structure in each participating profile's `config.yaml`; the profile names and card reference here are examples:

```yaml
plugins:
  isolation: in_process
  entries:
    hermes-cross-review:
      settings:
        reviewers:
          example-builder: example-reviewer
        skip_cards: []
        second_opinion_builders: []
```

- **`reviewers`** adds to or overrides the [built-in map](cross_review/__init__.py). Use the same map across participating profiles. Use lowercase profile IDs with no surrounding whitespace; a noncanonical builder alias or an invalid or self-reviewing peer blocks that builder. Removing an explicit mapping the running hook already saw does not silently restore a default or remove enforcement. Restart the worker after an intentional removal. At startup a missing custom entry is indistinguishable from no configuration, so test custom mappings before dispatching work.
- **`skip_cards`** defaults to `[]`. An operator can add an exact `board/task-id` such as `default/t_example` for a non-code card. Direct completion is permitted only after `kanban_comment` records the authorization; a failed audit vetoes the attempt. The comment is not evidence that completion succeeded. A normal review request still needs its mapped peer. Worker metadata cannot grant a skip. Remove temporary entries when no longer needed.

**Scope:** This is a tool guard, not board access control. It governs the active worker's relevant `kanban_complete` and `kanban_request_review` calls, and rejects explicit out-of-worker calls to those tools for governed profiles (or when the active profile cannot be resolved). An absent hook or unhandled hook exception is not a Hermes veto. CLI, API and dashboard administration are outside this guard.

## Second opinions on blocked cards

The [built-in wake list](cross_review/second_opinion_config.py) is separate from the reviewer map. Set `second_opinion_builders: []` to turn it off, or use a list of eligible profile IDs to replace the defaults. On the first qualifying worker block the plugin creates one ready scratch card on that board for `default`. Operator blocks do not wake it, and there is no backfill for cards already blocked or transitions that emit no hook.

The scratch card directs its worker to delegate, comment a recommendation on the original card, invoke the argument-free `cross_review_kanban_unblock`, and finish the scratch card. It instructs the worker to leave the original blocked if there is no recommendation; the release tool validates the active scratch claim and the exact original block episode, not the content or presence of a recommendation. Completed scratch cards are archived. Later blocks add an operator-facing board comment instead of starting another opinion; a repeat caught by Hermes's block-loop handling may be parked as `blocked`. Keep archived opinions for deduplication.

| Setting | Meaning |
| --- | --- |
| `second_opinion_primary_model` | Delegation option for the first opinion; defaults to `fable`. |
| `second_opinion_secondary_model` | Additional delegation option for important decisions; defaults to `astra`. The option names aren't fixed provider endpoints. |
| `second_opinion_title` | Scratch-card title template, with optional `{task_id}`. |
| `second_opinion_repeat_notice` | Repeat-block comment text, before the appended episode ID. The stock title and notice are in German; override both with your own English text if needed. |

For the opinion worker, enable the `delegation` and `cross-review` toolsets as well as the Kanban tools it needs. The release tool is exposed only for a matching active `default` scratch claim. It is not a general-purpose unblock tool.

## Privacy and data flow

- **Network destinations:** The source-install command retrieves the repository from GitHub. The plugin itself opens no network connections, sends no telemetry, starts no shell commands and runs no background service. Hermes can send normal builder and reviewer task context to the model providers or endpoints configured for those profiles. For second opinions there are two separate destinations:
  1. When Hermes runs the opinion card, the configured model provider or endpoint for the `default` worker can receive the card body, including the selected, redacted source-card context, as part of the worker's normal model prompt. This can happen even if no delegation call succeeds.
  2. When the worker delegates, the separately configured providers or endpoints for the delegation options can receive whatever context the worker includes in its delegation prompts.

  There is no plugin-owned inference endpoint. Check each route and its retention policy before enabling second opinions on sensitive boards.
- **Reads and writes:** The plugin reads Hermes profile settings, local worker identity/claim environment metadata and the board's SQLite database outside the plugin directory. It reads the current claim and task/block/run metadata and prior handoff summaries. It uses Hermes's redactor on the selected JSON context copied to the opinion card: board, task ID, title, assignee, reason and last handoff (or result fallback), not a blanket copy of the source task body. Redaction is not a guarantee that those fields are safe to send. Restrict access to the board and share only necessary context with delegated models.
- **Persistence:** Settings live in the selected Hermes profiles. The board keeps skip audits, repeat-block comments and events, the scratch card and its deduplication marker, and recommendations written by the opinion worker. The plugin can also change the original block state and archive its own opinion cards. Archiving is not deletion. The plugin creates no separate data store; Hermes's usual session and log retention can still apply.
- **Identities and credentials:** The policy uses local Hermes profile and worker claim identities; `default` executes opinion work, and the plugin marks the records it creates. It requests no API keys or OAuth grants, reads no credential stores and does not store tokens. Any credentials for model calls or installation belong to the Hermes provider setup or Git client, not to the plugin.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Builder can complete without review | Check the installed and enabled plugin in the actual worker profile, its `in_process` setting, a fresh worker attempt and the intended builder mapping. Verify in a worker, not through administrative CLI/API calls. |
| Correct peer is rejected or the claim cannot be verified | Check exact lowercase profile IDs, the same map in each profile, and that the worker owns the active card and board. Confirm Hermes 1.0.4 or rerun the native probe against your installed version. |
| Non-code exception does not work | Check the exact board/card pair and whether the audit comment could be recorded. An audit does not authorize a different card. |
| No second opinion, or the release tool is missing | Check the wake list, a qualifying worker-originated transition, the `default` worker, its toolsets and delegation options. A retry may already have an archived opinion. A stale or superseded claim cannot release a newer blockade. Check the worker logs for hook failures. |

## Tests and license

```sh
python -B -m unittest discover -s tests -v
coverage run -m unittest discover -s tests -v
coverage report
```

For the offline worker contract probe, put the Hermes **1.0.4** source on `PYTHONPATH` and run `python -B tests/native_hermes_104.py` in that source's Python environment. The probe uses a disposable profile and board, not a gateway or a model.

[Apache-2.0](LICENSE). Not affiliated with or endorsed by Nous Research.
