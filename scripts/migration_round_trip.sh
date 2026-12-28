#!/usr/bin/env bash
# Run the migration round trip from the repository root.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$REPO_ROOT"
exec python -m scripts.migration_round_trip
