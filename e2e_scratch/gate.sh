#!/usr/bin/env bash
# Scratch stand-in for a flow's gate: it checks the committed head only.
set -euo pipefail
if [ -n "$(git status --porcelain)" ]; then
  echo "GATE FAIL: uncommitted changes; commit first"; exit 1
fi
python3 e2e_scratch/check.py
echo "GATE PASS $(git rev-parse HEAD)"
