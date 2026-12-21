#!/usr/bin/env bash
set -euo pipefail
source ./lib.sh
greet "${1:-world}"
