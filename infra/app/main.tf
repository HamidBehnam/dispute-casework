data "azurerm_client_config" "current" {}

data "azurerm_resource_group" "dcw" {
  name = "rg-dcw-eus2"
}

locals {
  hostname      = "${var.subdomain}.${var.domain}"
  backend_image = "${data.azurerm_container_registry.dcw.login_server}/dcw-backend@${var.image_digest}"
  cerbos_image  = "ghcr.io/cerbos/cerbos:0.58.0@sha256:ef8fcc8b7a1b67fab17023113947b8f549a6225abca6cd693725242ad09322b4"
  identity_env = {
    IDENTITY_TENANT_ID = var.identity_tenant_id
    API_CLIENT_ID      = var.api_client_id
    MCP_CLIENT_ID      = var.mcp_client_id
  }
}

resource "azurerm_log_analytics_workspace" "dcw" {
  name                = "log-dcw-eus2"
  location            = data.azurerm_resource_group.dcw.location
  resource_group_name = data.azurerm_resource_group.dcw.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  daily_quota_gb      = 0.2
}

# Pulls images and reads Key Vault; never available to code (lifecycle None).
resource "azurerm_user_assigned_identity" "platform" {
  name                = "id-dcw-platform-eus2"
  location            = data.azurerm_resource_group.dcw.location
  resource_group_name = data.azurerm_resource_group.dcw.name
}

# The application's own identity (lifecycle Main).
resource "azurerm_user_assigned_identity" "main" {
  name                = "id-dcw-main-eus2"
  location            = data.azurerm_resource_group.dcw.location
  resource_group_name = data.azurerm_resource_group.dcw.name
}

data "azurerm_container_registry" "dcw" {
  name                = "crdcweus2"
  resource_group_name = data.azurerm_resource_group.dcw.name
}

resource "azurerm_role_assignment" "acr_pull" {
  scope                = data.azurerm_container_registry.dcw.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.platform.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_key_vault" "dcw" {
  name                       = "kv-dcw-eus2"
  location                   = data.azurerm_resource_group.dcw.location
  resource_group_name        = data.azurerm_resource_group.dcw.name
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
}

