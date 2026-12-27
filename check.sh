#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export HUSKY=0

case "${1:-tests}" in
  tests)
    docker compose -f docker/test.compose.yaml run --rm -T --no-deps autofixer-checks \
      python3 -B -m unittest discover -s tests -v
    ;;
  compose)
    for f in docker/*.compose.yaml; do
      docker compose -f "$f" config -q
    done
    ;;
  all)
    for f in docker/*.compose.yaml; do
      docker compose -f "$f" config -q
    done
    docker compose -f docker/test.compose.yaml run --rm -T --no-deps autofixer-checks \
      python3 -B -m unittest discover -s tests -v
    ;;
  *)
    echo 'Usage: bash check.sh [tests|compose|all]' >&2
    exit 2
    ;;
esac
