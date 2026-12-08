# ebay-lister — developer entry points
#
# Quick reference:
#   make install   create backend venv + install deps, install frontend packages
#   make migrate   apply alembic migrations (creates data/db/app.db)
#   make api       run FastAPI on http://127.0.0.1:8000
#   make web       run Vite dev server on http://127.0.0.1:5173
#   make test      run backend test suite

PYTHON ?= python3
VENV := backend/.venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
ALEMBIC := $(VENV)/bin/alembic
UVICORN := $(VENV)/bin/uvicorn
RUFF := $(VENV)/bin/ruff

.DEFAULT_GOAL := help

.PHONY: help install install-backend install-frontend migrate migration api web test lint typecheck build-web clean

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

clean:
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
	rm -rf backend/.pytest_cache backend/.mypy_cache backend/.ruff_cache frontend/dist frontend/node_modules/.vite
