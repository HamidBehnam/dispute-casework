import re
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings

from dispute_casework.database import DatabaseSettings
from dispute_casework.identity import IdentitySettings
from dispute_casework.mcp_server import McpSettings
from dispute_casework.mockbank import BankSettings

MAIN_TF = (Path(__file__).parents[1] / "infra" / "app" / "main.tf").read_text()
# A DATABASE_URL without a password signs in through the managed identity these name.
ENTRA_SIGN_IN = {"AZURE_TOKEN_CREDENTIALS", "AZURE_CLIENT_ID"}


def deployed_process(name: str) -> tuple[list[str], set[str]]:
    """The command of a container of infra/app/main.tf and its environment's names."""
    [container] = re.findall(rf'name\s*=\s*"{name}"\n(.*?)\w+_probe {{', MAIN_TF, re.S)
    command = re.search(r"command\s*=\s*\[(.*?)\]", container)
    names = set(re.findall(r'env {\s*name\s*=\s*"(.*?)"', container))
    for local in re.findall(r"for_each\s*=\s*local\.(\w+)", container):
        [values] = re.findall(rf"{local}\s*=\s*{{(.*?)}}", MAIN_TF, re.S)
        names |= set(re.findall(r"(\w+)\s*=", values))
    return re.findall(r'"(.*?)"', command[1] if command else ""), names


def setting_names(*settings: type[BaseSettings]) -> set[str]:
    return {
        (setting.model_config.get("env_prefix", "") + field).upper()
        for setting in settings
        for field in setting.model_fields
    }


@pytest.mark.parametrize(
    ("container", "module", "settings"),
    [
        (
            "mcp",
            "dispute_casework.mcp_server",
            (DatabaseSettings, McpSettings, IdentitySettings),
        ),
        ("mockbank", "dispute_casework.mockbank", (DatabaseSettings, BankSettings)),
    ],
)
def test_a_container_runs_its_module_with_the_settings_it_reads(
    container: str, module: str, settings: tuple[type[BaseSettings], ...]
) -> None:
    command, environment = deployed_process(container)
    assert command == [
        "uvicorn",
        f"{module}:create_app",
        "--factory",
        "--host",
        "0.0.0.0",
    ]
    assert environment == setting_names(*settings) | ENTRA_SIGN_IN
