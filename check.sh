#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export HUSKY=0

ensure_checks_image() {
  local img="${AUTOFIXER_IMAGE:-autofixer-checks:local}"
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    docker compose -f docker/test.compose.yaml build autofixer-checks
  fi
}

run_lint() {
  ensure_checks_image
  docker compose -f docker/test.compose.yaml run --rm -T --no-deps autofixer-checks \
    ruff check autofixer tests
  docker compose -f docker/test.compose.yaml run --rm -T --no-deps autofixer-checks \
    mypy autofixer
}

run_tests() {
  ensure_checks_image
  docker compose -f docker/test.compose.yaml run --rm -T --no-deps autofixer-checks \
    python3 -B -m unittest discover -s tests -v
}

run_compose() {
  for f in docker/*.compose.yaml; do
    docker compose -f "$f" config -q
  done
}

case "${1:-tests}" in
  tests)
    run_tests
    ;;
  lint)
    run_lint
    ;;
  compose)
    run_compose
    ;;
  all)
    run_compose
    run_lint
    run_tests
    ;;
  *)
    echo 'Usage: bash check.sh [tests|lint|compose|all]' >&2
    exit 2
    ;;
esac
