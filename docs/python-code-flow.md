# Python code flow and file reference

This guide explains the implemented Python application: how a ready Azure DevOps task becomes a module-only Terraform PR, which file owns each step, and how interrupted processing recovers.

The application uses **standard Azure Functions**, not Durable Functions or MCP. It never invokes Terraform, checks GitHub CI, applies infrastructure, merges PRs, or automatically closes Boards tasks. See the [deployment guide](../README.md) for the separate, Terraform-managed application deployment.

For a fresh Function App, Terraform first bootstraps the site and explicitly enables SCM publishing, then a second apply uploads the Python ZIP with `function_bootstrap_only = false`. Existing-app SCM 401 recovery is documented separately in that guide. GitHub/DevOps PATs are runtime integration credentials, not SCM publishing credentials.

## 1. Reading map

Start with the entry point, follow the coordinator, and then read the component responsible for the stage you need to understand.

| Python file | Main responsibility | Important entry points |
| --- | --- | --- |
| [function_app.py](../app/function_app.py) | Register triggers and construct the runtime dependency graph | `runtime`, `poll_boards`, `generate_terraform`, `report_failed_request` |
| [agent/__init__.py](../app/agent/__init__.py) | Describe the application package boundary | Package documentation |
| [config.py](../app/agent/config.py) | Read app settings, validate selectors/service-specific PATs, and identify administrator policy | `Settings.from_environment`, `Settings.policy_revision`, `is_module_directory_selector` |
| [models.py](../app/agent/models.py) | Define request/model/queue contracts and extract JSON from task descriptions | `WorkRequest`, `GenerationPlan`, `WorkItem.fingerprint`, `parse_request` |
| [service.py](../app/agent/service.py) | Pin request module revisions, coordinate stages, and classify outcomes | `Agent.poll`, `Agent.process`, `Agent._module_commit`, `Agent._process_owned`, `Agent.poison` |
| [boards.py](../app/agent/boards.py) | Authenticate with the DevOps PAT, read tasks, and post revision-aware outcomes | `Boards.ready_items`, `Boards.get`, `Boards.finish` |
| [storage.py](../app/agent/storage.py) | Coordinate ownership, queue delivery, checkpoints, and immutable artifacts | `Storage.schedule`, `Storage.claim`, `Storage.checkpoint`, `Storage.complete` |
| [catalog.py](../app/agent/catalog.py) | Resolve pinned module selectors and parse selected interfaces | `resolve_module_directories`, `build_catalog`, `module_source` |
| [planner.py](../app/agent/planner.py) | Request a typed composition from Foundry, without giving it tools | `Planner.compose`, `INSTRUCTIONS` |
| [render.py](../app/agent/render.py) | Enforce composition policy and construct native Terraform HCL | `render` |
| [workspace.py](../app/agent/workspace.py) | Inspect existing HCL and edit only authorized input/value spans | `Workspace.target_commit`, `Workspace.context`, `Workspace.apply` |
| [github.py](../app/agent/github.py) | Pin target snapshots and atomically publish file sets through the GitHub PAT | `Publisher.prepare`, `Publisher.publish`, `RepositorySnapshot` |
| [http.py](../app/agent/http.py) | Bound HTTP requests, classify failures, and consume JSON responses | `Http.request`, `json_object` |
| [errors.py](../app/agent/errors.py) | Separate rejected requests from retryable/permanent integration failures | `RejectedRequest`, `IntegrationError` |
| [test_agent.py](../tests/test_agent.py) | Test contracts, selector discovery/caching, catalog parsing, rendering, orchestration, and state ownership | Fixture builders and focused test groups |
| [test_publishing.py](../tests/test_publishing.py) | Test publication recovery, human-edit protection, PR reuse, and stream errors | `MemoryGitHub`, publication/download tests |

## 2. End-to-end call flow

