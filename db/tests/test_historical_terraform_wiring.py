import re
from pathlib import Path


TERRAFORM_ROOT = Path(__file__).resolve().parents[2] / "infra" / "terraform"
MODULE_DIR = TERRAFORM_ROOT / "modules" / "sa-function-app"
ENVIRONMENTS = ("dev", "stage", "prod")


def _variable_block(sql: str, name: str) -> str:
    match = re.search(
        rf'variable\s+"{re.escape(name)}"\s*\{{(.*?)\n\}}',
        sql,
        re.DOTALL,
    )
    assert match is not None, f"{name} is missing"
    return match.group(1)


def test_historical_previous_pseudonym_secret_is_optional_and_key_vault_backed():
    variables = (MODULE_DIR / "variables.tf").read_text(encoding="utf-8")
    main = (MODULE_DIR / "main.tf").read_text(encoding="utf-8")

    block = _variable_block(variables, "historical_pseudonym_previous_key_secret_name")
    assert re.search(r'default\s*=\s*""', block)
    assert "SA_HIST_PSEUDONYM_KEY_PREVIOUS" in main
    assert (
        'var.historical_pseudonym_previous_key_secret_name == "" ? "" : '
        '"@Microsoft.KeyVault(' in main
    )


def test_current_pseudonym_secret_uses_a_secret_uri_key_vault_reference():
    main = (MODULE_DIR / "main.tf").read_text(encoding="utf-8")

    assert re.search(
        r'SA_HIST_PSEUDONYM_KEY\s*=\s*"@Microsoft\.KeyVault\('
        r'SecretUri=https://\$\{var\.key_vault_name\}\.vault\.azure\.net/'
        r'secrets/\$\{var\.historical_pseudonym_key_secret_name\}\)"',
        main,
    )
    assert re.search(
        r'SA_HIST_PSEUDONYM_KEY_PREVIOUS\s*=\s*'
        r'var\.historical_pseudonym_previous_key_secret_name\s*==\s*""\s*\?\s*""\s*:\s*'
        r'"@Microsoft\.KeyVault\(SecretUri=https://\$\{var\.key_vault_name\}\.vault\.azure\.net/'
        r'secrets/\$\{var\.historical_pseudonym_previous_key_secret_name\}\)"',
        main,
    )


def test_all_historical_environments_mirror_previous_pseudonym_secret_variable():
    for environment in ENVIRONMENTS:
        variables = (
            TERRAFORM_ROOT / "environments" / environment / "variables.tf"
        ).read_text(encoding="utf-8")
        main = (
            TERRAFORM_ROOT / "environments" / environment / "main.tf"
        ).read_text(encoding="utf-8")
        _variable_block(variables, "historical_pseudonym_previous_key_secret_name")
        assert (
            "historical_pseudonym_previous_key_secret_name = "
            "var.historical_pseudonym_previous_key_secret_name"
        ) in main


def test_historical_execution_is_disabled_by_default_in_all_environments():
    for environment in ENVIRONMENTS:
        variables = (
            TERRAFORM_ROOT / "environments" / environment / "variables.tf"
        ).read_text(encoding="utf-8")
        block = _variable_block(variables, "historical_enabled")
        assert re.search(r"default\s*=\s*false", block)
