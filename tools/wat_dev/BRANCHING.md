# wat branch scheme: StarPilot 7.0

This file covers the 7.0 line, which starts from upstream `stable` because 7.0 can't be merged into the 6.x
base. Since 2026-12-12 (user decision) the 7.0 car branches below are the car branches. The 6.x scheme
(`Dom` -> `Dom-wat` -> `wat-bolt` / `wat-ioniq`, in `tools/wat_dev/BRANCHING.md` on `Dom-wat`) is kept as the
fallback: `wat-bolt` and `wat-ioniq` stay as they are, to roll a car back to 6.x if needed.

```
master/stable (upstream) ──> wat-7-stable ──> wat-7-common ──> wat-7-bolt   (no Bolt-only changes yet)
                                                          └──> wat-7-ioniq  (+ Ioniq 6 torque learner ports, cache tool)
```

| Branch | Contents | Deployed to |
|---|---|---|
| `wat-7-stable` | upstream `stable` + wat dev tooling (`tools/wat_dev/`, one opt-in patch to `scripts/laptop_device_build.sh`) | nothing; on `waffle` only |
| `wat-7-common` | `wat-7-stable` + wat features for both cars (the 7.0 `Dom-wat`); created 2026-12-13 (user decision) with Galaxy Power off as the first common port | nothing; on `waffle` only |
| `wat-7-bolt` | `wat-7-common`, no Bolt-only changes yet | Bolt (`github` `wat-7-bolt`) |
| `wat-7-ioniq` | `wat-7-common` + Ioniq 6 torque learner ports and `tools/wat_dev/ioniq_torque_cache.py` | Ioniq (`github` `wat-7-ioniq`) |
| `wat-bolt`, `wat-ioniq` | 6.x car branches (see `Dom-wat`) | nothing; 6.x fallback only |

Car branch changes follow that car's plan and need the user's OK; ingest `wat-7-common` into them by merge.

### Common layer (`wat-7-common`)
- Features for both cars land on `wat-7-common`, through a `feature/<name>` or `fix/<name>` branch off it (6.x
  naming). Car-only work stays on `wat-7-<car>-<class>-<name>` off that car branch.
- Flow: `wat-7-stable` -> `wat-7-common` -> car branches, each by merge. `wat-7-stable` itself stays upstream plus
  tooling (footprint rule below), so upstream merges stay cheap.
- Keep ports thin (new files first, small marked edits to upstream files) so `wat-7-common` also merges onto
  `testing` (see below).
