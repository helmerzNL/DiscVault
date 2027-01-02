# Branch & release strategy

DiscVault uses one clean promotion chain with **two logical images**. All
development happens in the beta branch; features then flow in a controlled
manner — per feature — through to production.

```
feature-branch  ──PR──▶  beta   (integration/test)   image :beta
   (from main)    │
                  └──PR──▶  main             (production)         image :latest + :v27 + :stable
                           └─ release.yml ──▶ tag v27.x.x         image :v27.x.x (+ :v27, :stable)
```

## Two images

| Image | Source | Docker tags |
|---|---|---|
| **Production** | branch `main` | `:latest`, `:v27`, `:stable` |
| **Development** | branch `beta` | `:beta` |
| **Release snapshot** | git tag `v27.x.x` on a `main` commit | `:v27.x.x`, `:v27`, `:stable` |
| **Manual escape** | workflow_dispatch (Actions) | `:dev`, `:dev-<sha>` |

`:stable` has followed **`main`** since the 2-image model (no longer just a
standalone tag). As a result, `:latest` and `:stable` are always the same image
and `:stable` can no longer accidentally get ahead of production because a tag
was set from beta.

> `release/v26` is deprecated: it produced the same `:latest`/`:v26`
> images as `main` and caused tag races. Use `main`.

## Update channels (in the app)

The in-app update check has three channels. Each channel reads its "latest
version" from `app/VERSION` on a branch — no longer dependent on separately
cut GitHub Releases:

| Channel | Source branch | Image |
|---|---|---|
| `stable` | `main` | `:stable` |
| `beta` | `beta` | `:beta` |
| `auto` | heuristic (chooses stable or beta) | — |

The old `v26` channel is discontinued; a saved `v26` preference is automatically
treated as `stable` (`main` == the old v26 line).

## Daily workflow (per feature)

1. Branch a feature branch **from `main`**.
2. Open a PR to **`beta`**. CI builds the `:beta`
   image for integration testing.
3. Complete translations for all supported locales (no missing i18n keys and no newly introduced
   hardcoded UI text) **before** the PR is merged.
4. Merge the PR into `beta` once it is green and reviewed.

Because each feature branch is branched from `main`, you can later **individually**
promote it without pulling in the rest of beta.

## Promoting a feature to production

When a feature is production-ready, open a **second PR** from that same feature
branch to `main`:

```sh
gh pr create --base main --head <feature-branch> \
  --title "promote: <feature>" --fill
# after green checks + review:
gh pr merge --merge
```

`main` is protected (PR required, `version-guard` must be green, Copilot review),
so promotion always goes through a PR — never via a direct push. After the merge,
`main` builds `:latest` + `:v27` + `:stable` (plus a transition alias `:v26`).

> Does a feature not yet decouple from other beta changes? Put it behind a
> **feature flag** instead of cherry-picking commits — this keeps the lineage
> clean and prevents drift.

## Cutting a release

`app/VERSION` is the single source of truth for the version number. Every promotion PR
carries `docs/releases/v<VERSION>.md`, one overview of what is new and fixed since the
previous `main` (the rule is in [`AGENTS.md` §13](../AGENTS.md#every-promotion-carries-one-release-overview)).
After the promotion has landed on `main`, cut a release via the **`Release (tag main)`**
workflow:

1. GitHub -> **Actions** -> **Release (tag main)** -> **Run workflow**.
2. Choose branch **`main`** and start.

The workflow reads `app/VERSION`, checks that the tag doesn't exist yet, puts
`v<VERSION>` on the current `main` commit, and publishes `docs/releases/v<VERSION>.md`
verbatim as the GitHub Release notes. If that file is missing it does not stop: it
generates the notes from `app/changelog/`, version by version, and fails only when there
is nothing to generate from. The tag push then triggers `docker-publish.yml`, which
builds the release snapshot (`:v27.x.x` + refreshed `:v27`/`:stable`) from
exactly that commit.

> Avoid manually cherry-picking/porting individual commits between branches:
> that was the cause of the earlier divergence between `main`, `v26`, and
> `v26-beta`.

## Version management

Changes to protected paths (`app/**`, `.github/workflows/`, `app/deploy/`,
`dist/plugins/`, ...) require a bump of [`app/VERSION`](../app/VERSION).
See the version-guard workflow. Documentation (`*.md`, `*.txt`) is exempt.

Auto-bump:

```sh
git config core.hooksPath .githooks   # once per clone/worktree
```
