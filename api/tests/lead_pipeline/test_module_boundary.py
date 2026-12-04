"""Architecture guard keeping the Lead Pipeline module self-contained."""

import ast
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[2]
EXCLUDED_PREFIXES = (
    ("services", "lead_pipeline"),
    ("db", "lead_pipeline"),
    ("tests", "lead_pipeline"),
    ("alembic",),
)
LEAD_PIPELINE_ROOTS = (
    "api.services.lead_pipeline",
    "api.db.lead_pipeline",
)

ALLOWED_IMPORTS: dict[str, set[str]] = {
    "db/models.py": {"api.db.lead_pipeline.models"},
    "db/db_client.py": {"api.db.lead_pipeline"},
    "routes/main.py": {"api.services.lead_pipeline.routes"},
    "tasks/arq.py": {"api.services.lead_pipeline.tasks"},
    "services/campaign/source_sync_factory.py": {
        "api.services.lead_pipeline.campaign_source"
    },
    "tasks/workflow_completion.py": {"api.services.lead_pipeline.hooks"},
    "services/telephony/status_processor.py": {"api.services.lead_pipeline.hooks"},
    "services/campaign/campaign_call_dispatcher.py": {
        "api.services.lead_pipeline.hooks"
    },
    "services/campaign/campaign_orchestrator.py": {"api.services.lead_pipeline.hooks"},
    # Kept outside api/tests/lead_pipeline/ because it tests core model handling;
    # one test checks decision_maker._supports_thinking_level for future Gemini versions.
    "tests/test_future_model_support.py": {"api.services.lead_pipeline.decision_maker"},
}


def _outside_module_python_files():
    for path in API_ROOT.rglob("*.py"):
        relative = path.relative_to(API_ROOT)
        if ".venv" in relative.parts:
            continue
        if any(relative.parts[: len(prefix)] == prefix for prefix in EXCLUDED_PREFIXES):
            continue
        yield path, relative


