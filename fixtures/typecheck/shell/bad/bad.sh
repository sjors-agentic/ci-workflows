#!/bin/sh
# Typecheck fixture: an unterminated if on purpose.
if true; then
  echo "never closed"
