#!/usr/bin/env bash

# The controller is executable by root through the runner's sudo rule.
set -Eeuo pipefail
controller="/usr/local/sbin/clouds-bots-deploy"
exec sudo --non-interactive "$controller" deploy --source "${CI_PROJECT_DIR:-$(pwd)}" --release "$(git rev-parse HEAD)"
