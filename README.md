# image-gen

Image generation toolkit powered by Gemini 3 Pro. Exposes a REST API and MCP server for generating images with rate limiting, OIDC authentication, and SQLite-backed persistence.

## Quick Start

```bash
# Install dependencies
uv sync

# Run locally (auth disabled, debug logging)
make dev

# Run tests
make test
```

## Providers / Configuration

image-gen supports multiple image generation backends. Set at least one provider API key
(or, for local ComfyUI, a server URL); the service will start only the providers that are
configured.

### Provider API Keys

| Variable | Provider | Description |
|----------|----------|-------------|
| `IMAGEGEN_GOOGLE_API_KEY` | Gemini | Google API key for Gemini 3 Pro |
| `IMAGEGEN_OPENAI_API_KEY` | OpenAI | OpenAI API key (gpt-image-2) |
| `IMAGEGEN_OPENROUTER_API_KEY` | OpenRouter | OpenRouter API key |
| `IMAGEGEN_COMFYUI_URL` | ComfyUI (local) | Base URL of a local ComfyUI server (e.g. `http://127.0.0.1:8188`) — generates on-device at zero API cost. See [docs/how-to-local-comfyui.md](docs/how-to-local-comfyui.md) and [ADR 0004](docs/adr/0004-local-comfyui-provider.md). |

### Default Provider

```bash
IMAGEGEN_DEFAULT_PROVIDER=gemini   # gemini | openai | openrouter | comfyui (default: gemini)
```

The service fails to start if `IMAGEGEN_DEFAULT_PROVIDER` names a provider whose key
is absent.

### Per-Request Provider Selection

Include a `provider` field in `POST /api/generate` or the MCP `generate_image` tool:

```json
{
  "name": "my-image",
  "prompt": "...",
  "provider": "openai"
}
```

Unknown or unconfigured providers return HTTP 422 with `available_providers`.

### Per-Request Model Selection

Include an optional `model` field to override the provider's configured default for a single request:

```json
{
  "name": "my-image",
  "prompt": "...",
  "provider": "gemini",
  "model": "gemini-2.5-flash-image"
}
```

Omitting `model` uses the provider's configured default (see `IMAGEGEN_GEMINI_MODEL` etc. above).
An explicit model is validated against the list discovered at startup; if the requested model is
absent, the API returns HTTP 422 with `available_models`. If discovery degraded for a provider,
the allowlist falls back to the configured default alone (fail-closed) — only the default is
accepted until discovery recovers. The selected model is persisted in the DB and echoed back in
the response.

Available models per provider are advertised on `GET /ready` under `models: { provider: [ids] }`,
with the configured default listed first. The web UI populates its model dropdown from this
endpoint at startup.

### Provider Models

| Variable | Default | Description |
|----------|---------|-------------|
| `IMAGEGEN_GEMINI_MODEL` | `gemini-3-pro-image-preview` | Gemini model |
| `IMAGEGEN_OPENAI_MODEL` | `gpt-image-2` | OpenAI image model |
| `IMAGEGEN_OPENROUTER_MODEL` | `openai/gpt-image-2` | OpenRouter model id |
| `IMAGEGEN_COMFYUI_MODEL` | `flux1-schnell` | ComfyUI diffusion model (local) |
| `IMAGEGEN_COMFYUI_STEPS` | `4` | ComfyUI sampler steps |
| `IMAGEGEN_REQUEST_TIMEOUT_SECONDS` | `120.0` | Provider call timeout |

## Configuration

All settings use the `IMAGEGEN_` prefix:

