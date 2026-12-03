# Load & Failure Test Results

> [!IMPORTANT]
> Benchmark numbers have **not been recorded yet** because the Docker daemon was not running when Milestone 6 was authored. No synthetic or estimated numbers are included here—run the commands below against the live Docker Compose stack and paste the actual k6 / script output into the table.

## How to Run

### 1. Start the 3-instance stack
```bash
docker compose up --build -d
```

### 2. Seed sample flags and measure SSE propagation
```bash
python load/seed_and_benchmark.py --base-url http://localhost:8080
```
Copy the printed `SDK_KEY` and `SSE_PROPAGATION_MS`.

### 3. Run the k6 `/evaluate` load test
Using Dockerized k6 (no local k6 install required):
```bash
docker run --rm --network host -i \
  -e BASE_URL=http://localhost:8080 \
  -e SDK_KEY=<YOUR_SDK_KEY> \
  grafana/k6 run - < load/evaluate_load.js
```

### 4. Failure Scenarios to Verify Manually
1. **Kill one API instance** (`docker compose stop api-2`): nginx routes `/evaluate` and `/sdk/config` to `api-1` and `api-3`; connected SDK clients reconnect to `/sdk/stream` with exponential backoff and zero stale evaluation.
2. **Restart Redis** (`docker compose restart redis`): API instances clear in-memory caches while Pub/Sub is disconnected, serve directly from PostgreSQL, then re-subscribe and run `catch_up_active_environments()` on reconnect.
3. **Stop all API instances** (`docker compose stop api-1 api-2 api-3`): the Python SDK in `demo/app.py` continues evaluating flags locally from its last known config.

## Recorded Measurements

| Test | Metric | Measured Result |
| --- | --- | --- |
| `POST /evaluate` (k6, 50 VUs) | `http_req_duration` p50 | *Pending run* |
| `POST /evaluate` (k6, 50 VUs) | `http_req_duration` p95 | *Pending run* |
| `POST /evaluate` (k6, 50 VUs) | `http_req_duration` p99 | *Pending run* |
| `POST /evaluate` (k6, 50 VUs) | Throughput (`http_reqs`/sec) | *Pending run* |
| `POST /evaluate` (k6, 50 VUs) | Error rate (`checks`) | *Pending run* |
| Flag flip -> SSE delivery (`seed_and_benchmark.py`) | End-to-end propagation | *Pending run* |
