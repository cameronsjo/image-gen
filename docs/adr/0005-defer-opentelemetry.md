# ADR 0005: Defer OpenTelemetry Tracing

**Date:** 2026-12-23
**Status:** Accepted
**Relates to:** ADR 0003 (Engineering Standards Baseline), section 4

## Context

image-gen has no OpenTelemetry instrumentation. The ComfyUI provider (ADR 0004, local
ComfyUI) was left uninstrumented to match the rest of the service, which raised the question
of whether to adopt tracing across the service or to decide against it for now
([#29](https://github.com/cameronsjo/image-gen/issues/29)).

What exists today:

- `RequestIDMiddleware` binds a `request_id` to structlog's context variables, so the
  structlog lines written while handling a request share one ID. The ID is returned in the
  `X-Request-ID` response header.
- `opentelemetry-api` is in `uv.lock` only because `fastmcp` and `mcp` depend on it. The
  project declares no OpenTelemetry SDK or exporter, so image-gen exports no spans.
- image-gen is one process. A generation request touches a SQLite database, local file
  storage, and an image provider's API. No request crosses into another process that this
  project instruments.

The project has no configured trace backend. Without one, spans would be created and dropped.

## Decision

**Defer OpenTelemetry.** Add no SDK, exporter, or spans. Request-ID logs stay the way to
follow one request.

New code, including new providers, follows the same rule: log through structlog and do not
add spans on its own. Partial instrumentation would give traces with unexplained gaps.

### What reopens this

Any one of these is enough:

1. A trace backend is running that image-gen could export to.
2. A latency or failure problem appears that the request-ID logs cannot explain.
3. image-gen is split into more than one service, or work moves to a queue or worker, so one
   request crosses a process boundary.

### If it is reopened

Start from these constraints:

- Instrument the whole path together: HTTP requests, `generate_image`, database, and storage.
- Keep it off by default, enabled only when an exporter endpoint is configured.
- Never put prompts, tokens, API keys, or image data in span attributes.
- `fastmcp` already creates its own MCP spans, which do nothing until an SDK is configured.
  Adding an SDK turns them on, so check what they record against the rule above.

## Alternatives considered

- **Adopt now, off by default.** Rejected for now: it adds dependencies and code to maintain
  with nothing to receive the output.
- **Provider spans only.** Rejected: provider calls are the slowest step, but the rest of the
  request would stay invisible, which is the inconsistency #29 set out to avoid.

## Consequences

- No new dependencies, configuration, or runtime cost.
- There is no per-step timing breakdown. Finding where time went means comparing timestamps
  on log lines that share a `request_id`.
- Reviewers can point here when a change adds spans, or omits them.
