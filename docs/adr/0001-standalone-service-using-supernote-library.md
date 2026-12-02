# ADR 0001: Standalone service that uses the `supernote` library, not a fork of Open Private Cloud

Status: accepted (Phase 0) · 2026-11-28

## Context
The spec lists Open Private Cloud (OPC), NoteBridge and others as candidates. OPC is published as
the PyPI package `supernote` (Apache-2.0, actively released; v0.28 at time of writing). It bundles
the jya `supernotelib` parser/renderer, a full self-hosted Supernote Cloud replacement (aiohttp,
SQLAlchemy, Gemini OCR, MCP), and test fixtures that generate valid `.note` files.

## Options
1. Fork OPC and add a Notion exporter inside it.
2. Standalone InkBridge service that depends on `supernote` for parsing and rendering only.
3. Write our own parser.

## Decision
Option 2. We get maintained parsing and rendering without inheriting OPC's server, database and
AI stack, and we keep the spec's FastAPI + adapter design. Option 3 contradicts the spec's "avoid
reverse engineering". Option 1 stays open for Phase 1: if the owner runs OPC as their sync server,
InkBridge can read from OPC's storage or REST API through a new source adapter.

## Consequences
- Pin `supernote` to a minor version; its parser API changes between releases.
- Firmware support is whatever the library supports. Must be validated on the owner's device.