def _resolve_import_from(relative: Path, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    package_parts = ["api", *relative.parts[:-1]]
    up = node.level - 1
    if up > len(package_parts):
        return node.module
    base_parts = package_parts[: len(package_parts) - up]
    if node.module:
        return ".".join([*base_parts, *node.module.split(".")])
    return ".".join(base_parts)


def _is_lead_pipeline_import(name: str) -> bool:
    return any(
        name == root or name.startswith(f"{root}.") for root in LEAD_PIPELINE_ROOTS
    )


def _imported_targets(relative: Path, node: ast.AST, allowed: set[str]) -> list[str]:
    if isinstance(node, ast.Import):
        return [
            alias.name for alias in node.names if _is_lead_pipeline_import(alias.name)
        ]
    if isinstance(node, ast.ImportFrom):
        module = _resolve_import_from(relative, node)
        if not module:
            return []
        if module in ("api.services", "api.db"):
            return [
                f"{module}.{alias.name}"
                for alias in node.names
                if alias.name == "lead_pipeline"
            ]
        if _is_lead_pipeline_import(module):
            if module in LEAD_PIPELINE_ROOTS:
                targets: list[str] = []
                for alias in node.names:
                    sub = f"{module}.{alias.name}"
                    if module in allowed and alias.name not in (
                        "models",
                        "client",
                        "*",
                    ):
                        targets.append(module)
                    else:
                        targets.append(sub)
                return targets
            return [module]
    return []


def _violations_for_source(relative: Path, source: str) -> list[str]:
    rel_posix = relative.as_posix()
    allowed = ALLOWED_IMPORTS.get(rel_posix, set())
    tree = ast.parse(source, filename=rel_posix)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for target in _imported_targets(relative, node, allowed):
            if target not in allowed:
                expected = (
                    ", ".join(sorted(allowed))
                    if allowed
                    else "api.services.lead_pipeline.hooks"
                )
                violations.append(
                    f"api/{rel_posix}:{node.lineno}: forbidden import '{target}' "
                    f"(allowed entry point: {expected})"
                )
    return violations


def test_lead_pipeline_module_boundary():
    violations: list[str] = []

    for path, relative in _outside_module_python_files():
        violations.extend(
            _violations_for_source(relative, path.read_text(encoding="utf-8"))
        )

    assert violations == [], (
        "Core Dograh files may only import the Lead Pipeline module via its "
        f"designated entry points: {violations}"
    )


def test_boundary_checker_catches_bypass_import_forms():
    def check(rel_path: str, code: str) -> list[str]:
        rel = Path(rel_path)
        allowed = ALLOWED_IMPORTS.get(rel.as_posix(), set())
        tree = ast.parse(code, filename=rel_path)
        bad: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in _imported_targets(rel, node, allowed):
                    if target not in allowed:
                        bad.append(target)
        return bad

    assert check(
        "services/other.py", "import api.services.lead_pipeline.reconciler"
    ) == ["api.services.lead_pipeline.reconciler"]
    assert check(
        "services/other.py", "from api.services.lead_pipeline import reconciler"
    ) == ["api.services.lead_pipeline.reconciler"]
    assert check("services/other.py", "from api.services import lead_pipeline") == [
        "api.services.lead_pipeline"
    ]
    assert check("services/other.py", "from .lead_pipeline import hooks") == [
        "api.services.lead_pipeline.hooks"
    ]
    assert check("db/db_client.py", "from api.db.lead_pipeline import models") == [
        "api.db.lead_pipeline.models"
    ]
    assert (
        check("db/db_client.py", "from api.db.lead_pipeline import LeadPipelineClient")
        == []
    )
    assert (
        check(
            "tasks/workflow_completion.py",
            "from api.services.lead_pipeline import hooks as lead_pipeline_hooks",
        )
        == []
    )


def test_module_boundary_guard_catches_forbidden_and_allows_entry_points():
    # Forbidden top-level, function-level, relative, package-level, and wildcard imports
    assert _violations_for_source(
        Path("services/other.py"),
        "from api.services.lead_pipeline.reconciler import settle_batch\n",
    ) == [
        "api/services/other.py:1: forbidden import 'api.services.lead_pipeline.reconciler' "
        "(allowed entry point: api.services.lead_pipeline.hooks)"
    ]
    assert _violations_for_source(
        Path("services/other.py"),
        "def f():\n    from ..services import lead_pipeline\n",
    ) == [
        "api/services/other.py:2: forbidden import 'api.services.lead_pipeline' "
        "(allowed entry point: api.services.lead_pipeline.hooks)"
    ]
    assert _violations_for_source(
        Path("services/campaign/campaign_orchestrator.py"),
        "from api.services.lead_pipeline.reconciler import settle_batch\n",
    ) == [
        "api/services/campaign/campaign_orchestrator.py:1: forbidden import "
        "'api.services.lead_pipeline.reconciler' (allowed entry point: api.services.lead_pipeline.hooks)"
    ]
    assert _violations_for_source(
        Path("db/db_client.py"),
        "from api.db.lead_pipeline import models\nfrom api.db.lead_pipeline import *\n",
    ) == [
        "api/db/db_client.py:1: forbidden import 'api.db.lead_pipeline.models' "
        "(allowed entry point: api.db.lead_pipeline)",
        "api/db/db_client.py:2: forbidden import 'api.db.lead_pipeline.*' "
        "(allowed entry point: api.db.lead_pipeline)",
    ]

    # Allowed pointer imports pass cleanly
    assert (
        _violations_for_source(
            Path("db/db_client.py"),
            "from api.db.lead_pipeline import LeadPipelineClient\n",
        )
        == []
    )
    assert (
        _violations_for_source(
            Path("tasks/workflow_completion.py"),
            "from api.services.lead_pipeline import hooks as lead_pipeline_hooks\n",
        )
        == []
    )
