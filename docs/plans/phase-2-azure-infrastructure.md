# Phase 2 — Azure infrastructure

**Status:** Not started
**Depends on:** Phase 1 complete (Snowflake account live + OAuth integration configured)
**Blocks:** Phase 3, 4

## Goal

Provision the Azure Function App, populate Key Vault with Snowflake connection settings, grant the Function App's managed identity all required scopes (Storage, Event Hubs, Snowflake), and validate the Function App starts cleanly.

## Environment Reference

### Resource Groups

| Environment | Resource Group |
|-------------|----------------|
| Dev | `<telecom-audit-rg-dev>` |
| Stage | `<telecom-audit-rg-stage>` |
| Prod | `<telecom-audit-rg-prod>` |

### Deployment SPN

| Property | Value |
|----------|-------|
| Name | `<deploy-spn>` |
| Client ID | `00000000-0000-0000-0000-000000000000` |
| Object ID | `00000000-0000-0000-0000-000000000000` |

### RBAC Access Requests

The deployment SPN (`<deploy-spn>`) requires the following role assignments:

**On the App Service Environments:**

| Resource | Environments | Role |
|----------|-------------|------|
| `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-ase-nonprod/providers/Microsoft.Web/hostingEnvironments/ase-nonprod-01` | Dev | Web Plan Contributor |
| `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-ase-prod/providers/Microsoft.Web/hostingEnvironments/ase-prod-01` | Stage, Prod | Web Plan Contributor |

**On the Resource Groups (all environments):**

| Resource Group | Role |
|----------------|------|
| `<telecom-audit-rg-dev>` | Custom - App Team Contributor |
| `<telecom-audit-rg-stage>` | Custom - App Team Contributor |
| `<telecom-audit-rg-prod>` | Custom - App Team Contributor |

### App Service Environments

The Function App is deployed onto ASE-hosted service plans. The SPN does not have read access to the ASE subscriptions, so these are referenced by resource ID.

| Environment | ASE Resource ID |
|-------------|-----------------|
| Dev | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-ase-nonprod/providers/Microsoft.Web/hostingEnvironments/ase-nonprod-01` |
| Stage | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-ase-prod/providers/Microsoft.Web/hostingEnvironments/ase-prod-01` |
| Prod | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-ase-prod/providers/Microsoft.Web/hostingEnvironments/ase-prod-01` |

---

## Prerequisites

- [ ] Phase 1 exit criteria all green.
- [ ] Snowflake account locator, warehouse name, and OAuth-mapped user captured from Phase 1.
- [ ] Azure subscription + resource group already exist (Terraform reads them as `data` blocks via `data.azurerm_resource_group.sa`).
- [ ] Azure Key Vault already exists in the resource group.
- [ ] **Upstream invoice MS Event Hub already provisioned** with a `listen` connection string available (used by `INVOICE_EVENT_HUB_CONNECTION`). Coordinate with the invoice MS team if not yet deployed.
- [ ] Operator has `Contributor` on the resource group + `Key Vault Secrets Officer` on the Key Vault.
- [ ] Terraform 1.8+ installed locally or in CI.
- [ ] `az` CLI logged in to the target subscription.

## Exit criteria

- [ ] Terraform `apply` succeeds with no diff drift.
- [ ] Function App provisioned, status = `Running` in Azure portal.
- [ ] All `app_settings` resolve (Key Vault references show ✅, not ❌).
- [ ] Managed identity has `Storage Blob Data Contributor` on the `sa-contracts` container.
- [ ] Managed identity has `Azure Event Hubs Data Sender` on the `sa-anomalies` event hub (Terraform handles this implicitly via `azurerm_eventhub_authorization_rule.sa_anomalies_send`, but verify).
- [ ] Managed identity registered as a Snowflake user with `SA_INGEST_ROLE` (this was Step 1.2 — confirm it landed correctly).
- [ ] `GET /api/health` returns `200 {"status": "ok", "service": "sa"}` (deployable empty Function App, before Phase 3 code publish).

---

## Steps

### Step 2.1 — MANUAL: Verify upstream prerequisites

**Owner:** Deploy operator.

Run through this checklist before touching Terraform:

```bash
# Resource group exists
az group show -n "$RESOURCE_GROUP_NAME" --query name -o tsv

# Key Vault exists and operator has secrets-officer role
az keyvault show -n "$KEY_VAULT_NAME" --query name -o tsv
az role assignment list --assignee "$(az account show --query user.name -o tsv)" \
  --scope "$(az keyvault show -n "$KEY_VAULT_NAME" --query id -o tsv)" -o table

# Invoice MS Event Hub namespace + hub exist
az eventhubs eventhub show \
  --namespace-name "$INVOICE_EVENTHUB_NAMESPACE" \
  --resource-group "$RESOURCE_GROUP_NAME" \
  --name "$INVOICE_EVENT_HUB_NAME" \
  --query name -o tsv
