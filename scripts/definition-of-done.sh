#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  ""|--fast) ;;
  *) echo "usage: $0 [--fast]" >&2; exit 2 ;;
esac
if (( $# > 1 )); then
  echo "usage: $0 [--fast]" >&2
  exit 2
fi

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src pytest -q tests/
