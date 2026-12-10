"""Read a few literal values out of the app's source without importing it:
FIELD_DESCRIPTIONS (shared/ai_client.py) and the Lending field list the AI
mapping offers (LENDING_DQ_CONFIG in web_api/main.py). Parsing the literals
keeps the tests on the real values instead of a hand-copied duplicate.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LENDING_FIELDS_PY = REPO_ROOT / "web_api" / "main.py"
AI_CLIENT_PY = REPO_ROOT / "shared" / "ai_client.py"


def _parse_module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def get_field_descriptions() -> dict:
    """The FIELD_DESCRIPTIONS dict literal from shared/ai_client.py."""
    tree = _parse_module(AI_CLIENT_PY)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "FIELD_DESCRIPTIONS" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(
        "FIELD_DESCRIPTIONS assignment not found in shared/ai_client.py - did it get renamed?"
    )


def get_lending_input_columns() -> list[tuple[str, bool]]:
    """LENDING_DQ_CONFIG['input_columns'] - a literal list of (field, required) pairs."""
    tree = _parse_module(LENDING_FIELDS_PY)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "LENDING_DQ_CONFIG" for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            for k, v in zip(node.value.keys, node.value.values, strict=True):
                if isinstance(k, ast.Constant) and k.value == "input_columns":
                    return ast.literal_eval(v)
    raise AssertionError(f"LENDING_DQ_CONFIG.input_columns not found in {LENDING_FIELDS_PY.name}")
