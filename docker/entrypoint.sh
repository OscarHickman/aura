#!/bin/bash
set -e

mkdir -p /app/data /app/user_credentials
touch /app/data/cron.log

# Lets the web app report scheduled jobs that stop running
if [ "$1" = "gunicorn" ]; then export AURA_CRON_ENABLED=1; fi

# Export environment variables for cron
printenv | grep -Ev '^(HOME|PWD|OLDPWD|SHLVL|_)=' > /etc/environment

# Start cron daemon
if [ "$1" = "gunicorn" ]; then cron; fi

# Schema upgrades run when the app opens the database (aura/database.py).

# Execute container command
exec "$@"
