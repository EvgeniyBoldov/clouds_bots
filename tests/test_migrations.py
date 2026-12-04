"""Migration hygiene: historical revisions may not grow new dependencies on live metadata."""
from pathlib import Path

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

# These revisions predate the frozen-DDL rule and are kept for upgrade
# compatibility. New revisions must be written with explicit ``op.*`` calls.
LEGACY_METADATA_REVISIONS = {
    "0001_initial.py",
    "0004_notification_integrations.py",
    "0005_gateway_topology.py",
    "0007_kopatych_runs.py",
    "0011_agents.py",
    "0012_external_a2a_agents.py",
    "0015_bot_test_chats.py",
}


def test_new_migrations_do_not_import_live_models():
    offenders = set()
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "gateway.backend.models" in text or "Base.metadata" in text:
            offenders.add(path.name)

    new_offenders = offenders - LEGACY_METADATA_REVISIONS
    assert not new_offenders, (
        "New migrations must use explicit op.* DDL instead of live ORM metadata: "
        f"{sorted(new_offenders)}"
    )