```

If any of these fail, **stop** — open the appropriate ticket (ops for RG/KV, invoice-MS team for the event hub).

### Step 2.2 — MANUAL: Populate Key Vault secrets

**Owner:** Deploy operator (Snowflake credentials are sensitive — do not delegate to an agent).

The Function App reads these via `@Microsoft.KeyVault(VaultName=...;SecretName=...)` references in [`infra/terraform/modules/sa-function-app/main.tf`](../../infra/terraform/modules/sa-function-app/main.tf):

```bash
KV="$KEY_VAULT_NAME"

az keyvault secret set --vault-name "$KV" --name "SNOWFLAKE-ACCOUNT"   --value "<orgname>-<accountname>"
az keyvault secret set --vault-name "$KV" --name "SNOWFLAKE-DATABASE"  --value "TELECOM_AUDIT_DB_DEV"
az keyvault secret set --vault-name "$KV" --name "SNOWFLAKE-SCHEMA"    --value "SERVICE_AGREEMENTS"
az keyvault secret set --vault-name "$KV" --name "SNOWFLAKE-WAREHOUSE" --value "TELECOM_AUDIT_WH_S"
az keyvault secret set --vault-name "$KV" --name "SNOWFLAKE-ROLE"      --value "TELECOM_AUDIT_DEV_ETL_ROLE"
```

### Step 2.3 — AGENT: Generate `terraform.tfvars.example`

**Goal:** Document required tfvars without committing real values.

**Automation Task:** Generate Terraform tfvars example using the prompt below.

**Prompt:**
> Goal: Create `infra/terraform.tfvars.example` documenting every variable in `infra/variables.tf` and `infra/modules/sa_function_app/variables.tf` for the SA platform deployment.
>
> Format: HCL with one variable per line, each line preceded by a `#` comment explaining the value. Do not include real secrets. Use placeholder values like `"<populate>"` for sensitive inputs and concrete defaults (e.g. `"sa-contracts"`) for non-sensitive ones.
>
> Also append a file-level header comment at the top:
> ```
> # SA platform Terraform variables — copy to terraform.tfvars and populate.
> # Sensitive values (anything marked SECRET below) MUST come from Azure Key Vault
> # references via the `azurerm_key_vault_secret` data source or `TF_VAR_*` env vars.
> # Never commit terraform.tfvars to source control.
> ```
>
> Update `.gitignore` to exclude `infra/terraform.tfvars` and `infra/*.tfstate*` if not already present.
>
> Constraints: read-only on existing Terraform; no docstrings beyond what's specified above.
>
> Deliverable: `infra/terraform.tfvars.example` (new file), `.gitignore` (modified). Confirm both paths in your reply.

### Step 2.4 — MANUAL: Create `terraform.tfvars` and review plan

**Owner:** Deploy operator.

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars
# Populate values; load secrets via TF_VAR_* env vars (DO NOT put them in tfvars)
export TF_VAR_invoice_eventhub_connection="<paste from KV>"

terraform init
terraform plan -out tfplan
# REVIEW the plan. Expect: ~10 resources to create on first apply, 0 to destroy.
# If you see any destroy operations on resources that look populated, STOP.
```

### Step 2.5 — MANUAL: Apply Terraform

**Owner:** Deploy operator. This action is hard to reverse if mistakes are made — review carefully.

```bash
terraform apply tfplan
```

Note the outputs for Phase 3:
- `function_app_default_hostname`
- `function_app_principal_id` (managed identity object ID)

### Step 2.6 — MANUAL: Grant managed identity scopes that Terraform did not handle

**Owner:** Deploy operator.

The Terraform module wires Key Vault access and the Event Hub send rule (via authorization rule + connection string), but a few RBAC scopes still need explicit grants:

```bash
PRINCIPAL_ID="$(terraform -chdir=infra output -raw function_app_principal_id)"
STORAGE_ACCOUNT_ID="$(az storage account show -n "$STORAGE_ACCOUNT_NAME" -g "$RESOURCE_GROUP_NAME" --query id -o tsv)"
CONTAINER_SCOPE="${STORAGE_ACCOUNT_ID}/blobServices/default/containers/sa-contracts"

# Storage Blob Data Contributor on the sa-contracts container only
az role assignment create \
  --assignee "$PRINCIPAL_ID" \
  --role "Storage Blob Data Contributor" \
  --scope "$CONTAINER_SCOPE"

# (Verify) Event Hub send already wired via auth rule, but confirm
az eventhubs eventhub authorization-rule show \
  --namespace-name "$EVENTHUB_NAMESPACE_NAME" \
  --eventhub-name sa-anomalies \
  --name sa-anomalies-send \
  --resource-group "$RESOURCE_GROUP_NAME" \
  --query rights