| Variable | Default | Description |
|----------|---------|-------------|
| `IMAGEGEN_GOOGLE_API_KEY` | *required* | Google API key for Gemini |
| `IMAGEGEN_PORT` | `8000` | HTTP server port |
| `IMAGEGEN_DATA_DIR` | `/app/data` | Base directory for image storage |
| `IMAGEGEN_AUTH_ENABLED` | `true` | Enable OIDC/forward-auth |
| `IMAGEGEN_TRUSTED_PROXIES` | `[]` | Proxy IPs/CIDRs (JSON array) allowed to set `Remote-User`; see [REST authentication](#rest-authentication) |
| `IMAGEGEN_OIDC_ISSUER` | `https://auth.sjo.lol` | OIDC issuer URL |
| `IMAGEGEN_LOG_LEVEL` | `INFO` | Log level |

## Docker

```bash
# Build locally
make docker-build

# Pull from GHCR
docker pull ghcr.io/cameronsjo/image-gen:latest
```

### Verify Image Provenance

Container images are signed with [Cosign](https://github.com/sigstore/cosign) (keyless OIDC) and include SLSA build provenance attestations.

```bash
# Verify build provenance attestation
gh attestation verify oci://ghcr.io/cameronsjo/image-gen:latest \
  --owner cameronsjo
```

## API Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/health` | No | Liveness probe |
| `GET` | `/ready` | No | Readiness probe (DB + providers + discovered models) |
| `POST` | `/api/generate` | Yes | Generate an image from a text prompt |
| `GET` | `/api/images` | Yes | List generation records |
| `GET` | `/api/images/costs` | Yes | Reported-cost aggregates (all time and current UTC day) |
| `GET` | `/api/images/{id}` | Yes | Get generation metadata |
| `GET` | `/api/images/{id}/file` | Yes | Download generated image |
| `POST` | `/mcp` | JWT | MCP server (Streamable HTTP) |

### REST authentication

With `IMAGEGEN_AUTH_ENABLED=true`, REST callers are identified by the `Remote-User`
header that the forward-auth proxy sets. The header is accepted only when the
connecting address is in `IMAGEGEN_TRUSTED_PROXIES`, a JSON array of IPs or CIDRs:

```bash
IMAGEGEN_TRUSTED_PROXIES='["172.20.0.5"]'
```

**Breaking upgrade:** the default is empty, which trusts no one. A deployment behind a
proxy must set this before upgrading, or every `/api` request returns HTTP 401. The log
line `Remote-User rejected: peer is not in IMAGEGEN_TRUSTED_PROXIES` names the address
it saw. `/mcp` (JWT), `/health`, `/ready` and `/ui` are unaffected.

- Anything inside a listed range can act as any user. Prefer the proxy's own fixed
  address over a whole container subnet, and never list a range that clients share.
- The proxy must overwrite or strip `Remote-User`, `Remote-Name`, `Remote-Email` and
  `Remote-Groups` from client requests.
- The check uses the connecting socket's address, never `X-Forwarded-For`. Start the
  server with `python -m image_gen` (the image's entrypoint); under another launcher
  every `Remote-User` request is rejected.
- Before trusting an address from the log, confirm that it belongs only to the proxy.
  The log also shows clients that forge the header, and with a published container port
  it can show a gateway address that direct clients share.
- An empty string, a bare IP, or a hostname is not valid and stops startup. Use `[]` for
  an empty list.

## MCP Tools

### Breaking upgrade: configure LAN/Traefik allowlists first

Upgrading to this SDK version enables strict Host/Origin protection on `/mcp`.
Existing LAN or Traefik clients using a non-loopback public hostname will receive
HTTP 403 unless that hostname is allowed. **Before upgrading**, set
`MCP_ALLOWED_HOSTS` and matching `MCP_ALLOWED_ORIGINS` to JSON arrays, for example
`MCP_ALLOWED_HOSTS='["images.example.lan"]'` and
`MCP_ALLOWED_ORIGINS='["https://images.example.lan"]'`. These names do not use the
`IMAGEGEN_` prefix; a comma-separated string is not a JSON array. Preserve the
actual public scheme, hostname, and non-default origin port. This PR does not
apply those deployment settings for you. Localhost/loopback access remains
available; the SDK also permits the bound server address.

401/403 rejections are logged at info with fixed reason labels (JWT validation,
missing subject/expiry, authentication, Host, or Origin), never bearer tokens.

Authenticated JWTs must contain a nonblank `sub` and an `exp` claim; otherwise
the verifier returns HTTP 401 before tool dispatch. Tools also fail closed if
authentication is enabled but no verified identity is available (including
non-HTTP dispatch). Anonymous access remains available only when authentication
is disabled. `uv run --locked python scripts/probe-mcp-subject.py`
checks missing, empty, and whitespace-only subjects using test-only tokens and
temporary data in both protocol eras.

The `/mcp` endpoint uses stateless Streamable HTTP with JSON responses. FastMCP 4
and Python MCP SDK 2 support protocol `2026-07-28`: modern requests carry their
context in `_meta`, require no initialize handshake, and receive no session ID.
Legacy clients can still initialize and call the same tools without a session ID.
JWT verification retains the configured OIDC issuer and audience; tools scope
images and quota to the SDK's verified token subject.

The MCP mount always enables FastMCP's strict Host/Origin protection, independent
of authentication. Localhost and loopback addresses work by default; the SDK
also permits the bound server address. Host headers outside those defaults and
the configured allowlist, and untrusted browser Origins, return HTTP 403.
Non-browser clients may omit Origin. FastMCP's rejected-Host 421 is mapped to
403 on this mount only.

For LAN or Traefik access, explicitly extend the host and matching origin
allowlists with JSON arrays (these two variables do **not** use `IMAGEGEN_`):

```bash
MCP_ALLOWED_HOSTS='["images.example.lan"]'
MCP_ALLOWED_ORIGINS='["https://images.example.lan"]'
```

Use the actual public hostname and browser origin (scheme and non-default port,
if any). Hosts are matched without their port by FastMCP; same-origin requests
to an allowed host remain accepted. Keep proxy forwarding consistent with the
public scheme/Host and do not use `*` to disable the allowlist. Explicit origins
permit trusted proxy/browser origins, not arbitrary cross-origin sites; this is
request protection, not CORS response permission. Localhost defaults remain
available after adding LAN hosts. No deployment configuration is changed here.

Run `uv run --locked python scripts/smoke-mcp.py` to start the real application
and enumerate/call tools over localhost HTTP and SDK stdio in both protocol eras.
The smoke test uses temporary storage and stubs provider discovery, so it does
not require real API credentials or generate billable images. This is a POSIX
developer check (macOS/Linux); the production entrypoint remains HTTP.

- **`generate_image`** — Generate an image with a configured provider (50+ word prompt required). Optional `model` selects an identifier advertised by `/ready`; omitting it uses the provider's configured default. Unknown models are rejected before consuming quota, and the resolved model is saved with the generation and included in the tool result.
- **`list_images`** — List recent generations with metadata
- **`get_quota_status`** — Check rate limit quota

## Development / Tooling

### Prerequisites

[uv](https://docs.astral.sh/uv/) manages the Python version and virtual environment.

```bash
uv sync          # Install all runtime + dev dependencies
```

### Linting & Formatting

[Ruff](https://docs.astral.sh/ruff/) handles both linting and formatting:

```bash
uv run ruff check .          # Lint (report only)
uv run ruff check --fix .    # Lint and auto-fix
uv run ruff format .         # Format
uv run ruff format --check . # Format check (CI mode)
```

### Type Checking

[mypy](https://mypy.readthedocs.io/) runs in pragmatic strict mode (untyped defs disallowed, redundant casts warned, implicit optionals rejected):

```bash
uv run mypy src
```

### Tests & Coverage

```bash
uv run pytest                              # Run all tests
uv run pytest --cov=src --cov-report=term-missing   # With coverage report
```

The CI gate requires ≥ 70% coverage across `src/`. This floor is intended to be ratcheted upward as the test suite grows.

### Interactive API Docs

When running locally, the OpenAPI docs are available at:

- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

### Pre-commit Hooks

Install once to run ruff, mypy, and pytest automatically before each commit:

```bash
uv run pre-commit install
```

Run against all files manually:

```bash
uv run pre-commit run --all-files
```

### Quota Notes

Rate limiting uses a token-bucket per user (`IMAGEGEN_QUOTA_MAX_TOKENS` burst, `IMAGEGEN_QUOTA_REFILL_RATE` tokens/second). Quota spans all providers — there are no per-provider buckets. See `.env.example` for all configurable variables.

## ComfyUI response limit

`IMAGEGEN_COMFYUI_MAX_IMAGE_BYTES` limits each `/view` image to 64 MiB by default and must be positive. Increase it explicitly for larger custom workflows. Both declared length and actual streamed bytes are checked, including responses without a length or with a misleading length. ComfyUI image requests ask for identity encoding; unexpected compressed responses are rejected to avoid expansion before the limit. Normal PNG responses and existing timeout behavior are unchanged.

## History costs

The UI shows per-generation reported costs and separate server aggregates for all time and the current UTC day, scoped by generation creation time. Completed rows without a reported cost are labeled unknown and excluded from the aggregate; pending, generating, and failed rows are counted by status separately. These are reported-cost summaries, not billing totals.

### Generation usage metadata

Generation metadata includes nullable `usage` with OpenRouter prompt, completion, and total token counts plus `cost_details` when supplied. Missing usage stays unknown; legacy records remain readable. The breakdown is persisted for REST and MCP generations without requiring UI display.

## Stored image names

New REST and MCP generations store the same descriptive, collision-free basename offered for download. Existing ULID-only files remain readable at their persisted paths; no bulk rename is performed. Stored paths are resolved and checked against the configured images directory before serving, including symlinks. Legacy relative paths retain their original process-working-directory interpretation. New writes refuse existing filenames instead of overwriting them.

## Supported output-cost estimates

`cost_usd` remains a provider-reported charge. The separate nullable `estimated_output_cost_usd` is an estimated image-output amount from published per-image tables, excluding input tokens, thinking, grounding and other charges. REST metadata, the UI result panel and MCP generation output distinguish the estimate explicitly; reported-cost history totals do not include it.

The lookup in `services/pricing.py` covers the exact `gpt-image-2` model at 1024x1024, 1024x1536 and 1536x1024 for low/medium/high quality, and stable `gemini-3-pro-image` at 1K/2K/4K. Every other model/size combination is unknown (`null`), with no interpolation or assumed preview/snapshot alias. In particular, the current OpenAI 2K default and the Gemini preview default stay unknown unless their exact published pricing is added and verified. Only 1024x1024/low is currently reachable for OpenAI through the canonical resolution mapper; the other published table rows are retained as exact lookups, not exposed as new size controls. Selecting a covered model/size uses the published output-only value; it never becomes a total request-cost claim.

## License

MIT
