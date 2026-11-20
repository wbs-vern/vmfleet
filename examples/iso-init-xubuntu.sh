#!/bin/sh
# One-shot Xubuntu installer VM. Safe to paste as a single word path.
set -e
cd "$(dirname "$0")/.."
exec ./vmfleet.py iso-init xubuntu --define --start --force "$@"
