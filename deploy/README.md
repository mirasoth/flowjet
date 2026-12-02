# FlowJet Server Deployment

Helm chart for flowjet-server using the sandbox-enabled [`nano.yml`](nano.yml)
profile — the same file baked into the Docker image at
`/flowjet/config/nano.yml`. A PostgreSQL + pgvector sidecar is still included in
the chart but is idle with this profile (state is SQLite on the server PVC).
The chart lives at
[`helm/flowjet`](helm/flowjet) and follows the `soothe/deploy/helm/soothe`
conventions (chart Secret or `existingSecret`, ConfigMap-supplied nano profile,
PVC state).

## Quick Start

```bash
# From the repository root:
cp deploy/helm/flowjet/values-secrets.example.yaml deploy/helm/flowjet/values-secrets.yaml
# edit values-secrets.yaml: DASHSCOPE_API_KEY, POSTGRES_PASSWORD, FLOWJET_API_KEY

helm upgrade --install flowjet deploy/helm/flowjet \
  --namespace flowjet --create-namespace \
  -f deploy/helm/flowjet/values-secrets.yaml \
  --set-file flowjet.config.nanoYml=deploy/nano.yml \
  --wait
```

`flowjet.config.nanoYml` is required — rendering fails loudly if it is missing.
`make helm-up` injects `deploy/nano.yml`: sandbox-enabled, SQLite state on the
`/flowjet` PVC. The same file is baked into the Docker image by `Dockerfile`
and `Dockerfile.prebuilt`, so `make run` and Helm use one profile. It is mounted
read-only at `/flowjet/config/nano.yml` in the container.

Health: `kubectl -n flowjet port-forward svc/flowjet-server 8618:8618` then
`curl http://127.0.0.1:8618/health`.

## Values

| Key | Default | Purpose |
|-----|---------|---------|
| `postgres.image.repository` / `tag` | `…/pgvector:pg17` | pgvector image |
| `postgres.persistence.size` | `20Gi` | PostgreSQL PVC |
| `postgres.service.type` | `ClusterIP` | `NodePort` for direct local access |
| `flowjet.image.repository` / `tag` | `…/flowjet-server:v2.3.11` | server image |
| `flowjet.replicaCount` | `1` | server replicas; the PVC is `ReadWriteOnce` |
| `flowjet.config.nanoYml` | `""` | nano profile injected via `--set-file` (`deploy/nano.yml` for Helm) |
| `flowjet.clarificationFormat` | `""` | `markdown` (default), `json`, or `both` |
| `flowjet.service.type` / `port` / `nodePort` | `ClusterIP` / `8618` / `null` | server Service |
| `flowjet.persistence.size` | `20Gi` | `/flowjet` PVC (state + caches) |
| `existingSecret` | `""` | use an externally managed Secret instead of chart-rendered one |
| `secrets` | see `values.yaml` | POSTGRES / DashScope / API-key values |

Never commit a filled `values-secrets.yaml` (gitignored). For production set
`existingSecret` to a Secret managed by Vault, Sealed Secrets, etc.

## Architecture

```
flowjet-pgvector (StatefulSet, PostgreSQL 17 + pgvector)
├── soothe_checkpoints   → LangGraph state (auto-provisioned on server start)
├── soothe_metadata      → Thread metadata
├── flowjet_vectors      → Embeddings (+ pgvector extension)
└── soothe_memory        → Long-term memory

flowjet-server (Deployment)
└── :8618  /v1/responses, /v1/models, /health
```

The Deployment injects `FLOWJET_PG_DSN` / `FLOWJET_PG_VECTORS_DSN` from the
chart Secret and pgvector Service name for custom profiles; the shipped
`deploy/nano.yml` profile uses SQLite and leaves the pgvector sidecar idle. No
credentials or hard-coded service names live in the ConfigMap.

## Operations

| Action | Command |
|--------|---------|
| Lint | `make helm-lint` |
| Render | `make helm-template` |
| Install / upgrade | `make helm-up` |
| Uninstall | `make helm-down` |
| Status | `kubectl -n flowjet rollout status deploy/flowjet-server` |
| Logs | `kubectl -n flowjet logs deploy/flowjet-server -f` |
| Connect DB | `kubectl -n flowjet exec -it sts/flowjet-pgvector -- psql -U postgres` |
| Backup | `kubectl -n flowjet exec sts/flowjet-pgvector -- pg_dumpall -U postgres > backup.sql` |

Changing `flowjet.image.tag`, the ConfigMap, or a Secret triggers a normal
`helm upgrade`. Note that changing only a loaded image tag of the same digest
needs `kubectl rollout restart deploy/flowjet-server` in a local registry
setup.

## Migrating from the old docker-compose stack

The compose stack and `deploy/env-example` were removed. There is no automatic
volume import: copy data from the old named volumes (`deploy_flowjet_postgres_data`,
`deploy_flowjet_server_data`) into the new PVCs before decommissioning it if
state must be preserved.
