.PHONY: up down logs build test backup

up:
	docker compose up -d

build:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail=100

test:
	python3 -m pytest -q

backup:
	scripts/backup.sh
