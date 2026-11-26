#!/bin/sh
# We want to set trial start date post migration to creation date, for existing accounts
cp $1 $1.bak
uv run python -m sqlite3 $1 'UPDATE users SET trial_start_date = created_on_utc;'