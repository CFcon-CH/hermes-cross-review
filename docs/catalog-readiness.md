# Hermes Market readiness: Hermes Cross Review

**Decision: hold submission.** This is a documentation and metadata draft in the plugin repository, not a Market listing, approval, or release. Package validation is not a substitute for policy review.

Policy and schema checked against the [Hermes plugin catalog README at the inspected source revision](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/plugin-catalog/README.md). Recheck both before any future submission.

## Admission checks

| Rules | Assessment |
| --- | --- |
| 1–5: submission and exact pins | No submission or publication. Only a repository owner or major contributor, or an upstream maintainer during a curated sweep, should submit. The draft deliberately has no usable pin. Each later pin change needs its own reviewed PR. No self-updater found. |
| 6: declared capabilities | The code registers one tool (`cross_review_kanban_unblock`) and four hooks (`pre_tool_call`, `kanban_task_claimed`, `kanban_task_blocked`, `kanban_task_completed`). No middleware or plugin-required environment secrets. Built-in tools called or mentioned by the workflow are not tools provided by this plugin. The isolated `hermes plugins validate --json` registration probe agrees with the manifest; the draft matches the manifest for all four capability lists. |
| 7–8: install scanner and Desktop SDK | Validation passed with `caution` for a `context_exfil` match in the README's disclosure prose, not executable instructions. The baseline scan was `safe`. No Desktop renderer component. Review findings at the exact release pin under rule 7; this draft adds no maintainer-only scan exceptions. |
| 9: public surfaces | **Readiness blocker.** No core rebinds detected, but the validator reports private Hermes imports. The implementation also reads and mutates internal Kanban SQLite tables. See below. |
| 10: dependencies | No additional Python runtime dependencies declared. Repeat the catalog's validation procedure, including `--install-deps`, on the exact release candidate in a disposable environment. |
| 11: credential handling | **No direct credential-store blocker found.** No plugin keys, OAuth client, token handling, or direct credential reads identified. Worker context variables are not secret injection. See below. |
| 12: approvals and unattended runs | The no-change check invokes bounded, local read-only Git subprocesses without a shell. Review subprocess policy for the release pin. The plugin also exposes a scoped release tool because native `kanban_unblock` is orchestrator-only on the tested release. Have maintainers review that authorization design separately; see below. |
| 13: disclosure | The [README disclosure](../README.md#privacy-and-data-flow) covers the current implementation. Carry the material disclosures into any future PR description and update them for the final pin. No PR description was submitted. |
| 14: compatibility and version | `>=1.0.4` and `1.1.0` match the manifest. Re-run the Windows package validator and offline worker probe at the final release pin. Windows is the only platform claimed in the draft; Linux unit CI is not evidence of native worker behavior there. Neither the floor nor an in-process registration probe proves host-isolated enforcement. |
| 15–20: package eligibility | Independent Kanban workflow plugin, not a skin or bundled plugin fork. No compiled payload, password-manager backend, infringing-media feature, or token promotion found. Recheck catalog name and lineage at release. Review the German stock title and repeat notice for an English-first experience, particularly if considered for a curated sweep. Both are configurable; this draft does not change the defaults. |

## Rule 9: private host integration and profile isolation

[Review enforcement](../cross_review/__init__.py) imports `hermes_cli.profiles.current_profile_name` and opens the worker-pinned board database read-only to identify the exact claimed run. [Second opinions](../cross_review/second_opinion.py) import `agent.delegation_context.owned_kanban_task`, `hermes_cli.kanban_db`, and `hermes_cli.kanban_db_connect`, query internal tables, and use Hermes helpers plus SQL writes and connection-local temporary triggers for guarded transitions. There is no in-place core override, but there is a tight dependency on private host internals. Seek documented worker identity, claim, and scoped board action surfaces before proposing admission, or defer the unsupported integration. No runtime refactor was done here.

The validator's host-readiness hint is informational. The tested policy path runs with `plugins.isolation: in_process`, which changes execution for the whole profile. It is not evidence that the review veto works under plugin-host isolation.

## Rule 11: plugin credentials versus worker context

The code reads `HERMES_PROFILE` and Hermes-provided board, task, run, tenant, database path and claim-lock metadata to identify and check the active worker. These local values are not third-party API credentials or user-provisioned `requires_env` entries. No `.env`, `auth.json`, vendor login, keychain, or other credential-file access is present in the plugin paths. It does not request, acquire, refresh, persist, or pass provider tokens. Inference is delegated by a Hermes worker using Hermes's normal provider routing and credential handling. That remains an indirect disclosure even though the plugin itself has no provider credential.

Keep `requires_env` empty while no plugin secrets are needed. If this changes, declared environment or schema secrets must resolve through `agent.secret_scope.get_secret`; subscription and third-party OAuth requests belong on the appropriate Hermes-owned authenticated request path (`credentialed_provider_request`, with `requires_auth` or a manifest `oauth:` client as applicable), not direct credential-store access.

## Rules 12 and 13: authorization and release disclosures

- The release handler is argument-free and checks a genuine active `default` opinion claim and the exact still-current source blockade inside the write. It is not the native operator tool. Because the worker invokes a plugin path to a normally operator-only transition, obtain an explicit maintainer decision on that design. The recommendation-before-release instruction is procedural: the database transition does not check whether a recommendation exists. Do not present that instruction as an approval gate.
- State in any release review that GitHub serves installation artifacts, the plugin opens no direct network connections, and Hermes can send ordinary builder and reviewer task context to their configured model providers or endpoints. Disclose the two second-opinion destinations separately: the `default` worker's configured model provider or endpoint can receive the opinion card body, including the selected, redacted source-card context, in the worker's ordinary model prompt even if no delegation call succeeds. Separately configured delegation providers or endpoints can receive the context the worker includes in its delegation prompts. Document the actual deployment's routes; a local board does not imply local-only processing. The wake list has defaults; an empty list disables the opinion path.
- Disclose the reads outside the plugin directory, including profile settings, worker metadata, board SQLite, workspace Git state, and the Budget Guard status tool. State what is retained on the board: selected redacted context and handoff summary, audit and repeat comments, scheduled deadlines, recommendations, archived scratch cards and deduplication state. Redaction does not guarantee that a title, reason or summary contains no sensitive material. The plugin starts no shell, stores no credentials, and runs no persistent service or telemetry.

## Before proposing a listing

1. Resolve the private API and scoped-release questions. Recheck material disclosures and test the supported native worker paths in disposable profiles at the intended Hermes floor and on each claimed platform.
2. Produce `assets/banner.png` from the [banner brief](banner-prompt.md) in a later change. Verify it is 1200 × 600. Substitute the same full lowercase 40-hex release SHA for both placeholders in the [catalog draft](catalog-entry.yaml), and verify the pinned README and raw GitHub image resolve. The draft is intentionally not submission-ready with placeholders in place.
3. Re-run native registration, capability comparison and catalog scanning at the exact pin. Only with separate authorization should an eligible submitter take that pin and the disclosure lines to upstream human review. The Market page is generated from a merged catalog entry, not by adding files to this repo.
