---
title: Deployment
description: Production deployment guide
---

<!-- markdownlint-disable-file MD046 -->

This guide walks you through deploying BaselithCore in a production environment. Proper deployment is essential to ensure **reliability**, **security**, and **scalability** of the system.

!!! info "When to Use This Guide"
    Use this guide when transitioning from local development to a production environment accessible by real users. Ensure the system functions correctly locally before proceeding.

---

## Prerequisites

Before beginning deployment, verify you have:

| Requirement        | Description                       | Verification             |
| ------------------ | --------------------------------- | ------------------------ |
| **Docker**         | Docker Engine 20.10+ installed    | `docker --version`       |
| **Docker Compose** | Docker Compose V2                 | `docker compose version` |
| **Resources**      | Minimum 4GB RAM, 2 CPU cores      | Check host dashboard     |
| **Storage**        | At least 20GB disk space for data | `df -h`                  |
| **Network**        | Port 8000 (or custom) accessible  | Test connectivity        |
| **Secrets**        | Credentials ready (DB, API keys)  | `.env` file prepared     |

!!! warning "Isolated Environment"
    Never deploy on machines running other critical services without proper containerization. Always use isolated environments.

---

## Production Architecture

The production system comprises several services working together:

```mermaid
graph TB
    LB[Load Balancer / Reverse Proxy] --> B1[Backend 1]
    LB --> B2[Backend 2]
    LB --> B3[Backend N]

    B1 --> Falkor[(FalkorDB Cache/Graph)]
    B2 --> Falkor
    B3 --> Falkor

    B1 --> PG[(PostgreSQL)]
    B2 --> PG
    B3 --> PG

    B1 --> Qdrant[(Qdrant Vector DB)]
    B2 --> Qdrant
    B3 --> Qdrant

    W1[Worker 1] --> Falkor
    W2[Worker N] --> Falkor

    B1 --> Ollama[(Ollama LLM)]
    W1 --> Ollama
```

**Core Services:**

- **API** (`api` service): FastAPI server handling HTTP requests and agent orchestration
- **FalkorDB**: Unified storage for knowledge graph, caching, and task queue (Redis-compatible)
- **PostgreSQL**: Relational database for structured data persistence
- **Qdrant**: Vector database for embeddings and semantic search (optional)
- **Workers**: Async task processors for long-running operations

---

## Docker Compose

### Which file is which

Four files, and each one answers a different question. There used to be six,
with `api` and `worker` defined four times over, Jaeger and Prometheus twice,
and two files both claiming in their own headers to be the production stack.

| File | What it is |
|---|---|
| `compose.yaml` | The single-host stack: API, worker, Postgres, FalkorDB, Qdrant. `docker compose up -d`. Optional groups are **profiles**, not files: `--profile observability` (Jaeger, Prometheus, Grafana) and `--profile local-llm` (Ollama) |
| `compose.prod.yaml` | The hardened production stack, used on its own (`-f compose.prod.yaml`). Deliberately **not** an overlay on `compose.yaml`: Compose *appends* list fields when merging, so an overlay cannot take a published port or a capability away — a production file expressed as a delta would silently inherit the base's host port bindings. Explicit beats inherited here |
| `compose.dev.yaml` | Live-reload overlay: mounts the working tree over the image. `-f compose.yaml -f compose.dev.yaml` |
| `compose.sandbox.yaml` | Opt-in Docker-in-Docker overlay for sandboxed agent code. `-f compose.yaml -f compose.sandbox.yaml` |

