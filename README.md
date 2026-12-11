# Platform Automation Agent

Azure DevOps tasks become module-only Terraform pull requests in an approved GitHub repository. The agent runs as standard Python Azure Functions and uses a Microsoft Foundry model for structured module composition.

The application does **not** validate, plan, apply, or merge generated workload code. GitHub workflows and reviewers own those steps. If a required module is unavailable, the agent comments on the task and stops before creating a branch or PR.

## Architecture

```text
Azure Boards -> timer Function -> Storage Queue -> queue Function
                                                    |
                       approved module catalog + Foundry model
                                                    |
                       controlled Terraform HCL renderer
                                                    |
                       approved GitHub repository -> branch -> draft PR
                                                    |
                       Boards comment with PR link; processing ends

Table Storage: ownership, progress, publication checkpoints, duplicate prevention
Blob Storage: immutable catalog and successful composition snapshots
Key Vault: one shared GitHub PAT plus a separate Azure DevOps PAT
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

- Terraform **1.11 or newer**, below 2.0, AzureRM **4.81 or newer within v4**, and Azure CLI authentication. The provider lockfile records the tested versions.
- A subscription/tenant supporting the chosen model and Linux Elastic Premium Functions. **EP1 has an ongoing baseline cost**, even without tasks.
- Azure permissions to create resources and role assignments. The caller also needs Key Vault data access; Terraform grants Secrets Officer on the new vault, but organization policy must allow it. Initial RBAC propagation can require retrying the same apply.
- An existing Azure DevOps Services organization/project and an **organization-scoped Azure DevOps PAT** with **Work Items: Read & write**. The PAT owner must already be able to read/edit tasks and comments in the configured project/area.
- The DevOps PAT saved in its own protected local file. It is not the GitHub token. The runtime does not onboard a managed identity into Azure DevOps, and Terraform no longer needs the Azure DevOps provider or organization-administrator permissions.
- One fine-grained GitHub personal access token (PAT), selecting `mathewsg/plat-terraform-modules` and approved destination repositories such as `mathewsg/plat-applications-01`, with **Contents: Read and write** and **Pull requests: Read and write**. Do not grant workflow administration or branch-protection bypass.
- The PAT saved in a protected local file outside the repository. No GitHub App IDs, installation IDs, or PEM keys are required. The token owner must already have the necessary repository access; organization policies may require token approval.
- Approved module directory selectors and a revision policy: track `main` by default, or supply an explicit commit pin. Use exact paths or `modules/*` to discover immediate module folders at the request's resolved commit. The private repository was inaccessible during implementation; **no real module inventory or coverage has been verified**.
- Destination repositories must have an initialized base branch and their own validation/review workflows.

## Deploy with Terraform and a tfvars file

An existing app with an SCM `401` or a tainted Function resource must use [the recovery procedure](#recover-a-running-app-after-an-scm-401) below instead of the fresh-site bootstrap.

1. Copy `infra/terraform.tfvars.example` to `infra/terraform.tfvars`.
2. Replace all example IDs, organization/project/repository names, and both service token-file paths. Confirm the module branch/selectors (or optional commit pin), model name/version, placement, capacity, regional availability, and quota.
3. Authenticate Azure CLI as the deployment identity in the correct tenant.
4. For a **new site**, leave `function_bootstrap_only = true` for the first apply. From the repository root, run:

```powershell
terraform -chdir=infra init
terraform -chdir=infra plan '-var-file=terraform.tfvars'
terraform -chdir=infra apply '-var-file=terraform.tfvars'
```

This creates infrastructure and explicitly enables the SCM publishing policy through ARM, but deliberately does not upload code. The output `application_deployment_enabled` is false and `deployed_package_hash` is null.

5. After bootstrap succeeds, set `function_bootstrap_only = false` in tfvars and run the same plan/apply commands again. Terraform then uploads the ZIP and Azure performs the Python remote build. Keep the setting false for subsequent updates; it is a first-creation bootstrap switch, not a way to turn deployment off on an existing ZIP-tracked app.

In PowerShell, quote the entire `-var-file=...` argument so the dotted filename is passed as one argument.

There is **no local deployment script or non-Terraform code-publishing command**. The first deployment deliberately uses two Terraform applies to order app creation, SCM authentication, and ZIP publication. Terraform:

- Creates the resource group, Premium hosting, host/data storage, queues, table, catalog container, Key Vault, managed identity, Foundry account/project/model, and monitoring.
- Grants the runtime only Azure data/inference/secret permissions. It receives no infrastructure-deployment role and does not create Azure DevOps identities/groups.
- Loads the separate GitHub and Azure DevOps token files into Key Vault through write-only `value_wo` arguments. PAT values are not Terraform outputs or ordinary secret-value state fields.
- Archives only application Python files, the host configuration, and requirements.
- Uses the Function App's `zip_deploy_file` property only after bootstrap. Azure's remote Oryx build installs dependencies; local Python/Functions Core Tools are not required for deployment.
- Uses a content hash and `deployment_revision` in the ZIP filename. Application changes publish automatically when bootstrap is false; incrementing the revision explicitly retries an unchanged package after an interrupted deployment. Revision zero preserves the old unrevisioned filename for recovery.

The selected baseline uses public HTTPS endpoints with authenticated access. It exposes **no application HTTP-triggered functions**. SCM basic publishing authentication remains enabled because Terraform ZipDeploy requires it; FTP is disabled. A separate host storage account uses its storage key for the Functions/Azure Files content deployment path. Agent queues, state, catalog, Foundry calls, and Key Vault access use managed identity. GitHub uses its PAT as a Bearer token; Boards uses the separate Azure DevOps PAT with HTTP Basic authentication.

**Protect Terraform state.** The default backend is local, making the documented commands self-contained. State contains infrastructure secrets such as the host-storage key even though integration PAT values use write-only arguments. State, actual tfvars, plans, `.token` files, PEMs, and deployment ZIPs are gitignored. Configure an organization-approved encrypted backend before production use; Terraform backend initialization cannot be configured using ordinary tfvars.

## Deployment failures with restricted Storage or Key Vault

The approved baseline uses authenticated public endpoints and permits shared keys **only for the Function host's Azure Files/content storage**, not for agent data storage. Its settings are explicit:

- Host Storage: public endpoint enabled, shared keys enabled for the Premium content/deployment path, anonymous nested items disabled.
- Agent data Storage: public endpoint enabled, shared keys disabled, runtime managed identity retained.
- Key Vault: public endpoint enabled with Azure RBAC; runtime Secrets User and deployer Secrets Officer permissions remain required.
- Function App: public endpoint enabled so the Terraform ZIP deployment can reach SCM; no application HTTP triggers are exposed.

AzureRM 4.81+ supports `features { storage { data_plane_available = false } }`. This project uses that documented **ARM-only account-management mode** because it does not configure `queue_properties` or `static_website` blocks. It avoids Blob readiness probes and Queue/static-website data-plane reads while Terraform repairs account network/authentication settings. Containers, queues, and tables are already managed through ARM using AzAPI. It does not disable authentication or test/prove runtime data access. If data-plane-managed features are added later, reassess this provider setting.

The provider also uses `storage_use_azuread = true` for any supported Blob/Queue data-plane operations. It does not turn the Premium/Azure Files content deployment into a keyless path; host keys remain intentionally enabled.

For a partial deployment that created the resources but failed on data-plane access:

1. Finish any active Terraform process. Do not force-unlock state or delete resources/state/random names.
2. Keep the existing state and run `terraform init` from `infra`.
3. If Key Vault secret creation is still blocked by `ForbiddenByConnection`, first apply **only the approved vault network update** through ARM:

   ```powershell
   terraform apply '-var-file=terraform.tfvars' '-target=azurerm_key_vault.agent'
   ```

   Verify that the live vault's `publicNetworkAccess` is `Enabled` before continuing. This is a one-off recovery step, not the normal deployment workflow. If it stays disabled or is reverted, investigate organization controls or concurrent changes rather than repeatedly retrying secret writes.

4. Generate a fresh full plan and review it before applying:

   ```powershell
   terraform plan '-var-file=terraform.tfvars'
   terraform apply '-var-file=terraform.tfvars'
   ```

   Do not reuse a saved plan created before the network setting changed. Existing Storage accounts and Key Vault should be updated in place. If the plan proposes replacing them, stop and investigate rather than accepting deletion; a separate failed create can leave a resource tainted.

**Key Vault `ForbiddenByConnection` is a network error, not merely an RBAC error.** If public access is prohibited or is reverted by organization controls, stop and obtain the approved private-endpoint/VNet design and a network-connected Terraform runner. Do not bypass those controls. Merely adding roles or trusting generic Azure services does not grant a workstation private connectivity.

**Foundry `409 RequestConflict`:** project creation now precedes model deployment to avoid concurrent child updates on one account. Let any independently running Azure operation finish before retrying.

## Recover a running app after an SCM 401

The AzureRM 4.81 ZIP helper authenticates to SCM/Kudu using publishing credentials, not the GitHub or DevOps PAT. Its Function create path explicitly disables Basic auth when false but does not explicitly enable it when true. A site whose platform default is disabled can therefore fail publishing with 401 despite the Terraform flag being true. `azapi_update_resource.scm_publishing_auth` makes the configured Basic-auth prerequisite explicit after the infrastructure-only bootstrap.

Only use Basic publishing when organizational policy permits it. FTP publishing remains disabled. If Basic auth must remain disabled, use an Entra-based publishing design instead; repeatedly retrying this ZIP helper or changing the runtime PATs will not fix authentication.

For an **existing running app whose creation failed only during its first ZIP upload**, first confirm the site still exists and review whether Terraform marked it tainted. Do not blindly apply a replacement. This can happen when a fresh environment reuses `function_bootstrap_only = false` from an older deployment: the inline ZIP upload fails before the dependent SCM policy can be enabled. Use the following Terraform-only recovery without recreating the app. Commands in this section run from the repository root.

1. If it is tainted, and you have verified that the infrastructure was created successfully, clear **only that taint**:

   ```powershell
   terraform -chdir=infra untaint 'azurerm_linux_function_app.agent'
   ```

   This changes Terraform's local bookkeeping, not Azure. Do not do it for an app whose infrastructure creation genuinely failed.

2. Keep publication enabled for this existing ZIP-tracked site and retain the **exact failed ZIP filename** while applying authentication. If the failed path ends in `-r1.zip`, keep revision **1**, not zero:

   ```powershell
   terraform -chdir=infra plan '-var-file=terraform.tfvars' '-var=function_bootstrap_only=false' '-var=deployment_revision=1' '-target=azapi_update_resource.scm_publishing_auth'
   terraform -chdir=infra apply '-var-file=terraform.tfvars' '-var=function_bootstrap_only=false' '-var=deployment_revision=1' '-target=azapi_update_resource.scm_publishing_auth'
   ```

   For another revisioned failure, substitute its recorded revision. Use revision **0 only for a legacy unrevisioned** path such as `agent-<source-hash>.zip`. The application source hash must also still match the failed upload; do not edit the application or increment the revision before this authentication repair succeeds. If the hash differs, stop for a revised recovery sequence. This one-off targeted apply may update the existing Function's publishing settings before managing the SCM policy, but must not replace the site or retry a changed ZIP. Review the plan before accepting it.

3. Confirm SCM publishing reports `allow = true`. Then keep `function_bootstrap_only = false` and increment `deployment_revision` in your tfvars: **1 to 2** for the example above, or **0 to 1** for a legacy unrevisioned failure. Generate a fresh full plan:

   ```powershell
   terraform -chdir=infra plan '-var-file=terraform.tfvars'
   terraform -chdir=infra apply '-var-file=terraform.tfvars'
   ```

   The new ZIP filename forces the failed upload to be retried rather than assuming that a ZIP path recorded during failed creation means code was published. Do not reuse an old saved plan.

The [example tfvars](infra/terraform.tfvars.example) defaults to fresh-site bootstrap (`true`). Each **new environment** needs that first infrastructure-only apply before switching to false. Leave bootstrap false after publication: the provider's optional/computed ZIP field is not an undeploy switch, and this mode is intended only for first creation. The hash output identifies requested source only, not deployment completion or runtime health.

## Recover from a missing TLS CA certificate bundle

`OSError: Could not find a suitable TLS CA certificate bundle` naming `.python_packages/lib/site-packages/certifi/cacert.pem` means Python cannot access its local CA file. This happens before remote authentication; changing PATs or RBAC does not repair it. Both GitHub calls and Azure SDK calls use Requests, so a failed state-cleanup call can repeat the original failure.

The [Linux Function settings](infra/function.tf) set `REQUESTS_CA_BUNDLE` and `SSL_CERT_FILE` to `/etc/ssl/certs/ca-certificates.crt`, the system-managed CA bundle outside the deployed application packages. Certificate and hostname verification remain enabled. The Requests setting covers application HTTP calls and Azure SDK transports; the SSL setting keeps Python's default SSL contexts on the same trust store.

For an existing deployment, keep `function_bootstrap_only = false` and apply the configuration from the repository root:

```powershell
terraform -chdir=infra plan '-var-file=terraform.tfvars'
terraform -chdir=infra apply '-var-file=terraform.tfvars'
```

Review the plan for an in-place Function app-settings update, not resource replacement. Updating app settings restarts the Function App.

If the failure persists, confirm the system CA file is readable **in the Function runtime**, not just the separate SCM container. If application dependencies are also missing, increment `deployment_revision` in your tfvars, then review and apply a fresh full plan to force ZIP publication and a new remote build. Do not edit installed dependencies in place, disable TLS verification, or delete Terraform state. Microsoft has [documented this missing-certifi symptom with intermittent Linux Function package-mount failures](https://learn.microsoft.com/en-us/answers/questions/1192437/azure-function-error-could-not-find-a-suitable-tls); recurring missing content needs deployment/platform investigation rather than assuming an authentication problem.

## Create and rotate the GitHub token

In GitHub, open **Settings > Developer settings > Personal access tokens > Fine-grained tokens**. Create one token with both repository selections and the permissions listed above. Metadata read access is included automatically; no Actions/workflow administration permission is needed by this app.

Save the raw token as a single value in a protected local file, without quotes or base64 encoding. Do not paste the token into tfvars, source, logs, or chat. Configure only its file path:

```hcl
github_token = {
  token_file    = "C:\\secure\\github.token"
  token_version = 1
}
```

Terraform reads and trims the file contents, validates that the file contains one nonempty token, writes one Key Vault secret, and configures a versioned secret reference on the Function App. Python rejects missing/unresolved credentials and multiline token values. GitHub enforces actual repository/permission scopes; the app does not grant token permissions.

**Single-token trade-off:** fine-grained PAT permissions apply to all its selected repositories. The shared credential therefore also has Contents write permission on the module repository. The catalog client still blocks mutations in application code, but this is not a GitHub-side read-only credential boundary. Protect the module branch and token accordingly.

PATs are user-bound and are **not automatically renewed**. Set an expiration and rotate before expiry: replace the token file, increment `token_version`, and run the same Terraform plan/apply commands. The versioned Key Vault reference updates the Function configuration; no deployment script is needed. Verify access before revoking the old token. Key Vault purge protection deliberately prevents immediate permanent deletion.

A fine-grained PAT is limited to one resource owner. All selected repositories must be accessible under that owner; cross-owner automation needs a different authentication design. GitHub Apps remain preferable for some long-lived production integrations, but this implementation now uses the requested single-PAT setup.

## Create and rotate the Azure DevOps token

This is a **different token** from the GitHub PAT:

1. Sign in to the configured organization, such as `https://dev.azure.com/mathewsg01/`.
2. Open **User settings > Personal access tokens > New Token**.
3. Give it a name, select **mathewsg01** as its organization, and set a short practical expiration. Do not select a global/all-organizations token.
4. Choose custom scopes and enable only **Work Items: Read & write**. The token owner must already have work-item/comment access in `platform-automation-board`; a scope does not grant permissions the owner lacks.
5. Save the raw value in a protected local file, not tfvars, source, logs, or chat.
6. Configure its path:

```hcl
azure_devops_token = {
  token_file    = "C:\\secure\\azure-devops.token"
  token_version = 1
}
```

Terraform writes a separate `azure-devops-token` Key Vault secret and passes a versioned reference as `ADO_TOKEN`. The Boards client formats `:<PAT>` as HTTP Basic credentials over HTTPS. Missing/unresolved tokens, multiline values, and reusing the GitHub credential for DevOps fail explicitly; there is no managed-identity fallback for Boards.

Renew before expiry, replace the local file, increment this token's `token_version`, and run the same Terraform plan/apply commands. Terraform does not create tokens, grant the PAT owner's project permissions, or renew PATs. Azure CLI authentication is still needed for Azure resource deployment, not for runtime Boards requests.

Microsoft recommends managed identity for long-lived Azure automation where available. This implementation uses the explicitly selected PAT alternative, so expiry/revocation monitoring and rotation remain operational responsibilities.

## Configure a request

Create a Task (or the configured work-item type). Its description must contain a JSON object, either directly, in a preformatted HTML block, or in one fenced JSON block:

```json
{
  "target_repository": "your-org/your-workload-repo",
  "base_branch": "main",
  "operation": "create",
  "deployment_profile": "dev",
  "location": "swedencentral",
  "capabilities": ["describe-each-required-capability"],
  "requirements": "Describe the complete infrastructure request and supply required naming, sizes, CIDRs, and other configuration.",
  "required_module_paths": []
}
```

Then add the configured ready tag, by default `Terraform-Ready`.

The Azure DevOps rich-text editor can store indentation as HTML `&nbsp;` entities. The parser normalizes those spaces between JSON tokens while preserving literal spaces, Unicode, escaped quotes, and backslashes inside quoted values. Valid JSON does not need to be rewritten because of editor formatting. Malformed JSON receives a line/column diagnostic; schema errors identify field names without echoing their values.

- `target_repository` must be in the tfvars allowlist and accessible to the publisher installation.
- `target_directory` is optional and defaults to `"."`, the repository root. Set it in the task's JSON description, for example `"target_directory": "stacks/dev"`, to use another **GitHub-relative path with `/`**. Traversal, hidden paths, symlinks, and submodules remain forbidden. Nested stacks are independent of a root deployment.
- `operation` defaults to `"create"`. Creation never replaces another task's or hand-written Terraform; use `"update"` for existing code.
- `deployment_profile` selects administrator-controlled subscription, tags, and AzureRM version constraints, plus the default location.
- `location` is optional. When provided, use an Azure location short name (for example `swedencentral`); otherwise the profile default location is used.
- `capabilities` lists every requested capability. Incomplete or ambiguous module coverage blocks publication.
- `required_module_paths` is optional. When supplied, unavailable paths block before calling the model. Only catalog-approved module directories are selectable. Do not list `modules/naming`: resource modules use it internally; specify their declared naming inputs instead.
- Never put credentials or secret values in work-item requests or Terraform inputs; use approved module-supported secret references.
- To use an existing custom text field instead of the description, set `request_field` in tfvars.

New configurations contain three matching native HCL files, committed together:

- `main.tf`: approved module calls and provider/version configuration, using `var.<name>` for configurable literal values.
- `variables.tf`: declarations for exactly those variable names, including the provider subscription.
- `terraform.tfvars`: matching values, automatically loaded by Terraform. Primitive values have primitive root types; containers use `any` to preserve heterogeneous values while the approved module enforces its complete type constraints.

Module-output dependencies stay native HCL expressions, never invalid expressions inside tfvars. Mixed literal/reference objects parameterize their literal portions. Module sources and Terraform/provider version constraints remain constants because Terraform does not allow ordinary input-variable references there.

A controlled renderer, not model-written HCL, constructs the files. Strings and keys are safely escaped, literal interpolation stays literal, and output references must name declared catalog outputs. Foundry's composition/cache remains internal JSON.

On regeneration, an unchanged, ownership/hash-verified `agent-task-<id>.tf` or `.tf.json` is replaced atomically by the three-file layout in the same directory and open task PR. Human edits, unowned Terraform, or both old task formats present block creation instead of being overwritten. Do not manually delete old output before retrying.

### Updating existing Terraform

Both previous agent output and hand-written native HCL are supported. Set `"operation": "update"`, list the exact existing **HCL module labels** in `target_modules`, and describe the input changes in `requirements`:

```json
{
  "target_repository": "your-org/your-workload-repo",
  "operation": "update",
  "target_modules": ["existing_storage"],
  "deployment_profile": "dev",
  "capabilities": ["storage-account"],
  "requirements": "Change the existing_storage replication setting to ZRS. Preserve all other configuration."
}
```

Replace the example label with the actual `module "..."` label. Omit `target_directory` for root code, or supply the directory containing the existing stack.

Updates preserve module addresses, sources, comments, backend/provider configuration, unrelated resources, files, and input assignments. Existing `var.<name>` bindings are reused; the effective assignment in `terraform.tfvars` or the highest-precedence `*.auto.tfvars` is updated. Literal inputs become matching variable declarations, tfvars values, and references. Object/map patches retain unspecified entries; explicit entry removals use an internal `{"$remove": true}` marker that never reaches generated Terraform. Lists are complete replacements. Required profile tags cannot be removed. A variable shared with another input/output/resource cannot be changed indirectly; give that input a dedicated variable first.

Input-only updates retain the selected modules' existing full commit SHA instead of silently upgrading their source. All selected modules must use pinned Git sources in the approved repository and the same commit, and any administrator `module_commit` override must agree. Their paths must still be catalog-approved. Declared sensitive values are redacted from model context.

Ambiguous changes, missing targets, computed object values that cannot be merged safely, JSON Terraform, module additions/deletions/source upgrades, and resource/provider/backend edits require clarification rather than an unrestricted rewrite. Use creation for a new standalone stack. Every supported update still goes to a separate branch/PR; concurrent human changes stop publication.

Every generated module source points to the approved private repository and the request's full resolved commit SHA, never a floating branch. Dependencies inside those platform modules are not subject to this source restriction. Required profile tags and subscription cannot be overridden by the request. Location defaults to the deployment profile and can be set explicitly per request through `location`. For create operations, module instance names must be lowercase `snake_case`; generated variable declarations include descriptions, and sensitive string inputs must be reference-style values (for example secret URIs) rather than literal secrets. The runtime does not run HCL linting or Terraform commands.

## Module indexing

The default tracks `main`, while `module_directories` accepts exact reusable-module paths and trailing `/*` selectors:

```hcl
module_branch      = "main"
module_directories = ["modules/*"]
```

For each new create-request fingerprint, the reader App resolves the latest branch commit and checkpoints its full SHA **before indexing, model calls, or publication**. Retries reuse that SHA, even if `main` moves. Input updates instead retain their existing module pin as described above. To disable branch tracking for creation, set `module_commit` to an approved full 40-character SHA; an explicit pin overrides `module_branch`.

**Branch tracking automatically trusts newly merged commits.** Protect/review changes to the module repository's `main` branch. A new or edited creation request selects the latest head; requeueing unchanged text retains its existing pin. Input updates keep their selected modules' existing pin.

The wildcard discovers only immediate children of `modules` with their own `.tf` or `.tf.json` files at that resolved SHA. It does not recursively discover deeper modules. Automatic discovery excludes any path component named `example`, `examples`, `test`, or `tests` (case-insensitive), plus hidden components. Exact directory entries can still be mixed with wildcards, but exact selectors targeting hidden/test/example paths are rejected. Indexing also ignores auxiliary README fragments (`header.md`, `footer.md`, `_header.md`, `_footer.md`) and other non-interface files. Overlapping matches are deduplicated. Recursive/embedded wildcards are not supported, and every selector must match at least one module or catalog creation fails explicitly.

`modules/naming` is excluded from discovery and cannot be selected explicitly or called separately in generated code, including cached compositions. Azure resource modules handle naming internally; their declared naming inputs and internal dependencies remain supported. Other module paths are unaffected.

On first use of a resolved catalog, the reader App downloads that pinned repository snapshot. The agent parses each selected module's Terraform definitions for inputs, defaults, constraints, outputs, and provider requirements; bounded README excerpts provide discovery context. The catalog contains concrete module paths, never wildcard source URLs.

The cached catalog retains **all approved module interfaces**; it is not limited to one model prompt. Each inference has a 160,000-character application JSON-input budget, separate from Foundry's model/token quota. The planner reduces optional README excerpts first, without dropping modules, inputs, defaults, validations, or outputs. If the complete create-request context still exceeds the budget, an extra structured inference selects candidates from an index containing every approved path, input/output names, and bounded descriptions. Composition then receives their complete interfaces plus the full discovery index. If composition returns another approved module path from that index, the planner retries once with that complete interface included. Explicit `required_module_paths` are always included. Updates use the named existing modules' interfaces directly, without discovery.

An unselected candidate is not evidence that a module is missing: uncertain coverage requires clarification. If the necessary complete interfaces still cannot fit, processing stops and asks for smaller tasks; it never silently drops required infrastructure or truncates contracts to fit. No new Azure search/indexing service is required. Existing compositions remain snapshot-cached, so successful retries need no additional inference.

The source restriction applies only to module calls in the generated code. Dependencies declared inside approved platform modules may use local paths, other Git repositories, or Terraform Registry modules such as `Azure/avm-utl-interfaces/azure`. The agent does not traverse, validate, rewrite, or pin those dependencies; their review and validation belong to platform-module maintainers and GitHub workflows. Indexing parses text only; it does not execute Terraform or module scripts.

The catalog is cached immutably in Blob Storage using the resolved commit and configured selectors as its key; cached module paths are checked against that selector scope. Updating `module_branch`, an explicit `module_commit`, or `module_directories` in tfvars requires apply and changes selection policy. New branch commits are selected by subsequent new request fingerprints without another Terraform deployment. Inaccessible repositories/branches, unmatched selectors, and incorrectly configured catalog paths are configuration/access failures, not claims that a workload module is missing.

## Status, retries, and recovery

- The poller runs every two minutes by default and enqueues up to 50 eligible tasks per poll.
- Conditional Table Storage updates enforce per-task ownership. A ten-minute Function timeout is bounded by a fifteen-minute processing lease.
- Module SHAs and immutable target-repository snapshots are checkpointed before model calls. Successful compositions include both SHAs in their cache key. Pending commits and per-file hashes let retries reconcile the whole atomic file set without duplicate PRs.
- Changed requests reuse the task's open automation PR. Human branch/file changes are not force-pushed or overwritten. A closed PR for the exact same request is not reopened automatically.
- Requests are re-read before publishing; superseded queue messages do not publish.
- The queue retries up to five deliveries. A poison handler reports final failure. Lost enqueues are recovered after five minutes; interrupted processing/retry records are reconciled after thirty minutes.
- Status is written as an idempotent Boards comment. Existing process states are not changed and tasks are not automatically closed.
- Generation-policy updates advance the request-policy version so earlier outcomes/cached compositions are not reused. After deploying this version, re-add the ready tag to regenerate task-owned output with matching variable files and no standalone naming call. Existing descriptions with `target_directory` keep their explicit directory; omit it only when root output is intended. Remove any explicit `modules/naming` requirement. Table Storage deletion is not required.
- The ready tag is removed on publication, rejection, or final failure. Correct the issue and re-add the tag to retry the same snapshot. If the fix requires a newer module branch commit, edit the request or create a new task before requeueing.
- `PR created` means publication succeeded, **not** that validation passed. The app does not wait for or poll GitHub checks.

Monitor the three Functions (`PollBoards`, `GenerateTerraform`, `ReportFailedRequest`) in Application Insights. Logs contain task IDs and request fingerprints rather than generated code or credentials. Destination repositories remain responsible for private-module authentication, source-policy checks, Terraform validation/plan, and review.

Each generation run now logs a single structured trace line with Foundry usage totals (`calls`, `input_tokens`, `output_tokens`, `total_tokens`, `cached_input_tokens`) keyed by task and request fingerprint. Terraform deploys an Application Insights workbook by default (`enable_run_usage_workbook = true`) so operators can review per-run token usage and hourly totals. The workbook includes a `TimeRange` picker (default: last 4 hours) that drives all queries. The outputs `run_usage_workbook_id` and `run_usage_workbook_name` identify that workbook; set `enable_run_usage_workbook = false` to skip it.

### Foundry rate limits (HTTP 429)

An HTTP 429 from Foundry is a throttling response, not a Boards pickup or module-source rejection. Check the deployment's tokens-per-minute (TPM) and requests-per-minute (RPM) allocation, as well as available subscription quota for the same model, region, and deployment type. The full catalog contributes to input-token usage.

The example uses `capacity = 100` inside the `model` object, allocating 100,000 TPM for this GPT-4.1-mini Standard deployment rather than 10,000 TPM at capacity 10. Capacity units are model-specific. Review and apply a normal Terraform plan after adjusting this value; keep the existing model, placement, and `function_bootstrap_only = false` for an already-published app.

Queue failures are retried after two minutes, up to five deliveries. Let an active request retry after the capacity update instead of repeatedly requeueing it manually. If bounded retries have already ended and the agent removed the ready tag, re-add `Terraform-Ready` and save. No request edit or state deletion is needed for a capacity-only change.

Standard is pay-as-you-go: allocating more rate-limit quota is not a fixed-price PTU reservation. Charges depend on token usage, and allowing higher throughput can permit higher consumption. Increasing the allocation does not guarantee that all transient throttling disappears. See [Azure OpenAI quota and rate limits](https://learn.microsoft.com/en-us/azure/foundry-classic/openai/how-to/quota).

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
terraform -chdir=infra test
```

Tests use fixture modules and fake external services. They do not prove access to your private repository, deployed model quota, or live Azure/GitHub/Boards behavior. A live pilot with real tfvars is still required.

The Terraform publishing tests mock every provider and use clearly fake PAT files under `infra/tests/fixtures`. They plan the bootstrap/publish/legacy modes without deploying Azure resources.

See [the architecture plan](architecture-plan.md) for the design and approval boundaries.
