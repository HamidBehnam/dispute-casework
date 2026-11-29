-- As the Entra administrators group, before the migrations. psql takes the
-- group's access token as its password (Microsoft Learn, "Use Microsoft Entra ID
-- Authentication in Azure Database for PostgreSQL Flexible Server",
-- learn.microsoft.com/en-us/azure/postgresql/security/security-entra-configure):
--   PGPASSWORD="$(az account get-access-token --resource-type oss-rdbms --query "[accessToken]" -o tsv)" \
--   psql "host=<server> dbname=postgres user=<administrators group>" -v upn="$TEST_USER_UPN" -f part-a.sql
\connect postgres
SELECT pgaadauth_create_principal(:'upn', false, false);
\connect dcw
CREATE EXTENSION IF NOT EXISTS vector;
