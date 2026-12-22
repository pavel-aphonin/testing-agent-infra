#!/usr/bin/env bash
# Launch with bash testing-agent-infra/scripts/local-demo/run.sh [speedup]
# Requires locally built testing-agent-infra-backend, pgvector/pgvector:pg17, redis:7-alpine.
set -euo pipefail
cd "$(dirname "$0")/../../.."
speed=${1:-1}
mkdir -p output
out=$(mktemp -d "$PWD/output/markov-replay.XXXXXX")
echo "Results $out"
printf 'speed=%s\nserverless=%s\n' "$speed" "${SIMULATE_VERCEL:-0}" > "$out/scenario.txt"
network=$(docker network create --internal "demo-$$")
containers=()
cleanup() {
  for id in "${containers[@]}"; do docker rm -fv "$id" >/dev/null; done
  docker network rm "$network" >/dev/null
}
trap cleanup EXIT
password=$(openssl rand -hex 24)
db=$(docker run --pull=never -d --network "$network" --network-alias markov-perf-db \
  -e POSTGRES_PASSWORD="$password" -e POSTGRES_DB=markov pgvector/pgvector:pg17)
containers+=("$db")
cache=$(docker run --pull=never -d --network "$network" --network-alias markov-perf-cache redis:7-alpine)
containers+=("$cache")
for i in {1..40}; do docker exec "$db" pg_isready -h 127.0.0.1 -U postgres -d markov >/dev/null && break; sleep 1; done
api=$(docker run --pull=never -d --network "$network" \
  -v "$PWD/testing-agent-backend:/app:ro" -v "$out:/bench" \
  -v "$PWD/testing-agent-infra/scripts/local-demo:/scripts:ro" \
  -v "$PWD/testing-agent-explorer-integration/explorer/local_demo.py:/tmp/local_demo.py:ro" \
  -e VERCEL="${SIMULATE_VERCEL:-}" -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/app:/tmp \
  -e DATABASE_URL="postgresql+asyncpg://postgres:$password@markov-perf-db/markov" \
  -e REDIS_URL=redis://markov-perf-cache:6379/0 -e INITIAL_ADMIN_EMAIL=perf@example.org \
  -e INITIAL_ADMIN_PASSWORD="$(openssl rand -hex 24)" -e JWT_SECRET="$(openssl rand -hex 32)" \
  -e WORKER_TOKEN="$(openssl rand -hex 32)" -e CRON_SECRET="$(openssl rand -hex 24)" \
  testing-agent-infra-backend uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log)
containers+=("$api")
for i in {1..50}; do
  if docker exec "$api" python -c 'import socket; socket.create_connection(("127.0.0.1",8000),1).close()' 2>/dev/null; then break; fi
  sleep 1
done
if [[ "${QUOTA_ONLY:-0}" = 1 ]]; then
  docker exec "$api" python /scripts/bench.py 2 1 quota
  exit
fi
docker exec -e TEST_REPLAY=1 "$api" python /scripts/bench.py 1 100 smoke
stats() {
  docker exec "$db" awk '/eth0:/{print $2,$10}' /proc/net/dev
  docker exec "$db" psql -U postgres -d markov -Atc "select pg_database_size(current_database()),pg_total_relation_size('demo_previews'),pg_total_relation_size('screens'),pg_total_relation_size('edges'),(select count(*) from edges where screenshot_before_path is not null and screenshot_after_path is not null)"
}
stats > "$out/size.log"
groups=(20 100)
if [[ "${ONLY_100:-0}" = 1 ]]; then groups=(100); fi
for users in "${groups[@]}"; do
  docker exec "$api" python /scripts/bench.py "$users" "$speed" "group$users"
  stats >> "$out/size.log"
done
docker exec "$api" python /scripts/retention.py
docker exec "$api" python -m app.cleanup_demos
docker exec "$api" python -c 'import httpx,os; url="http://127.0.0.1:8000/api/internal/runs/expire-demos"; assert httpx.get(url).status_code==403; assert httpx.get(url,headers={"Authorization":"Bearer "+os.environ["CRON_SECRET"]}).json()=={"deleted":0}; print("PASS scheduler")'
