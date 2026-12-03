# Design Decisions

This document records the major architectural choices, alternatives considered, and trade-offs made across each milestone.

---

## Milestone 1: Schema, Migrations, CRUD, and API Key Auth

### 1. Splitting `flags` and `flag_environments`
- **Decision:** Store project-wide flag metadata (`key`, `name`, `flag_type`, `variations`) in `flags`, and per-environment evaluation state (`enabled`, `off_variation`, `targets`, `rules`, `default_rule`) in `flag_environments`.
- **Alternative:** A single `flags` table keyed by `(project_id, environment_id, key)` duplicating variations everywhere, or storing a single JSON blob for all environments.
- **Why:** Flag keys, types, and variation definitions belong to the project (changing a variation contract affects all environments), whereas rollout rules and on/off kill switches must be completely independent between `dev`, `staging`, and `prod`.
- **Trade-off:** Creating a flag or adding a new environment must create `flag_environments` rows across existing environments/flags inside a transaction.

### 2. `JSONB` for `variations`, `targets`, and `rules`
- **Decision:** Store `variations`, `targets`, and `rules` as `JSONB` columns on `flags` and `flag_environments`, validated on write by Pydantic v2 schemas.
- **Alternative:** Normalized relational child tables (`variations`, `flag_targets`, `flag_rules`, `rule_clauses`, `rollout_slices`).
- **Why:** A flag's configuration is always read and written as one cohesive unit for evaluation and caching. `JSONB` avoids 4–5 way joins when loading environment configs and preserves exact rule ordering naturally in a JSON array.
- **Trade-off:** Foreign keys cannot be enforced inside `JSONB` (e.g., referencing a variation key), so application-level validation (`validate_flag_env_against_variations`) enforces referential integrity before every update.

### 3. Raw SQL + `asyncpg` instead of an ORM
- **Decision:** Use `asyncpg` with numbered `.sql` migration files and a lightweight startup runner protected by `pg_advisory_xact_lock`.
- **Alternative:** SQLAlchemy ORM + Alembic.
- **Why:** Direct SQL keeps latency low, makes transactions and locks explicit, and avoids ORM abstraction leaks. Using a PostgreSQL advisory transaction lock ensures multiple service instances starting concurrently do not race on migrations.
- **Trade-off:** Queries are hand-written SQL strings checked by integration tests against real PostgreSQL rather than static ORM models.

### 4. SHA-256 Hashing for API Keys (Admin vs SDK)
- **Decision:** Issue random 32-byte keys prefixed with `ff_adm_` or `ff_sdk_`, store only `key_prefix` (for display) and `SHA-256(raw_key)` in `api_keys`, and return the raw key only once at creation.
- **Alternative:** Storing plaintext keys, or using `bcrypt`/`argon2`.
- **Why:** Plaintext keys expose production secrets on a DB leak. Password hashes like `bcrypt` intentionally cost ~50–100 ms per check, which would destroy `/evaluate` throughput. Because API keys are high-entropy random tokens (not human-chosen passwords), `SHA-256` resists preimage/dictionary attacks while staying sub-millisecond on every request.
- **Trade-off:** Keys cannot be recovered after creation—if lost, a new key must be issued and the old one revoked (`revoked_at`).
