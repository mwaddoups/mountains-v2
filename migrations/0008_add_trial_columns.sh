#!/bin/sh
# Adds extra metadata needed for tracking trial members properly
cp $1 $1.bak
uv run python -m sqlite3 $1 'ALTER TABLE users ADD COLUMN trial_start_date DATE;'
uv run python -m sqlite3 $1 'ALTER TABLE users ADD COLUMN finished_trial BOOLEAN NOT NULL DEFAULT false;'
