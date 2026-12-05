# ADR 0011: Ship the Home Assistant app from this repo as prebuilt images

Status: accepted (2026-12-05).

## Context

InkBridge ran on Home Assistant as a local app: a git clone under `/local_apps`, updated by
`git pull` in the Terminal app and a Rebuild that compiled the image on the HA Green. Every
merge needed the owner at a terminal, and Claude can't run that pull (the HA connector has no
shell).

## Decisions

**The repo is an HA app repository.** `repository.yaml` at the root, the app in `inkbridge/`.
The owner adds the repo URL once; new versions then show up in Settings → Updates and can
auto-update. The repo is public, so HA needs no credentials.

**Prebuilt images on GHCR, not a build on the box.** `config.yaml` names
`ghcr.io/roofone/{arch}-inkbridge`. CI builds the root `Dockerfile` when `version` changes on
main, smoke-tests arm64 (Pango and fonts load) and pushes both architectures. An update is a
pull of about a minute; a failed build fails in CI, not on the HA box. Building from source on
HA would need the Dockerfile inside `inkbridge/` (HA's build context is the app folder) and
takes several minutes on the Green.

**Versions drive updates.** HA offers an update only when `version` changes, so CI fails a PR
that changes the app without bumping it. A published version is never overwritten. If the
owner presses Update before the image is pushed, the pull fails and can be retried.

**State moves by import, not by a broader mount.** The repository app has a new slug, so its
`/data` starts empty. On a first start with no state, it copies `inkbridge.db*` and the Drive
token from `/config/import` (filled once from a partial backup of the old app). Mapping
`/backup` or every app's config folder would have avoided the Terminal step but would widen the
app's access permanently.