- Like `wat-7-stable`, it never commits rebuilt binaries; firmware is a car-branch decision.
- Both car branches have been built on `wat-7-common` since 2026-12-13 (merged in with the user's OK). A
  `wat-7-stable` update reaches them through `wat-7-common`, not directly.

### Taking changes from upstream `testing`
The cars track `stable` (curated batches); `testing` is ahead of it and churns, including driving code. `stable` is
an ancestor of `testing`, so our branches merge forward. Assess each wanted `testing` change on its own (user,
2026-12-13) and record the outcome and why in the notes:
1. **Wait for `stable`** (default when not urgent): the next `stable` merge brings it in.
2. **Backport** (`git cherry-pick -x`): only for small, self-contained Python/UI changes that touch no panda or
   firmware, no binaries or `prebuilt.json`, no vendored safety code, and don't depend on other `testing`
   commits. It lands on `wat-7-common` (or the one car branch it concerns) and is listed in the notes
   ("Backports from `testing`"). At each `stable` merge, `git cherry` shows which ones upstream now carries; take
   upstream's version and drop ours.
3. **Trial branch:** anything touching firmware, safety code, binaries, or tied to other commits.
   `test/wat-7-<car>-testing` = `testing` + `wat-7-common` + that car's layer, tried on one car with its `stable`
   car branch as fallback; dropped when `stable` catches up.
4. **Move a car to `testing`:** per car, after trials drive well (decided in `_general/wat-7-dev-env`).
Anything touching driving goes through a plan as high-risk work.

## Rules specific to 7.0

- **The 7.0 updater validates the branch.** `openpilot/system/updated/updated.py` runs `validate_revision`
  (`openpilot/common/vendor_manifest.py`) and refuses a revision that tracks a gitlink, a `.gitmodules`, any file
  named `agents.md` (any case, any folder), or altered vendored dependency folders (`upstream-sync.json`). Check
  before every push:
  `python -c "from openpilot.common.vendor_manifest import validate_revision; validate_revision('.', 'HEAD')"`.
  The pre-commit hook blocks the first three.
- **Footprint: new files plus one patch.** `git diff --stat master/stable..wat-7-stable` should list only
  `tools/wat_dev/**` and `scripts/laptop_device_build.sh` (opt-in `COMMA_ALLOW_EXTERNAL_BUILD_PATHS=1`, which lets the
  sysroot and cache live outside the checkout; marked `# wat:`). On an upstream merge conflict there, take upstream's
  side and re-apply the opt-in. Any other upstream file edit goes through a plan first.
- **`tools/wat_dev/bin` is git-ignored upstream** (`.gitignore`: `bin/`). Tracked files are unaffected; add new files
  there with `git add -f`.
- **Moving to upstream `testing`** is deferred until a car build on `stable` drives well; then merge (preferred) or
  rebase is decided in `_general/wat-7-dev-env` on `wat-dev-notes`.

## Building in the wat_dev container

The 6.x `starpilot-dev` container (launched from `Dom-wat`) also builds 7.0; no separate image.

- **Use `tools/wat_dev/bin/sp-*` from the 7.0 tree, not bare `sp-*`.** The bare commands on `PATH` are the 6.x copies;
  in a 7.0 clone they would offer to refresh the shared 6.x sysroot to 7.0's AGNOS.
- **Per-AGNOS sysroot and cache.** `tools/wat_dev/lib/agnos-env.sh` points `./build` at
  `$DEV_ROOT/sysroot-<hash12>` and `$DEV_ROOT/build_cache-<hash12>` (through the opt-in above), keyed by the `system` hash in
  `openpilot/system/hardware/tici/agnos.json`. The 6.x `$DEV_ROOT/sysroot` and `build_cache` are never touched. An
  AGNOS bump makes new folders; delete old ones by hand when no branch uses them.
- `tools/wat_dev/bin/sp-agnos-check [--print | --yes]`: show the folders, or set up the sysroot (multi-GB download).
- `tools/wat_dev/bin/sp-build [args for ./build]`: runs `./build` with those folders; checks the sysroot first unless
  only `--panda`, `--mapd` or `--check-startup` is given; fails on firmware stamped `unknown`. 7.0's
  `laptop_device_build.sh` mounts a worktree's git dir itself, so no script patch is needed. Run it as the checkout's
  owner (`docker exec -u batman`), not root.
- `tools/wat_dev/bin/sp-panda-build`: panda firmware only (`sp-build --panda`); no sysroot needed.
- **Full builds need a QCOM artifact package** (`tools/laptop_device_build/VERIFIED_QCOM_ARTIFACTS.md`), generated on
  a device. With these scripts it goes in `$DEV_ROOT/build_cache-<hash12>/qcom-artifact-package`, not the clone's
  `.cache/`. `--panda`, `--params` and `--cereal` don't need it.
- Host-side tools and tests run through upstream's `./dev` (native host runtime in `.host_runtime/`, needs `uv`).

## Firmware and generated files

`panda/board/obj/**`, `openpilot/selfdrive/locationd/models/generated/**` and about 86 prebuilt binaries (`*.so`, `*.a`,
`*.o`, `*.os`, `*.bin`, `*.signed`, e.g. `openpilot/common/libparams_c.so`) are tracked upstream, and builds rewrite
them: after `sp-panda-build` or `sp-build`, `git status` shows them modified. Drop them with
`git restore -- <files>` unless you mean to keep them. The pre-commit hook rejects staged files there except while finishing an upstream merge and on car branches (`wat-7-*` other than `wat-7-stable` and `wat-7-common`, which may ship
their own rebuilt binaries: with a `prebuilt` file in the repo the device runs the committed binaries and doesn't build); override deliberately with
`WAT_ALLOW_BUILD_ARTIFACTS=1`. It always rejects a staged `panda/board/obj/version` containing `unknown`. On merge
conflicts in those paths, take upstream's side. Whether a 7.0 car branch needs its own rebuilt firmware is decided in
that car's plan.

## Closing out worktrees and branches

- **Closed worktrees:** remove the worktree directory once it is clean and the work is closed out.
- **Trial (`test/*`) branches:** delete local and remote `test/*` branches when closed out, as long as no work is
  lost (changes are landed on the target branch or preserved on the working branch).
- **Working branches (`feature/*`, `fix/*`, `tune/*`, `experiment/*`, `wat-7-<car>-<class>-*`, etc.):** never
  delete unless explicitly asked for by the user.

## Shared with 6.x

Merge-message, backup-tag, worktree naming (directory = branch with `/` -> `-`) and car-work naming
(`wat-7-<car>-<class>-<name>`) rules are the same as in the 6.x file on `Dom-wat`.

## Setup

Run once per clone: `./tools/wat_dev/bin/wat-setup` (or `git wat-setup`). It sets
`core.hooksPath=tools/wat_dev/git-hooks` (relative, so each worktree runs its own branch's hook) and
`rerere.enabled=true`.
