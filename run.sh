#!/bin/bash
# Daily run, started automatically by the schedule set up in setup.command.
cd "$(dirname "$0")" || exit 1
mkdir -p data
set -a; . ./.env; set +a
caffeinate -i .venv/bin/python -m dealfinder.main >> data/run.log 2>&1
