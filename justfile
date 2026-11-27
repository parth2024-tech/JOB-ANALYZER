set shell := ["bash", "-cu"]

python := ".venv/bin/python"
pytest := ".venv/bin/pytest"

default:
    @just --list

test:
    {{pytest}} tests/ -v

lint:
    ruff check app/ tests/ scraper.py web_server.py notifier.py main.py

typecheck:
    mypy app/ scraper.py web_server.py notifier.py main.py

security:
    gitleaks protect --staged --no-banner || gitleaks detect --no-git --no-banner
    sg scan || true

validate: lint typecheck test

migrate db="jobs.db":
    {{python}} -c "from app.db.migrations import apply_migrations; import sqlite3; c=sqlite3.connect('{{db}}'); apply_migrations(c); c.close(); print('Migrations applied cleanly to {{db}}')"

backup db="jobs.db" dir="backups":
    {{python}} -m app.db.backup --db {{db}} --dir {{dir}}

web port="8080" host="0.0.0.0":
    {{python}} main.py --web --host {{host}} --port {{port}}

run:
    {{python}} main.py --test

audit-yield:
    {{python}} -m app.services.yield_audit --config config.yaml

record-fixtures:
    {{python}} -m app.services.fixture_recorder