Both stacks set `BASELITH_RUN_EVENTS_BRIDGE=redis` on the API and on the worker, so a
run executing in the worker can be followed,
[cancelled](../core-modules/orchestration.md#cancelling-a-live-run) and
[stopped](../core-modules/orchestration.md#stopping-everything-a-tenant-or-an-agent)
through the API. Run events then cross the Redis of the stack. To turn it off, set the
variable to an empty value in the shell or in `.env`; the service's `env_file` does not
override it.

The names are the Compose Specification's canonical ones: Compose looks for
`compose.yaml` ahead of the legacy docker-compose spelling, so a bare
`docker compose up` finds this stack with no `-f`. No file carries the obsolete
`version:` key.

Two files were removed rather than renamed:

- **The infrastructure-only dev file.** Its job — start Postgres, Redis and
  Qdrant while the backend runs on the host — is what
  `docker compose up -d postgres redis qdrant` already does from
  `compose.yaml`, correctly. As written it also published both stores on
  `0.0.0.0` instead of loopback, pinned `falkordb/falkordb:latest` against a
  repository rule that every runtime image is pinned, and used plain
  `postgres:16-alpine` where the main stack uses `pgvector/pgvector:pg16` — so
  the `pgvector` backend could not work in the environment meant for
  developing against it. Nothing in the repository referenced the file. (The
  production stack carried the same image divergence; see below.)
- **The observability overlay.** It is now the `observability` profile of
  `compose.yaml`. As a separate file it declared Jaeger and Prometheus a second
  time, with different port exposure from the production stack's copies, and
  required a network created elsewhere.

Ollama is now behind the `local-llm` profile and is no longer a startup
dependency of `api`/`worker`. It reserves 4GB for a runtime most deployments
replace with a hosted provider, and `depends_on: ollama: service_healthy` made
every `up` wait for a model runtime to report healthy before the API could
start — for something nothing touches until a request arrives.

### The production stack

The `compose.prod.yaml` file defines the entire infrastructure, including reverse proxy and observability.

```yaml title="compose.prod.yaml"
# Rotated json-file logs (5 x 10MB per service), referenced by every service.
x-logging: &logging
  driver: json-file
  options:
    max-size: "10m"
    max-file: "5"

services:
  # Main service: API Backend
  api:
    build:
      # One Dockerfile for every environment: multi-stage, so the compiler
      # toolchain stays in the build stage and never ships.
      context: .
    container_name: baselith-core-api
    # Docker sends SIGKILL 10 s after SIGTERM unless told otherwise. The API
    # drains open streams for up to GRACEFUL_SHUTDOWN_TIMEOUT (30 s) and then
    # tears down for up to 40 s more, so the default killed every open stream
    # and the teardown on each redeploy.
    stop_grace_period: 80s
    env_file: configs/.env.production
    environment:
      - APP_ENV=production
      - ENVIRONMENT=production
      - LOG_JSON=true
      - HOST=0.0.0.0
      - PORT=8000
      # Same value on the worker; "" in the shell or .env turns it off.
      - BASELITH_RUN_EVENTS_BRIDGE=${BASELITH_RUN_EVENTS_BRIDGE-redis}
      - DOCKER_HOST=tcp://${SANDBOX_DOCKER_HOST:?SANDBOX_DOCKER_HOST must be set}
      - DOCKER_TLS_VERIFY=1
      - DOCKER_CERT_PATH=/certs/client
      - TELEMETRY_OTEL_ENDPOINT=http://jaeger:4317
      - SENTRY_DSN=${SENTRY_DSN}
      # Trust X-Forwarded-* from the gateway's fixed address only, so per-IP
      # rate limits / admin lockout see the real client, not nginx — and no
      # other container on app_net can forge one.
      - FORWARDED_ALLOW_IPS=${FORWARDED_ALLOW_IPS:-${GATEWAY_IP:-172.28.0.10}}
    volumes:
      - ${SANDBOX_CERTS_DIR:-./deploy/sandbox/client-certs}:/certs/client:ro
      - ./data:/app/data
    networks:
      - app_net
      - obs_net
    depends_on:
      postgres:
        condition: service_healthy
      falkordb:
        condition: service_healthy
      qdrant:
        condition: service_healthy
    init: true
    read_only: true
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    tmpfs:
      - /tmp:size=64m,noexec,nosuid
    restart: unless-stopped
    logging: *logging
    deploy:
      resources:
        limits:
          pids: 1024     # processes AND threads; Chromium forks liberally
          cpus: '1.0'
          memory: 4G     # a PDF read with Docling peaks at 2.4-2.8G
    healthcheck:
      # No curl in the runtime stage (and pulling one in only for the probe
      # would widen the image): probe with the interpreter already there.
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=8)"]
      interval: 30s
      timeout: 10s
      retries: 3
      # Same budget as the image HEALTHCHECK: on the 1-CPU limit the boot
      # regularly outlasted the 150s this used to say. start_interval polls
      # every 5s meanwhile (Docker >= 25; ignored by older daemons).
      start_period: 300s
      start_interval: 5s

  # Cache and Message Queue
  # Graph Database and Cache (Redis compatible)
  falkordb:
    # Pinned: a `latest` re-pull silently changes the data plane.
    image: falkordb/falkordb:v4.20.4
    container_name: baselith-falkordb
    # REDIS_PASSWORD is REQUIRED here, like DB_PASSWORD.
    # configs/.env.production builds CACHE_REDIS_URL / QUEUE_REDIS_URL /
    # GRAPH_DB_URL from the same variable. URL-safe value
    # (`openssl rand -hex 32`), or percent-encode it.
    # Passed via REDIS_ARGS (not a command override) so the image's default
    # entrypoint keeps loading the FalkorDB graph module.
    # REDIS_APPENDONLY=yes turns the append-only file on. New volumes only:
    # see redis-tiering.md before setting it on a volume that holds data.
    environment:
      - REDIS_ARGS=--requirepass ${REDIS_PASSWORD:?REDIS_PASSWORD must be set} --appendonly ${REDIS_APPENDONLY:-no}
      # redis-cli reads REDISCLI_AUTH: the healthcheck authenticates without
      # the password on its command line.
      - REDISCLI_AUTH=${REDIS_PASSWORD}
    # Publish to host loopback so a natively-deployed app (running on the host,
    # not in a container) can reach the cache/graph at 127.0.0.1. Bound to
    # 127.0.0.1 only — not exposed on any external interface. Harmless for the
    # all-in-container deployment (services still talk over app_net).
    ports:
      - "127.0.0.1:6379:6379"
    volumes:
      # Not /data: the image starts Redis with `--dir /var/lib/falkordb/data`, so
      # a volume on /data stays empty and the data dies with the container.
      - falkordb_state:/var/lib/falkordb/data
    networks:
      - app_net
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    restart: unless-stopped
    deploy:
      resources:
        limits:
          cpus: '0.8'
          memory: 1G
    healthcheck:
      test: ['CMD-SHELL', 'redis-cli ping | grep PONG']
      interval: 10s
      timeout: 5s
      retries: 5

  # Vector store (excerpt; see compose.prod.yaml for the full service).
  # REQUIRED API key: Qdrant ships unauthenticated. The app sends the same
  # value as QDRANT_API_KEY (configs/.env.production).
  qdrant:
    image: qdrant/qdrant:v1.19.1
    environment:
      - QDRANT__SERVICE__API_KEY=${QDRANT_API_KEY:?QDRANT_API_KEY must be set}

  # Relational Database
  postgres:
    # Same image as compose.yaml — see "Postgres image and the vector store"
    # below for the collation step an EXISTING volume needs.
    image: pgvector/pgvector:pg16
    # Publish to host loopback so a natively-deployed app (running on the host,
    # not in a container) can reach Postgres at 127.0.0.1. Bound to 127.0.0.1
    # only — not exposed on any external interface. Harmless for the
    # all-in-container deployment (services still talk over app_net).
    ports:
      - "127.0.0.1:${DB_PORT:-5432}:5432"
    environment:
      - POSTGRES_DB=${DB_NAME:-baselithcore}
      - POSTGRES_USER=${DB_USER:-baselithcore}
      - POSTGRES_PASSWORD=${DB_PASSWORD:?DB_PASSWORD must be set}
    volumes:
      - postgres_data:/var/lib/postgresql/data
    networks:
      - app_net
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    # `cap_drop: ALL` alone does not work for this image: its entrypoint starts
    # as root, prepares (and chowns) the data directory, then drops to the
    # `postgres` user via gosu. Without these five, first boot fails in initdb
    # and the container restart-loops — the hardening looks applied while the
    # database never comes up. This is the minimal set for that sequence; the
    # dangerous ones (SYS_ADMIN, NET_RAW, SYS_PTRACE …) stay dropped.
    cap_add:
      - CHOWN           # chown the PGDATA volume on first boot
      - DAC_OVERRIDE    # read/write it before the ownership change lands
      - FOWNER          # chmod 0700 PGDATA as required by initdb
      - SETGID          # gosu: drop to the postgres group
      - SETUID          # gosu: drop to the postgres user
    restart: unless-stopped
    deploy:
      resources:
        limits:
          cpus: '0.5'
          memory: 512M
    healthcheck:
      test: ['CMD-SHELL', 'pg_isready -d ${DB_NAME:-baselithcore} -U ${DB_USER:-baselithcore}']
      interval: 10s
      timeout: 5s
      retries: 5

  # Worker for Async Tasks
  worker:
    build:
      context: .
    container_name: baselith-core-worker
    # The worker lets the job in hand finish for up to 100 s before it stops;
    # Docker's 10 s default killed it mid-job on every redeploy.
    stop_grace_period: 120s
    env_file: configs/.env.production
    command: python -m baselith.core.task_queue.worker
    environment:
      - APP_ENV=production
      - ENVIRONMENT=production
      - LOG_JSON=true
      - DOCKER_HOST=tcp://${SANDBOX_DOCKER_HOST:?SANDBOX_DOCKER_HOST must be set}
      - DOCKER_TLS_VERIFY=1
      - DOCKER_CERT_PATH=/certs/client
      - TELEMETRY_OTEL_ENDPOINT=http://jaeger:4317
      - SENTRY_DSN=${SENTRY_DSN}
    volumes:
      - ${SANDBOX_CERTS_DIR:-./deploy/sandbox/client-certs}:/certs/client:ro
      - ./data:/app/data
    networks:
      - app_net
      - obs_net
    depends_on:
      postgres:
        condition: service_healthy
      falkordb:
        condition: service_healthy
    init: true
    read_only: true
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    tmpfs:
      - /tmp:size=64m,noexec,nosuid
    restart: unless-stopped
    # The image HEALTHCHECK probes :8000/health, which an RQ consumer never
    # serves: inherited, it flagged the worker unhealthy after every start.
    healthcheck:
      disable: true
    logging: *logging
    deploy:
      resources:
        limits:
          pids: 1024
          cpus: '0.8'
          memory: 4G     # a PDF read with Docling peaks at 2.4-2.8G

  # Reverse Proxy
  gateway:
    image: nginx:1.31.5-alpine
    container_name: baselith-gateway
    ports:
      # IPv4 only: a bare "80:80" also binds [::]:80, and IPv6 clients then
      # arrive through docker-proxy from the bridge gateway — one shared
      # rate-limit bucket for all of them.
      - "0.0.0.0:80:80"
    volumes:
      - ./deploy/nginx/nginx.conf:/etc/nginx/nginx.conf:ro
      - ./deploy/nginx/errors:/usr/share/nginx/errors:ro
    networks:
      app_net:
        # Fixed so the api trusts exactly this peer (FORWARDED_ALLOW_IPS).
        ipv4_address: ${GATEWAY_IP:-172.28.0.10}
    depends_on:
      - api
    read_only: true
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    # NET_BIND_SERVICE alone is not enough: the master process starts as root
    # and `user nginx;` (deploy/nginx/nginx.conf) makes it fork its workers as
    # an unprivileged user, which needs SETUID/SETGID. Without them nginx exits
    # at startup with "setgid(101) failed (1: Operation not permitted)".
    # CHOWN: the master chowns its temp dirs on the /var/cache/nginx tmpfs
    # to the worker user at startup; without it nginx exits there.
    cap_add:
      - NET_BIND_SERVICE  # bind :80 as a non-root worker
      - SETGID            # master -> worker privilege drop
      - SETUID
      - CHOWN             # temp dirs on the tmpfs -> worker user
    tmpfs:
      - /var/cache/nginx
      - /var/run
      - /tmp:size=32m,noexec,nosuid
    restart: unless-stopped
    logging: *logging
    deploy:
      resources:
        limits:
          pids: 128
          cpus: '0.5'
          memory: 256M
    healthcheck:
      # The gateway's own liveness: nginx answers 204 on this path itself.
      test: ["CMD", "wget", "-q", "--spider", "http://127.0.0.1/__gateway/healthz"]
      interval: 30s
      timeout: 5s
      retries: 3

  # Optional TEI model servers (`--profile inference`): see
  # "Inference model servers" below.

  # === Observability Stack ===
  jaeger:
    image: jaegertracing/all-in-one:1.76.0
    container_name: baselith-jaeger
    environment:
      - COLLECTOR_OTLP_ENABLED=true
    ports:
      - "127.0.0.1:16686:16686"
    networks:
      - obs_net
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    restart: unless-stopped

  prometheus:
    image: prom/prometheus:v3.5.5
    container_name: baselith-prometheus
    volumes:
      - ./prometheus.yml:/etc/prometheus/prometheus.yml:ro
      - ./deploy/prometheus/alert-rules.yml:/etc/prometheus/alert-rules.yml:ro
      - ./deploy/prometheus/slo-rules.yml:/etc/prometheus/slo-rules.yml:ro
      - prometheus_data:/prometheus
    networks:
      - app_net
    command:
      - '--config.file=/etc/prometheus/prometheus.yml'
      - '--storage.tsdb.path=/prometheus'
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    restart: unless-stopped

volumes:
  falkordb_state:
  postgres_data:
  qdrant_data:
  prometheus_data:
  tei_embed_models:
  tei_rerank_models:

networks:
  app_net:
    # Fixed subnet so the gateway can hold the fixed GATEWAY_IP that
    # FORWARDED_ALLOW_IPS trusts; override APP_NET_SUBNET on collision and
    # move GATEWAY_IP into the new subnet with it.
    ipam:
      config:
        - subnet: ${APP_NET_SUBNET:-172.28.0.0/24}
  obs_net:
```

!!! warning "Production Compose Hardening"
    The backend container is intentionally **not** published directly on the host anymore. Route traffic through the reverse proxy only.
    Also avoid weak fallback credentials in production: `DB_PASSWORD` must be explicitly set, and the runtime reads both `APP_ENV` and `ENVIRONMENT` (`APP_ENV` wins) to activate production-only checks consistently. The aliases `prod`, `prd` and `live` now resolve to `production` too, and an environment name the framework does not recognise is treated as production — see [Environment naming](#environment-naming).
    As an extra hardening layer, the production compose enables `no-new-privileges` broadly, drops ambient Linux capabilities for non-privileged services, and keeps the Nginx gateway on a read-only filesystem with dedicated `tmpfs` mounts.
    The `api` and `worker` containers run with a **read-only root filesystem** too, the posture the Helm chart already had: writable paths are `/tmp` and the `./data` volume. Any plugin that writes under `/app` needs a volume of its own, and `baselith plugin enable` (which rewrites `configs/plugins.yaml`) becomes a deploy-time change, as in Kubernetes. Every service logs through the `x-logging` anchor (`json-file`, `max-size: 10m`, `max-file: 5`), so a chatty worker or a flood of edge `429`s cannot fill the host disk, and carries a `pids` limit under `deploy.resources.limits` (1024 for `api`/`worker`, 512 for Postgres, Qdrant and the TEI servers, 256 for FalkorDB, Jaeger and Prometheus, 128 for the gateway) so a fork bomb from a tool result stops at the cgroup. The `worker` disables the inherited image `HEALTHCHECK` (`healthcheck: disable: true`) — it probes `:8000/health`, which an RQ consumer never serves, and flagged the worker unhealthy after every start; `compose.yaml` does the same. The `api` start period is `300s` with `start_interval: 5s`.
    The gateway publishes `0.0.0.0:80:80` — **IPv4 only**. A bare `"80:80"` also binds `[::]:80`, and on a dual-stack host IPv6 clients reach nginx through `docker-proxy` with the bridge gateway as their source address, so every IPv6 client shared one rate-limit bucket. Put a real IPv6 listener in front, or run the daemon with `userland-proxy` off, before publishing on `[::]`. Its own healthcheck probes `/__gateway/healthz`, which nginx answers `204` itself, so a backend restart does not flag the gateway unhealthy.
    JSON logs are selected by `LOG_JSON` (default `true`), which the `api` and `worker` services set explicitly; the older `CORE_LOG_FORMAT` and `CORE_LOG_STRUCTURED` are deprecated and have no effect — see [Production Configuration](#production-configuration).
    The runtime images now honor `HOST`, `PORT`, and optional `WEB_CONCURRENCY`, so container startup stays aligned with Compose, health checks, and reverse proxy settings.
    TLS is expected to terminate on an external reverse proxy or load balancer. The bundled Nginx gateway stays on internal HTTP only and **does not trust any caller by default**: it sends `X-Forwarded-For: $remote_addr` (never appending to a client-supplied chain) and its own `$scheme` / `$server_port` as `X-Forwarded-Proto` / `-Port`. Behind a load balancer, name it in `deploy/nginx/nginx.conf` — uncomment `set_real_ip_from <LB CIDR>` and add the same CIDR to the `geo $realip_remote_addr $from_trusted_lb` block: `realip` then recovers the client address from the LB's `X-Forwarded-For`, and the LB's `X-Forwarded-Proto` / `-Port` are honoured, but only on connections whose TCP peer is the LB. Never list a range untrusted clients can connect from.
    **Behind a CDN such as Cloudflare there are two trusted hops**, the TLS terminator in front of the gateway and the CDN in front of that. List both in `set_real_ip_from` (the CDN's published ranges, for Cloudflare <https://www.cloudflare.com/ips-v4> and `/ips-v6`) with `real_ip_recursive on`; with only the terminator listed, every request reports a CDN edge address and the per-IP limits, the failed-auth throttle and the admin lockout share a handful of buckets. Lock the origin as well: the CDN's WAF, DDoS protection and rate limits hold only if the origin refuses traffic that did not come through it. Restrict 80/443 to the CDN ranges at the host firewall (ports Docker publishes bypass ufw, so the rules belong in the `DOCKER-USER` chain), use the CDN's tunnel, or have the gateway reject a request whose terminator saw a peer outside those ranges (the terminator's own `X-Real-IP` through a `geo` of the CDN ranges, judged only for connections from the terminator). And every proxied `location` sets `X-Forwarded-For` and `X-Real-IP` itself: a location that sets any `proxy_set_header` inherits none, and nginx then forwards the caller's own headers (`/health` did until this was pinned by `tests/unit/deploy/test_edge_gateway.py`).
    The production compose does not start a privileged sandbox daemon locally. API and worker connect to an external sandbox host via `SANDBOX_DOCKER_HOST` and a client cert bundle mounted from `SANDBOX_CERTS_DIR`. The default single-host `compose.yaml` follows the same rule — its Docker-in-Docker daemon moved to the opt-in `compose.sandbox.yaml` overlay (see [Opt-in sandbox overlay](#opt-in-sandbox-overlay-single-host)).
    Runtime-critical images are **pinned**, not `latest`: `falkordb/falkordb:v4.20.4` in both compose files, `ollama/ollama:0.33.2` in the default stack and `nginx:1.31.5-alpine` for the production gateway — a `latest`/`alpine` re-pull must not silently change the data plane, the local LLM runtime or the edge. Both stacks carry healthchecks for Qdrant (TCP connect probe — the image ships no curl), and `api`/`worker` gate on `condition: service_healthy` rather than `service_started`. In the production stack the `api` service used the bare list form of `depends_on`, which waits only for the container to be *created*, so it could take its first requests against a Postgres still running `initdb`; it now gates on health like the worker always did.

    **Data-tier authentication is mandatory in `compose.prod.yaml`.** `REDIS_PASSWORD` and `QDRANT_API_KEY` are required like `DB_PASSWORD`: `docker compose config` refuses to interpolate the stack without them. `REDIS_PASSWORD` arms `--requirepass` on FalkorDB and is embedded in `CACHE_REDIS_URL` / `QUEUE_REDIS_URL` / `GRAPH_DB_URL` by `configs/.env.production` (so use a URL-safe value — `openssl rand -hex 32` — or percent-encode it); `QDRANT_API_KEY` becomes the server's `QDRANT__SERVICE__API_KEY` and the key the app sends. Without them any container on `app_net` — and any host process through the loopback publish — had full read/write access to the cache, the RQ queue (pickled jobs the worker executes), the graph, the rate-limit counters and every vector collection. The FalkorDB healthcheck authenticates through `REDISCLI_AUTH` rather than a `-a` flag. In the single-host `compose.yaml` stack both stay optional: unset, the URLs read `redis://:@…` and the key is empty, which the clients treat as "no credentials". Both compose files pass the Redis password through the FalkorDB image's `REDIS_ARGS` environment variable — the image entrypoint ignores a `command:` override, so `REDIS_ARGS` is the only way to add flags while the graph module keeps loading (the default stack also sets `--appendonly yes --maxmemory 512mb --maxmemory-policy allkeys-lru` there, in a container limited to 1 GB: Redis counts only its data against `maxmemory`, and the graph module, client buffers and the append-only-file rewrite need room on top, so raise the two together and keep the limit at twice `maxmemory`). When set, point `CACHE_REDIS_URL` / `QUEUE_REDIS_URL` / `GRAPH_DB_URL` at `redis://:<password>@falkordb:6379` — in the default stack the service is named `redis` but carries a `falkordb` network alias, so the same URL works.

### Inference model servers

`compose.prod.yaml` carries two optional Hugging Face Text Embeddings Inference
servers behind the `inference` profile, mirroring the chart's `inference.tei`:
`tei-embed` (`BAAI/bge-m3`, `--max-batch-tokens 4096`, 9G memory limit) and
`tei-rerank` (`BAAI/bge-reranker-v2-m3`, `--max-batch-tokens 4096`, 9G), both
`ghcr.io/huggingface/text-embeddings-inference:cpu-1.9.4` (`linux/amd64` only),
read-only, every capability dropped, models cached in the
`tei_embed_models` / `tei_rerank_models` volumes. `configs/.env.production`
points the core inference services at them by default:

```bash
BASELITH_EMBEDDING_URL=${BASELITH_EMBEDDING_URL:-http://tei-embed:8080}
BASELITH_RERANK_URL=${BASELITH_RERANK_URL:-http://tei-rerank:8080}
BASELITH_QDRANT_URL=${BASELITH_QDRANT_URL:-http://${QDRANT_HOST:-qdrant}:6333}
BASELITH_QDRANT_API_KEY=${QDRANT_API_KEY:-}
```

Start them with `docker compose -f compose.prod.yaml --profile inference up -d`.
Without the profile those URLs resolve to nothing and the first embedding call
fails — point them at your own servers instead. No bearer token is configured
between the API and these servers in compose (they share the private
`app_net`); a server reached across the network needs `https`, see
[Inference Services › Client hardening](inference-services.md#client-hardening).

On Kubernetes, `inference.tei` in the Helm chart (0.9.1) adds four values:

| Value | Default | Effect |
|---|---|---|
| `inference.tei.apiKeySecret.name` / `.key` | `""` / `TEI_API_KEY` | Bearer token the model servers demand. The same Secret key is read into TEI's `API_KEY` and into the API and worker pods' `BASELITH_EMBEDDING_API_KEY` / `BASELITH_RERANK_API_KEY`, so the two cannot drift. Without it, only the NetworkPolicy (which exists only with `networkPolicy.enabled`) stands between the model servers and every pod in the cluster |
| `inference.tei.image.digest` | `""` | `sha256:` digest that replaces the tag, as `image.digest` does for the app; anything else fails the render |
| `inference.tei.networkPolicy.egress.enabled` / `.rules` | `true` / `[]` | Deny-by-default egress for the TEI pods: DNS plus TCP/443 to the internet (the Hub download) with cloud metadata and the private ranges carved out, like the app's `internetHttps` preset. A private model mirror goes under `rules`. Rendered only with `networkPolicy.enabled` |
| `inference.tei.podDisruptionBudget.enabled` / `.maxUnavailable` | `true` / `1` | Disruption budget per model server, rendered only above one replica (a budget over one pod hangs every node drain) |

The TEI pods also inherit `priorityClassName` and, above one replica, the
release's `topologySpreadConstraints`. See
[Kubernetes (Helm)](kubernetes.md#what-the-chart-provides).

### Container Image Build

There is **one** `Dockerfile`, multi-stage, and local, dev and production all
build it. It replaced a pair of files — a single-stage one suffixed *slim* and
a multi-stage one suffixed *full* — that installed the same `requirements.txt`.
That was not two products; it was one product and a drift source, and it had
drifted in both directions:

- **The names were backwards.** The *slim* one was the *bigger* image (5.26GB
  against 4.83GB), because it kept `build-essential`, `git`, `curl`, `wget` and
  `make` in its shipped layer; the *full* one was the hardened multi-stage
  build.
- **The `slim` / `full` tags never existed.** The Helm chart told operators to
  pick a `slim` tag that "excludes heavy browser/OCR extras" and a `full` tag
  for when they need them. No build produced either, and both files installed
  the same Playwright, Chromium and pytesseract.
- **The released image had no `baselith` command.** The multi-stage build never
  ran `pip install .`, so the console script was absent — while the chart's
  worker Deployment runs `["baselith", "queue", "worker"]`. That pod could only
  CrashLoop with `baselith: not found`, and `baselith doctor` was equally
  unavailable in the one image a production deployment actually pulls.
- **The released image had no thread caps.** `OMP_NUM_THREADS`,
  `OPENBLAS_NUM_THREADS` and `TOKENIZERS_PARALLELISM` were set only in the
  local/dev file, so in production torch and OpenBLAS sized their pools from
  the *host's* core count and ignored the container's CPU limit.
- **Three of the dev image's baked settings bound nothing.** `OLLAMA_API_BASE`
  and `OLLAMA_MODEL` match no setting alias (the field reads
  `LLM_OLLAMA_API_BASE`), and `QDRANT_MODE=embedded` is not one of the two
  values that field accepts (`server`, `local`). They are not carried over;
  configuration belongs in the environment, not baked into the image.

The consolidated file keeps the multi-stage layout, which is the part that was
worth keeping: dependencies and the project distribution are built in earlier
stages and only their install prefixes are copied forward, so no compiler
toolchain reaches the shipped layers. `--target deps` still gets you a shell
with the toolchain when a dependency build needs debugging.

The application's bytecode is compiled at build time (`python -m compileall
--invalidation-mode checked-hash`) for `backend.py` and the whole `baselith`
package. Of the package it used to cover `baselith/core` and `baselith/plugins`
only, which left out the facade, the module every import of `baselith` runs
first. See
[Runtime tuning › Container build reproducibility](runtime-tuning.md#container-build-reproducibility)
for why the `.pyc` files are hash-checked.

The dependency set is installed **from `uv.lock` with hashes**: `uv export
--frozen` emits every pinned version together with the sha256 digests the
lock recorded, and the install runs `pip install --require-hashes --no-deps`,
so a re-uploaded or tampered artifact fails the build instead of installing
silently, and nothing outside the lock can arrive through a dependency's own
metadata (`pip check` in the next stage proves the closure is consistent). The
CUDA strip that keeps the image CPU-only is block-aware, because each hashed
requirement spans several lines. The CPU builds of `torch`/`torchvision` come
from the PyTorch index pinned by version — `uv.lock` resolved the PyPI build,
so their per-architecture wheel hashes are not in it — and the lock's
requirement is then already satisfied. Rebuilding the same commit with this
change produced the same 11.6GB image and an identical `docker history` layer
for layer; the difference is that the bytes are now verified.

The runtime stage sets **`HF_HUB_OFFLINE=1`**. The pre-cached models under
`/app/models` are the whole model set the image serves; without it every
in-process model load still asked the Hub whether `main` had moved and pulled a
newer revision if so — untested weights swapped under a running deployment, a
write into a cache that is read-only in production, and an outbound call the
egress policy has to allow. The chart's TEI pods download their own models and
are unaffected.

The pre-cache step also keeps **one copy of each model's weights**. `BAAI/bge-m3`
publishes only `pytorch_model.bin` on `main`, so transformers fetched the
safetensors file from the Hub's auto-conversion pull request as well, and the
image carried both: 2.27GB twice, 4.4GB of cache measured on a built image.
Offline, only the `main` snapshot is read, which made the safetensors copy dead
weight and loaded the model through `torch.load`. The step now links the
safetensors file into `main` and drops the pickle, leaving 2.3GB that loads
without unpickling anything (checked with `--network none`). It also covers a
build where the Hub hands over only the converted file: `main` would then hold
no weights at all, and the link is what lets the offline load find them.

That link step used to race with transformers. When it sees a repo with only a
pickled file, it converts to safetensors on a background thread
(`Thread-auto_conversion`) that the loader does not wait for, and Python waits
for it only at interpreter exit, after the dedupe has already looked. Two
builds of one tree, back to back on one machine, gave a 2.3GB models layer when
the download won and a 4.7GB one, both copies kept, when it lost. The step now
joins that thread before it links, and ends with a check that fails the build
if any weight blob over 50MB is not reachable from the `main` snapshot, the
only one read offline: a lost race, or a half-finished `.incomplete` download,
now stops the build instead of adding 2.3GB to every pull.

**Every baked model is pinned.** The build reads each model repository at a fixed
commit, and compares the bytes with a sha256 written in the `Dockerfile`: the
spaCy wheel, the embedder's and the reranker's weights, and each Docling file
the image keeps, the OCR weights included (they come from another host, and
Docling does not check them). `main` and tags move; without the pin, two builds
of one commit could ship different weights. A file that differs, is missing or
is not in the list stops the build and is named. What follows from it:

- To build with another embedder or reranker, pass its revision and digest too:
  `EMBEDDER_MODEL`, `EMBEDDER_REVISION`, `EMBEDDER_SHA256` (of its
  `model.safetensors`), and the same three for `RERANKER_`. The repository has to
  hold, or be convertible to, a single safetensors file.
- A Docling upgrade that changes models stops the build until the new revisions
  and digests are reviewed and written in the `Dockerfile`.
- A model that cannot be downloaded stops the build. It used to print a warning
  and leave an image that could not embed offline.

**Docling's models are in the image as well**, under `/app/models/docling`, and
`DOCLING_ARTIFACTS_PATH` points at them. The `document_sources` plugin reads PDFs
with Docling, which otherwise fetches its layout and table models from the Hub and
its OCR weights from another host: an offline image on a read-only root can do
neither. Earlier images lacked the models, and `libgl1` with them, which Docling's
OpenCV wheel links; every PDF fell back to the plain-text reader, without tables or
headings, and a scan gave no text. The build ends the step with a scanned page
read under `--network=none`, so a model that is not there stops the build. The
ONNX copy of the layout model and the `fast` table model are left out, because
nothing loads them: the models take 427MB instead of 730MB. An image of your own that turns on
another Docling feature (formulas, picture classes, `fast` tables) has to add its
model to that directory.

Reading a PDF takes memory: 2.4GB at the peak, 2.8GB with the local embedder in
the same process. The compose files and the chart allow the API and the worker
4GB. If you cannot give them that, set `DOCUMENTS_PDF_READER=pypdf`.

`.dockerignore` now excludes `**/.env` and `**/.env.*`, not
only the root copies: `COPY plugins/`, `configs/` and `templates/` take whole
trees, so a filled-in `plugins/<name>/.env` would otherwise ride into a pushed
layer. It also lists every tree no stage `COPY`s — the docs site, setuptools'
`build/` output, the Backstage portal, demo media, the SDK clients, CI and
agent tooling, the evals corpora, the hypothesis cache — because the whole
context is tarred and uploaded before the first instruction runs. Measured
with a `COPY . /ctx` probe, that took the context from 123MB to under 20MB. A
tree that a stage starts to COPY must come off that list in the same change.

#### Build arguments and image variants

The one `Dockerfile` produces four images, selected by two build arguments.
Each defaults to the full image; nothing changes for a build that passes
neither.

| Argument | Values | What `remote` / `none` leaves out |
|---|---|---|
| `ML_RUNTIME` | `local` (default), `remote` | torch, torchvision, sentence-transformers, accelerate, docling's models with `libgl1`, and the pre-cached `BAAI/bge-m3` + reranker weights — about 3GB. The in-process embedder and reranker are then unavailable: point `BASELITH_EMBEDDING_URL` / `BASELITH_RERANK_URL` at TEI, see [Inference Services](inference-services.md#an-image-without-torch) |
| `BROWSER_RUNTIME` | `bundled` (default), `none` | The Chromium headless shell, its shared libraries and the font set — 615MB measured on a built image. With `ML_RUNTIME=local`, `libgl1` and the Mesa libraries it pulls in (204MB) stay, because Docling needs them without a browser. The playwright Python package stays (the `web` extra needs it), so a `chromium.launch()` on such an image fails with Playwright's own "Executable doesn't exist" at call time: set `browser_agent: enabled: false` in `configs/plugins.yaml` alongside |

```bash
# Smallest image the file produces: no local ML runtime, no browser.
docker build --build-arg ML_RUNTIME=remote --build-arg BROWSER_RUNTIME=none \
  -t baselith:remote-nobrowser .
```

Any other value fails the build with a message naming the argument. The
compose stack builds the default image; a deployment that runs the
`inference` profile and no browser agent can pass both arguments through
`build.args` and drop the bytes it never executes.

Two trims apply to every variant:

- **Test suites and headers are not shipped.** The wheels ship their own test
  suites and torch ships its C++ headers: 264MB of `tests/` and `test/`
  directories (torch 91, pandas 37, scipy 32, sympy 32, numpy 16,
  scikit-learn 15, …) plus 64MB under `torch/include`, measured on a built
  image. The deps stage deletes them before the spaCy load check and the
  sentence-transformers pre-cache run, so both of those exercise the trimmed
  tree and a package that imported from its tests directory would fail the
  build, not the pod. The headers served only `torch.utils.cpp_extension` and
  inductor's C++ codegen, which need a compiler the image does not ship.
- **`MALLOC_ARENA_MAX=2`.** glibc opens up to 8 × cores malloc arenas as
  threads contend for the heap, and a process with a thread pool
  (`asyncio.to_thread`, torch, the tokenizers) accumulates a few hundred MB
  of fragmented, never-returned arena memory that counts against the
  container limit. Two arenas is the usual container setting; the cost is a
  little lock contention on a path that is not this service's bottleneck.
  Override it in the environment if a profile shows otherwise.

#### What the layer rewrite changed

Both files closed with `chown -R appuser:appuser /app /install /ms-playwright`,
which is the one instruction that silently doubles an image: changing a file's
owner copies it up out of its earlier layer, so the image held a second copy of
the installed dependencies and of the whole Chromium install. On `docker
history` that single layer measured **3.14GB of a 9.04GB image**.

Ownership is now handed over as the files arrive — `COPY --chown`, or a `chown`
inside the same `RUN` that created them — and the dependencies under `/install`
stay root-owned, because the process only reads them (a compromised process
cannot rewrite its own `site-packages`). `/app` keeps the ownership it had,
since the app rewrites `configs/plugins.yaml` on every plugin toggle and a
plugin may persist state under its own directory.

| | Before | After |
|---|---|---|
| Released image | 9.04GB | **4.85GB** |

A later pass took it further, to **4.02GB** — see
[What could not run inside the image](#what-could-not-run-inside-the-image).

Two further changes to the same effect:

- **`torchvision` is no longer installed.** Nothing in `baselith/core/` or `plugins/`
  imports it (the tree's only `torch` import is the Hugging Face provider, and
  `sentence-transformers` needs torchvision only for image models, which no
  plugin loads).
  *Superseded:* `docling`, now in the `documents` extra, depends on it, so the
  image installs `torchvision==0.28.0` from the same CPU index as torch. The
  PyPI wheel the lock would otherwise pull is built against the CUDA torch, and
  beside the CPU build its ops never register (`operator torchvision::nms does
  not exist`), which broke the model pre-cache step.
- **The Chromium install moved above the source `COPY`s.** It is the largest
  single step (1.39GB) and depends on nothing but the installed dependencies;
  sitting below them, a one-line code change invalidated it and the build
  reinstalled the browser and its apt packages from scratch.

`git`, `ssdeep` and `libfuzzy-dev` are no longer installed at all: no
requirement is a VCS URL, and nothing in the repository references the fuzzy
hashing library — the released image never carried it at runtime, so nothing
could have been linking it.

#### What could not run inside the image

A later pass built the image and then *ran* things in it, rather than reading
the Dockerfile. Five payloads turned out to be unreachable from any code path
the container can execute. Measured on `linux/arm64`: **4.94GB → 4.02GB**.

| Removed | Size | Why it could never work |
|---|---:|---|
| `chromium` (the full browser) | 641MB | `playwright install chromium` fetches two binaries, and with no channel set `launch(headless=True)` resolves the *headless shell*, not this one. The full browser is what `headless=False` would start — and no stage installs Xvfb or an X client, so a headed launch fails with `Target page, context or browser has been closed`. Verified both ways. The install now passes `--only-shell` |
| `cuda-bindings`, `cuda-pathfinder` | 27MB | CUDA Python bindings in a CPU-only image. They are linux dependencies of the PyPI `torch` wheel, and the filter that strips the GPU stack matched `^nvidia-` and `^triton` only. The post-install guard missed them too — it checked `site-packages` for a directory starting with `nvidia`, and these install one called `cuda`, so it reported success on every build |
| the second copy of `baselith/core/` and `plugins/` | 25MB | `pip install .` materialises them inside `/install-app` alongside the console script, and `/install-app` precedes `/app` on `PYTHONPATH`. Which copy won depended on the working directory — `/app/core` from `WORKDIR`, `/install-app/…/core` from anywhere else. Since `baselith plugin enable` *writes* `configs/plugins.yaml`, the CLI run from the wrong directory edited a tree the API never read. Only the entry point and its `dist-info` are kept |
| `pytesseract`, `pdf2image` | ~10MB | Wrappers around the `tesseract` and `pdftoppm` binaries, neither of which the image installs. `pytesseract.get_tesseract_version()` raised `TesseractNotFoundError` in the released image; the plugin caught it and degraded, so the capability was never delivered and never complained |
| `pyautogui`, `mss` | ~5MB | Both need an X11 display: `KeyError: 'DISPLAY'` and `Cannot connect to display` in a headless container |

One thing was *added* in the same pass, for the opposite reason. spaCy and its
compiled stack are ~160MB and `enable_spacy_documents` defaults to **on**, but
no model was baked — so `spacy.load("en_core_web_sm")` raised `E050` and
`baselith/core/nlp/` silently fell back to a blank sentencizer with no NER. The 15MB
model is now installed at a pinned version, and the build fails if the
installed spaCy cannot load it.

An operator who needs OCR or a headed browser derives an image that installs
the missing system packages and adds the extra back; that is a smaller and more
honest surface than shipping the Python half to everyone.

#### Release pipeline

The workflow builds each platform on a runner of its own architecture
(`ubuntu-latest` and `ubuntu-24.04-arm`) and merges the two into one multi-arch
index with `docker buildx imagetools create`. It previously built
`linux/amd64,linux/arm64` on a single amd64 runner, which runs the arm64 half
under QEMU emulation — torch, the apt set, Chromium and two model downloads,
all interpreted.

A release build restores **no layer cache** (`no-cache: true`). The registry
cache is a tag that any workflow run allowed to write packages can move, and
BuildKit trusts the layers it restores, so a planted layer would ship inside an
image the workflow then signs as built from the tagged source. Each release is
therefore a cold build from the source and the pinned base images, well inside
the job's timeout. The two build jobs also hold no signing identity: the
Dockerfile runs there, and the signature is made by `publish`, which runs none.

Signing and the provenance attestation run against the **index** digest, which
is what a puller of the tag resolves. `cosign sign --recursive` signs the
per-platform manifests as well as the index, because a verifier that resolves
the tag to its platform image (an admission controller on a single-arch node)
found no signature on an index-only signing. Before signing, the job reads the
index back by digest and fails unless it references exactly the two platform
digests the run built — the tag is a mutable pointer, and anything that
re-pushed it between `create` and `inspect` would otherwise hand the signing
step a foreign index.

Three things the pipeline gained once it was turned back on by default:

- **The CVE gate moved ahead of the tag.** It ran as the closing step of the
  publish job, after `imagetools create` had already pointed the release tag and
  `latest` at the index — a report, not a gate. It is now a job of its own
  between the builds and the merge, so a fixable HIGH/CRITICAL means no tag is
  ever created. See [Security](security.md#supply-chain-security).
- **Moving tags.** Each release publishes `X.Y.Z`, `X.Y`, `X` and `latest` for
  the same index; a prerelease gets its exact tag only.
- **The image is built on pull requests.** `image_build` in `ci.yml` builds and
  scans the same `Dockerfile` whenever a PR touches what the image contains
  (`Dockerfile`, `.dockerignore`, `pyproject.toml`, `uv.lock`), and smoke-tests
  the result: the `baselith` console script answers, `core` resolves under
  `/app` from every working directory, no CUDA package is present, the spaCy
  pipeline loads with NER, and Playwright launches headless. Each of those
  assertions exists because the corresponding property had silently broken. A
  main-branch run also refreshes `:buildcache-amd64`, the layer cache these
  pull-request builds read. Nothing they build leaves the runner, which is why
  they may use a cache and a release may not.

### Postgres image and the vector store

Two gaps in the production stack, both of the same shape: a default that looked
harmless and produced no error.

**One Postgres image everywhere.** Production ran `postgres:16-alpine` while the
single-host stack ran `pgvector/pgvector:pg16` — a different Postgres build from
the one everything is developed against, and one in which the documented
optional backend `VECTORSTORE_PROVIDER=pgvector` could not work at all, because
the extension was not in the image. Both stacks now use
`pgvector/pgvector:pg16`, which is the official `postgres:16` plus that
extension. Verified on the running container: extension `vector` 0.8.6 installs
and `'[1,2,3]'::vector <-> '[3,2,1]'::vector` answers.

!!! warning "Migrating an existing production volume"
    alpine links musl, this image links glibc, and the two sort text
    differently. The data files are compatible (same major version), but every
    index on a text column is ordered by the old collation and must be rebuilt,
    or lookups silently miss rows:

    ```bash
    docker compose -f compose.prod.yaml up -d postgres
    docker compose -f compose.prod.yaml exec postgres \
      psql -U baselithcore -d baselithcore -c 'REINDEX DATABASE baselithcore;'
    ```

    A fresh deployment needs none of this.

**The production stack had no vector store.** `VectorStoreConfig` defaults to
provider `qdrant`, `compose.prod.yaml` shipped no `qdrant` service, and
`configs/.env.production` pointed `VECTORSTORE_QDRANT_HOST` at `localhost` —
which inside the `api` container is the container itself, where nothing
listens. The pgvector alternative was unavailable for the reason above. Nothing
failed at boot, because the store is resolved lazily, so retrieval and
long-term memory broke at request time on a stack whose whole premise is that
everything else is bundled.

A hardened `qdrant` service is now part of it (loopback publish, TCP healthcheck,
`cap_drop: ALL`, resource limits, its own volume), `api` and `worker` gate on its
health, and the host defaults to that service. Set `QDRANT_HOST` to point at a
managed instance instead.

### Uvicorn Runtime Flags

The production image's entrypoint runs Uvicorn with proxy-aware and shutdown flags:

```bash
uvicorn backend:app --host "$HOST" --port "$PORT" \
    --proxy-headers --no-server-header \
    --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}" \
    --timeout-graceful-shutdown "${GRACEFUL_SHUTDOWN_TIMEOUT:-30}" \
    --timeout-keep-alive "${UVICORN_KEEP_ALIVE:-75}" \
    --ws-max-size "${UVICORN_WS_MAX_SIZE:-1048576}" \
    ${UVICORN_LIMIT_CONCURRENCY:+--limit-concurrency "$UVICORN_LIMIT_CONCURRENCY"} \
    ${RECYCLE}  # --limit-max-requests N [--limit-max-requests-jitter J], opt-in, WEB_CONCURRENCY > 1 only
    ${ACCESS}   # --no-access-log when UVICORN_ACCESS_LOG=false
```

(The image's `CMD` is a short `sh -c` script that computes `RECYCLE` and
`ACCESS` from the environment, creates and empties `PROMETHEUS_MULTIPROC_DIR`
when it is set, and then `exec`s uvicorn; `tests/unit/test_container_cmd.py`
runs that script against a stand-in `uvicorn`.)

`python backend.py` and `baselith run` pass the same settings from the same
variables, so the three entry points behave alike behind one proxy.
(`deploy/docker/core-entrypoint.sh`, the entrypoint of the standalone core
compose file, does not carry the opt-in recycling and access-log switches.)

- **`--proxy-headers --forwarded-allow-ips`** — trust `X-Forwarded-For` only from
  your load balancer / reverse proxy. **Set `FORWARDED_ALLOW_IPS` to the LB
  address** (IPs or CIDRs, comma-separated): without it every request appears
  to originate from the proxy IP, and per-IP rate limiting, the failed-auth
  throttle and the admin lockout collapse into a single shared bucket. The
  production compose gives the nginx gateway a fixed address (`GATEWAY_IP`,
  default `172.28.0.10`, inside `APP_NET_SUBNET`, default `172.28.0.0/24`) and
  trusts only that address — not the whole subnet, where any other container
  could forge the header; the Helm chart exposes the
  same knob as `forwardedAllowIps`. Narrow it to the ingress controller's own
  pods (their node range or a dedicated node pool), **not** the cluster's pod
  CIDR: the whole pod network is every pod in the cluster, and any of them
  could then forge `X-Forwarded-For` (pick its rate-limit bucket, dodge the
  admin lockout) or claim `https`. The `10.244.0.0/16` placeholder in
  `values-production.yaml` is flannel/kindnet's default; on Calico, EKS or GKE
  it matches nothing, every client collapses into one bucket and nothing logs
  it — check with `kubectl get pods -n ingress-nginx -o wide` that the
  controller's addresses fall inside the value.
- **`--no-server-header`** — drop the `Server: uvicorn` banner. The bundled
  nginx replaces it at the edge, but a pod behind a cloud LB / ingress that
  passes upstream headers through would otherwise advertise the exact server
  stack to every caller.
- **`--timeout-graceful-shutdown`** — bound the connection-drain window on
  SIGTERM (default 30s, the same value `backend.py` and
  `deploy/docker/core-entrypoint.sh` use so one variable cannot mean two
  drains). The lifespan teardown runs only *after* this drain, under its own
  40s deadline, and Kubernetes counts the 5s `preStop` sleep against the same
  grace — so the Helm chart sets `terminationGracePeriodSeconds: 80`
  (5 + 30 + 40, plus a margin). The bare Kubernetes default of 30s is too short
  for this image: set the grace explicitly outside the chart, and raise it
  first if you raise this. `compose.yaml` and `compose.prod.yaml` do so with
  `stop_grace_period: 80s` on `api`: Docker sends SIGKILL 10 s after SIGTERM
  unless told otherwise, which is shorter than the drain alone, so the default
  killed every open stream and the teardown on each redeploy. See
  [Connection-pool drain on shutdown](runtime-tuning.md#connection-pool-drain-on-shutdown)
  for the arithmetic.
- **`--timeout-keep-alive`** — how long an idle client connection is kept
  open (default 75s). Uvicorn's own default is 5s, *shorter* than the idle
  timeout of the upstream keepalive pool of every common reverse proxy
  (nginx, ALB and Envoy all default to 60s), so the proxy would reuse sockets
  the app had already closed and surface sporadic `502`s. Keep the app side
  longer than the proxy side; set `UVICORN_KEEP_ALIVE` to match yours.
- **`--limit-concurrency`** (`UVICORN_LIMIT_CONCURRENCY`, unset by default) —
  load shedding. Above that many concurrent connections/tasks uvicorn answers
  `503` immediately instead of queueing work until the client or the proxy
  times out: an explicit "over capacity" signal the proxy can retry against
  another replica and the HPA can scale on, where unbounded queueing shows up
  as latency collapse across every request. Size it from a load test against
  a single replica; the `${VAR:+...}` form passes the flag only when the
  variable is set, so leaving it unset keeps uvicorn's default (no limit).

- **`--limit-max-requests`** (`UVICORN_LIMIT_MAX_REQUESTS`, with
  `UVICORN_LIMIT_MAX_REQUESTS_JITTER`; unset = off) — recycle a worker after
  that many requests, the defence against slow memory growth in a long-lived
  process; the jitter staggers the restarts so workers started together do not
  all go at once. **It needs `WEB_CONCURRENCY` above 1.** The multiprocess
  supervisor restarts a worker that exits; a single server process has no
  supervisor, so the same setting would end the process — and the container —
  after N requests. With one worker (and in `--reload` mode) it is therefore
  ignored, with a line on stderr saying why, and so is a value that is not a
  positive integer. A recycled worker's live gauges are dropped when its
  replacement starts (see
  [Observability › Complete Configuration](observability.md#complete-configuration) for the
  multiprocess directory), so `http_requests_in_progress` does not keep counting
  requests that ended with it. The in-flight requests of the exiting worker are
  completed under the usual graceful-shutdown window.
- **`--no-access-log`** (`UVICORN_ACCESS_LOG=false`; on by default) — drop
  uvicorn's per-request line when the gateway in front (the bundled nginx, an
  ALB, an ingress) already logs every request: the line is then a duplicate
  that costs one log write on the event loop per request.
- **`--ws-max-size`** (`UVICORN_WS_MAX_SIZE`, default 1048576) — the largest
  single WebSocket message. Uvicorn's own default is 16 MiB, and the HTTP body
  cap (`MAX_REQUEST_SIZE_BYTES`) never sees a WebSocket frame. The chat socket
  also refuses, before parsing it, any frame over 128 K characters (close code
  1009), so a deployment that starts uvicorn without this flag still never feeds
  the JSON parser a multi-megabyte frame; this flag is what bounds the bytes read
  off the wire in the first place.

!!! tip "Worker processes (`WEB_CONCURRENCY`)"
    Size `WEB_CONCURRENCY` to roughly the number of CPU cores available to the
    container in production. A single worker means any CPU-bound work (embedding,
    tokenization, JSON serialization) freezes the whole API for its duration.

    Startup migrations are multi-worker safe: `ensure_schema` takes a Postgres
    session **advisory lock** before running `alembic upgrade head`, so with
    `WEB_CONCURRENCY>1` exactly one worker migrates while the others ask for the
    lock every half second, then run `upgrade head` as a no-op. A process that
    waits for 30 minutes gives up with an error instead of migrating unlocked.

### Load shedding and in-flight autoscaling

`UVICORN_LIMIT_CONCURRENCY` is unset by default, so an overloaded replica
queues work until the client or the proxy gives up. Set it once you have a
number from a load test against **one replica**: the in-flight count at which
the p95 leaves its objective, times about 1.5 (the margin keeps short bursts
from being shed). It is a per-process limit, so a pod running `WEB_CONCURRENCY`
workers admits that many times as much.

The autoscaler should act *before* the replica starts answering `503`:

- **Kubernetes** — the default HPA scales on CPU, and an API pod waiting on an
  LLM or a vector store can sit at a fraction of its CPU with every connection
  busy. `autoscaling.keda.enabled=true` renders a KEDA `ScaledObject` in place
  of the HPA that scales on the sum of `http_requests_in_progress` (the CPU
  target stays as a second trigger). Set `autoscaling.keda.inFlightPerReplica`
  well below `UVICORN_LIMIT_CONCURRENCY` — for example an illustrative 70% of
  it — so a new replica (whose cold start takes tens of seconds) is already
  coming when shedding would begin. The defaults are a starting point, not a
  measurement: `inFlightPerReplica: 20` and an unset limit.
- **Compose / VM** — alert on the same gauge and add a replica by hand.

### Connection pooling and PgBouncer

Every uvicorn worker is its own process with its own pool of up to
`DB_POOL_MAX_SIZE` connections (default 20), so a deployment can open
`(API replicas × WEB_CONCURRENCY + queue-worker processes) × DB_POOL_MAX_SIZE`
connections at peak, against PostgreSQL's `max_connections` (default 100, of
which 3 are reserved for superusers). The default Helm scale-out alone —
10 replicas × 1 worker × 20 — asks for 200. The overflow does not show at
boot: it appears under load as `FATAL: sorry, too many clients already` on
whichever process loses the race, which reads as a database outage.

The arithmetic is checked in two places:

- **At deploy time (Helm)** — `helm install`/`upgrade` prints a `WARNING:
  PostgreSQL connection budget` in the release notes when the full scale-out
  would exceed `database.maxConnections` (default 100, set it to the server's
  real value) less the 3 reserved connections. `database.poolMaxSize` sets
  `DB_POOL_MAX_SIZE` for the pods and is the number the warning suggests
  lowering; unset (`null`) it leaves the application default and the ConfigMap
  untouched. The check is advisory — nothing fails, and the migrations Job, the
  backup CronJob and any `psql` session are not counted.
- **At boot (application)** — `baselith.core.db.pool_budget` reads the server's
  own limit and logs `db_pool_budget_exceeds_max_connections` with the largest
  safe pool size for this process.

Three ways out, in the order to try them:

1. **A smaller pool.** Most requests hold a connection for milliseconds; a pool
   of 5–10 per worker usually serves a replica that used to ask for 20.
   `values-production.yaml` sets 10: 220 connections at its full scale-out of 22
   processes, which needs a server with `max_connections` of at least 223.
2. **A larger `max_connections`** on the server (and `database.maxConnections`
   in the chart to match). Each backend costs memory on the server, so size the
   instance for it.
3. **PgBouncer between the two**, when the connection count is large because
   there are many replicas, not because any one needs many. Run it in
   `pool_mode = transaction` and point `DB_HOST`/`DB_PORT` at it. A
   transaction-mode pooler needs two settings on the application side:
   `DB_PREPARED_STATEMENTS=false` (a statement prepared on one backend would be
   executed on another; not needed on PgBouncer 1.21+ with
   `max_prepared_statements` set) and, when `DB_RLS_ENABLED=true`,
   `DB_RLS_TENANT_SCOPE=transaction` — the session-scoped tenant binding would
   leak a tenant across pooled backends, so the application **refuses to start**
   with RLS, no prepared statements and the session scope. See
   [Multi-tenancy › Row-Level Security](multi-tenancy.md#defense-in-depth-row-level-security).
   Once PgBouncer is in front, the startup budget check can no longer read the
   server's limits through it and stays quiet (it returns "unknown"); the
   Helm warning is then noise — raise `database.maxConnections` to the pooler's
   `max_client_conn` to silence it.

When a pool is saturated, two settings decide how it fails. `DB_POOL_MAX_WAITING`
bounds the queue for a connection (default `4 x DB_POOL_MAX_SIZE`): once that many
requests are waiting, the next is refused **immediately** with `503` and
`Retry-After` instead of waiting out `DB_POOL_TIMEOUT` (30 s) to fail anyway, so an
overload sheds load in milliseconds instead of stacking requests for half a minute
each. `0` restores the unbounded queue. `DB_POOL_CHECK_SKIP_SECONDS` (default `1`)
skips the per-checkout liveness probe for a connection that answered one that recently,
so a busy connection is probed once per window and not at every checkout. A failover inside that window is noticed by the first
query on each connection, so do not go over two seconds; `0` probes every checkout. If a read replica
(`DB_REPLICA_URL`) is configured, the operator run listing, feedback analytics,
webhook-delivery and online-evaluation listings and the subject-access export are
served from it; approvals, claims, recovery and erasure never are. See
[Database layer](../core-modules/db.md#saturation-and-the-liveness-probe).

### Runtime-state retention

The checkpoint tables (runs and their per-version history), the tool-call ledger,
webhook deliveries and the outbox's dead letters, and A2A tasks only grow. Retention
is **opt-in** (every `RETENTION_*_DAYS` defaults to `0`, keep forever) and the app logs
a `runtime_state_grows_without_bound` warning at boot naming the tables that nothing
trims. Set `RETENTION_CHECKPOINT_DAYS`, `RETENTION_TOOL_LEDGER_DAYS`,
`RETENTION_WEBHOOK_DELIVERY_DAYS`, `RETENTION_A2A_TASK_DAYS` and
`RETENTION_WEBHOOK_OUTBOX_DAYS` to the age beyond which a finished row is of no use
to you (keep the ledger's above the task queue's redelivery window); a daily sweep
deletes only terminal rows, in batches of `RETENTION_DELETE_BATCH_ROWS` (5,000), each
batch its own short transaction, so the sweep never holds a long lock or outlives
`DB_STATEMENT_TIMEOUT_MS`. `configs/.env.production` and the Helm values set the first two
to `90` days; the rest stays at `0` until you decide. The sweep runs in the `api`
process, so a deployment of workers alone has none. Runs that are `running` or `awaiting_approval` are never
deleted. Plan for the first sweep on a database that has grown for a year: it deletes
a lot in one cycle (autovacuum then has the dead rows to reclaim). See
[Privacy › runtime-state retention](../core-modules/privacy.md#runtime-state-retention-retention_days).

### Service Explanation

#### API Service (`api`)

The FastAPI application server that:

- Handles HTTP API requests
- Orchestrates agent workflows
- Manages plugin lifecycle
- Serves WebSocket connections for streaming

**Health checks** ensure the container restarts if unresponsive.

#### FalkorDB Service (Redis-Compatible)

Provides three critical functionalities:

- **Graph Storage**: Knowledge Graph for agent reasoning.
- **Session cache**: User context and conversation history.
- **Task queue**: Async job distribution via RQ.

**Persistence** via AOF (Append-Only File) prevents data loss on restart.

**Authentication** is mandatory in `compose.prod.yaml` (`REDIS_PASSWORD`, see
the hardening note above) and optional in the single-host stack; the
healthcheck authenticates through `REDISCLI_AUTH`, so a password-protected
instance still reports healthy. (The single-host healthcheck used to pass
`-a $REDIS_PASSWORD`, a variable that did not exist inside the container, so
with a password set the service could never turn healthy.)

#### PostgreSQL Service

Stores structured data:

- User accounts and authentication
- Plugin configurations
- Audit logs
- System metadata

**Volumes** ensure data persists across container restarts.

#### Worker Service

Processes background tasks:

- LLM batch processing
- Document embedding generation
- Report generation
- External API integrations

**Concurrency** parameter determines parallel task execution (adjust based on CPU cores).

Both compose files give the service `stop_grace_period: 120s`. On a stop signal
the worker lets the job in hand finish for up to 100 s (see
[Task Queue › Running Workers](../core-modules/task-queue.md#running-workers));
under Docker's default of 10 s it was killed mid-job on every redeploy.

#### External Sandbox Host

Production code execution is expected to run on a separate sandbox host or node. API and worker connect to it over mutual TLS:

- `SANDBOX_DOCKER_HOST` points to the external daemon address, for example `sandbox.internal.example:2376`
- `SANDBOX_CERTS_DIR` provides the client TLS bundle mounted at `/certs/client`
- the sandbox host should run in an isolated trust zone and should not share the same node as the main application stack

#### Opt-In Sandbox Overlay (Single Host)

The default `compose.yaml` stack ships **without** a sandbox daemon. The
Docker-in-Docker service needs `privileged: true`, which is root-equivalent on
the compose host — a container escape from sandboxed agent code would
compromise every other service, including the Postgres volume — so it lives in
a separate opt-in overlay, `compose.sandbox.yaml`. Enable sandboxed agent
code execution with:

```bash
docker compose -f compose.yaml -f compose.sandbox.yaml up -d
```

The overlay starts the `sandbox-daemon` service (`docker:24-dind`, mutual TLS
on port `2376`) on a dedicated bridge network and injects `DOCKER_HOST`,
`DOCKER_CERT_PATH` and `DOCKER_TLS_VERIFY` plus the read-only `sandbox_certs`
client-certificate volume into the `api` and `worker` services.

!!! danger "Privileged DinD is host-root-equivalent"
    Run the overlay only on a host you are prepared to treat as fully exposed
    to agent-executed code — ideally a dedicated VM — or use a rootless/Sysbox
    runtime instead. For production, prefer the external sandbox host wired
    via `SANDBOX_DOCKER_HOST` above.

#### Dev Override Overlay (Explicit Only)

The live-reload development overlay is named
`compose.dev.yaml` — **deliberately not**
`compose.override.yaml`. Compose auto-merges a file with either stock
override name (`compose.override.yaml`, `docker-compose.override.yml`)
override name into every plain `docker compose up`, which silently
bind-mounted the source tree over the production image, converting the stack
into a dev deploy without any visible flag. Dev usage is now explicit:

```bash
docker compose -f compose.yaml -f compose.dev.yaml up -d
```

A plain `docker compose up -d` runs the image as built, with no source
mounts.

### Starting the System

```bash
# Fill in the production env file. Both api and worker read it via
# `env_file: configs/.env.production`; the preflight requires DB_HOST,
# DB_PASSWORD, SECRET_KEY (>= 32 chars), APP_BASE_URL, SANDBOX_DOCKER_HOST and
# SANDBOX_CERTS_DIR. APP_BASE_URL is the public https URL: with AUTH_REQUIRED=true
# the api refuses to start in production unless the JWT issuer/audience are
# bound, and both are derived from it (explicit JWT_ISSUER/JWT_AUDIENCE win).
$EDITOR configs/.env.production

# Run preflight checks (required vars, sandbox certs, external daemon reachability)
./scripts/prod-preflight.sh

# Point every docker compose command below at the production stack
export COMPOSE_FILE=compose.prod.yaml

# Start all services. --env-file feeds compose interpolation
# (DB_PASSWORD, REDIS_PASSWORD, QDRANT_API_KEY, APP_BASE_URL,
#  SANDBOX_DOCKER_HOST, SANDBOX_CERTS_DIR, SENTRY_DSN)
docker compose --env-file configs/.env.production up -d

# Once the api is healthy (it runs the core Alembic migrations at boot), build
# the enabled plugins' own tables, then restart so the plugins that booted
# against a missing schema initialise again. Repeat after every upgrade and
# after enabling a plugin. The exit code is the number of plugins that failed.
docker compose --env-file configs/.env.production exec api baselith plugin schema-init
docker compose --env-file configs/.env.production restart api worker

# Verify status
docker compose ps
```

!!! note "Plugin schemas are a deploy step in Compose"
    The Helm chart (`database.pluginSchemaInit`) can run
    [`baselith plugin schema-init`](../api/cli.md#plugin-schema-init-build-plugin-schemas-at-deploy-time)
    for you; `compose.prod.yaml` does not, because the serving process must not
    hold DDL. Skip it and every plugin that keeps its own tables fails at its
    first query (`relation ... does not exist`).

!!! note "Shipping the tree with `git archive`"
    `.gitattributes` excludes `/tests/`, `/benchmarks/`, `/.github/` and
    `/.devcontainer/` from archives, anchored at the root. A plugin's own
    `tests/` directory is part of the tree its `integrity_sha256` covers, so an
    archive that drops it makes the plugin fail its integrity check on the
    target.

!!! note "Recreating the api behind the gateway"
    The gateway resolves `api` through Docker's embedded DNS
    (`resolver 127.0.0.11` plus `server api:8000 resolve` in
    `deploy/nginx/nginx.conf`), so `docker compose up -d api` recreating the
    container at a new address does not leave nginx answering `502` until it
    is restarted.

---

## Scaling

One of the system's strengths is horizontal scalability to handle increasing loads.

!!! tip "Kubernetes / Helm"
    For production clusters, prefer the Helm chart over Docker Compose — it ships
    HPA autoscaling, a PodDisruptionBudget, liveness/readiness probes, hardened
    pod security, and an optional worker Deployment. See
    [Kubernetes (Helm)](kubernetes.md).

!!! warning "Multi-replica coordination"
    When running more than one replica, any periodic trigger / cron / run-once
    task must be guarded with a [distributed lock](../core-modules/resilience.md#distributed-lock)
    so it fires on exactly one replica — in-memory coordination does not span pods.

    The startup index bootstrap (`ensure_startup_bootstrap`) already does
    this: with Redis as the cache backend it elects one leader via the
    `DistributedLock` named `index_bootstrap` (TTL 10 minutes, never
    explicitly released — the winner only needs the window in which it writes
    its sentinel), so `WEB_CONCURRENCY=N` or N replicas don't run N parallel
    re-index passes. Losers skip; a lock **error** fails open and bootstraps
    anyway — a duplicate bootstrap is wasted load, a missing one is missing
    indices.

### Horizontal Scaling (API)

Launch multiple API instances to distribute load. The load balancer (Nginx, Traefik, or cloud LB) distributes requests.

!!! warning "`--scale` and fixed container names"
    `compose.prod.yaml` pins `container_name: baselith-core-api` on `api`
    (and `baselith-core-worker` on `worker`), and Compose refuses to scale a
    service with a fixed container name. To run several replicas on one host,
    drop `container_name` from the service in an override file and add the
    extra upstreams to `deploy/nginx/nginx.conf`; for real horizontal scaling
    use the [Helm chart](kubernetes.md).

```bash
# Start 3 API instances (after removing container_name from the api service)
docker compose up --scale api=3 -d
```

!!! tip "Statelessness"
    The backend is designed to be **stateless**: all sessions are in Redis, so you can scale without consistency issues.

**When to Scale:**

- CPU consistently > 70%
- Request latency > 2 seconds
- Frequent 503 errors

**Monitoring scaling effectiveness:**

```bash
# Monitor container resource usage
docker stats

# Check request distribution
docker compose logs api | grep "Request completed"
```

### Worker Scaling

Workers process async tasks (embeddings, LLM batches, etc.). Scale based on queue depth.

```bash
# Start 5 parallel workers (same container_name caveat as the API above)
docker compose up --scale worker=5 -d
```

**Queue Monitoring:**

```bash
baselith queue status
```

If you consistently see `Pending > 100`, add workers.

**Optimal worker count:**

- **CPU-bound tasks**: Number of CPU cores
- **I/O-bound tasks**: 2-4x CPU cores
- **Mixed workloads**: Start with CPU cores, then scale based on metrics

---

## Reverse Proxy (Production)

In production, **never expose the backend directly**. Use a reverse proxy like Nginx or Traefik.

### Nginx Configuration

```nginx title="/etc/nginx/sites-available/multiagent"
upstream backend {
    # Backend server pool (if scaled)
    server 127.0.0.1:8000;
    server 127.0.0.1:8001;
    server 127.0.0.1:8002;

    # Keepalive connections — only honoured when the proxied request carries
    # NO `Connection: close` (see the map below and `proxy_http_version 1.1`).
    keepalive 32;
}

# WebSocket upgrade passthrough that keeps the upstream keepalive pool alive.
# The textbook `'' close` sends `Connection: close` upstream on every ordinary
# request, so nginx opens a fresh TCP connection to uvicorn per request and the
# pool above never holds a socket. An empty value omits the header instead.
map $http_upgrade $connection_upgrade {
    default upgrade;
    '' "";
}

# Edge/app log correlation. The app keeps a caller-supplied X-Request-ID only
# when it is a bounded ASCII token ([A-Za-z0-9._-]{1,128}) and mints a UUID
# otherwise, so an id forwarded unchecked would appear in the edge log and
# nowhere else. Same rule here: keep a well-formed id, replace anything else
# with nginx's own $request_id, send it upstream and log it — one id on the
# edge line and on every app log line for that request.
map $http_x_request_id $req_id {
    default $request_id;
    "~^[A-Za-z0-9._-]{1,128}$" $http_x_request_id;
}

log_format main '$remote_addr - $remote_user [$time_local] "$request" '
                '$status $body_bytes_sent "$http_referer" '
                '"$http_user_agent" "$http_x_forwarded_for" "$req_id"';
access_log /var/log/nginx/access.log main;

server {
    listen 80;
    server_name baselith.ai;

    # Redirect HTTP -> HTTPS
    return 301 https://$server_name$request_uri;
}

server {
    listen 443 ssl http2;
    server_name baselith.ai;

    # SSL Certificates (Let's Encrypt recommended)
    ssl_certificate /etc/letsencrypt/live/baselith.ai/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/baselith.ai/privkey.pem;

    # Security headers. Each value must EQUAL what SecurityHeadersMiddleware
    # sends: add_header appends a second copy rather than replacing the
    # upstream one, and browsers apply the last (X-Frame-Options: conflicting
    # values are treated as DENY, so a looser edge value cannot relax the app,
    # but a stricter app value cannot be relaxed by the edge either).
    add_header X-Frame-Options "DENY" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-XSS-Protection "0" always;   # legacy auditor off — matches the app
    add_header Referrer-Policy "same-origin" always;
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    location / {
        proxy_pass http://backend;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $host;
        # Let nginx compress (gzip on, in C, off the app's event loop) instead
        # of the app's Python gzip middleware: strip the client's
        # Accept-Encoding so the upstream answers identity.
        proxy_set_header Accept-Encoding "";
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Request-ID $req_id;

        # Timeout for LLM (long responses): above LLM_REQUEST_TIMEOUT (120s
        # default), or a synchronous POST /chat still working on a slow
        # answer is cut into a 504 by the edge. An Anthropic answer may take
        # longer than that timeout: raise this one, or use /chat/stream.
        proxy_read_timeout 180s;
        proxy_connect_timeout 10s;
    }

    # Synchronous workflow runs (POST /workflows/{id}/run and the signed
    # POST /workflows/{id}/trigger, `wait: true` by default) answer once the
    # run is finished, up to WORKFLOWS_RUN_TIMEOUT_SECONDS (300s default).
    # Under `location /` the edge cut them into a 504 after 60s while the
    # run kept going, and a trigger cannot be retried: its signature is
    # accepted once. Keep this timeout at the run timeout.
    location ~ ^(/v1)?/workflows/[^/]+/(run|trigger)$ {
        proxy_pass http://backend;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header Accept-Encoding "";
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Request-ID $req_id;
        proxy_read_timeout 300s;
        proxy_connect_timeout 10s;
    }

    # SSE / chat streaming: disable proxy buffering to preserve token-by-token
    # delivery. Regex so the versioned alias /v1/chat/stream is covered too —
    # a plain prefix location would let it fall through to `location /` and
    # its shorter read timeout. The other long-lived streams are listed as
    # well: the run event feed (GET /runs/{id}/events and the run owner's
    # GET /agent/runs/{id}/events), the MCP Streamable
    # HTTP transport (POST /mcp, SSE responses) — under `location /` each of
    # them was cut by the read timeout after a minute of silence (an agent waiting on a
    # slow LLM call).
    location ~ ^(/v1)?/(chat/stream|(agent/)?runs/[^/]+/events|mcp)$ {
        proxy_pass http://backend;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Request-ID $req_id;
        # Empty Connection so the stream reuses the upstream keepalive pool;
        # no path here is a WebSocket (those stay under `location /`).
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        # NOT `add_header X-Accel-Buffering no` here: one add_header inside a
        # location cancels EVERY header inherited from the server block, so
        # the streams would ship without any security header. The app already
        # emits X-Accel-Buffering on every stream; just pass it through.
        proxy_pass_header X-Accel-Buffering;
        proxy_read_timeout 300s;
    }
}
```

The streaming location matches `/chat/stream`, `/runs/{id}/events`,
`/agent/runs/{id}/events` (the feed a run's owner reads) and `/mcp`, each with
and without the `/v1` prefix. A long-lived stream on any other path falls
through to `location /` and its shorter read timeout.

The `http` block of the shipped `deploy/nginx/nginx.conf` also sets
`gzip_proxied any`. nginx's default is `off`: a request that arrives with a
`Via` header — one that crossed another proxy, a cloud load balancer, a
corporate egress proxy, a CDN — got its response uncompressed, and the
upstream could not step in because `Accept-Encoding` is stripped above. Those
are exactly the deployments where the bytes cross the most network.

The bundled gateway config (`deploy/nginx/nginx.conf`, mounted by
`compose.prod.yaml`) applies the same rules — empty `Connection`
for non-upgrade requests so `keepalive 32` is actually used, the extended
streaming location, no `add_header` inside any location (the error-page
headers come from server-level maps, below), the validated
`X-Request-ID` that is forwarded and logged, and `X-Forwarded-For` set (not
appended) to the client address — plus three of its own: a `location ~
^(/v1)?/chat$` with a 180s read timeout so synchronous chat outlives the LLM
timeout instead of turning into a 504 at 60s, `/metrics` **and** `/v1/metrics`
denied at the edge (`deny all`, a `403` for every source), and the trusted-LB
`realip` block described
in [The production stack](#the-production-stack). It is checked with
`nginx -t` inside the pinned `nginx:1.31.5-alpine` image.

Three process-level settings of the bundled config are worth knowing before you
change the gateway's resources:

- **`worker_processes 2`** (it was `auto`). `auto` counts the *host's* CPUs —
  nginx does not read the container's cgroup quota — so under the gateway's
  `cpus: '0.5'` a 16-core host started 16 workers sharing half a CPU. Two is
  enough for a proxy that is I/O bound; raise it together with `cpus`, one
  worker per CPU granted.
- **A buffered access log** (`buffer=32k flush=5s`). One `write` per 32 KB of
  log or every five seconds replaces one per request. The cost: a line can show
  up in `docker logs` up to five seconds late, and the unflushed tail is lost if
  nginx is `SIGKILL`ed (a stop or a reload flushes it). Remove `buffer=...` if
  the access log is an audit trail that must be complete.
- **An optional TLS + HTTP/2 server block**, commented out at the end of the
  file (`listen 443 ssl; http2 on;`, TLS 1.2/1.3, no session tickets, HSTS). The
  default stays plain HTTP behind an external TLS terminator; the comment lists
  the four steps (publish 443, mount the certificate, share the locations
  between the two servers, redirect :80) and ends with "run `nginx -t`". Nothing
  in it is active, and `$scheme` already feeds `X-Forwarded-Proto`, so the app
  sees `https` on that listener without touching the maps.

When the backend is down, restarting or overloaded, the gateway answers
502/503/504 from `deploy/nginx/errors/` (mounted at `/usr/share/nginx/errors`)
instead of nginx's bare default page. A `map` on `Accept` picks the body: a
browser gets `50x.html`, one self-contained file (no external assets, since
nothing behind the proxy is reachable) that names the failing hop, shows the
real status through `ssi`, re-checks the same URL with backoff and reloads
itself once the service answers; API clients get a `50x.problem` (`application/problem+json`) body, so
an SDK never parses HTML out of a 502. The `/__errors/` location is
`internal`, so neither page is reachable directly. An external edge proxy in
front of the stack (a load balancer, Nginx Proxy Manager, openresty) serves its
own default page unless it is given the same `error_page 502 503 504`
directive and a copy of these files.

The gateway's own rejections get the same treatment: `413` (from
`client_max_body_size`) and `429` (from `limit_req` / `limit_conn`) are served
as `4xx.problem` (`application/problem+json`, type
`urn:baselith:error:edge_rejected`) or, for `Accept: text/html`, `4xx.html` —
they came back as nginx's stock HTML, so an SDK expecting RFC 9457 got a parse
error on exactly the response that tells it to back off. The error documents
are also the one place the edge sets a CSP (with the SHA-256 of `50x.html`'s
inline script — edit that script and the hash must change too), plus COOP,
CORP and `Cache-Control: no-store`. Those four are declared at server level
from `map $uri` blocks that are empty everywhere except `/__errors/`: nginx
sends no header whose value is empty, so a response proxied from the app never
gets a second CSP, and after the `error_page` internal redirect `$uri` is the
error document's path. No location carries an `add_header` of its own, because
one would cancel every header inherited from the server block;
`tests/unit/deploy` fails if one appears.

**`/metrics` never through the edge.** Prometheus scrapes the `api` service
directly on `app_net` (`prometheus.yml`: `api:8000`), so nothing legitimate asks
the gateway for it. The private-range allow-list that used to sit there
admitted the Docker bridge gateway — the source address of every client
arriving through `docker-proxy` — and served no scraper. The app still demands
its own credential on the path.

It also sheds floods at the edge, keyed on `$binary_remote_addr` (the client
address after `realip`, so a caller cannot choose its bucket), before a
request costs the app a worker, a quota lookup or a Redis round trip:

| Zone | Applies to | Limit | Over the limit |
|---|---|---|---|
| `api_req` | `location /` and synchronous chat | 30 r/s, burst 120 (`nodelay`) | `429` |
| `auth_req` | `/admin`, `/admin/*`, `/v1/admin/*`, `/api/auth/*` (token and login endpoints an auth plugin serves) | 30 r/min, burst 20 (`nodelay`) | `429` |
| `conn_per_ip` | every location | 64 concurrent requests per client | `429` |
| `stream_conn` | the streaming location (`/chat/stream`, `/runs/{id}/events`, `/agent/runs/{id}/events`, `/mcp`, and `/v1` aliases) | 16 concurrent streams per client | `429` |

Streams are exempt from `limit_req` — one stream is one request that lives for
minutes, so its cost is concurrency, which `limit_conn` caps. `/health`
carries no request-rate limit (probes must not be shed), and
`/__gateway/healthz` is answered `204` by nginx itself.
These are a coarse first line; the app's per-key and per-tenant quotas and its
failed-auth throttle remain the precise layer behind them. Raise the numbers
if many clients share one address (a corporate NAT) — a dashboard SPA fetches
dozens of assets on first load, which is what the `api_req` burst is sized for.

### SSL Certificate Setup (Let's Encrypt)

```bash
# Install certbot
sudo apt install certbot python3-certbot-nginx

# Obtain certificate
sudo certbot --nginx -d baselith.ai

# Auto-renewal is configured automatically
sudo certbot renew --dry-run
```

### Landing page

The framework registers no route at `/`: the homepage of an installation is one
of the plugin SPAs it loaded, which the core cannot guess, so the bare hostname
answers `404` — which reads as an outage to whoever opens the link for the first
time. Name the landing and the root redirects to it instead:

```env
BASELITH_ROOT_REDIRECT=/<plugin>/
```

The redirect is a `307`, deliberately temporary: a `301` is cached by browsers
indefinitely and would outlive the setting being changed or removed. Only a
site-relative path is accepted — an absolute URL, a protocol-relative `//host`,
a backslash or an embedded newline fails the boot rather than turning the root
into an open redirect. Left empty (the default), the `404` stands.

---

## Production Checklist

Before going live, verify every point:

### Security

- [ ] `CORE_DEBUG=false` - Disable debug mode
- [ ] `APP_ENV=production` and `ENVIRONMENT=production` set consistently (`prod`/`prd`/`live` also resolve to production; an unrecognised name is hardened as production — see [Environment naming](#environment-naming))
- [ ] Secrets in environment variables (never in code)
- [ ] HTTPS configured with valid certificate
- [ ] Rate limiting active (enforced by `SecurityManager` through the sliding-window `RateLimiter`; `RATE_LIMIT_FAIL_MODE` resolved for the Redis backend)
- [ ] CORS configured for authorized domains only
- [ ] API documentation disabled or restricted (`DOCS_ENABLED=false`; when unset, `/docs`, `/redoc` and the OpenAPI schema are switched off automatically once the environment resolves to production)
- [ ] Strong JWT secret (256-bit minimum); `PyJWT >= 2.10.1` pinned
- [ ] `MAX_REQUEST_SIZE_BYTES` set for workload (default 10 MiB; raise only for endpoints that legitimately accept large bodies)
- [ ] No `BaseHTTPMiddleware` in the stack — pure ASGI only (see [Security › Security Headers](../advanced/security.md#security-headers))
- [ ] `DB_PASSWORD` set to a strong value with no insecure fallback in compose
- [ ] No credential still holds the `.env.example` placeholder (`__CHANGE_ME__`): the app refuses to start in production with one
- [ ] `BASELITH_REQUIRE_SIGNED_PLUGINS=true` (set in `configs/.env.production` and in `values-production.yaml`): a plugin whose digest covers only a superseded hash surface is refused until it is re-signed
- [ ] Firewall rules configured (only necessary ports open)
- [ ] The Redis behind `CACHE_REDIS_URL` does not evict (`maxmemory-policy noeviction`, or no `maxmemory`): token revocations, API-key revocation tombstones and replay nonces are keys in it, and an evicted one silently makes a revoked credential valid again. Startup logs an ERROR in production when it reads an evicting policy (it cannot read it where `CONFIG` is denied, as on some managed Redis — then check the setting yourself)
- [ ] `FORWARDED_ALLOW_IPS` set to the load balancer address (so per-IP rate limiting / admin lockout do not collapse into one bucket behind the proxy)
- [ ] Jaeger UI (`16686`) bound to `127.0.0.1` — not exposed externally, accessed via SSH tunnel

### Data isolation, audit and identity

These stay **off by default** on purpose: each one changes where data is
written, which database role the app needs, or what a login flow must do, so
the framework never turns one on behind an operator's back. A deployment that
needs them switches them on here, and `BASELITH_COMPLIANCE_PROFILE` (with
`BASELITH_COMPLIANCE_PROFILE_STRICT=true` to fail startup instead of warning)
makes the app check the set for a named regulatory posture.

- [ ] **Row-level security** for multi-tenant data: `DB_RLS_ENABLED=true` plus a
  least-privilege runtime role (`database.runtimeRole` in the Helm chart). In
  production the app refuses to boot when the role would bypass the policies
  (superuser, `BYPASSRLS`, or table owner). Behind a transaction-mode pooler
  (PgBouncer `pool_mode = transaction`, `DB_PREPARED_STATEMENTS=false`) also set
  `DB_RLS_TENANT_SCOPE=transaction`: the session-scoped binding would leak a
  tenant across pooled backends, so the app refuses that combination. See
  [Multi-tenancy › Row-Level Security](multi-tenancy.md#defense-in-depth-row-level-security).
- [ ] **Durable audit trail**: `AUDIT_ENABLED=true` with `AUDIT_CHAIN_HMAC_KEY`
  set and `AUDIT_CHAIN_REQUIRE_KEY=true`, so the hash chain needs a key an
  attacker with write access does not have. On Kubernetes keep
  `AUDIT_LOG_SINK_ENABLED=true` and ship the records through the cluster's log
  pipeline. A per-pod `AUDIT_DB_PATH` on an `emptyDir` dies with the pod; use it
  only on a persistent volume with one writer. Retention defaults to 180 days,
  the AI Act floor. The chain's **truncation checkpoint** is a second file,
  `<AUDIT_DB_PATH>.checkpoint`: keep both on the same persistent volume and back
  them up together, or a restore reads as truncation (which is what it is). See
  [Audit trail](../core-modules/audit-trail.md).
- [ ] **MFA**: `MFA_ENABLED` is a flag plus a TOTP provider
  (`AuthManager.mfa`). Nothing in the core enforces a second factor on its own,
  so the login flow you build has to call it. Turning the flag on without that
  flow protects nothing.
- [ ] **Outbound traffic**: `networkPolicy.egress.enabled: true` (on in
  `values-production.yaml`), with your managed datastores listed under
  `networkPolicy.egress.rules`.

### Resilience

- [ ] Health checks configured for each service
- [ ] Restart policy (`unless-stopped`) set
- [ ] Monitoring configured (Prometheus/Grafana)
- [ ] Alerting configured for critical metrics
- [ ] Automated database backups (daily minimum)
- [ ] Log rotation configured
- [ ] Circuit breakers enabled (LLM, VectorStore)
- [ ] Retry policies configured (LLM, VectorStore, Database)
- [ ] Run `baselith db migrate` (or `alembic upgrade head` from a checkout) before first deploy — the migrations ship inside the package, so a `pip install` deployment needs no checkout; migration status is checked at startup and logged as ERROR if outdated

### Performance

- [ ] Database connection pooling (`DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE=20`)
- [ ] Redis persistence enabled
- [ ] LLM cache active for repeated prompts
- [ ] Indexes created on frequently queried columns (run `alembic upgrade head` — migrations `017` to `019` backfill in bounded batches and build their indexes `CONCURRENTLY`, so the upgrade holds no table lock beyond an instant; see [Database layer](../core-modules/db.md#migrations-that-must-not-lock-a-table))
- [ ] `RETENTION_*_DAYS` decided for the runtime tables (the boot warning `runtime_state_grows_without_bound` names the ones left unbounded)
- [ ] `AgentState.MAX_TRAJECTORY_ENTRIES` / `MAX_LOG_ENTRIES` tuned for session length (defaults 200 / 500; check `trajectory_dropped` / `logs_dropped` counters in production)
- [ ] Static content CDN configured
- [ ] Compression enabled (gzip/brotli)

### Observability

- [ ] Structured logging (JSON format)
- [ ] Log aggregation (ELK/Splunk/Datadog)
- [ ] Distributed tracing (Jaeger)
- [ ] Metrics collection (Prometheus)
- [ ] Error tracking (Sentry)
- [ ] Uptime monitoring configured

---

## Production Configuration

Complete example of `configs/.env.production` (the file both `api` and `worker` load through `env_file`):

```env title="configs/.env.production"
# Environment
APP_ENV=production
ENVIRONMENT=production
CORE_DEBUG=false
LOG_LEVEL_CONSOLE=INFO
LOG_LEVEL_FILE=INFO
LOG_JSON=true
LOG_MASKING_ENABLED=true

# Security (CHANGE THESE VALUES!)
SECRET_KEY=your-256-bit-secret-key-change-me-use-openssl-rand
ALLOW_ORIGINS=["https://baselith.ai","https://app.baselith.ai"]
AUTH_REQUIRED=true
DOCS_ENABLED=false
MAX_REQUEST_SIZE_BYTES=10485760

# Runtime / proxy (set FORWARDED_ALLOW_IPS to your load balancer / proxy
# address; the production compose defaults it to the gateway's GATEWAY_IP)
WEB_CONCURRENCY=4
FORWARDED_ALLOW_IPS=172.28.0.10
GRACEFUL_SHUTDOWN_TIMEOUT=30

# Database
DB_HOST=postgres
DB_NAME=baselithcore
DB_USER=baselithcore
DB_PASSWORD=strong_password_here
DB_POOL_MIN_SIZE=5
DB_POOL_MAX_SIZE=20

# Cache / Queue / Graph
CACHE_BACKEND=redis
CACHE_REDIS_URL=redis://falkordb:6379/1
QUEUE_REDIS_URL=redis://falkordb:6379/2
GRAPH_DB_ENABLED=true
GRAPH_DB_URL=redis://falkordb:6379

# LLM
LLM_PROVIDER=openai
LLM_MODEL=gpt-6-luna
LLM_OPENAI_REASONING_EFFORT=none
LLM_OPENAI_API_KEY=${OPENAI_API_KEY:-}
# The one token cap of a request, which stops a runaway agent loop. Every model
# call of the run counts, history and tool output included. 0 disables it.
COST_CONTROL_ENABLED=true
ORCHESTRATOR_LOOP_MAX_TOKENS=400000

# Rate Limiting
API_KEY_ENABLED=true

# Observability
TELEMETRY_ENABLED=true
TELEMETRY_OTEL_ENDPOINT=http://jaeger:4317
SENTRY_DSN=${SENTRY_DSN}
```

!!! danger "Secrets Security"
    **NEVER commit `.env.production` to Git!** Add to `.gitignore`. Use secret managers (Vault, AWS Secrets Manager, etc.) in enterprise environments.

    The file is also **kept out of the Docker build context**: `.dockerignore`
    excludes `configs/.env*`, so a filled-in template on the build host is never
    baked into an image layer. Compose injects it from the host via `env_file:`;
    the application itself never reads `configs/.env.*` at runtime.

    The same holds for **plugin runtime state**: `plugins/*/.state/` is
    excluded, because a working checkout that has run a plugin may hold its
    secret-store master key (`.state/.secret_key`) there, and an image built
    from it would silently encrypt production credentials with the
    developer's key. Credential, log, SQLite and cache patterns carry a `**/`
    prefix — Docker matches a bare `*.key` only at the context root, so it
    never reached the `COPY baselith/core/` and `COPY plugins/` trees.

### Environment naming

`APP_ENV` (falling back to `ENVIRONMENT`) is what switches the framework
between its permissive and hardened postures — plugin signature enforcement,
unsigned-A2A rejection, the A2A SSRF internal-host deny, admin lockout on Redis
loss, the `JWT_ISSUER`/`JWT_AUDIENCE` startup check and the anonymous `/docs`
gate all read it. Two rules matter when you name a deployment:

| You declare | Resolves to | Hardened? |
|-------------|-------------|-----------|
| `production`, `prod`, `prd`, `live` | `production` | yes |
| `development`, `dev`, `local`, `test`, `ci`, `staging`, `stage`, `qa`, `uat`, `sandbox`, `demo`, `preview`, `preprod`, `nonprod` (and their variants) | as declared | no |
| anything else (`integration-eu`, `eu-west-1`, a typo) | as declared | **yes** — unrecognised fails closed |

!!! warning "Upgrading with a custom environment name"
    Before this release only the literal `production` counted, so a cluster
    running `APP_ENV=prod` was silently unhardened and a cluster running
    `APP_ENV=integration-eu` was too. Both now get the production posture. If
    the environment is genuinely not production, set `APP_ENV` to a known
    non-production name and keep the custom label in `DEPLOYMENT_ENVIRONMENT`
    (the OTel `deployment.environment` tag) instead. The full alias list lives
    in [Configuration › Runtime
    environment](../core-modules/config.md#runtime-environment).

### Marketplace integration

A BaselithCore instance reaches the plugin marketplace in **client mode**. The only variables you need to set on your host are the publishing credentials (if you also publish plugins) and the marketplace URL (if you run a private mirror).

| Variable | Default | Purpose |
|----------|---------|---------|
| `MARKETPLACE_API_KEY` | — | Publisher API key sent by the CLI/CI when running `baselith plugin marketplace publish` |
| `MARKETPLACE_CENTRAL_URL` | `https://marketplace.baselithcore.xyz/api/marketplace/plugins/registry.json` | Registry index URL (`PluginConfig.REGISTRY_URL`; `PLUGIN_REGISTRY_URL` / `REGISTRY_URL` are aliases). Override only if you mirror the marketplace internally |

See the [Publishing to the Marketplace](../plugins/marketplace.md#publishing) guide for the end-to-end workflow.

---

### Generating Secure Secrets

```bash
# Generate JWT secret (256-bit)
openssl rand -base64 32

# Generate API key salt
openssl rand -hex 16

# Generate strong database password
openssl rand -base64 24
```

---

## Troubleshooting

### Backend Won't Start

**Symptoms:** Container in restart loop, connection errors.

**Diagnosis:**

```bash
# Check logs
docker compose logs api --tail 50

# Verify infrastructure connectivity (Redis, DB, LLM) from inside the container
docker compose exec api baselith doctor

# Check environment variables
docker compose exec api env | grep -E '^(DB_|CACHE_REDIS_URL|QUEUE_REDIS_URL|GRAPH_DB_URL)'
```

**Common Solutions:**

- **Database unreachable** -> Verify `DB_HOST` / `DB_PASSWORD` (or `DATABASE_URL`) and that `postgres` is healthy
- **Redis unreachable** -> Verify `CACHE_REDIS_URL` / `QUEUE_REDIS_URL` / `GRAPH_DB_URL` (including the `REDIS_PASSWORD` embedded in them)
- **Port already in use** -> Change the published port in `compose.yaml`
- **Missing dependencies** -> Rebuild image: `docker compose build --no-cache`

### Performance Degradation

**Symptoms:** High latency, frequent timeouts.

**Diagnosis:**

```bash
# Check resource usage
docker stats

# Check task queue
baselith queue status

# Check cache hit rate
baselith cache stats

# Check database connections
docker compose exec postgres psql -U baselithcore -d baselithcore -c "SELECT count(*) FROM pg_stat_activity;"
```

**Solutions:**

- **High CPU** → Scale the API (`--scale api=N`, see [Horizontal Scaling](#horizontal-scaling-api))
- **Long queue** → Scale workers (`--scale worker=N`)
- **High cache miss rate** → Increase TTL or cache size
- **Database connection pool exhausted** → Increase `DB_POOL_MAX_SIZE`

### 502/503 Errors

**Symptoms:** Bad Gateway or Service Unavailable from reverse proxy.

**Solutions:**

1. Verify the `api` container is running: `docker compose ps`
2. Increase `proxy_read_timeout` for long LLM requests
3. Check health endpoint: `curl http://localhost:8000/health`
4. Review API logs: `docker compose logs api --tail 100`
5. Verify nginx configuration: `sudo nginx -t`

### Database Connection Issues

**Symptoms:** `FATAL: remaining connection slots are reserved`

**Diagnosis:**

```bash
# Check active connections
docker compose exec postgres psql -U baselithcore -d baselithcore -c \
  "SELECT count(*), state FROM pg_stat_activity GROUP BY state;"
```

**Solutions:**

- Increase PostgreSQL `max_connections` in `postgresql.conf`
- Reduce application `DB_POOL_MAX_SIZE`
- Investigate connection leaks in application code
- Enable connection pooling with PgBouncer

---

## Backup Strategy

### Database Backups

**Automated daily backups** of the `compose.prod.yaml` stack, in root's crontab:

```cron
0 2 * * * /opt/baselith/scripts/backup-db.sh >> /var/log/backup.log 2>&1
```

Replace `/opt/baselith` with the path of the checkout. The line needs nothing
else: cron starts in another directory with almost no environment, so the script
finds `compose.prod.yaml` from its own path, reads its variables from
`configs/.env.production`, and takes the database name and user from the running
postgres container.

| Variable | Default | |
| --- | --- | --- |
| `ENV_FILE` | `configs/.env.production` in the checkout | the file passed to `docker compose --env-file` |
| `BACKUP_DIR` | `/backups/postgres` | where the dumps go; the user running cron must be able to write there |

!!! warning "cron does not see what you exported in a shell"
    A line such as `DB_PASSWORD=${DB_PASSWORD}` in the env file is empty for cron.
    Compose then refuses to run (`DB_PASSWORD must be set`) and no backup is
    written. Put the values themselves in the file, readable only by its owner.

The script exits non-zero on any failure. It dumps to a hidden `.partial` file and
gives it the name `backup_<date>.sql.gz` only when `pg_dump` has succeeded and the
dump ends with pg_dump's closing line, so a failed run leaves no file that looks
like a backup. Dumps older than 30 days are deleted after a successful run. Watch
the age of the newest file, not only the log: a cron job that does not start
writes nothing.

To check a dump and to restore it, see the
[runbook](runbooks.md#disaster-recovery).

### Graph Backups

The graph is part of the Redis snapshot below. To export it alone, as JSON, run the
script from a checkout with the package installed. The port is published on the
host's loopback address:

```bash
export GRAPH_DB_URL="redis://:<REDIS_PASSWORD>@127.0.0.1:6379/0" GRAPH_DB_NAME=<graph>

python scripts/backup_graph.py -o backups/graph.json
python scripts/restore_graph_backup.py backups/graph.json
```

The restore refuses a graph that already holds nodes, unless you pass `--clear` to
delete them. It stops with a non-zero exit at the first node or relationship it
cannot write. Indexes are not in the export, and a vector comes back as a plain
list of numbers.

### Redis Backups

The data directory of the FalkorDB image is `/var/lib/falkordb/data`, not `/data`:

```bash
# Write a snapshot and wait for it (redis-cli authenticates through REDISCLI_AUTH)
docker compose --env-file configs/.env.production exec falkordb redis-cli SAVE

# Copy it out
docker compose --env-file configs/.env.production cp falkordb:/var/lib/falkordb/data/dump.rdb ./backups/redis/
```

`SAVE` blocks Redis while it writes. On a large graph use `BGSAVE` and wait until
`redis-cli LASTSAVE` changes before copying. A backup job that archives the volume must
name `falkordb_state` (`redis_data` in `compose.yaml`).

### Application State Backups

```bash
# Backup plugin configurations
docker compose exec api tar czf - /app/configs \
  > backups/configs_$(date +%Y%m%d).tar.gz

# Backup uploaded files (if any)
docker compose exec api tar czf - /app/uploads \
  > backups/uploads_$(date +%Y%m%d).tar.gz
```

---

## Monitoring Setup

### Readiness Endpoint

`GET /health/ready` gates on the database (503 → traffic drains) — and
answers 503 `{"status": "draining"}` from the moment the process receives
SIGTERM, so the pod leaves the endpoints while it finishes in-flight work —
and
additionally reports two **advisory** keys that never gate readiness: `redis`
(the framework falls back to in-memory) and `vectorstore` (recall degrades to
keyword search). Watch both in dashboards/alerts — an operator should see them
down even though the pod keeps serving. With `DB_RLS_ENABLED=true` in production
the endpoint also answers 503 while the row-level-security posture is
*unverified* — the startup check could not run because the database was down —
until the first working checkout finds it sound
([Database](../core-modules/db.md#when-the-check-cannot-run)). See
[REST API › Readiness Check](../api/rest.md#get-healthready-readiness-check).

### Prometheus Metrics

Prometheus is already part of `compose.prod.yaml` (`prom/prometheus:v3.5.5`,
no host port published — reach the UI over `app_net` or an SSH tunnel). It loads
the repository's `prometheus.yml` plus the rule files mounted from
`deploy/prometheus/` (`alert-rules.yml`, `slo-rules.yml`) and scrapes the API
container directly:

```yaml title="prometheus.yml"
global:
  scrape_interval: 15s
  evaluation_interval: 15s

rule_files:
  - '/etc/prometheus/alert-rules.yml'
  - '/etc/prometheus/slo-rules.yml'

scrape_configs:
  - job_name: 'baselith-core'
    static_configs:
      - targets: ['api:8000']
    metrics_path: /metrics
    scrape_interval: 10s
    basic_auth:
      username: metrics
      password_file: /etc/prometheus/secrets/metrics_password

  - job_name: 'baselith-worker'
    dns_sd_configs:
      - names: ['worker']
        type: A
        port: 9091
    # metrics_path, scrape_interval and basic_auth as above
```

The second target is the queue worker: what its jobs count (LLM calls, cost, tool
failures) is only there. Both Compose files set `TASK_QUEUE_METRICS_PORT=9091` and
`PROMETHEUS_MULTIPROC_DIR` on `worker` and publish no port. It accepts the same
credential, and no other ([why](../core-modules/task-queue.md#what-the-jobs-count-the-workers-own-metrics)).
It is found by name, so `docker compose up --scale worker=N` has all `N` scraped, and a
stack without a worker has no target that looks down. A worker that stops leaves the
target list instead of firing `TargetDown`: `QueueStalled` is the alert for that.

`compose.yaml` runs the same Prometheus, with the same files, under
`--profile observability`, on `http://localhost:9090`.

`GET /metrics` requires basic auth by default (`METRICS_AUTH_REQUIRED=true`). Both
stacks scrape with the scrape-only credential, which opens no other route. Set in
`configs/.env.production`:

```env title="configs/.env.production"
METRICS_PASSWORD=<a long random value>
TRUSTED_HOSTS=["api.example.com","api"]   # your own hosts, plus `api`
```

- Compose writes `METRICS_PASSWORD` to the file Prometheus reads, and takes it from
  the shell, from `.env` or from `--env-file`. Starting the stack with
  `docker compose --env-file configs/.env.production …` needs it in one place only;
  otherwise repeat the same value in `.env`.
- `api` is the `Host` of the scrape. Without it in `TRUSTED_HOSTS` the answer is 400.
- Leave `METRICS_USERNAME` unset, or change `username` in `prometheus.yml` with it.

Check **Status › Target health** in the Prometheus UI: `baselith-core` is `UP`. With
no password set the stack starts all the same, the target answers 401, then 429
once the failed attempts reach the lockout, and no alert on the API can fire.
With `METRICS_AUTH_REQUIRED=false`, for a private scrape network, the credential is
ignored.

The password file is a Compose `configs` entry with inline `content`, which needs
Docker Compose 2.23.1 or later.

### Grafana Dashboards

```yaml
grafana:
  image: grafana/grafana:latest
  ports:
    - "3000:3000"
  environment:
    - GF_SECURITY_ADMIN_PASSWORD=${GRAFANA_PASSWORD}
  volumes:
    - grafana_data:/var/lib/grafana
  restart: unless-stopped
```

Access Grafana at `http://localhost:3000` and import pre-built dashboards for FastAPI applications.

!!! warning "No default Grafana password"
    The bundled observability stack (the `observability` profile of `compose.yaml`)
    **requires** `GRAFANA_ADMIN_PASSWORD` — compose aborts when it is unset,
    instead of falling back to `admin`/`admin`. Whatever compose file you use,
    never ship the default credential: a reachable Grafana on `admin`/`admin`
    hands over every dashboard and datasource.

---

## Next Steps

After deployment:

1. **Configure Monitoring** -> See [Observability](observability.md)
2. **Setup Backups** -> Schedule daily PostgreSQL backups
3. **Load Testing** -> Verify behavior under load (use tools like Locust, k6)
4. **Operations** -> See the [Runbooks](runbooks.md) for incident response
5. **Security Review** -> Perform security audit and penetration testing
6. **Disaster Recovery Plan** -> Document recovery procedures

---

## Cloud Platform Guides

COMING SOON
