# ADR 0005: Phase 0 reads a local folder; cloud connectors come in Phase 1

Status: accepted · 2026-11-28

## Context
SN-01 asks for connecting to Supernote storage. Options: Supernote Cloud (unofficial API,
e.g. `sncloud`), Google Drive / Dropbox (official APIs; device syncs natively), Supernote
Private Cloud / OPC, USB/Partner app export.

## Decision
Phase 0 uses `LocalFolderSource`. Any of the above can produce a local folder (Drive for Desktop,
Dropbox, Partner app, USB copy), so it proves parsing → Notion without committing to a transport.
Phase 1 adds a Google Drive adapter, which the spec recommends for the outbound MVP, unless Chief
already uses a different sync path.