resource "azurerm_role_assignment" "secrets_user" {
  scope                = azurerm_key_vault.dcw.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.platform.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "secrets_officer" {
  scope                = azurerm_key_vault.dcw.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_role_assignment" "certificates_officer" {
  scope                = azurerm_key_vault.dcw.id
  role_definition_name = "Key Vault Certificates Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_key_vault_secret" "origin_header" {
  name             = "origin-header-secret"
  key_vault_id     = azurerm_key_vault.dcw.id
  value_wo         = var.origin_header_secret
  value_wo_version = 1

  depends_on = [azurerm_role_assignment.secrets_officer]
}

resource "azurerm_key_vault_secret" "bank_api_key" {
  name             = "bank-api-key"
  key_vault_id     = azurerm_key_vault.dcw.id
  value_wo         = var.bank_api_key
  value_wo_version = 1

  depends_on = [azurerm_role_assignment.secrets_officer]
}

# The key is generated inside the vault; the pending request's CSR is signed by
# Cloudflare's Origin CA and merged back. The key is exportable because the
# environment imports the certificate, key included, through the platform identity.
resource "azurerm_key_vault_certificate" "origin" {
  name         = "origin-certificate"
  key_vault_id = azurerm_key_vault.dcw.id

  certificate_policy {
    issuer_parameters {
      name = "Unknown"
    }

    key_properties {
      exportable = true
      key_size   = 2048
      key_type   = "RSA"
      reuse_key  = false
    }

    secret_properties {
      content_type = "application/x-pkcs12"
    }

    x509_certificate_properties {
      subject            = "CN=${local.hostname}"
      key_usage          = ["digitalSignature", "keyEncipherment"]
      extended_key_usage = ["1.3.6.1.5.5.7.3.1"]
      validity_in_months = 180

      subject_alternative_names {
        dns_names = [local.hostname]
      }
    }
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [azurerm_role_assignment.certificates_officer]
}

resource "azurerm_container_app_environment" "dcw" {
  name                       = "cae-dcw-eus2"
  location                   = data.azurerm_resource_group.dcw.location
  resource_group_name        = data.azurerm_resource_group.dcw.name
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.dcw.id

  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.platform.id]
  }
}

resource "azurerm_container_app" "dcw" {
  name                         = "ca-dcw-eus2"
  container_app_environment_id = azurerm_container_app_environment.dcw.id
  resource_group_name          = data.azurerm_resource_group.dcw.name
  workload_profile_name        = "Consumption"
  revision_mode                = "Single"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.platform.id, azurerm_user_assigned_identity.main.id]
  }

  registry {
    server   = data.azurerm_container_registry.dcw.login_server
    identity = azurerm_user_assigned_identity.platform.id
  }

  secret {
    name                = "origin-header-secret"
    identity            = azurerm_user_assigned_identity.platform.id
    key_vault_secret_id = azurerm_key_vault_secret.origin_header.versionless_id
  }

  secret {
    name                = "bank-api-key"
    identity            = azurerm_user_assigned_identity.platform.id
    key_vault_secret_id = azurerm_key_vault_secret.bank_api_key.versionless_id
  }

  ingress {
    external_enabled = true
    target_port      = 8000

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }

    dynamic "ip_security_restriction" {
      for_each = data.cloudflare_ip_ranges.cloudflare.ipv4_cidrs
      content {
        name             = "cloudflare-${replace(ip_security_restriction.value, "/", "-")}"
        ip_address_range = ip_security_restriction.value
        action           = "Allow"
      }
    }

    dynamic "ip_security_restriction" {
      for_each = var.developer_ip_addresses
      content {
        name             = "developer-${replace(ip_security_restriction.value, ".", "-")}"
        ip_address_range = "${ip_security_restriction.value}/32"
        action           = "Allow"
      }
    }
  }

  template {
    min_replicas = var.min_replicas
    max_replicas = 1

    # Cerbos serves the policies of the backend image the replica runs. At its
    # start the backend compares the PDP's answers with the suites of the same
    # image; it reads no policy file. The PDP does not watch its files, so until it
    # restarts it serves the policies those answers came from.
    init_container {
      name    = "policies"
      image   = local.backend_image
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["sh", "-c", "cp -R /app/src/dispute_casework/policies/_schemas /app/src/dispute_casework/policies/*.yaml /policies/"]

      volume_mounts {
        name = "policies"
        path = "/policies"
      }
    }

    container {
      name   = "backend"
      image  = local.backend_image
      cpu    = 0.36
      memory = "0.5Gi"

      env {
        name  = "AZURE_TOKEN_CREDENTIALS"
        value = "managedidentitycredential"
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.main.client_id
      }
      env {
        name        = "ORIGIN_HEADER_SECRET"
        secret_name = "origin-header-secret"
      }
      dynamic "env" {
        for_each = local.identity_env
        content {
          name  = env.key
          value = env.value
        }
      }

      startup_probe {
        transport               = "TCP"
        port                    = 8000
        initial_delay           = 1
        interval_seconds        = 1
        timeout                 = 3
        failure_count_threshold = 240
      }
      liveness_probe {
        transport               = "TCP"
        port                    = 8000
        initial_delay           = 1
        interval_seconds        = 10
        timeout                 = 1
        failure_count_threshold = 3
      }
      readiness_probe {
        transport               = "TCP"
        port                    = 8000
        initial_delay           = 3
        interval_seconds        = 5
        timeout                 = 5
        success_count_threshold = 1
        failure_count_threshold = 48
      }
    }

    container {
      name   = "cerbos"
      image  = local.cerbos_image
      cpu    = 0.13
      memory = "0.5Gi"
      args = [
        "server",
        "--set=storage.disk.directory=/policies",
        "--set=engine.strictEvaluation=true",
        "--set=schema.enforcement=reject",
        "--set=audit.enabled=true",
        "--set=audit.backend=file",
        "--set=audit.file.path=stdout",
        "--set=audit.decisionLogsEnabled=true",
        "--set=storage.disk.watchForChanges=false",
      ]
      env {
        name  = "CERBOS_NO_TELEMETRY"
        value = "1"
      }

      startup_probe {
        transport               = "HTTP"
        port                    = 3592
        path                    = "/_cerbos/health"
        initial_delay           = 1
        interval_seconds        = 1
        timeout                 = 3
        failure_count_threshold = 240
      }
      liveness_probe {
        transport               = "HTTP"
        port                    = 3592
        path                    = "/_cerbos/health"
        initial_delay           = 1
        interval_seconds        = 10
        timeout                 = 1
        failure_count_threshold = 3
      }
      readiness_probe {
        transport               = "HTTP"
        port                    = 3592
        path                    = "/_cerbos/health"
        initial_delay           = 3
        interval_seconds        = 5
        timeout                 = 5
        success_count_threshold = 1
        failure_count_threshold = 48
      }

      volume_mounts {
        name = "policies"
        path = "/policies"
      }
    }

    container {
      name    = "mcp"
      image   = local.backend_image
      cpu     = 0.13
      memory  = "0.25Gi"
      command = ["uvicorn", "dispute_casework.mcp_server:create_app", "--factory", "--host", "0.0.0.0"]
      args    = ["--port", "8001"]

      env {
        name  = "MCP_URL"
        value = "http://127.0.0.1:8001"
      }
      env {
        name  = "DATABASE_URL"
        value = var.database_url
      }
      env {
        name  = "BANK_URL"
        value = "http://127.0.0.1:8002"
      }
      env {
        name        = "BANK_API_KEY"
        secret_name = "bank-api-key"
      }
      env {
        name  = "AZURE_TOKEN_CREDENTIALS"
        value = "managedidentitycredential"
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.main.client_id
      }
      dynamic "env" {
        for_each = local.identity_env
        content {
          name  = env.key
          value = env.value
        }
      }

      startup_probe {
        transport               = "TCP"
        port                    = 8001
        initial_delay           = 1
        interval_seconds        = 1
        timeout                 = 3
        failure_count_threshold = 240
      }
      liveness_probe {
        transport               = "TCP"
        port                    = 8001
        initial_delay           = 1
        interval_seconds        = 10
        timeout                 = 1
        failure_count_threshold = 3
      }
      readiness_probe {
        transport               = "TCP"
        port                    = 8001
        initial_delay           = 3
        interval_seconds        = 5
        timeout                 = 5
        success_count_threshold = 1
        failure_count_threshold = 48
      }
    }

    container {
      name    = "mockbank"
      image   = local.backend_image
      cpu     = 0.13
      memory  = "0.25Gi"
      command = ["uvicorn", "dispute_casework.mockbank:create_app", "--factory", "--host", "0.0.0.0"]
      args    = ["--port", "8002"]

      env {
        name  = "DATABASE_URL"
        value = var.database_url
      }
      env {
        name        = "BANK_API_KEY"
        secret_name = "bank-api-key"
      }
      env {
        name  = "AZURE_TOKEN_CREDENTIALS"
        value = "managedidentitycredential"
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.main.client_id
      }

      startup_probe {
        transport               = "TCP"
        port                    = 8002
        initial_delay           = 1
        interval_seconds        = 1
        timeout                 = 3
        failure_count_threshold = 240
      }
      liveness_probe {
        transport               = "TCP"
        port                    = 8002
        initial_delay           = 1
        interval_seconds        = 10
        timeout                 = 1
        failure_count_threshold = 3
      }
      readiness_probe {
        transport               = "TCP"
        port                    = 8002
        initial_delay           = 3
        interval_seconds        = 5
        timeout                 = 5
        success_count_threshold = 1
        failure_count_threshold = 48
      }
    }

    volume {
      name         = "policies"
      storage_type = "EmptyDir"
    }
  }

  # The provider reads back an empty value for a Key Vault reference (vendor note on secret).
  lifecycle {
    ignore_changes = [secret]

    # With no IP restriction rule the ingress allows all inbound traffic.
    precondition {
      condition     = length(data.cloudflare_ip_ranges.cloudflare.ipv4_cidrs) > 0
      error_message = "Cloudflare's IPv4 range list is empty; the ingress would have no Allow rule and accept every address."
    }
  }

  depends_on = [azurerm_role_assignment.acr_pull, azurerm_role_assignment.secrets_user]
}

