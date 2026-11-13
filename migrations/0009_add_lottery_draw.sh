#!/bin/sh
# E
cp $1 $1.bak
uv run python -m sqlite3 $1 'ALTER TABLE attendees ADD COLUMN lottery_draw INTEGER NOT NULL DEFAULT 0;'