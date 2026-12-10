PORT ?= 8765
export BABY_PORT := $(PORT)

.PHONY: up up-public down logs build test lint update admin

build:
	docker compose build

up:
	docker compose up --build -d --wait
	@echo "Baby tracker: http://localhost:$(PORT)"

# Public stack with the tunnel; secrets are read from KeePassXC (needs BABY_KEEPASS_DB).
up-public:
	./start-public.sh

down:
	docker compose down

logs:
	docker compose logs -f --tail 100

test:
	uv run pytest

lint:
	uv run ruff check . && uv run mypy babytracker

# Stop, snapshot the DB to backups/, and replace the code from a code-only zip.
#   make update                      (looks for ../baby-tracker-update.zip, then ~/baby-tracker-update.zip)
#   make update ZIP=/path/to.zip UP=1   (UP=1 also rebuilds and starts)
update:
	./update.sh $(ZIP) $(if $(UP),--up)

# Manage admins; the service must be stopped (DuckDB allows one process on the file).
#   make admin CMD=add EMAIL=me@example.com   (CMD: add | remove | list)
admin:
	docker compose run --build --rm --no-deps tracker python -m babytracker.admin $(CMD) $(EMAIL)