# azurerm 5.11.0 has no argument for identitySettings.
resource "azapi_update_resource" "identity_lifecycle" {
  type                    = "Microsoft.App/containerApps@2025-07-01"
  resource_id             = azurerm_container_app.dcw.id
  ignore_casing           = true
  list_unique_id_property = { "properties.configuration.identitySettings" = "lifecycle" }

  body = {
    properties = {
      configuration = {
        identitySettings = [
          { identity = azurerm_user_assigned_identity.platform.id, lifecycle = "None" },
          { identity = azurerm_user_assigned_identity.main.id, lifecycle = "Main" },
        ]
      }
    }
  }
}

resource "azurerm_container_app_environment_certificate" "origin" {
  count = var.origin_certificate_issued ? 1 : 0

  name                         = "origin-certificate"
  container_app_environment_id = azurerm_container_app_environment.dcw.id

  certificate_key_vault {
    identity            = azurerm_user_assigned_identity.platform.id
    key_vault_secret_id = azurerm_key_vault_certificate.origin.versionless_secret_id
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_container_app_custom_domain" "dcw" {
  count = var.origin_certificate_issued ? 1 : 0

  name                                     = local.hostname
  container_app_id                         = azurerm_container_app.dcw.id
  container_app_environment_certificate_id = azurerm_container_app_environment_certificate.origin[0].id
  certificate_binding_type                 = "SniEnabled"

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [cloudflare_dns_record.verification]
}

resource "azurerm_container_app_job" "smoke" {
  name                         = "caj-dcw-smoke-eus2"
  location                     = data.azurerm_resource_group.dcw.location
  resource_group_name          = data.azurerm_resource_group.dcw.name
  workload_profile_name        = "Consumption"
  container_app_environment_id = azurerm_container_app_environment.dcw.id
  replica_timeout_in_seconds   = 900
  replica_retry_limit          = 0

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.platform.id]
  }

  registry {
    server   = data.azurerm_container_registry.dcw.login_server
    identity = azurerm_user_assigned_identity.platform.id
  }

  secret {
    name                = "origin-header-secret"
    identity            = azurerm_user_assigned_identity.platform.id
    key_vault_secret_id = azurerm_key_vault_secret.origin_header.versionless_id
  }

  template {
    container {
      name    = "smoke"
      image   = local.backend_image
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "-m", "dispute_casework.topology_smoke"]

      env {
        name  = "PUBLIC_URL"
        value = "https://${local.hostname}"
      }
      env {
        name  = "INGRESS_URL"
        value = "https://${azurerm_container_app.dcw.ingress[0].fqdn}"
      }
      env {
        name  = "INTERNAL_URL"
        value = "http://${azurerm_container_app.dcw.name}"
      }
      env {
        name        = "ORIGIN_HEADER_SECRET"
        secret_name = "origin-header-secret"
      }
    }
  }

  depends_on = [azurerm_role_assignment.acr_pull, azurerm_role_assignment.secrets_user]
}

resource "azapi_update_resource" "job_identity_lifecycle" {
  type                    = "Microsoft.App/jobs@2025-07-01"
  resource_id             = azurerm_container_app_job.smoke.id
  ignore_casing           = true
  list_unique_id_property = { "properties.configuration.identitySettings" = "lifecycle" }

  body = {
    properties = {
      configuration = {
        identitySettings = [
          { identity = azurerm_user_assigned_identity.platform.id, lifecycle = "None" },
        ]
      }
    }
  }
}
