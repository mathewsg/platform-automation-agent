# Platform Automation Agent

Azure DevOps tasks become module-only Terraform pull requests in an approved GitHub repository. The agent runs as standard Python Azure Functions and uses a Microsoft Foundry model for structured module composition.

The application does **not** validate, plan, apply, or merge generated workload code. GitHub workflows and reviewers own those steps. If a required module is unavailable, the agent comments on the task and stops before creating a branch or PR.

## Architecture

```text
Azure Boards -> timer Function -> Storage Queue -> queue Function
                                                    |
                       approved module catalog + Foundry model
                                                    |
                       controlled Terraform JSON renderer
                                                    |
                       approved GitHub repository -> branch -> draft PR
                                                    |
                       Boards comment with PR link; processing ends

Table Storage: ownership, progress, publication checkpoints, duplicate prevention
Blob Storage: immutable catalog and successful composition snapshots
Key Vault: separate module-reader and publisher GitHub App keys
Poison-queue Function: final failure reporting after bounded retries
GitHub: all generated-code checks, planning, and human review
```

No MCP server, Durable Functions, local deployment script, provisioner, or app-side Terraform executable is used.

## Python code walkthrough

See the [Python code-flow and file-reference guide](docs/python-code-flow.md) for
the module-by-module responsibilities, trigger call flow, request fingerprints,
catalog indexing, model composition, safe PR publication, and retry/recovery paths.
Application and test Python files also contain explanatory docstrings and focused
comments around their non-obvious policy and concurrency decisions.

## Prerequisites

- Terraform **1.11 or newer**, below 2.0, and Azure CLI authentication.
- A subscription/tenant supporting the chosen model and Linux Elastic Premium Functions. **EP1 has an ongoing baseline cost**, even without tasks.
- Azure permissions to create resources and role assignments. The caller also needs Key Vault data access; Terraform grants Secrets Officer on the new vault, but organization policy must allow it. Initial RBAC propagation can require retrying the same apply.
- An existing Azure DevOps Services organization linked to the same Entra tenant, and an existing project.
- The deploying identity must be authorized to add application identities to that organization and manage project groups/area permissions. Terraform uses the Azure DevOps provider and Azure CLI authentication to onboard the runtime managed identity.
- Two registered, installed GitHub Apps:
  - **Catalog App:** Contents read access to `mathewsg/plat-terraform-modules`.
  - **Publisher App:** Contents read/write and Pull requests read/write, installed only on approved destination repositories. Do not grant workflow administration or branch-protection bypass.
- Locally accessible private-key PEM files for those Apps. GitHub App registration/installation is an administrator consent prerequisite; this deployment does not create GitHub Apps.
- Verified module directories and an approved full commit SHA. The private repository was inaccessible during implementation; **no real module paths or module coverage have been verified**.
- Destination repositories must have an initialized base branch and their own validation/review workflows.

## Deploy with Terraform and a tfvars file

1. Copy `infra/terraform.tfvars.example` to `infra/terraform.tfvars`.
2. Replace all example IDs, organization/project/repository names, PEM paths, module paths, and the commit SHA. Confirm model name, version, placement, capacity, regional availability, and quota.
3. Authenticate Azure CLI as the deployment identity in the correct tenant.
4. From the repository root, run:

```powershell
terraform -chdir=infra init
terraform -chdir=infra plan -var-file=terraform.tfvars
terraform -chdir=infra apply -var-file=terraform.tfvars
```

There is **no separate application deployment command**. Terraform:

- Creates the resource group, Premium hosting, host/data storage, queues, table, catalog container, Key Vault, managed identity, Foundry account/project/model, and monitoring.
- Grants the runtime only data/inference/secret permissions and its Azure DevOps work-item permissions. It receives no Azure infrastructure-deployment role.
- Loads the two local PEMs into Key Vault through write-only `value_wo` arguments. PEM contents are not Terraform outputs or ordinary secret-value state fields.
- Archives only application Python files, the host configuration, and requirements.
- Uses the Function App's Terraform `zip_deploy_file` property. Azure's remote Oryx build installs the Python dependencies; local Python/Functions Core Tools are not required for deployment.
- Uses a content-derived ZIP filename, so application or requirements changes trigger deployment on the next apply.

The selected baseline uses public HTTPS endpoints with identity-based access. It exposes **no application HTTP-triggered functions**. SCM basic publishing authentication remains enabled because Terraform ZipDeploy requires it; FTP is disabled. A separate host storage account uses its storage key for the Functions/Azure Files content deployment path. Agent queues, state, catalog, Foundry calls, Boards calls, and Key Vault access use managed identity or scoped GitHub App tokens.

**Protect Terraform state.** The default backend is local, making the documented commands self-contained. State contains infrastructure secrets such as the host-storage key even though GitHub PEM values use write-only arguments. State, actual tfvars, plans, PEMs, and deployment ZIPs are gitignored. Configure an organization-approved encrypted backend before production use; Terraform backend initialization cannot be configured using ordinary tfvars.

