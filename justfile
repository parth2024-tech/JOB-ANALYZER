set shell := ["bash", "-cu"]

python := ".venv/bin/python"
pytest := ".venv/bin/pytest"

default:
    @just --list

test:
    {{pytest}} tests/ -v

lint:
    ruff check app/ tests/ database.py scraper.py web_server.py notifier.py scheduler.py main.py

typecheck:
    mypy app/ database.py scraper.py web_server.py notifier.py scheduler.py main.py

security:
    gitleaks protect --staged --no-banner || gitleaks detect --no-git --no-banner
    sg scan || true

validate: lint typecheck test

migrate db="jobs.db":
    {{python}} -c "from app.db.migrations import apply_migrations; import sqlite3; c=sqlite3.connect('{{db}}'); apply_migrations(c); c.close(); print('Migrations applied cleanly to {{db}}')"

backup db="jobs.db" out="backups/jobs_backup.db":
    {{python}} -m app.db.backup --db {{db}} --out {{out}}

web port="8080" host="127.0.0.1":
    {{python}} main.py --web --host {{host}} --port {{port}}

run:
    {{python}} main.py --test
