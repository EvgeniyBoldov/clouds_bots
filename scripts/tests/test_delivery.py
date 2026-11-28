import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Sources deploy.sh without running main() and replaces every external effect
# (docker compose, nginx, state files) with log lines, so ordering can be asserted.
HARNESS = r'''
set -Eeuo pipefail
CLOUDS_BOTS_APP_ROOT="$TMP/app" CLOUDS_BOTS_ETC_ROOT="$TMP/etc" source "$ROOT/scripts/deploy.sh"
LOG="$TMP/log"; : > "$LOG"
# Keep the real compose wrapper for the guard test, then stub it for the rest.
eval "real_compose() $(declare -f compose | tail -n +2)"
mkdir -p "$TMP/bin"; printf '#!/bin/sh\necho "docker $SLOT_PORT $*" >> "%s"\n' "$LOG" > "$TMP/bin/docker"; chmod +x "$TMP/bin/docker"
PATH="$TMP/bin:$PATH"; COMPOSE_PROJECT=stub
current_value() {
  case "$1" in
    STANDBY_DIR) echo "$TMP/old" ;; STANDBY_PROJECT) echo standby ;;
    ACTIVE_SLOT) echo blue ;; ACTIVE_PROJECT) echo active ;; ACTIVE_DIR) echo "$TMP/new" ;; ACTIVE_PORT) echo 8000 ;;
  esac
}
load_bundle() { RELEASE_DIR="$1"; COMPOSE_PROJECT=stub; BLUE_PORT=8000; GREEN_PORT=8001; if [[ "$1" == "$TMP/old" ]]; then DB_REVISION=0009; else DB_REVISION=0010; fi; }
compose() { echo "compose[$SLOT_PORT:${RELEASE_DIR##*/}] $*" >> "$LOG"; }
wait_ready() { [[ "${STANDBY_READY:-yes}" == yes ]]; }
switch_upstream() { return 0; }
write_state() { echo "write_state" >> "$LOG"; }
stop_release_service() { echo "stop_release_service $3" >> "$LOG"; }
release_log() { echo "log: $*" >> "$LOG"; }
fail() { echo "fail: $*" >> "$LOG"; exit 1; }
'''


class DeliveryTests(unittest.TestCase):
    def test_preview_and_invalid_manifest(self):
        preview = subprocess.run(['bash', 'scripts/release.sh', 'preview', 'release.env'], cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn('Rebuild base:', preview.stdout)
        with tempfile.NamedTemporaryFile(mode='w', delete=False) as manifest:
            manifest.write('RELEASE_VERSION=0.1.0\nRELEASE_VERSION=0.1.1\n')
            name = manifest.name
        try:
            result = subprocess.run(['bash', 'scripts/release.sh', 'preview', name], cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
        finally:
            os.unlink(name)

    def test_shell_syntax(self):
        scripts = list((ROOT / 'scripts').glob('*.sh'))
        subprocess.run(['bash', '-n', *map(str, scripts)], check=True)


class DeployScriptTests(unittest.TestCase):
    def run_harness(self, body, **env):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('new', 'old'):
                (Path(tmp) / name).mkdir()
                (Path(tmp) / name / 'release.env').write_text('')
                (Path(tmp) / name / 'compose.yaml').write_text('services: {}\n')
            script = 'TMP="$1"; ROOT="$2"\n' + HARNESS + body
            result = subprocess.run(
                ['bash', '-c', script, 'harness', tmp, str(ROOT)],
                capture_output=True, text=True, env=os.environ | env, timeout=60, check=False,
            )
            log = (Path(tmp) / 'log').read_text().splitlines()
            return result, log

    def test_compose_refuses_to_run_without_an_explicit_slot_port(self):
        result, log = self.run_harness('RELEASE_DIR="$TMP/new"; SLOT_PORT= real_compose ps; echo BAD >> "$LOG"\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SLOT_PORT must be set', result.stderr)
        self.assertNotIn('BAD', log)
        self.assertEqual(log, ['log: EXIT: phase=startup status=1'])

    def test_compose_config_still_validates_a_bundle_without_a_slot(self):
        result, log = self.run_harness('RELEASE_DIR="$TMP/new"; real_compose config --quiet\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(log), 1)
        self.assertTrue(log[0].startswith('docker 0 compose ') and log[0].endswith(' config --quiet'), log)

    def test_rollback_downgrades_before_starting_the_standby_and_restores_on_failure(self):
        result, log = self.run_harness('rollback\n', STANDBY_READY='no')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(log, [
            # The newer active image must unapply its own revisions first.
            'compose[8000:new] run --rm --no-deps gateway alembic downgrade 0009',
            'compose[8001:old] up -d --force-recreate --remove-orphans --no-deps gateway',
            'compose[8001:old] logs --tail=100 gateway',
            'compose[8001:old] stop gateway',
            # The aborted rollback leaves the active release on its own schema.
            'compose[8000:new] run --rm --no-deps gateway alembic upgrade 0010',
            'fail: Standby release failed healthcheck; active release was not changed',
            'log: EXIT: phase=startup status=1',
        ])

    def test_rollback_switches_to_the_standby_when_it_is_healthy(self):
        result, log = self.run_harness('rollback\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(log, [
            'compose[8000:new] run --rm --no-deps gateway alembic downgrade 0009',
            'compose[8001:old] up -d --force-recreate --remove-orphans --no-deps gateway',
            'write_state',
            'stop_release_service 8000',
            'log: Rollback complete',
        ])


if __name__ == '__main__':
    unittest.main()
