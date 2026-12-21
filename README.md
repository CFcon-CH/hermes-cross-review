# Hermes Cross Review

The agent that builds a change should not be the one that signs it off. Hermes Cross Review routes configured Kanban builders to a named peer on the **same card**. It can also queue a separate, board-local second opinion when an eligible builder gets stuck. Neither feature publishes a code review to a repository.

## Before you install

- The minimum Hermes Agent version is **1.0.4**. The plugin uses internal Kanban APIs and reads and writes the local SQLite board. Retest before upgrading. Put Git on the worker's and the dispatcher's PATH if they need to qualify detached checkouts for direct completion.
- Use Hermes Kanban with separate builder and reviewer profiles. Configure the peers to use different models yourself: the plugin verifies profile routing, not model independence.
- The guard needs **in-process** plugin execution in participating profiles. There are no extra Python dependencies. The second-opinion workflow additionally needs a `default` Kanban worker with `delegate_task`, Kanban comment access, the `cross-review` toolset and the configured delegation options.

## Set it up

This is a source install, not a Hermes Market listing. Select each participating builder and reviewer profile (including reviewer-only profiles), the dispatcher's profile if any card should qualify for the no-change exception to direct completion (whether its workspace is a plain directory or a Git checkout), and, if using second opinions, `default`. In each selected profile, replace the pin below with an approved full commit SHA before running the commands:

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
        review_holds: {}
        second_opinion_builders: []
