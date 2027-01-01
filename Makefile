# ebay-lister — developer entry points
#
# Quick reference:
#   make install   create backend venv + install deps, install frontend packages
#   make migrate   apply alembic migrations (creates data/db/app.db)
#   make api       run FastAPI on http://127.0.0.1:8000
#   make web       run Vite dev server on http://127.0.0.1:5173
#   make test      run backend test suite
#   make backup    database snapshot + photo mirror to BACKUP_DEST (see scripts/backup_all.py)

PYTHON ?= python3
VENV := backend/.venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
ALEMBIC := $(VENV)/bin/alembic
UVICORN := $(VENV)/bin/uvicorn
RUFF := $(VENV)/bin/ruff

# Backup folder for `make backup` / `backup-verify` / `restore-db`, e.g.
#   make backup BACKUP_DEST="/path/to/My Drive/ebay-lister-backups"
# Leave it unset to use $EB_LISTER_BACKUP_DEST from your shell instead; the scripts never guess.
BACKUP_DEST ?=
BACKUP_DEST_ARG := $(if $(BACKUP_DEST),--dest "$(BACKUP_DEST)")

.DEFAULT_GOAL := help

.PHONY: help install install-backend install-frontend migrate migration api web test lint typecheck build-web clean backup backup-verify restore-db

help:
	@echo "ebay-lister make targets"
	@echo "  install           install backend + frontend dependencies"
	@echo "  install-backend   create backend/.venv and install Python deps"
	@echo "  install-frontend  npm install in frontend/"
	@echo "  migrate           alembic upgrade head (creates data/db/app.db)"
	@echo "  migration         alembic autogenerate revision, e.g. make migration m='add foo'"
	@echo "  api               run FastAPI with --reload on 127.0.0.1:8000"
	@echo "  web               run Vite dev server on 127.0.0.1:5173"
	@echo "  test              run pytest"
	@echo "  lint              run ruff"
	@echo "  typecheck         run mypy on backend and tsc on frontend"
	@echo "  build-web         production build of the frontend"
	@echo "  backup            DB snapshot + photo mirror to BACKUP_DEST (or \$$EB_LISTER_BACKUP_DEST)"
	@echo "  backup-verify     verify the newest DB archive in the backup folder"
	@echo "  restore-db        restore the newest DB archive (stop the API first; FORCE=1 overwrites)"
	@echo "  clean             remove caches and build artifacts (keeps data/)"

install: install-backend install-frontend

install-backend:
	$(PYTHON) -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -e "backend[dev]"

install-frontend:
	cd frontend && npm install

migrate:
	cd backend && .venv/bin/alembic upgrade head

migration:
	cd backend && .venv/bin/alembic revision --autogenerate -m "$(m)"

api:
	cd backend && .venv/bin/uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

web:
	cd frontend && npm run dev

test:
	cd backend && .venv/bin/pytest -q

lint:
	cd backend && .venv/bin/ruff check app tests

typecheck:
	cd backend && .venv/bin/mypy app
	cd frontend && npx tsc --noEmit

build-web:
	cd frontend && npm run build

# Local backup: WAL-safe DB snapshot + incremental mirror of data/processed. Runs from backend/
# because DATABASE_URL and DATA_DIR are relative. Idempotent: a second run the same day skips
# both. See scripts/launchd/com.ebay-lister.backup.plist.example for the nightly schedule.
backup:
	cd backend && .venv/bin/python scripts/backup_all.py $(BACKUP_DEST_ARG)

backup-verify:
	cd backend && .venv/bin/python scripts/backup_all.py $(BACKUP_DEST_ARG) --verify

# Deliberately runs WITHOUT --force: an accidental `make restore-db` cannot overwrite app.db.
# Add FORCE=1 only once the backend is stopped and you mean it.
restore-db:
	@echo "STOP THE API FIRST (Ctrl-C the uvicorn terminal): SQLite must not have app.db open"
	@echo "while the file is replaced. Restoring the newest archive in the backup folder."
	@echo "Add FORCE=1 to overwrite the existing database."
	cd backend && .venv/bin/python scripts/backup_all.py $(BACKUP_DEST_ARG) --restore-db $(if $(FORCE),--force)

clean:
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
	rm -rf backend/.pytest_cache backend/.mypy_cache backend/.ruff_cache frontend/dist frontend/node_modules/.vite