```text
Functions host
  |
  +-- Timer: PollBoards
  |     poll_boards()
  |       -> runtime().poll()
  |           -> Boards.ready_items()
  |           -> WorkItem.has_tag() + fingerprint()
  |           -> Storage.schedule()
  |                -> conditional Table write
  |                -> base64-encoded Queue message
  |
  +-- Queue: GenerateTerraform
  |     generate_terraform()
  |       -> runtime().process(QueueMessage)
  |           -> Storage.claim()
  |           -> Agent._process_owned()
  |                -> re-read task and parse WorkRequest
  |                -> enforce repository/profile selection
  |                -> Publisher.prepare() -> pin/inspect target snapshot
  |                -> for updates, inspect explicitly authorized module labels
  |                -> resolve/reuse module SHA and checkpoint it
  |                -> load/build approved Catalog
  |                -> check explicitly required modules
  |                -> load cached plan or Planner.compose()
  |                -> render() -> matching HCL files or scoped existing-file edits
  |                -> persist accepted composition
  |                -> re-read request for changes
  |                -> Publisher.publish()
  |                -> persist PR URL
  |                -> Boards.finish()
  |                -> Storage.complete()
  |
  +-- Poison queue: ReportFailedRequest
        report_failed_request()
          -> runtime().poison(QueueMessage)
              -> acquire the same ownership gate
              -> report final failure to Boards
              -> complete the state record

After publication:
  GitHub workflows and humans own validation, planning, and review.
```

## 3. Startup: from tfvars to Python settings

Python does **not** open the platform-deployment tfvars file. Workload tfvars are separate files read from the selected target-repository snapshot when preparing an explicit update.

1. [Terraform configuration](../infra/function.tf) converts deployment variables into Function App settings and versioned Key Vault references.
2. The Azure platform resolves the separate GitHub and Azure DevOps PAT references using the Function App's configured managed identity.
3. A trigger calls `runtime`. Its `lru_cache` constructs one `Agent` and its clients per Python worker process.
4. `Settings.from_environment` reads those settings, checks the configured branch/optional commit/selectors/repositories/profiles, and loads the two service-specific opaque PAT values. Both fields are excluded from the dataclass representation.
5. `runtime` creates the managed-identity credential for Azure storage/model access, the shared HTTP gateway, the PAT-backed Boards client, and reader/publisher GitHub clients sharing only the GitHub PAT.

An unresolved Key Vault reference is an explicit configuration error, not a string sent to an API as a credential. Empty/multiline values or identical GitHub/DevOps values are rejected without echoing their contents. Tokens are not included in the model request or policy fingerprint.

The runtime cache is only a client/configuration optimization. Workers can restart; ownership and recovery evidence live in Table/Blob Storage rather than Python globals.

## 4. Polling, request identity, and scheduling

`Boards.ready_items` uses WIQL to find up to 50 project/type/tag candidates, ordered by change time, then batch-loads the fields needed for generation. The WIQL `CONTAINS` operator is broader than an exact tag match, so `Agent.poll` additionally calls `WorkItem.has_tag`.

All Boards calls use the dedicated `ADO_TOKEN` through HTTP Basic credentials formed from `:<PAT>` and base64-encoded for the HTTPS header. This is not a GitHub Bearer token or Azure Resource Manager credential. Authorization depends on an organization-scoped Work Items read/write PAT and the owner's actual project/area permissions; Terraform does not create an Azure DevOps identity/group or expand those permissions.

Two hashes identify the work:

- **Policy revision:** includes policy version, organization/project, request field, configured module branch or explicit commit, directory selectors, destination allowlist, and deployment profiles. Credential rotation is excluded.
- **Request fingerprint:** hashes the task ID, raw configured request-field text, and policy revision.

Task revision numbers, comments, and tags are not fingerprint inputs. Therefore the agent's own comment/tag updates do not manufacture a new request. Because raw request text is used, editing its formatting can still change its fingerprint.

The module SHA is checkpointed separately, not continuously added to the fingerprint. Creation retries keep their original snapshot when `main` moves; new/edited creation requests select the current head. Input updates preserve their selected modules' existing full pin. The target-repository source head is pinned independently before composition.

The queue message contains only:

```json
{
  "task_id": 123,
  "fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

The displayed hash is illustrative. Actual fingerprints are calculated by the application.

`Storage.schedule` first records `Queued` in Table Storage using a conditional write, then sends the message. These are **not one distributed transaction**. If the send fails after the row is saved, the poller can reschedule the stale queued record later.

## 5. Queue ownership and persistent state

The queue binding decodes base64 according to [host.json](../app/host.json). `QueueMessage` rejects malformed IDs/fingerprints, and `Storage.claim` decides whether the snapshot is still eligible.

Each task has one Table row:

- Partition key: a hash of the configured organization URL and project.
- Row key: task ID.
- `Fingerprint`: the snapshot currently represented by the row.
- `Owner` and `LeaseUntil`: an application-level ownership token/window.
- Azure ETag: the compare-and-swap condition for writes.

These are application leases, not Azure Table service locks. Two competing workers cannot both win the same ETag update. Stale, already completed, or currently leased messages yield no claim and do not enter generation.

The shipped host timeout is ten minutes; the ownership window is fifteen minutes. If a normal processing path completes, `Storage.complete` clears ownership. If processing exits without completion, the claim context releases ownership and leaves `Retrying`. If the host terminates the process before cleanup, the ownership timestamp eventually expires.

Useful record fields:

| Fields | Purpose |
| --- | --- |
| `Status`, `EnqueuedAt`, `CompletedAt`, `LastError` | Scheduling, reconciliation, and operational outcome |
| `ModuleFingerprint`, `ModuleCommit` | Bind the resolved full module SHA to its request snapshot before indexing |
| `Repository`, `Directory`, `Branch` | Identify the publication location across retries/changed requests |
| `Head` | Last checkpointed branch head |
| `PendingCommit` | Commit intended for a reference update whose result might be unknown |
| `SourceFingerprint`, `SourceHead`, `SourceApproved` | Pin and preflight the original target-repository snapshot; retries do not recompose against moved files |
| `FileHashes`, `ContentHash` | Per-file SHA-256 ownership proofs and a hash of the published file set; legacy single-file hashes remain usable for migration |
| `PublicationOperation` | Distinguish generated-stack ownership from permission to patch existing hand-written code |
| `PullRequestUrl` | Link saved after PR creation/reconciliation |

New fingerprints preserve publication evidence so the task's open PR can be reused. Do not edit these proofs manually to bypass human-change protection.

## 6. Parsing and authorizing the task

`Agent._process_owned` re-reads the task before expensive work. A different fingerprint or missing ready tag makes the message `Superseded`.

`parse_request` accepts:

- A direct JSON object.
- JSON wrapped by Boards rich-text HTML.
- One fenced JSON block.

It extracts HTML text without executing markup. The editor's `&nbsp;` indentation becomes U+00A0 during HTML decoding; `_normalize_html_json_whitespace` changes that character to an ASCII space only outside JSON strings. A quote/escape-aware linear scan preserves literal nonbreaking spaces, escaped quotes, and backslashes inside values. Fenced JSON is extracted before normalization so surrounding prose cannot affect string tracking.

Strict request fields still reject unknown properties, unsafe destination paths, and ambiguous capability lists. Syntax errors report the JSON parser's line/column after text extraction; schema errors report field names. Neither echoes supplied field values. The input-policy version advances with this interpretation change so old rejected outcomes are not reused when a user requeues the task.

The coordinator then checks:

1. The target repository is on the administrator allowlist.
2. The requested deployment profile exists.
3. Explicit module requirements do not include `modules/naming`; resource modules handle naming internally. Such a requirement receives `Needs information` before pinning or calling the model.
4. `target_directory` defaults to `"."`; explicit paths remain relative and protected. `operation` defaults to `create`; `update` requires unique, explicit `target_modules`.
5. Pin/inspect the target repository through `Publisher.prepare`. Creation requires empty or task-owned Terraform files. Updates parse the existing native HCL and verify their selected module sources.
6. For creation, resolve the configured branch/commit. For input updates, retain the existing targets' full module SHA; reject mixed commits or disagreement with an explicit administrator pin.
7. The catalog matches that pinned snapshot and configured selectors, and every explicit `required_module_paths` entry exists.

An explicit missing path stops processing **before a model call or branch creation**. A repository access/configuration failure instead becomes `Failed`; it must not be reported as proof that a module is missing.

## 7. Catalog loading and repository indexing

`Agent._catalog` uses this immutable artifact-key shape:

```text
v3/catalog/<resolved-commit>/<hash-of-configured-selectors>.json
```

Before catalog loading, `Agent._module_commit` reuses a saved SHA only when `ModuleFingerprint` matches the current request. Creation otherwise uses the optional `module_commit` override or calls `GitHub.branch_commit` for `module_branch` (default `main`). Input updates keep their existing full SHA, with an explicit administrator pin still enforced. The result is checkpointed. Invalid/inconsistent saved pins fail explicitly. Branch tracking for new stacks automatically trusts newly merged changes; protect that branch accordingly.

A cached catalog must deserialize, match the request's resolved commit, and contain only concrete module paths permitted by configured selectors. Every selector must match. Corrupt/mismatched artifacts fail rather than silently switching revisions. The v3 namespace also rebuilds catalogs with variable-sensitivity metadata for safe update context; the internal naming helper remains excluded.

On a cache miss, `build_catalog`:

1. Downloads the request's resolved commit using the shared GitHub PAT through the read-only client.
2. Checks compressed/uncompressed size, repository paths, links, and indexed-file sizes.
3. Reads relevant archive members into memory without extracting files onto disk.
4. Finds directories with their own `.tf`/`.tf.json` files and resolves configured exact paths or terminal `/*` selectors against those paths, then parses each selected directory.
5. Extracts variable names/types/defaults/validation/sensitivity metadata, output names, and parsed Terraform configuration metadata.
6. Adds bounded README context and returns the selectable module catalog.

The full catalog is cached independently of the size of one model prompt. Existing archive/file limits still bound indexing. Prompt budgeting belongs to `Planner`, not `build_catalog`, so a large approved inventory does not fail before request-specific selection.

`module_directories = ["modules/*"]` selects only immediate child directories containing Terraform definitions at that pinned commit. Wildcards are not recursive: `modules/group/internal` is not selected by `modules/*`. Automatic discovery excludes hidden path components and components named `example`, `examples`, `test`, or `tests`, case-insensitively. These exclusions concern wildcard discovery; exact administrator-selected directories retain their existing behavior.

The exact path `modules/naming` is additionally excluded from wildcard discovery and rejected as an explicit selector. It remains usable inside resource modules; declared naming inputs on those resource modules are indexed normally. No other module path or naming-related input is excluded.

`resolve_module_directories` validates each selector, expands matches, deduplicates overlaps, and sorts the final concrete paths for repeatable catalogs. Each wildcard must match even if another selector succeeds; otherwise an incorrect pattern could silently omit modules. Embedded/recursive glob syntax is rejected.

Only exact-selected or discovered directories are advertised as selectable modules. Dependencies inside those modules are not traversed or source-validated and do not automatically become selectable. They may use local paths, other Git repositories, or Terraform Registry modules; platform-module maintainers and GitHub workflows own their review and validation. Catalog caches store concrete paths; the same resolver verifies their selector scope without downloading the repository on each use. Wildcards/branch names never appear in generated module sources. Later `main` revisions affect new requests, not retries of a previously pinned snapshot.

A variable is required when its declaration has **no `default` key**; a declared null default is different from no default. Output names are recorded, not evaluated. Validation expressions/types are discovery metadata, not a substitute for Terraform semantic validation.

The shared `module_source` constructor produces the approved Git source and full SHA. Neither the work item nor the model can supply a replacement repository.

## 8. Foundry composition and controlled rendering

The composition artifact key is:

```text
v3/requests/<table-partition>/<task-id>/<request-fingerprint>/<target-source-head>/<module-commit>.json
```

A successful composition is keyed by request, target-repository source head, and module SHA. Reusing it avoids another model call and keeps retries tied to the same immutable code. Otherwise `Planner.compose` builds a bounded JSON input for the Azure OpenAI v1 Responses endpoint:

1. Use the complete approved interfaces; updates need only the explicitly authorized existing module paths. Preserve their existing, redacted target-module context.
2. Reduce optional README excerpts if necessary to meet the 160,000-character application input budget. Never truncate variable types, descriptions, defaults, validations, output names, or provider metadata.
3. If a create request still cannot fit, send a complete discovery index (all approved paths, input/output names, bounded README descriptions) using the strict `ModuleCandidates` schema. Validate candidate paths and retain every explicitly required path.
4. Send complete candidate interfaces and the full discovery index using `GenerationPlan`. Reject a composition that guesses an interface not provided. Candidate omission alone cannot produce a module-unavailable verdict; unresolved coverage requires clarification.
5. If required interfaces still exceed the budget even without README text, stop before composition and request smaller tasks, without publishing a partial solution.

Compaction and direct update scoping need no extra inference. Discovery adds one inference only for create contexts whose complete contracts cannot fit. Every input is checked against the same budget before HTTP:

- Managed identity authenticates inference.
- `GenerationPlan` supplies the strict output JSON schema.
- Instructions treat task/README content as data, not authority.
- No repository-writing tools are exposed.
- Conversation storage is disabled.
- For updates, declared sensitive inputs/variables are redacted. Model inputs describe current values but cannot authorize extra file or module changes.

The answer describes module instances, input assignments, capability coverage, unavailable capabilities, and any clarification needed. It is **not HCL or a Terraform execution plan**.

`render` then checks:

- Neither selected nor explicitly required root paths include `modules/naming`, even for cached compositions or legacy catalogs. It rejects rather than silently dropping a call that other inputs might reference.
- Every requested capability maps to existing selected instance names.
- Selected/explicitly required module paths are in the approved catalog.
- Inputs are declared, not duplicated, and do not replace module metaparameters such as `source` or `providers`.
- Required inputs exist and profile-controlled location/subscription/tags are respected.
- Output references name selected instances and declared catalog outputs, without cycles.

Input `value_json` values are decoded as literals. The only expression escape hatch is an application-defined marker:

```json
{
  "$module_output": {
    "module": "group",
    "output": "id"
  }
}
```

This is an illustrative instance/output pair. The renderer must find the real names in the selected composition/catalog before constructing a native HCL expression such as `module.ado_123_group.id`. Markers can be nested in objects/lists; references are not quoted string templates, so object/list-valued outputs retain their types.

Ordinary `${` and `%{` sequences are escaped so model-supplied strings stay literal. String/control-character escapes use HCL syntax, object keys are safely encoded, and dynamic attribute/output names must be HCL identifiers.

Creation emits `main.tf`, `variables.tf`, and `terraform.tfvars` with matching names. Configurable literals use `var.<name>`; references stay expressions and are never placed in tfvars. Primitive root types follow their literal values; containers use `any` so heterogeneous values retain their types and platform modules enforce the full constraints. Provider subscription is parameterized too; sources and version constraints stay constants as required by Terraform.

`Workspace` uses HCL parse-tree source positions for updates, not whole-file reconstruction or arbitrary model-written HCL. Selected module labels/sources stay unchanged. Only requested input expressions and their effective tfvars assignments are replaced. Existing variable names are reused when exclusive to that input; shared variables require clarification. Literal inputs receive matching declarations/values/references. Object patches merge literal existing entries, with an explicit `{"$remove": true}` entry marker for requested deletions; it is consumed internally, rejected elsewhere, and cannot remove required profile tags. Lists are replacements. Unsupported computed objects reject rather than silently dropping data. Existing module dependencies are retained except those in replaced inputs before new edges are checked.

Terraform's autoload order determines the effective assignment: `terraform.tfvars`, then lexical `*.auto.tfvars`. Only the effective value is edited. Module/variable declarations, comments, backend/provider settings, unrelated resources, files, and unchanged inputs survive. No module creation/deletion, source upgrade, or arbitrary resource/provider/backend edit is exposed by update mode. Selected modules must share a full approved-repository commit; JSON Terraform requires conversion before updates.

The accepted composition is persisted as internal JSON **after rendering succeeds and before publication**; that cache format does not determine the published files. Creation exposes no root for model-written resources, data sources, provisioners, or scripts; updates preserve existing unrelated blocks without giving the model permission to edit them.

These checks are construction/request guardrails. They do not execute variable validation expressions, providers, module scripts, Terraform validation, or a plan.

## 9. GitHub publication and unknown-result recovery

Before calling Publisher, the coordinator re-reads the request/tag again to avoid publishing a snapshot it already knows has changed.

`GitHub` sends its configured PAT directly in the HTTPS `Authorization: Bearer` header. The reader and publisher share one value supplied through a Key Vault reference; there is no App JWT signing, installation-token exchange, or automatic credential renewal. GitHub enforces the PAT's selected repositories/permissions. The catalog client rejects mutations, and Publisher independently enforces the destination allowlist.

Terraform reads the local token file named in tfvars and writes it through a Key Vault write-only secret argument. The runtime credential arrives as `GITHUB_TOKEN`, not App IDs or PEMs. Rotating it requires replacing its file, incrementing `token_version`, and applying Terraform so the versioned secret reference changes. Expired/revoked tokens fail explicitly without another-credential fallback; the operator must renew the token.

The shared credential necessarily has Contents/Pull requests write permissions across its selected repositories, including the module repository. The reader guard is an application restriction, not a narrower GitHub identity; token/branch protection is therefore important.

`Publisher.prepare` and `Publisher.publish` follow this sequence:

1. Resolve the requested base branch, or the actual repository default.
2. Reuse the task's existing open automation PR/branch when known; otherwise use `automation/ado-123-<fingerprint-prefix>`.
3. Before composition, pin `SourceHead` and inspect immediate Terraform files in the requested directory (root by default). Nested stacks are independent. Bound file count/size and reject unsafe encodings, symlinks, and submodules.
4. Creation rejects unowned or externally changed Terraform. Update mode authorizes only the selected module/input patches against that immutable snapshot.
5. After composition, re-read the branch and reject concurrent changes. Checkpoint publication location/head.
6. Create the branch if absent and one Git tree/commit for every changed file. Creation can remove an ownership/hash-verified task-owned `.tf` or `.tf.json` while adding the three-file layout atomically. Updates preserve every unrelated tree entry and existing file modes.
7. Persist `PendingCommit` **before** moving the branch reference.
8. Update the reference with `force: false`, then checkpoint the new head, per-file hashes, aggregate content hash, and operation; clear the pending marker.
9. Find the task-marked PR, create a draft if absent, or update the existing PR body/fingerprint.
10. Return `Publication` with link and integrity proofs.

Creation remains a standalone stack rather than an unrestricted merge. Explicit update requests may patch both previous agent output and hand-written native HCL. Repository-wide compatibility remains GitHub's responsibility.

Legacy migration requires matching repository/directory proofs and the old content hash. If both old task formats exist or a human changed the file, publication stops before mutation. Pending-commit recovery covers the entire atomic file set, including legacy deletion. Updating a hand-written file does not grant later creation permission to rewrite that stack wholesale.

### Why the pending commit matters

GitHub may move a branch successfully while the response is lost. Retrying as though nothing happened risks duplicate or conflicting writes.

The retry instead compares the current commit with known `Head`/`PendingCommit` evidence, request marker, every rendered file's exact bytes, and any required deletions. The original source snapshot remains pinned even after a ref update succeeds. A matching commit message alone is not sufficient proof.

Human branch/file changes are rejected rather than overwritten or force-pushed. An explicitly closed PR for the exact snapshot is not reopened automatically.

The application is not a distributed transaction across Boards, Storage, and GitHub. Partial branches/commits/PRs can exist after an integration failure; persisted proofs support safe reconciliation rather than pretending all remote effects rolled back.

## 10. Boards feedback and final state

After publication, Agent saves the PR URL and calls `Boards.finish`.

1. Re-read the request fingerprint.
2. Search comments for a fingerprint/status marker to avoid duplicate POSTs.
3. Post an escaped status/message if that outcome has not already been recorded.
4. Re-read the task because comment creation and tag modification are separate operations.
5. PATCH only the ready tag, with a revision test to avoid overwriting concurrent edits.

Unrelated tags and the task's process state are preserved. If newer request text is detected, `finish` returns False and the storage outcome becomes `Superseded`; an older snapshot comment may already exist, but the newer request's ready tag is not deliberately finalized.

`PR created` means publication succeeded. The application stops there; it does not mark checks successful or wait for CI/human review.

## 11. Failures, retries, and operational interpretation

| Situation | Code path | Outcome |
| --- | --- | --- |
| Missing module/capability or rejected publication policy | `RejectedRequest` | `Blocked` or the explicit rejection status; report to Boards |
| Missing/ambiguous request data | `RejectedRequest(status="Needs information")` | Report the issue rather than invent values |
| Permanent access/configuration failure | `IntegrationError(retryable=False)` | `Failed`, not "module unavailable" |
| Temporary HTTP/concurrency failure | `IntegrationError(retryable=True)` | Save `LastError`, re-raise, and allow queue retry |
| Other processing exception | Propagates through ownership cleanup | Host logs/retries; poison handling can use a generic diagnostic message |
| Duplicate/stale/leased queue message | `Storage.claim` yields no claim | Skip generation; do not overwrite another run |
| Request changed or ready tag removed | Coordinator freshness checks | `Superseded` |
| Retry budget exhausted | Poison trigger and `Agent.poison` | Reacquire ownership, report final failure, and complete the row |

Terminal reporting assumes the Boards/state writes themselves succeed; failures in reporting still propagate and can be retried.

The shipped [host configuration](../app/host.json) allows five queue deliveries and a two-minute visibility delay after failure. The poller does not continually create fresh messages that would reset that dequeue budget.

Reconciliation uses the last enqueue timestamp:

- A stale `Queued` record can be enqueued again after five minutes.
- `Retrying`/interrupted `Processing` records use a thirty-minute reconciliation threshold, after any active ownership window has ended.
- A normal queue redelivery can claim released work sooner; these thresholds control the **poller's extra sends**, not every retry.

After a reported terminal outcome, the ready tag is removed. Correct the issue and re-add the tag to retry the existing snapshot. If the fix depends on newly merged module code, edit the task request or create a new task so a new fingerprint resolves the latest branch commit.

## 12. Tests, debugging, and maintenance

The test files use fictional module paths and fake services, not evidence about the private repository's real inventory.

- [Request/catalog/renderer/workflow/state tests](../tests/test_agent.py) exercise real Boards rich-text indentation, preservation of quoted data, safe JSON diagnostics, native HCL literals/identifiers/references, PAT-authenticated reads/reporting, service-token separation, wildcard discovery/cache scope, branch pin recovery, capability accounting, profile enforcement, allowed internal dependencies with restricted generated sources, duplicate delivery, and interrupted-state recovery.
- [Publisher/download tests](../tests/test_publishing.py) simulate remote ref updates followed by lost responses, including atomic legacy JSON-to-HCL migration, verify shared direct PAT headers and reader mutation guards, protect human edits, check branch-head response shapes, and check credential-safe download errors.
- See [development checks](../README.md#development-checks) for the normal test/type-check commands.
- [Terraform publishing tests](../infra/tests/publishing.tftest.hcl) use mocked providers and fake credentials to check bootstrap-without-code, revisioned publication, and legacy-filename recovery without Azure changes.

For diagnosis, follow the stage rather than treating every error as an AI issue:

| Symptom | Start here |
| --- | --- |
| Worker cannot initialize | `Settings.from_environment`; app settings and Key Vault reference resolution |
| No tasks are scheduled | `Boards.ready_items`, exact ready-tag matching, work-item type, DevOps PAT expiry/scopes, and the owner's project permissions |
| Catalog approval fails | Approved SHA/directories, archive safety, and selected module interface parsing |
| Needs information / Blocked | Request fields, declared inputs/outputs, coverage, and deployment profile |
| Publisher refuses an update | Explicit module labels/operation, source pin, shared variables, expected file/head proofs, concurrent changes, and PR disposition |
| Repeated transient failures | `LastError`, task ID/fingerprint logs, queue delivery count, and owner/timestamp state |

Keep configuration/token values and raw generated content out of logs. Pydantic schema-model explanations intentionally use comments rather than new class docstrings: class docstrings can alter the JSON schema supplied to Foundry.

Python comments/docstrings are included in Terraform's source-package hash. They therefore produce a new ZIP on the next publishing apply, even when executable behavior is unchanged. `deployment_revision` can explicitly retry unchanged source; the existing-site legacy recovery retains the previous filename with revision zero. This guide itself is outside the application package.
