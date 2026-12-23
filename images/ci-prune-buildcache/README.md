# Binary Cache Mirror Pruner

Spack's public build caches grow every day as CI builds new specs for a growing number of stacks. Left alone, they become slow to search for CI pipelines and for users of the public mirrors. This image prunes the `develop` build cache (`s3://spack-binaries/develop`) down to the binaries that recent CI and unexpired snapshots still need, keeps the per-stack and per-snapshot **view indices** consistent with what is left, and cleans up PR build caches.

It runs as the `prune-buildcache-v3` CronJob in the `custom` namespace (`k8s/production/custom/prune-buildcache/cron-jobs.yaml`), at midnight UTC on even-numbered days.

## How a run works

`entrypoint.sh` runs these steps in order. Any failure stops the run before anything later happens (`set -euo pipefail`), except that step 4 still runs if step 3 fails.

1. **Build the keep list** (`fetch_keeplists.py`). See [Keep list](#keep-list).
2. **Update view indices** (`update_views.py`). Rebuild each active stack's view, and empty views for retired stacks and expired snapshots. See [View indices](#view-indices).
3. **Prune the mirror** (`prune.py`). Delete everything the keep list doesn't protect. See [Pruning](#pruning).
4. **Rebuild the top-level index** with `spack buildcache update-index develop`.
5. **Prune PR mirrors** (`prune_pr_mirrors.py`). Delete PR build caches in `spack-binaries-prs` for pull requests to `spack/spack` and `spack/spack-packages` that are closed, are drafts, or haven't been updated on GitHub (including comments) in the last `PRUNE_SINCE_DAYS` days.

View indices are updated **before** the prune on purpose. Spack's pruning only deletes objects; it never touches an index. A view index that still listed a pruned spec would send clients to a binary that no longer exists. Rewriting the views first means no view lists a spec while it is being deleted.

## Keep list

The keep list (`keeplist.txt`, one spec hash per line) is every hash that must survive the prune. `fetch_keeplists.py` builds it from the `spack.lock` artifacts of successful `generate` jobs in GitLab pipelines on `develop`:

* **Rolling window**: every `spack/spack-packages` pipeline updated in the last `PRUNE_SINCE_DAYS` days (14 by default).
* **Core pipelines**: every `spack/spack` pipeline in the same window. They build a few stacks (`build_systems` and `tutorial` as of December 2026) and push to the same mirror. A change in spack can alter their hashes, so `spack-packages` lockfiles don't always cover them. Their `generate` jobs run in child pipelines. If any successful core pipeline has no specs, the run stops.
* **Snapshots**: every `refs/snapshots/develop-YYYY-MM-DD` ref on GitHub dated within the last 2 months. Each snapshot points at the commit of a successful develop pipeline (see `images/snapshot-release-tags`), which may have finished days before the snapshot was taken. So pipelines are looked up by commit SHA, not by date. Snapshots older than 2 months have expired, and their specs are pruned unless something else keeps them.

The snapshot window must stay safely below GitLab's 90-day artifact expiry (`default_artifacts_expire_in` in `terraform/modules/spack_gitlab/application_settings.tf`), or the lockfiles it depends on will no longer exist.

`fetch_keeplists.py` also writes:

* `stacks/<stack>/<job id>/`: a spack environment for each rolling-window lockfile of the stack, including core ones. These are the inputs for the stack view indices. A lockfile whose specs are all in the stack's other lockfiles is skipped.
* `snapshot_views.json`: the names of the unexpired snapshot views, used by `update_views.py`.
* `keeplist.txt` is also copied to `s3://spack-logs/pruning/<date>/keeplist.txt` for later debugging.

A keep list was chosen over a purely date-based approach (prune everything older than N days) because the latter almost always removes dependencies of binaries that are still in use. Fixing that means walking up the dependency graph from every pruned spec, which becomes very aggressive and breaks running pipelines and user installs as binaries disappear underneath them.

## View indices

A view index lists only a subset of the mirror's specs and lives at `v3/manifests/index/<view>/index.manifest.json`, next to the top-level index. Clients configured with a view only see that subset. The develop mirror has three kinds:

* **Stack views** (e.g. `e4s/`), which CI also appends to as it pushes binaries.
* **Dated snapshot views** (`snapshots/develop-YYYY-MM-DD/`), each written once by the snapshot job.
* **`snapshots/develop-latest/`**, meant to match the newest snapshot.

`update_views.py` rebuilds each stack view with `spack buildcache update-index --force --name <stack>`, passing all of the stack's environments. Spack takes the specs from the lockfiles, so it only has to list the mirror, not download each spec. `update_views.py` then handles each other view:

| View | Action |
| --- | --- |
| Stack in `stacks/` | Replaced with the specs in the stack's lockfiles that exist in the mirror. See below. |
| Unexpired dated snapshot | Left alone. Its specs are in the keep list. |
| Any other view (an expired snapshot, `snapshots/develop-latest`, or a stack removed from CI) | Kept while every spec it lists survives the prune; otherwise emptied. |

All specs in those lockfiles are in the keep list, so a stack view never lists a spec that is about to be pruned. CI keeps appending to stack views while the pruner runs. If a pipeline starts after the lockfiles are fetched and finishes before its stack's view is rewritten, its new entries are dropped from the view. The binaries stay in the mirror, and the stack's next pipeline that uses them lists them again, since CI appends every spec in its environment.

Stale views are **emptied, not deleted**. A client then sees "no binaries" and builds from source, instead of finding a binary that is missing. An emptied view is also easy to recreate. A view that is already empty is left alone, so expired views aren't rewritten on every run and keep the modification time of when they were emptied.

Other views are judged by the specs they list because names and dates can mislead. A retired stack's view looks recently updated, since the pruner itself rewrote it until the stack left the window. A snapshot created during the run isn't in `snapshot_views.json`. And `develop-latest` can lag behind its ref: it was still identical to `develop-2026-10-19` well after newer snapshots were taken.

## Pruning

`prune.py` calls spack's `prune_buildcache` with the keep list, which does two passes:

1. **Direct pruning**: delete every spec manifest whose hash is not in the keep list.
2. **Orphan pruning**: delete blobs (binaries and other files) that no remaining manifest references.

spack stops the orphan pass, before it deletes anything, if a manifest can't be read or no blobs can be listed ([spack/spack#53351](https://github.com/spack/spack/pull/53351)). Otherwise the blobs of an unreadable manifest would look like orphans, and an S3 error or expired credentials would delete binaries of specs that still exist. The spack commit pinned in the `Dockerfile` must include that change.

Both passes only consider objects older than the top-level `index.manifest.json`'s modification time. Anything pushed after the index was last rebuilt is never pruned in that run. This protects specs pushed while the run is in progress, but it also means a stale top-level index holds the cutoff back.

## Fail-safes

The main risk is over-pruning: deleting binaries that a pipeline, a snapshot, or a user still needs. So the run stops, without deleting anything, when it can't be sure what to keep:

* A `spack.lock` artifact can't be downloaded from GitLab (for example it was deleted or has expired).
* An unexpired snapshot has no matching develop pipeline, or none of its pipelines produced any specs (`SnapshotError`).
* No `spack/spack-packages` pipeline in the rolling window produced any specs (`PackagesProjectError`), even if core pipelines did. Pruning with that keep list would delete nearly every non-snapshot binary.
* Any successful `spack/spack-packages` (`PackagesProjectError`) or `spack/spack` (`CoreProjectError`) pipeline in the window produced no specs. The likely cause is a change in how CI is set up, such as renaming the `generate` stage, which older pipelines in the window would otherwise hide.
* The mirror has a `v<N>/` directory for another build cache layout (`LayoutError`). See [Build cache layouts](#build-cache-layouts).
* An index in the mirror is in a format newer than the pinned spack writes, or in an older format that was written within the rolling window (`IndexFormatError`). See [Index formats](#index-formats).

All of these checks happen before any view index is written. A run they stop leaves the mirror and its view indices unchanged; the only cost is that the cache keeps growing until the cause is fixed. The Python errors are reported to Sentry (`python-scripts-sentry-config`). `entrypoint.sh` also stops if there are no stacks at all; that is a shell check, so it shows up only as a failed Job.

The orphan pass has its own check in spack, described under [Pruning](#pruning): it runs after the views are written and after direct pruning, but stops before any orphan is deleted. The top-level index is still rebuilt in that case, so it doesn't list the specs that direct pruning deleted, and then the run fails.

The safety of snapshot pruning also depends on GitLab not deleting old pipelines automatically. Automatic pipeline cleanup is disabled for `spack/spack-packages`. If it were enabled, deleted snapshot pipelines would make the run stop (see above) rather than prune silently, but only for snapshots still inside the window.

## Index formats

An index manifest can list one index per spack database format, for example `application/vnd.spack.db.v9+json` and `...v8+json`. A client reads the newest format it knows, falling back to older ones. When spack writes an index, it replaces only the format it writes and keeps the others ([spack/spack#53094](https://github.com/spack/spack/pull/53094)).

The spack pinned in the `Dockerfile` is usually older than CI's. That's fine while both write the same index format, but the order of updates matters when the format changes:

* **The pruner's index format must be at least as new as CI's.** If CI starts writing a newer format, CI keeps that index current and newer clients read it. The pruner would only replace the older format, so after the prune, the newer index would still list every pruned spec. `update_views.py` therefore stops before writing anything if any index in the mirror has a format the pinned spack doesn't know. The fix is to update the spack commit in this image's `Dockerfile` to one that writes that format.
* **Move the pruner to a new format only after all of CI has moved.** Both `spack/spack` and `spack/spack-packages` pipelines write view indices, and they can use different spack versions for weeks. If the pruner moves first, it stops updating the older index that some CI still reads and writes. So `update_views.py` also stops if an older index was written in the last `PRUNE_SINCE_DAYS` days. The pruner writes indices too, so after a format change it stays stopped until that long after its own last run with the old spack.
* **Older formats that nothing writes any more are left as they are.** In November 2026, 19 of the 51 index manifests on the develop mirror also carried a v8 index, which current spack never updates. Clients that can only read v8 see that frozen index, so after pruning they can try to download binaries that are gone, fail, and build from source. Removing the v8 index instead would leave those clients unable to read the view at all (spack raises an error when no format matches), which is worse.

## Build cache layouts

Each layout keeps its manifests in its own directory (`v3/manifests/`), but blobs live in `blobs/`, which a later layout could share. spack's orphan pass only reads the manifests of the layout it writes, so it would delete every blob that only another layout references. `update_views.py` therefore stops if the mirror has any other `v<N>/` directory (it checks a few numbers past the current one).

Unlike a new index format, **updating the pinned spack does not fix this**: a pruner on the new layout would delete the blobs of the old one. First teach spack's orphan pass to read every layout, or remove the old layout from the mirror.

## Configuration

Set on the CronJob:

| Variable | Default | Meaning |
| --- | --- | --- |
| `GITLAB_URL` | `https://gitlab.spack.io` | GitLab instance to read pipelines from. |
| `GITLAB_PROJECT` | `spack/spack-packages` | GitLab project, and also the GitHub repository whose snapshot refs are read. |
| `BUILDCACHE_URL` | `s3://spack-binaries/develop/` | Mirror to prune. |
| `PRUNE_REF` | `develop` | Branch whose pipelines feed the keep list. |
| `PRUNE_SINCE_DAYS` | `14` | Rolling pipeline window. Also how recent an older index format must be to stop the run, and how long an open PR can go without an update before its build cache is deleted. |
| `PRUNE_DRY_RUN` | `false` | See [Dry runs](#dry-runs). |
| `PR_BUILDCACHE_BUCKET` | (required) | Bucket holding PR build caches. |
| `GITHUB_TOKEN` | (unset) | Token for reading snapshot refs and PR state. Without it GitHub is read anonymously, which has a much lower rate limit. |
| `SPACK_ROOT` | `/app/spack` | Spack checkout to use; the image pins a specific spack commit in its `Dockerfile`. |

The core project (`spack/spack`) and the repositories whose PR caches are pruned (`spack/spack` and `spack/spack-packages`) can't be set here. The first is the default of `--core-project` in `fetch_keeplists.py`, and the others are in `entrypoint.sh`.

## Dry runs

With `PRUNE_DRY_RUN=true`, every step still runs and reads from GitLab, GitHub and S3, but nothing in the mirrors is changed:

* `update_views.py` reports how many specs each stack view would hold and which views it would empty.
* `prune.py` and `prune_pr_mirrors.py` report what they would delete.
* The top-level index update is printed, not run.

The keep list is still uploaded to `s3://spack-logs/pruning/`.

## Known limitations

* **CI can still undo the pruner's view update.** If CI reads a stack view just before the pruner rewrites it and writes just after, it puts back entries the pruner removed, which then point at pruned binaries until the next run. CI's write fails and is retried instead if CI's spack also writes view indices conditionally, as `spack buildcache update-index` does since [spack/spack#52698](https://github.com/spack/spack/pull/52698).
