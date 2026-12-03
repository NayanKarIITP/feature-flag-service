# Feature Flag Service

Self-hosted feature flag service built with **Python (FastAPI + `asyncpg`)**, **PostgreSQL**, and **Redis** (added in Milestone 3).

## Quick Start

```bash
docker compose up --build
```

The API listens on `http://localhost:8000` with a bootstrap admin key set in `docker-compose.yml` (`ff_adm_dev_bootstrap_key_change_me`).

## Running Tests Locally

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"

# Unit tests (no DB required)
pytest tests/unit -v

# Integration tests (requires PostgreSQL running)
docker compose up -d postgres
pytest tests/integration -v
```

## Milestone Progress
- [x] Milestone 1: Setup, schema & migrations, project/environment/flag CRUD, API key auth
- [ ] Milestone 2: Evaluation engine + `POST /evaluate`
- [ ] Milestone 3: Redis caching, config versioning, audit log
- [ ] Milestone 4: SSE + Redis Pub/Sub, 3 instances behind nginx
- [ ] Milestone 5: Python SDK + demo app
- [ ] Milestone 6: k6 load & failure tests, `RESULTS.md`