For key rotation, replace the local PEM and increment the corresponding App's `key_version` in tfvars, then apply. Versioned Key Vault references update the Function configuration. Key Vault purge protection deliberately prevents immediate permanent deletion.

## Configure a request

Create a Task (or the configured work-item type). Its description must contain a JSON object, either directly, in a preformatted HTML block, or in one fenced JSON block:

```json
{
  "target_repository": "your-org/your-workload-repo",
  "base_branch": "main",
  "target_directory": "stacks/request-123",
  "deployment_profile": "dev",
  "capabilities": ["describe-each-required-capability"],
  "requirements": "Describe the complete infrastructure request and supply required naming, sizes, CIDRs, and other configuration.",
  "required_module_paths": []
}
```

Then add the configured ready tag, by default `Terraform-Ready`.

- `target_repository` must be in the tfvars allowlist and accessible to the publisher installation.
- `target_directory` is a **GitHub-relative path using `/`**, not a local Windows path. Use a dedicated directory without other Terraform files. This first version creates a standalone root or updates the same task's managed file; it does not edit existing hand-written stacks.
- `deployment_profile` selects administrator-controlled subscription, location, tags, and AzureRM version constraints.
- `capabilities` lists every requested capability. Incomplete or ambiguous module coverage blocks publication.
- `required_module_paths` is optional. When supplied, unavailable paths block before calling the model. Only catalog-approved module directories are selectable.
- Never put credentials or secret values in work-item requests or Terraform inputs; use approved module-supported secret references.
- To use an existing custom text field instead of the description, set `request_field` in tfvars.

The output is `agent-task-<id>.tf.json`. Terraform JSON configuration is native Terraform, not a plan/state file. A controlled JSON renderer can create only approved module compositions and provider/version configuration; the model cannot emit resource blocks, scripts, alternate module sources, or raw HCL. Literal interpolation sequences are escaped; module-output expressions are constructed only from declared catalog outputs.

Every module source points to the approved private repository and full commit SHA. Required profile tags/location/subscription cannot be overridden by the request. The runtime does not run HCL linting or Terraform commands.

## Module indexing

`module_directories` identifies approved reusable modules, excluding examples/tests. On first use of a new approved catalog, the reader App downloads the repository snapshot at `module_commit`. The agent parses actual `.tf`/`.tf.json` definitions for inputs, defaults, constraints, outputs, and dependencies; bounded README excerpts provide discovery context.

Local dependencies must stay inside the repository. Remote nested module sources must use that same repository and approved commit. External or unpinned nested sources block catalog approval. Indexing parses text only; it does not execute Terraform or module scripts.

The catalog is cached immutably in Blob Storage. Updating `module_commit` or `module_directories` in tfvars and applying selects a new catalog and changes request fingerprints. Inaccessible repositories and incorrectly configured catalog paths are configuration/access failures, not claims that a workload module is missing.

## Status, retries, and recovery

- The poller runs every two minutes by default and enqueues up to 50 eligible tasks per poll.
- Conditional Table Storage updates enforce per-task ownership. A ten-minute Function timeout is bounded by a fifteen-minute processing lease.
- Successful compositions are persisted before publication. Pending commits and expected branch heads are checkpointed so retries can reconcile interrupted GitHub writes without duplicate PRs.
- Changed requests reuse the task's open automation PR. Human branch/file changes are not force-pushed or overwritten. A closed PR for the exact same request is not reopened automatically.
- Requests are re-read before publishing; superseded queue messages do not publish.
- The queue retries up to five deliveries. A poison handler reports final failure. Lost enqueues are recovered after five minutes; interrupted processing/retry records are reconciled after thirty minutes.
- Status is written as an idempotent Boards comment. Existing process states are not changed and tasks are not automatically closed.
- The ready tag is removed on publication, rejection, or final failure. Correct the issue and re-add the tag to retry.
- `PR created` means publication succeeded, **not** that validation passed. The app does not wait for or poll GitHub checks.

Monitor the three Functions (`PollBoards`, `GenerateTerraform`, `ReportFailedRequest`) in Application Insights. Logs contain task IDs and request fingerprints rather than generated code or credentials. Destination repositories remain responsible for private-module authentication, source-policy checks, Terraform validation/plan, and review.

## Development checks

Python 3.12 is the deployed runtime. Local development uses an isolated Python environment:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:PYTHONPATH = "$PWD\app"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m mypy
terraform fmt -check -recursive
terraform -chdir=infra init -backend=false
terraform -chdir=infra validate
```

Tests use fixture modules and fake external services. They do not prove access to your private repository, deployed model quota, or live Azure/GitHub/Boards behavior. A live pilot with real tfvars is still required.

See [the architecture plan](architecture-plan.md) for the design and approval boundaries.
