---
name:
confirmed: false     # set to true by the human after reviewing init's draft
---

# Project profile

Empty until `/init`. The architect inspects the repo and drafts every section below; the human confirms it once.

## Stack

- Language and toolchain:
- Engine / framework and version:
- Target platforms:

## Commands

```yaml
build:
verify:
  fast:     # incremental build of touched modules + their unit tests; {modules} is filled from nav
  full:     # full build + all automated tests
  visual:   # render diff / perf against baselines (optional)
error_parsers: []   # e.g. [msvc, ubt, shader, automation]
```

## Conventions

- Naming:
- Layout:
- Style / formatting:

## No-go zones

Paths agents must not edit (generated code, vendored deps, engine sources):

-

## Baselines

Test maps / scenes and where golden captures and perf numbers live:

-
