# ADR 0004: Transcription chain: tablet text first, then Claude vision

Status: accepted · 2026-11-28

## Context
AI-01 targets ≥95% word accuracy. Notebooks created with real-time recognition already carry
the tablet's recognized text; others need vision OCR. The spec asks for interchangeable models and
a private mode.

## Decision
A `Transcriber` interface with a chain: `NativeTextTranscriber` → `ClaudeTranscriber` → none.
Mode via `INKBRIDGE_TRANSCRIBER` = `auto | native | claude | off`. Claude call: model
`claude-opus-5-5`, effort `medium`, server-side refusal fallback enabled, prompt asks for verbatim
Markdown and marks illegible words. Unchanged pages are never re-transcribed (cost control).

## Open
- Accuracy and cost per page to be measured on the owner's real pages, then compared with a cheaper
  model and with Flowstate.
- OpenRouter / other providers are one more class implementing `Transcriber`.
