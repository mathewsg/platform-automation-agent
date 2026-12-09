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

The AI proposes a structured module composition. Deterministic application code owns authorization, module-availability and input preflight checks, safe module-source construction, native Terraform JSON rendering, and external writes. It does not validate generated Terraform. A prompt alone must never enforce the module restriction.

```text
 Azure DevOps Boards
   | Tasks tagged Terraform-Ready
   | Timer polling; managed identity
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
   |                                    Read-only GitHub App
   |                                    Approved, immutable commit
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
   |              GitHub App: approved target repositories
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
- A module catalog is derived from actual Terraform definitions at a reviewed commit, not from model knowledge or similarity search alone.
- The app finishes after publishing the PR and its Boards link. It does not wait for CI, decide validation outcomes, or execute Terraform; destination repository workflows own that lifecycle.
- No UI, vector database, multi-agent framework, API Management, or Service Bus is required for the initial scope.

A separate Foundry-hosted agent resource is not required for this design: the custom agent runs in Functions and calls the Foundry model API.

## 3. Work item contract

Use custom fields where the Azure DevOps process allows them; otherwise use a documented structured section in the task description.

| Input | Requirement |
| --- | --- |
| Target repository | Required GitHub owner/repository, checked against an administrator-managed allowlist and App installation access |
| Base branch | Required, or an explicitly configured repository default |
| Target directory | Required relative directory; reject traversal, symlinks, and protected paths |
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

1. A platform owner selects an approved module repository commit. Refreshes are explicit and reviewed; tasks cannot choose an arbitrary revision.
2. Build the catalog from administrator-selected module directories, variables, types, defaults, validation rules, outputs, provider requirements, and dependencies at that commit. Parse the actual definitions; examples/tests are not automatically treated as reusable modules.
3. Give the model relevant schemas and request a structured composition: module identifiers, typed inputs, and output references checked against the catalog. Do not accept arbitrary raw HCL from the model.
4. Verify that every requested capability and dependency can be implemented with available modules. Ambiguous matches require clarification.
5. Construct module sources in application code. Every source must resolve to an approved directory in the approved repository at the approved full commit SHA.
6. Render only approved root composition/configuration using native `.tf.json` syntax. The renderer exposes no mechanism for the model to emit direct resource/data/provisioner blocks, arbitrary scripts, alternative module sources, or raw HCL. Literal interpolation is escaped and output references are built from declared catalog outputs.
7. Check transitive module sources when building the approved catalog. Local dependencies must remain within the pinned repository; external module dependencies prevent catalog approval unless the module policy is explicitly changed and approved.
8. Use a dedicated destination directory with no unrelated Terraform files, or update the same task's managed file. Existing hand-written stack editing is outside the first version. GitHub owns generated-code compatibility/policy checks; never rewrite unrelated infrastructure to make checks pass.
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
| Key Vault | GitHub App private keys and other integration secrets |
| Managed identities and RBAC | Functions access to Azure services and separate runtime/deployment privileges |
| Application Insights and Log Analytics | Correlated runs, audit events, failures, latency, and cost signals |
| Networking | Confirmed public-endpoint baseline; no application HTTP triggers, HTTPS-only deployment, and managed-identity/scoped-App access |
| Terraform state | Local backend for the self-contained deployment; secure state and configure an approved external backend before production |

Prefer AzureRM; use AzAPI only where required by the selected Foundry capabilities. Pin reviewed provider versions and commit lockfiles.

Deploy using `terraform init` and `terraform apply -var-file=terraform.tfvars`. No local deployment script, provisioner, or separate application publishing command is required. Backend configuration is an initialization concern, not an ordinary tfvars input. Never commit state.

Supply local GitHub App PEM file paths in tfvars. Terraform 1.11+ and AzureRM write-only Key Vault secret arguments load these keys without ordinary secret-value state fields. Rotation uses explicit key-version counters. The Functions host/content storage key still enters state, so state remains sensitive.

Terraform's archive provider packages source and requirements; the Linux Function App's ZIP deployment invokes Azure remote build to install Python dependencies. A content-derived package filename makes subsequent applies redeploy changed code. Standard Linux Elastic Premium hosting is used because Flex Consumption rejects the legacy Python remote-build app settings. SCM basic publishing authentication is required for Terraform ZipDeploy; FTP is disabled. The host/content account uses a storage key for the Azure Files deployment path; agent data storage uses managed identity.

Runtime identities have no infrastructure-deployment permissions. User-run platform Terraform uses a separate identity with Azure resource/role permissions and Azure DevOps organization/project administration permissions.

### External integration setup

- Terraform onboards the managed identity through the Azure DevOps provider and grants only the needed project/work-item permissions through a dedicated group. The deployer must have organization permission to add application identities and manage those permissions. Azure RBAC alone does not grant Boards access.
- Use a read-only GitHub App for the private module repository and a separate publishing App installed only on approved target repositories.
- Grant the publisher only required repository Contents and Pull requests access; no workflow administration or branch-protection bypass.
- Target repository owners configure required checks, reviewers, and CI environments in advance; these workflows are not generated or managed by the app.
- Use workload identity federation/OIDC for approved Azure pipeline access rather than stored Azure client secrets. Generated-code validation credentials belong to GitHub workflows, not the agent runtime.

GitHub App registration/installation and approval of the deployment identity's organization permissions remain administrator prerequisites. The app uses a JSON request in the description by default, so no Boards process customization is required.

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

- A supported task creates exactly one automation branch and PR in the task's approved target repository, with every workload module source pinned to the approved repository commit.
- A missing module blocks the task with a precise explanation and creates no code, branch, or PR.
- Missing inputs and inaccessible repositories receive distinct, accurate statuses.
- Catalog approval excludes unapproved nested module sources; the controlled renderer cannot emit direct workload resources or arbitrary model-supplied HCL.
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

Application and platform Terraform source are generated locally. Terraform handles Azure resources, Azure DevOps runtime-identity permissions, key loading, and application packaging/deployment through tfvars-driven apply. No live Azure provisioning, external configuration changes, model inference, branches, or PRs have been performed during implementation. Real integration inputs and a live pilot remain necessary.

## References

- [Microsoft Foundry Agent Service and direct Responses API options](https://learn.microsoft.com/en-us/azure/foundry/agents/overview)
- [Manage Foundry resources with Terraform](https://learn.microsoft.com/en-us/azure/foundry/how-to/create-resource-terraform)
- [Azure Functions Storage Queue trigger](https://learn.microsoft.com/en-us/azure/azure-functions/functions-bindings-storage-queue-trigger)
- [Azure Table Storage overview](https://learn.microsoft.com/en-us/azure/storage/tables/table-storage-overview)
- [Azure DevOps service principals and managed identities](https://learn.microsoft.com/en-us/azure/devops/integrate/get-started/authentication/service-principal-managed-identity?view=azure-devops)
- [GitHub App installation authentication](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)
