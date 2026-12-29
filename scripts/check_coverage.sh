#!/usr/bin/env bash
# Запуск из любого каталога после установки тестовых зависимостей из docs/administration.md.
set -euo pipefail
cd "$(dirname "$0")/.."
export COVERAGE_RCFILE="$PWD/tests/coverage.ini"
python3 -m coverage run -m pytest -q tests/
python3 -m coverage html
python3 -m coverage report --show-missing --fail-under=100
npm --prefix tests/js test