```

- **`reviewers`** adds to or overrides the [built-in map](cross_review/__init__.py). Use the same map across participating profiles. Use lowercase profile IDs with no surrounding whitespace; a noncanonical builder alias or an invalid or self-reviewing peer blocks that builder. Removing an explicit mapping the running hook already saw does not silently restore a default or remove enforcement. Restart the worker after an intentional removal. At startup a missing custom entry is indistinguishable from no configuration, so test custom mappings before dispatching work.
- **`skip_cards`** defaults to `[]`. An operator can add an exact `board/task-id` such as `default/t_example` for a non-code card. Direct completion is permitted only after `kanban_comment` records the authorization; a failed audit vetoes the attempt. The comment is not evidence that completion succeeded. A normal review request still needs its mapped peer. Worker metadata cannot grant a skip. Remove temporary entries when no longer needed.

### Direct completion with no code changes

Without a `skip_cards` entry, a builder may complete directly when the claimed card has no branch or project binding, no worktree workspace kind, and no publication contract (absent or `local-only`). A recognized PR/MR URL or publication metadata in the card, its comments, its run history, or the completion request requires review. The board's recorded workspace must be an absolute path, with `~` expanded as Hermes does, to an empty directory outside Git or a clean detached checkout whose commit is contained in a locally known remote-tracking branch. The plugin records a baseline when the dispatcher claims the card's first run, before the worker starts, and stores it in a plugin-owned table on the board. For a Git checkout it holds, for the checkout and each of its submodules, HEAD and whether it is detached, every ref (including stashes and remote-tracking branches) and the object store's counts, and whether all of them were clean with a detached HEAD that a remote-tracking branch contains. For a plain directory it records whether the directory was empty and outside Git. A directory that does not exist yet counts as empty, because Hermes creates it after the claim; for a fresh scratch card the plugin uses the path Hermes will create under the board's scratch workspace root. Completion requires the same workspace, of the same kind (Git checkout or plain directory) and in the same state, and a workspace that was already clean or empty at the claim. So a commit, a pushed or deleted branch, a stash, even a dropped one, the removal of a change that existed at the claim, a directory emptied during the card or a checkout that stopped being one needs review regardless of its date. Without a baseline (the plugin was not loaded in the dispatcher, the card had an earlier run, or an older plugin version recorded no baseline or one without the clean state), the card needs review. Staged, unstaged, untracked and ignored files, and files hidden by the assume-unchanged or skip-worktree index flags or marked intent-to-add (even unchanged ones), count as changes for this check, in the checkout and in every submodule, nested ones included; so does a submodule checked out at another commit than its superproject records. A submodule that is not checked out cannot be read, a submodule path that is a symbolic link, junction or other reparse point is not the submodule even if it leads to a matching checkout, an untracked directory that Git cannot read may hide files, a split index does not hold its entries itself, a sparse index holds directories in place of entries, and a checkout whose `core.worktree` points Git at another folder is not the recorded workspace, so their cards need review. The plugin never runs a Git command that can run a filter driver's command (for example Git LFS), such as status, diff or checkout. It reads each checkout once per claim and once per completion, only with commands that read the index, refs and objects (`rev-parse`, `ls-files`, `ls-tree`, `for-each-ref`, `count-objects`), and hashes each tracked file's raw bytes itself, in chunks, as `git hash-object --no-filters` would. It also reads the index file itself (versions 2 to 4) for the extended flags, such as intent-to-add, that `ls-files` does not show, and requires it to hold exactly the entries that `ls-files` lists. An index that Git would not read as written is no evidence, and the checkout counts as not clean: a trailing checksum (SHA-1 or SHA-256, by the repository's object format) that does not match the content, including the zero checksum that `index.skipHash` (part of `feature.manyFiles`) writes, an entry or extension out of bounds, entry padding that is not NUL, a version 4 path that strips more than the previous path, a duplicate entry (the same path and stage), or a required extension (one whose signature does not start with a capital letter), such as the `link` of a split index or the `sdir` of a sparse index. Clean means: the index matches HEAD's tree, every tracked file's raw content, symbolic link target and executable bit match its index entry, and there are no untracked or ignored files. No filter, attribute or line-ending conversion is applied, so a file that would need one to match its index entry (for example a smudged Git LFS file, or text checked out with CRLF line endings through `core.autocrlf`) counts as a change and its card needs review; a configured filter driver whose files hold exactly their indexed content does not prevent the exception. On Windows, the executable bit comes from the index, as Git for Windows does not record it. A checkout whose index lists a symbolic link (mode 120000), in the checkout or a submodule, needs review on Windows whatever `core.symlinks` says: without it, Git for Windows checks the link out as a placeholder file holding the target; with it, Git counts a regular file in the link's place as a change of type even if it holds the target; the plugin does not read the setting and cannot tell a placeholder from such a file. Missing or unreadable evidence does not grant the exception. Known limit: the evidence comes from several Git commands and file reads, not from one atomic snapshot, so it assumes that no other process writes to the workspace while the claim or completion hook reads it. The plugin audits the allowed attempt on the board before letting Hermes complete it.

This check is deliberately fail-closed. A local baseline cannot prove who changed the repository in between, so ref or object changes by other processes during the card (a fetch, another worktree, an operator commit) also make read-only work need review. So does any Git error, timeout or other unclear evidence. The plugin does not try to tell these cases apart. It never blocks such a card: it vetoes `kanban_complete` and tells the worker to hand off with `kanban_request_review`, so the card takes the normal review path. The cost is an occasional review of work that changed nothing.

This is a local check, not proof of what happened in another checkout or forge. A clean checkout on a named branch, a read-only report that links to a PR, or a non-Git directory with files still needs review unless the operator explicitly authorizes the exception with `skip_cards`.

### Parking a held review route

On a valid `kanban_request_review` to the mapped peer, the plugin reads Budget Guard's cache-only `budget_status` tool in the builder's runtime. Enable Budget Guard there and map the reviewer profile to its runtime in Budget Guard's `profiles` setting. A `critical` or `exhausted` state of the reviewer profile defers the handoff until that profile's `resets_at` in Budget Guard's `profile_details`. Budget Guard resolves the reviewer's model and that reset from its own settings, so both plugins agree on the effective model; cross-review does not read the Hermes configuration for this. Without a known future reset, including with an older Budget Guard that reports no `profile_details` or with malformed or out-of-range details, the card is parked for one hour, or until a later operator hold, and then retries. The builder's own budget is not used to park a review. Without a usable automatic reading, an operator can set a hold with **`review_holds`**, mapping exact `board/reviewer` IDs to their budget reset, for example `{"engineering/example-reviewer": "2026-12-28T11:00:00+01:00"}`. Quote the timestamp in YAML. Expired holds are ignored; if both sources provide a deadline, the later one applies. An unavailable Budget Guard tool is not by itself a hold. A Hermes configuration outage (`ConfigBackendUnavailable`, a `SystemExit` subclass) in any host call the plugin makes is contained like any other dependency error and fails closed; a plain `SystemExit` from a host shutdown still propagates. While the `reviewers` setting is unreadable or malformed (not a mapping), every profile is treated as governed, so a configured builder is never released by an outage or a broken setting, even at worker start. Until it is fixed, `kanban_complete` and `kanban_request_review` are blocked for every worker outside a review run; reviewers can still issue their verdicts.

The plugin calls native `kanban_schedule` with `until`, rather than `kanban_block`. Hermes ends the builder run as `scheduled` and returns the card to the normal queue at the deadline; the builder then retries the review request. Parking leaves the reviewer assignment and the builder's model pins unchanged. A native refusal (for example, on a goal-mode card) vetoes the review request without moving the card to `blocked` or parking it indefinitely.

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

- **Network destinations:** The source-install command retrieves the repository from GitHub. The plugin itself opens no network connections, sends no telemetry and runs no background service. It invokes local, read-only Git commands (without a shell or fetch) for detached-checkout checks, none of which can run a configured filter driver. Hermes can send normal builder and reviewer task context to the model providers or endpoints configured for those profiles. For second opinions there are two separate destinations:
  1. When Hermes runs the opinion card, the configured model provider or endpoint for the `default` worker can receive the card body, including the selected, redacted source-card context, as part of the worker's normal model prompt. This can happen even if no delegation call succeeds.
  2. When the worker delegates, the separately configured providers or endpoints for the delegation options can receive whatever context the worker includes in its delegation prompts.

  There is no plugin-owned inference endpoint. Check each route and its retention policy before enabling second opinions on sensitive boards.
- **Reads and writes:** The plugin reads Hermes profile settings, local worker identity/claim metadata and the board's SQLite database. No-change checks also read the card's comments, run metadata, and workspace state. Review parking reads the cache-only Budget Guard result and uses the native schedule tool to persist the reset deadline. The plugin uses Hermes's redactor on the selected JSON context copied to the opinion card: board, task ID, title, assignee, reason and last handoff (or result fallback), not a blanket copy of the source task body. Redaction is not a guarantee that those fields are safe to send. Restrict access to the board and share only necessary context with delegated models.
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
