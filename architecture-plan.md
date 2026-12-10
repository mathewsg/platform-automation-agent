# Azure Boards to Module-Only Terraform Agent

Status: Application and Terraform source generated. Azure provisioning remains a separate user-run operation.

## 1. Confirmed requirements

- Read requests from Azure DevOps Boards tasks.
- Generate workload Terraform using only modules from the private repository [mathewsg/plat-terraform-modules](https://github.com/mathewsg/plat-terraform-modules).
- If any required module is missing, update the work item and stop. Do not generate a partial solution, substitute another source, or create a branch or PR.
- Each task specifies the destination GitHub repository. Changes go to a separate branch and a pull request.
- GitHub owns generated-code validation and human review. The app does not run Terraform commands, linters, or security scanners.
- Provision the agent's Azure infrastructure using Terraform.
- As clarified, the module-only restriction applies to generated workloads, not the agent platform. Platform Terraform may use native AzureRM/AzAPI resources.

The private module repository currently returns 404 through the available GitHub connection. Its module inventory and capabilities have not been verified. Repository access is a prerequisite, not evidence that modules are missing.

## 2. Recommended architecture

Use a custom Python agent hosted in standard Azure Functions, with a timer-triggered poller, Azure Storage Queue, and queue-triggered processing. Azure Table Storage holds processing state; Durable Functions is not required. Microsoft Foundry supplies the Azure-hosted reasoning model through its Responses API.

The AI proposes a structured module composition. Deterministic application code owns authorization, module-availability and input preflight checks, safe module-source construction, native Terraform HCL rendering, and external writes. It does not validate generated Terraform. A prompt alone must never enforce the module restriction.

```text
 Azure DevOps Boards
   | Tasks tagged Terraform-Ready
   | Timer polling; separate Azure DevOps PAT
   v
 Timer-triggered Azure Function
   |
 Azure Storage Queue
   |
 Queue-triggered Azure Function <--> Table Storage processing state
   |
   +-- Read task + check approved destination and required inputs
   |
   +-- Module resolver/catalog ------------------------+
   |                                                  |
   |                                    Private module repository
   |                                    Shared PAT; reader client blocks writes
   |                                    Resolve main once; pin SHA per request
   |
   +-- Microsoft Foundry model
   |     Requirements -> structured module composition
   |
   +-- Module-availability and input preflight
   |       |
   |       +-- Missing module / missing input / access error
   |       |       -> Explain on Boards; stop before publication
   |       |
   |       +-- Available -> render Terraform; no code validation
   |                       |
   |                       v
   |              Restricted publishing component
   |              Shared PAT: approved target repositories
   |                       |
   |              Branch -> draft PR
   |
   +-- Update Boards with PR URL and finish processing

 GitHub owns the subsequent lifecycle:
 PR -> repository-managed checks / Terraform plan -> human review

 Supporting Azure services, provisioned with Terraform:
 Foundry account/project/model, Functions hosting, managed identities,
 Storage, Key Vault, Application Insights/Log Analytics, networking.
```

### Why this design

- Standard Functions and Storage Queue handle bounded processing stages. Table Storage records progress and per-task ownership; application code handles recovery and idempotency, including reconciliation of interrupted publication.
- Queue retries are bounded, with poison-queue handling and actionable failure reporting to Boards. Duplicate delivery must not create duplicate branches or PRs.
- Timer polling is the proposed first release: it avoids a public inbound webhook and keeps setup smaller. Service hooks can be added later if near-real-time triggering is required.
- A module catalog is derived from actual Terraform definitions at the request's pinned commit, not from model knowledge or similarity search alone. New stacks resolve the latest `main` head by default; input updates retain their existing module pin. An explicit administrator commit override remains available and enforced.
- The app finishes after publishing the PR and its Boards link. It does not wait for CI, decide validation outcomes, or execute Terraform; destination repository workflows own that lifecycle.
- No UI, vector database, multi-agent framework, API Management, or Service Bus is required for the initial scope.

A separate Foundry-hosted agent resource is not required for this design: the custom agent runs in Functions and calls the Foundry model API.

## 3. Work item contract

Use custom fields where the Azure DevOps process allows them; otherwise use a documented structured section in the task description.

| Input | Requirement |
| --- | --- |
| Target repository | Required GitHub owner/repository, checked against an administrator-managed allowlist and App installation access |
| Base branch | Required, or an explicitly configured repository default |
| Target directory | Optional; repository root by default, or an explicit safe relative directory |
| Operation / update targets | `create` by default; `update` explicitly lists existing module labels and describes the requested input changes |
| Deployment profile | Approved environment, subscription, region, naming/tags, provider and backend configuration |
| Infrastructure request | Resources/capabilities, sizing, dependencies, and module input values |
| Ready signal | Explicit tag or automation field that authorizes processing |

The task cannot change the approved module repository, approved catalog revision, provider allowlist, or publishing permissions.

Write back an automation status, actionable explanation, correlation ID, and PR link. Proposed statuses are Queued, Generating, Needs information, Blocked, Publishing, PR created, and Failed. PR created means publication succeeded, not that the generated Terraform passed validation.

These are automation statuses, not assumed built-in Azure Boards states. Map them to the organization's actual process without automatically closing the task.

Example missing-module comment:

> Blocked: a required module for "<capability>" is not available in the approved catalog for mathewsg/plat-terraform-modules at <commit>. Cannot proceed. No code, branch, or PR was created. Add an approved module or revise the request, then requeue this task.

An unreadable repository produces an access/configuration error, not a "module unavailable" message. Missing required inputs produce Needs information rather than invented values.

## 4. Module-only enforcement

1. A platform owner configures the module repository branch (default `main`) or optional commit override. Creation resolves/checkpoints that SHA before indexing/model calls. Input updates retain the selected modules' existing full commit without implicit upgrades; an explicit administrator pin must agree. Retries retain the chosen pin. Protect/review the tracked branch.
2. Build the catalog from administrator-selected directories or trailing `/*` selectors, variables, types, defaults, validation rules, outputs, and provider requirements at that resolved commit. Wildcards discover immediate child modules with Terraform definitions, exclude hidden/example/test folders, and fail if unmatched. Exact selectors remain supported. Catalog entries and generated sources use concrete paths and the request's immutable SHA, never floating branch/wildcard sources.
3. Retain the complete approved catalog independently of prompt size. Bound optional README context first; for oversized create contexts, select candidates from a complete path/input/output discovery index, then provide their complete interfaces for structured composition. Explicit required paths cannot be dropped; updates use their authorized existing interfaces directly. Unselected candidates are not proof of missing modules, and contracts are never truncated to fit. Request module identifiers, typed inputs, and output references checked against the catalog; do not accept arbitrary raw HCL from the model.
4. Verify that every requested capability and workload dependency can be implemented with available modules. Ambiguous matches require clarification.
5. Construct module sources in application code. Every generated source must resolve to an approved directory in the approved repository at the approved full commit SHA.
6. Render new stacks as matching native `main.tf`, `variables.tf`, and `terraform.tfvars`, using declared `var.<name>` references for configurable values and native expressions for module outputs. Sources/version constraints stay constants. The model cannot emit direct resource/data/provisioner blocks, scripts, alternative sources, or arbitrary HCL. Literal strings/keys are safely escaped. Regeneration atomically migrates ownership/hash-verified old task output.
7. Treat dependencies inside approved platform modules as their implementation, not as generated code. Do not traverse or restrict their sources: local paths, other Git repositories, and Terraform Registry modules are allowed. Resource modules handle naming internally: exclude `modules/naming` from selectable/generated root calls while preserving resource-module naming inputs and internal dependencies. Platform-module maintainers and GitHub workflows own their review and validation.
8. Default to the repository root unless the task supplies a directory. Creation does not overwrite unrelated Terraform. Explicit update tasks may modify inputs on named, existing approved-module calls in both agent-generated and hand-written HCL, preserving module addresses, sources, existing variable bindings, comments, unrelated resources/files, and backend/provider settings. Reuse effective tfvars assignments; parameterize changed literals consistently. Reject ambiguous/shared-variable or unsupported rewrites rather than silently broadening scope.
9. Keep module-availability and publishing-authorization checks in the app before any branch or PR is created. These are request/catalog guardrails, not generated-code validation.

Resource blocks inside the approved modules are expected; the restriction is on composing workloads exclusively from those approved modules rather than generating replacement resources.

## 5. Publication and GitHub-owned validation

1. A timer Function polls eligible tasks and queues processing requests. Key processing to the organization/project/task and a fingerprint of relevant request fields.
2. Queue-triggered processing uses conditional Table Storage updates for per-task ownership and progress. Ignore the agent's own status/comment updates and prevent duplicate branches and PRs.
3. Resolve all required modules and inputs before creating a branch.
4. Render changes against the selected base commit without executing Terraform or validating the generated code. Keep each invocation bounded; persist progress and split stages where needed.
5. Create a branch such as `automation/ado-1234-terraform` and a draft PR. Keep the protected base branch untouched.
6. Restrict changes to approved Terraform files in the requested directory. Never modify CI workflows, execute task-supplied commands, or overwrite human edits.
7. Update Boards with PR created and the PR link, then finish the app's processing. Do not wait for checks, claim validation success, mark the PR ready based on checks, or automatically close the work item.

### GitHub responsibilities

- The destination repository's owners manage its existing workflows, required checks, reviewers, and approval rules.
- Generated-code checks, including module-source policy, formatting, initialization, `terraform validate`, security scanning, and `terraform plan`, belong entirely to GitHub workflows according to repository policy.
- Validation outcomes and review readiness are managed in GitHub, not evaluated or polled by this app.
- Human review and merge remain required. Automatic merge and `terraform apply` are out of scope.

Workflow owners must use trusted workflows rather than execute PR-supplied workflows with privileged credentials. Keep private-module retrieval credentials separate from untrusted Terraform execution. Any approved Azure plan access uses a separate least-privilege OIDC identity and, where needed, a network-connected runner. The app does not provision or operate a generated-code validation runner.

Retries are bounded. Transient failures are retried; permanent failures are explicit and actionable. Reconcile interrupted queue processing against persisted state and existing GitHub branches/PRs. Repeated processing updates the task's existing automation PR rather than creating duplicates. Changed requests produce a new commit whose checks are managed by GitHub.

## 6. Azure deployment through Terraform

Use separate Terraform roots and state for the platform and generated workloads.

| Platform component | Purpose |
| --- | --- |
| Foundry account/project and model deployment | Azure-hosted model inference; region/model/quota verified before deployment |
| Function App and Elastic Premium hosting | Confirmed EP1 default, configurable via tfvars; standard timer/queue Functions with public service endpoints and identity-based access |
| Azure Storage | Separate host/content account and identity-only data account with queues, poison queues, Table records, and Blob snapshots |
| Key Vault | Shared GitHub PAT and a separate organization-scoped Azure DevOps PAT |
| Managed identities and RBAC | Functions access to Azure services and separate runtime/deployment privileges |
| Application Insights and Log Analytics | Correlated runs, audit events, failures, latency, and cost signals |
| Networking | Confirmed public-endpoint baseline; no application HTTP triggers, HTTPS-only deployment, and managed-identity/scoped-PAT access |
| Terraform state | Local backend for the self-contained deployment; secure state and configure an approved external backend before production |

Prefer AzureRM; use AzAPI only where required by the selected Foundry capabilities. Pin reviewed provider versions and commit lockfiles.

Deploy using Terraform only. New sites first apply with `function_bootstrap_only = true` to create the app and explicitly enable SCM publishing through ARM, then apply with it false to upload code. Keep it false thereafter; increment `deployment_revision` to retry unchanged source. Quote complete variables-file arguments in PowerShell. No local deployment script, provisioner, or non-Terraform publishing command is required. Backend configuration is an initialization concern, not an ordinary tfvars input. Never commit state.

Supply separate local GitHub and Azure DevOps PAT file paths in tfvars. Terraform 1.11+ and AzureRM write-only Key Vault arguments load their values without ordinary secret-value state fields. Each token rotates through its own `token_version` and the same Terraform apply. PAT expiry/renewal is operator-managed; no App IDs, installation IDs, or PEMs are required. The Functions host/content storage key still enters state, so state remains sensitive.

Terraform's archive provider packages source and requirements; the Linux Function App's ZIP deployment invokes Azure remote build to install Python dependencies after bootstrap. The package filename contains a source hash and deployment revision. The explicit `azapi_update_resource.scm_publishing_auth` addresses AzureRM 4.81's create-path assumption that SCM Basic auth is enabled by default. Standard Linux Elastic Premium hosting is retained; SCM Basic publishing is explicitly permitted for this design and FTP remains disabled. The host/content account uses a storage key for the Azure Files deployment path; agent data storage uses managed identity.

Runtime identities have no infrastructure-deployment permissions. User-run platform Terraform needs Azure resource/role permissions. Azure DevOps organization administration is not required by Terraform in PAT mode; the DevOps PAT owner must already have the necessary project/area access.

### External integration setup

- Create an organization-scoped Azure DevOps PAT with Work Items read/write, owned by a user who can read/edit the configured project's tasks/comments. Terraform stores it in Key Vault; the Boards client uses HTTP Basic authentication. No Azure DevOps identity/group provisioning or provider is needed. Managed identity remains in use for Azure services.
- Create one fine-grained PAT selecting the module repository and approved target repositories with Contents/Pull requests read-write. Both clients use it; the reader client's mutation guard remains enabled.
- The shared PAT also has write permissions on the module repository because token permissions apply across its selected repositories. This is a deliberate single-token trade-off, not a server-enforced read-only reader identity. Protect the source branch and token.
- Grant the publisher only required repository Contents and Pull requests access; no workflow administration or branch-protection bypass.
- Target repository owners configure required checks, reviewers, and CI environments in advance; these workflows are not generated or managed by the app.
- Use workload identity federation/OIDC for approved Azure pipeline access rather than stored Azure client secrets. Generated-code validation credentials belong to GitHub workflows, not the agent runtime.

Service-specific token creation/authorization (including any organization policy approval) remains a prerequisite. Both PATs are user-bound and must be rotated before expiry; neither Terraform nor the runtime creates or renews them. The GitHub token cannot authenticate to Azure DevOps. The app uses a JSON request in the description by default, so no Boards process customization is required.

## 7. Implementation phases

| Phase | Deliverable and completion condition |
| --- | --- |
| 1. Access and contract | Authorize private-module access; inventory real modules; confirm task fields, approved target repositories, Azure DevOps tenant/project/process, and one pilot workload |
| 2. Platform infrastructure | Terraform for Foundry, Functions, identities, storage, vault, observability, and the agreed public-endpoint baseline; verify state protection, region, model quota, and cost before deployment |
| 3. Controlled workflow | Standard timer/queue Functions, Boards reader/writer, Table Storage state, bounded retries, poison handling, recovery, duplicate prevention, and audit correlation |
| 4. Module-only generation | Catalog builder, structured planner, controlled renderer, and fail-closed module/input preflight; no generated-code validation in the app |
| 5. PR integration | Restricted branch/commit/PR publication and Boards PR link; hand off to repository-owned GitHub validation and review |
| 6. Pilot and hardening | Run positive/negative acceptance tests, review operational runbooks and permissions, then approve wider use |

Implementation approval does not by itself authorize Azure provisioning or paid model usage. Subscription, region, network requirements, model availability/quota, and deployment approval must be confirmed before provisioning.

## 8. Acceptance criteria

- A supported task creates exactly one automation branch and PR in the task's approved target repository, containing native `.tf` HCL with every workload module source pinned to the approved repository commit.
- New stacks default to root and contain matching variable declarations, tfvars values, and `var.<name>` references; an explicit task directory overrides the default.
- Explicit existing-module input updates preserve unrelated hand-written/agent code and variable bindings, retain module versions, and publish the atomic file set without overwriting concurrent changes.
- A missing module blocks the task with a precise explanation and creates no code, branch, or PR.
- Missing inputs and inaccessible repositories receive distinct, accurate statuses.
- Platform modules may depend on external repositories or registries without blocking catalog approval. Generated module calls remain pinned to the approved platform repository; the controlled renderer cannot emit direct workload resources or arbitrary model-supplied HCL.
- Malicious instructions cannot override module selection or publishing permissions; unauthorized repositories and protected-path changes are rejected.
- Duplicate polling, retries, and self-authored Boards updates do not create duplicate PRs or trigger loops.
- Human changes are not silently overwritten, and the protected base branch is never written directly.
- The app runs no Terraform commands, generated-HCL validation, linting, security scanning, or plan execution.
- Boards receives a PR link and publication status, never an app-authored assertion that the code passed validation.
- GitHub owns code checks, plan execution, and review outcomes; the app neither waits for nor polls these results.
- The runtime cannot deploy infrastructure, merge PRs, or bypass required review.
- All Azure platform resources are reproducibly managed by reviewed Terraform; no secret values or state files are committed.

## 9. Approval checkpoint

The user requested implementation with Python, standard timer/queue Azure Functions, Table Storage state, Foundry inference, module-only generation, and PR publication. EP1 hosting and public identity-secured endpoints were selected. All generated-code validation/review remains in GitHub. No MCP, Durable Functions, app-side generated-code validation, or local deployment script is included.

Application and platform Terraform source are generated locally. Terraform handles Azure resources, separate integration-token loading, and application packaging/deployment through tfvars-driven apply. Azure DevOps uses a PAT rather than managed-identity onboarding. No live Azure provisioning, external configuration changes, model inference, branches, or PRs have been performed during implementation. Real integration inputs and a live pilot remain necessary.

## References

- [Microsoft Foundry Agent Service and direct Responses API options](https://learn.microsoft.com/en-us/azure/foundry/agents/overview)
- [Manage Foundry resources with Terraform](https://learn.microsoft.com/en-us/azure/foundry/how-to/create-resource-terraform)
- [Azure Functions Storage Queue trigger](https://learn.microsoft.com/en-us/azure/azure-functions/functions-bindings-storage-queue-trigger)
- [Azure Table Storage overview](https://learn.microsoft.com/en-us/azure/storage/tables/table-storage-overview)
- [Azure DevOps organization-scoped personal access tokens](https://learn.microsoft.com/en-us/azure/devops/organizations/accounts/use-personal-access-tokens-to-authenticate?view=azure-devops)
- [GitHub fine-grained personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
