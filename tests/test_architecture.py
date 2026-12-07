"""Structural guards for the application composition."""
import ast
from pathlib import Path

from gateway import main
from gateway.app import app
from gateway.worker import (
    BaseWorker,
    CredentialSyncWorker,
    JobWorker,
    SingleInstanceJobWorker,
    SupervisedWorker,
)

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "gateway"

_CRITICAL_RE_EXPORTS = (
    "Session",
    "create_app",
    "create_bot",
    "dispatch_template_message",
    "notification_token_digest",
    "process_jobs",
    "settings",
)


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _imports_entrypoint(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name == "gateway.main" for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        if node.module == "gateway.main":
            return True
        # ``from .main import`` / ``from ..main import`` inside the package.
        return bool(node.level) and node.module == "main"
    return False


def test_main_re_exports_the_application_and_compatibility_api():
    assert main.app is app
    for name in _CRITICAL_RE_EXPORTS:
        assert hasattr(main, name), name


def test_main_declares_no_routes_or_domain_classes():
    """The entry point is a re-export surface, not another place for logic."""
    for node in _tree(Path(main.__file__)).body:
        assert not isinstance(node, ast.ClassDef), f"class {node.name} belongs in a module"
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and isinstance(decorator.func.value, ast.Name)
                    and decorator.func.value.id == "app"
                ):
                    raise AssertionError(f"route {node.name} must live in gateway.routers")


def test_package_modules_do_not_import_the_entrypoint():
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        if path.name == "main.py":
            continue
        if any(_imports_entrypoint(node) for node in ast.walk(_tree(path))):
            offenders.append(str(path.relative_to(PACKAGE)))
    assert not offenders, f"Import gateway.db/app instead of gateway.main: {offenders}"


def test_worker_hierarchy_exposes_the_supervision_contract():
    assert issubclass(SupervisedWorker, BaseWorker)
    assert issubclass(JobWorker, SupervisedWorker)
    assert issubclass(SingleInstanceJobWorker, SupervisedWorker)
    assert issubclass(CredentialSyncWorker, SupervisedWorker)


# --------------------------------------------------------------------------------------
# Layer contract: transport/domain (backend) < plugins (bots) < services < runtime/api.
# ``core`` modules (app, db, worker, main, schemas) compose the layers and may import any.
# The documented ingress and work-policy seams can consult the bot registry.
# --------------------------------------------------------------------------------------
LAYERS = {"backend", "services", "routers", "runtime", "bots"}
ALLOWED_EDGES = {
    "backend": {"backend", "bots"},
    "bots": {"backend", "bots", "services"},
    "services": {"backend", "bots", "services"},
    "runtime": {"backend", "bots", "services", "runtime"},
    "routers": {"backend", "bots", "services", "routers"},
}
# The plugin base class is the one remaining seam with runtime imports into higher
# layers; every other module must import at module scope.
LAZY_IMPORT_ALLOWLIST = {"bots/base.py"}


def _source_layer(path: Path) -> str:
    parts = path.relative_to(PACKAGE).parts
    return parts[0] if len(parts) > 1 and parts[0] in LAYERS else "core"


def _absolute_module(path: Path, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    base = [PACKAGE.name, *path.relative_to(PACKAGE).parts[:-1]]
    base = base[: len(base) - node.level + 1]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _target_layers(path: Path, node: ast.Import | ast.ImportFrom) -> set[str]:
    if isinstance(node, ast.Import):
        modules = [alias.name for alias in node.names]
    else:
        package = _absolute_module(path, node)
        modules = [f"{package}.{alias.name}" for alias in node.names]
    return {
        module.split(".", 2)[1] for module in modules
        if module.startswith(f"{PACKAGE.name}.") and module.split(".", 2)[1] in LAYERS
    }


def _imports(tree: ast.Module) -> list[tuple[ast.Import | ast.ImportFrom, bool]]:
    """Yield package imports and whether they are deferred inside a function."""
    found: list[tuple[ast.Import | ast.ImportFrom, bool]] = []

    def visit(node: ast.AST, *, lazy: bool) -> None:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            for child in node.body:
                visit(child, lazy=False)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append((node, lazy))
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.walk(node):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    found.append((child, True))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, lazy=lazy)

    for statement in tree.body:
        visit(statement, lazy=False)
    return found


def test_layers_only_import_downward():
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        source = _source_layer(path)
        if source == "core":
            continue
        for node, _lazy in _imports(_tree(path)):
            for target in sorted(_target_layers(path, node) - ALLOWED_EDGES[source]):
                offenders.append(f"{path.relative_to(PACKAGE)}: {source} -> {target}")
    assert not offenders, "Layers may only import downward: " + ", ".join(offenders)


def test_backend_never_imports_services_or_api():
    offenders = []
    for path in (PACKAGE / "backend").rglob("*.py"):
        for node, _lazy in _imports(_tree(path)):
            for target in sorted(_target_layers(path, node) & {"services", "routers", "runtime"}):
                offenders.append(f"{path.relative_to(PACKAGE)} -> {target}")
    assert not offenders, "backend must not depend on higher layers: " + ", ".join(offenders)


# The transport/domain layer may consult the template registry only at these two
# seams: BotX ingress (message_command/get_template) and the agent work-policy check.
BACKEND_TO_BOTS_ALLOWLIST = {"backend/bot.py", "backend/agent_passes.py"}


def test_backend_to_bots_edges_are_explicit():
    offenders = []
    for path in (PACKAGE / "backend").rglob("*.py"):
        rel = str(path.relative_to(PACKAGE))
        for node, _lazy in _imports(_tree(path)):
            if "bots" in _target_layers(path, node) and rel not in BACKEND_TO_BOTS_ALLOWLIST:
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "backend may import bots only through the documented seams "
        f"{sorted(BACKEND_TO_BOTS_ALLOWLIST)}: " + ", ".join(offenders)
    )


def test_imports_are_module_level_outside_the_plugin_seam():
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        if str(path.relative_to(PACKAGE)) in LAZY_IMPORT_ALLOWLIST:
            continue
        for node, lazy in _imports(_tree(path)):
            if lazy and _target_layers(path, node):
                offenders.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    assert not offenders, "Move deferred imports to module scope: " + ", ".join(offenders)
