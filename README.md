# FlowJet

[![PyPI version](https://img.shields.io/pypi/v/flowjet.svg)](https://pypi.org/p/flowjet)
[![Python versions](https://img.shields.io/pypi/pyversions/flowjet.svg)](https://pypi.org/p/flowjet)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**A coding agent that lives in your terminal.** Ask a question, get an answer — no UI, no context switching. When you need to drive it from code, the same agent runs as a service with an OpenAI-compatible HTTP API and ACP over WebSocket.

![fj running in the terminal](https://raw.githubusercontent.com/caesar0301/flowjet/main/docs/assets/fj-demo.gif)

| Surface | Command | Use it when |
|---------|---------|-------------|
| CLI | `fj` | You want answers in your terminal |
| Service | `flowjet-server` | An app, editor, or SDK drives the agent |

Built on [soothe](https://github.com/mirasoth/soothe): tools, skills, MCP and subagents, with conversations saved locally so you can pick up where you left off.

## Architecture

![FlowJet architecture](docs/assets/architecture.png)

The CLI and the server are two thin surfaces over one shared core runtime (`flowjet.core`): every session resolves to an isolated workspace, tool calls can run inside a sandbox (OS sandbox or microVM), and the agent loop is delegated to soothe (host middleware over soothe-nano) or straight to soothe-nano, which routes to any OpenAI-compatible LLM. Conversations persist locally in SQLite, or in PostgreSQL for server deployments that must survive restarts.

---

## CLI

Requires Python 3.11+.

```bash
pip install flowjet
```

Configure OpenAI-compatible service with env:
```bash
export OPENAI_BASE_URL=your-openai-compatible-base-url
export OPENAI_API_KEY=your-openai-compatible-api-key
export SOOTHE_MODEL=openai:your-model-name
```

```bash
fj "explain this repo"
fj -f "and now add tests"    # continue the latest thread in this project
```

Something off? Run `fj doctor` (add `--deep` or `--live-llm` for a full check).

---

## Server (Optional)

Server mode is used to integrate with AI-native apps.

```bash
pip install 'flowjet[server]'   # adds the HTTP stack
flowjet-server                  # port 8618 (or: fj serve --port 8618)
```

```python
from openai import OpenAI

client = OpenAI(api_key="local", base_url="http://127.0.0.1:8618/v1")
print(client.responses.create(model="default", input="Hello"))
```

Per-request options go in `extra_body.flowjet`:

| Field | Values | Meaning |
|-------|--------|---------|
| `session` | string | Isolates workspace + conversation thread |
| `interaction_mode` | `agent` (default) / `ask` | `ask` is hard read-only |
| `projection` | `report` / `progress` / `developer` | How much SSE detail to expose |

Walkthroughs for the OpenAI SDK, raw HTTP, and ACP: [examples/README.md](examples/README.md) · deployment: [deploy/README.md](deploy/README.md).

---

## File Configuration (Optional)

Both the CLI and server read `nano.yml` — the CLI from `$FLOWJET_HOME/config/nano.yml` (default `~/.flowjet/config/nano.yml`), the server from `/flowjet/config/nano.yml`. `fj setup` writes one for you; for server deployments, mount your own. The shipped profile is [`deploy/nano.yml`](deploy/nano.yml) (sandbox-enabled, SQLite): both Dockerfiles bake it into the image and `make helm-up` mounts the same file. A minimal example:

```yaml
providers:
  - name: default
    provider_type: openai
    api_base_url: "http://127.0.0.1:11434/v1"
    api_key: "ollama"
    models:
      - llama3.2

router_profiles:
  - name: default
    router:
      default: "default:llama3.2"

active_router_profile: default

skills:
  - ~/.flowjet/skills/my-reviewer

mcp_servers:
  - name: filesystem
    transport: stdio
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
```

Skills are `SKILL.md` files loaded on demand; MCP tools are deferred by default.

---

## Development

```bash
git clone https://github.com/caesar0301/flowjet.git
cd flowjet
make sync-dev && make test && make lint
```

## License

MIT
