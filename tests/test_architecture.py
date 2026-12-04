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
