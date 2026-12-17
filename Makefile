.PHONY: run test lint load down

run:
	docker compose up --build

down:
	docker compose down -v

test:
	docker compose up -d --wait db
	python -m pytest tests/ -v

lint:
	python -m ruff check app tests scripts

load:
	docker compose up -d --build --wait
	python scripts/load_test.py