# Expected: ["Send"]
```

The Snowflake side of the identity grant was Step 1.2 — confirm the user `SA_FUNC_APP_SVC` has `LOGIN_NAME` matching the principal ID above.

### Step 2.7 — AGENT: Generate post-provision validation script

**Automation Task:** Generate Phase 2 validation script (`scripts/phase2_validate.sh`) using the prompt below.

**Prompt:**
> Goal: Create `scripts/phase2_validate.sh` that asserts the Function App and its dependencies are healthy after Terraform apply.
>
> Checks (each prints PASS/FAIL and the script exits non-zero if any fail):
> 1. `az functionapp show -n "$FUNCTION_APP_NAME" -g "$RESOURCE_GROUP_NAME" --query state -o tsv` returns `Running`.
> 2. The Function App has a system-assigned managed identity (`identity.principalId` is non-null).
> 3. App settings contain all of: `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_ROLE`, `BLOB_ACCOUNT_NAME`, `SA_CONTRACTS_CONTAINER`, `INVOICE_EVENT_HUB_CONNECTION`, `INVOICE_EVENT_HUB_NAME`, `ANOMALY_EVENT_HUB_CONNECTION`, `ANOMALY_EVENT_HUB_NAME`, `KEY_VAULT_NAME`.
> 4. Each Key Vault reference resolves successfully (`@Microsoft.KeyVault(...)` should NOT show as `Key vault reference resolution failed`).
> 5. The managed identity has `Storage Blob Data Contributor` on the `sa-contracts` container.
> 6. `GET https://${FUNCTION_APP_HOSTNAME}/api/health` returns `200` and a body containing `"service":"sa"`.
>
> Required env vars: `RESOURCE_GROUP_NAME`, `FUNCTION_APP_NAME`, `FUNCTION_APP_HOSTNAME`, `STORAGE_ACCOUNT_NAME`. Read these from Terraform outputs if available; else require them in the env.
>
> Constraints: bash only; uses `az`, `curl`, and `jq`; no docstrings; idempotent.
>
> Deliverable: `scripts/phase2_validate.sh`. Confirm path in reply.

**Note:** Check 6 will fail until Phase 3 publishes code — that's expected. Skip with `--skip-health` flag if running before Phase 3 publish.

### Step 2.8 — MANUAL: Verify Function App started

In the Azure portal, navigate to the Function App and confirm:
- **Status:** Running
- **Configuration → Application settings:** All Key Vault references show a green ✅ (not "Key vault reference resolution failed")
- **Identity → System assigned:** principal ID populated

If any KV refs fail to resolve, the access policy in Terraform did not apply correctly. Check `azurerm_key_vault_access_policy.sa_func` and re-run `terraform apply`.

---

## Validation commands

```bash
# Function App status
az functionapp show -n "$FUNCTION_APP_NAME" -g "$RESOURCE_GROUP_NAME" --query "state"

# App settings (Key Vault refs should show source as 'Key vault Reference')
az functionapp config appsettings list -n "$FUNCTION_APP_NAME" -g "$RESOURCE_GROUP_NAME" \
  | jq -r '.[] | select(.name | test("^SNOWFLAKE_|^INVOICE_|^ANOMALY_|^BLOB_|^SA_")) | "\(.name)=\(.value | .[0:60])..."'

# Managed identity grants
PRINCIPAL_ID="$(az functionapp identity show -n "$FUNCTION_APP_NAME" -g "$RESOURCE_GROUP_NAME" --query principalId -o tsv)"
az role assignment list --assignee "$PRINCIPAL_ID" -o table

# Run the generated validator
bash scripts/phase2_validate.sh --skip-health
```

## Risks

| Risk | Mitigation |
|------|------------|
| Terraform plan shows unintended destroys | The `moved` block in `infra/main.tf` handles `module.ecms_function_app → module.sa_function_app`. If state is empty (first apply) this is irrelevant. If non-empty and plan shows destroys, STOP and inspect — do not apply. |
| Key Vault access policy race condition (Function App created before policy applied) | Terraform handles dependency ordering via `azurerm_key_vault_access_policy.sa_func` referencing `azurerm_linux_function_app.sa.identity`. If you ever see KV-ref failures after a clean apply, restart the Function App from the portal — it re-resolves on startup. |
| Snowflake user created in Step 1.2 has wrong `LOGIN_NAME` | Phase 3 smoke test will surface this as a 500 from `/api/trigger-analysis`. Easier to verify upfront with `snow sql --user $LOGIN_NAME ...` from Step 1.7. |
| Cost surprise: Function App on Y1 (consumption) plan + Cortex calls | The plan uses `Y1` (consumption) — pay-per-execution, no idle cost. Cortex tokens are the real cost lever; budget review is part of Phase 4. |

## Rollback

```bash
cd infra
terraform destroy
```

This is safe — none of the resources hold persistent customer data. The Snowflake side (Phase 1) is unaffected.
