#!/usr/bin/env spack-python
"""
Regenerate the buildcache view index for each stack.

Each stack view is replaced by `spack buildcache update-index --force`, given the
lockfiles of the stack's recent pipelines as environments. Entries of pipelines newer
than those lockfiles are dropped; CI adds them back when it next appends to the view.

It also empties the view index of every view that should no longer reference
specs in the mirror, so that pruning cannot leave it pointing at deleted
binaries (views that are already empty are left alone).

Before writing anything, it stops if the mirror has another build cache layout (see
check_layouts), or an index format that this spack doesn't know or that something else
still writes (see check_index_formats).

Views it empties: any that isn't a stack in this run or an unexpired snapshot listed in
--snapshot-views, if it lists a spec that the prune will delete (see view_status).

This script is meant to be run using:
    `spack python update_views.py --mirror <mirror> --keeplist <file> --snapshot-views <file> <stack_dir> [...]`
"""

import argparse
import contextlib
import hashlib
import json
import pathlib
import subprocess
import tempfile
import time
from typing import Callable, Dict, Iterator, List, Optional, Set, Tuple

import sentry_sdk

import spack.binary_distribution as bindist
import spack.config
import spack.paths
import spack.spec
import spack.stage
import spack.util.url as url_util
import spack.util.web as web_util
from spack.enums import InstallRecordStatus
from spack.mirrors.utils import require_mirror_name
from spack.url_buildcache import BlobRecord
from spack.util import tty


class LayoutError(Exception):
    """The mirror has a build cache layout other than the one this spack prunes."""


class IndexFormatError(Exception):
    """An index in the mirror is in a format this spack doesn't keep up to date."""


sentry_sdk.init(
    # This cron job only runs every other day,
    # so just record all transactions.
    traces_sample_rate=1.0,
)


def manifest_hash(manifest: str) -> str:
    # The hash is the last "-" field of the manifest's file name
    return manifest.split("/")[-1].split("-")[-1].split(".")[0]


def buildcache_class():
    return bindist.get_url_buildcache_class(
        layout_version=bindist.CURRENT_BUILD_CACHE_LAYOUT_VERSION
    )


def prune_cutoff(url: str) -> float:
    """The time before which prune.py may delete specs that are not in the keep list.

    Mirrors spack.buildcache_prune.prune_buildcache: the top-level index's mtime,
    or now if the mirror has no top-level index.
    """
    stat = web_util.stat_url(buildcache_class().get_index_url(url))
    return stat[1] if stat is not None else time.time()


def lockfile_hashes(envs: List[pathlib.Path]) -> Set[str]:
    """The hashes of every concrete spec in the environments' lockfiles."""
    hashes: Set[str] = set()
    for env in envs:
        hashes.update(json.loads((env / "spack.lock").read_text())["concrete_specs"])
    return hashes


def update_stack_view(mirror: str, view: str, envs: List[pathlib.Path]) -> None:
    """Replace a view's index with the environments' specs that are in the mirror."""
    # A process per view, so that one stack's environments are freed before the next
    subprocess.run(
        [spack.paths.spack_script, "buildcache", "update-index", "--force", "--name", view]
        + [mirror, *map(str, envs)],
        check=True,
    )


def view_metadata(url: str, view: str):
    return bindist.MirrorMetadata(url, bindist.CURRENT_BUILD_CACHE_LAYOUT_VERSION, view)


def read_view_index(db, url: str, view: str) -> bool:
    """Load the current index of a view into db. Returns whether the view has one."""
    metadata = view_metadata(url, view)
    try:
        bindist.BINARY_INDEX._fetch_and_cache_index(metadata, force=True)
    except bindist.BuildcacheIndexNotExists:
        return False
    with bindist.BINARY_INDEX.read_index(metadata) as f:
        db._read_from_stream(f)
    return True


def push_view_index(db, url: str, view: str) -> None:
    """Write db as the view's index."""
    bindist._url_push_index(view_metadata(url, view), db)


def listed_specs(db) -> Iterator[spack.spec.Spec]:
    """The specs a view index says are in the build cache.

    Skips dependencies the index knows about but doesn't provide.
    """
    for spec in db.query_local(installed=InstallRecordStatus.ANY):
        record = db.query_local_by_spec_hash(spec.dag_hash())
        if record and record.in_buildcache:
            yield spec


def list_view_indices(url: str) -> Dict[str, float]:
    """Map each view in the mirror to the mtime of its index manifest ("" is the top level)."""
    index = bindist.BuildcacheComponent.INDEX
    index_dir = "/".join(buildcache_class().get_relative_path_components(index)) + "/"
    manifests, _ = bindist.get_entries_from_cache(url, component_type=index)
    # .../v3/manifests/index/<view>/index.manifest.json
    return {
        m.partition(index_dir)[2].removesuffix("index.manifest.json").rstrip("/"): mtime
        for m, mtime in manifests.items()
    }


def index_records(url: str, view: str) -> List[dict]:
    """The blob records of a view's index manifest, one per index format."""
    manifest = json.loads(web_util.read_text(buildcache_class().get_index_url(url, view)))
    return manifest["data"]


def is_empty_index(url: str, view: str, empty_checksum: str) -> bool:
    """Whether a view's index, in the format this spack writes, is empty.

    Indices in other formats are ignored: writing an index never changes them (see
    check_index_formats), so they can't be emptied by this script anyway.
    """
    written = buildcache_class().component_to_media_types(bindist.BuildcacheComponent.INDEX)[0]
    checksums = [r["checksum"] for r in index_records(url, view) if r["mediaType"] == written]
    return checksums == [empty_checksum]


def check_layouts(url: str) -> None:
    """Stop if the mirror has a build cache layout other than the one this spack uses.

    Layouts can share the blobs/ directory, but spack's orphan pruning only reads the
    manifests of its own layout, so it would delete every blob that only another layout
    references. Updating the pruner's spack doesn't help: it would then delete the blobs
    of the old layout instead.
    """
    current = bindist.CURRENT_BUILD_CACHE_LAYOUT_VERSION
    # Probe by number, since spack can only list a mirror's directories by listing every
    # object. Layouts before v3 have no v<N>/ directory or shared blobs.
    others = [
        f"v{n}"
        for n in range(3, current + 10)
        if n != current and web_util.list_url(url_util.join(url, f"v{n}"), recursive=True)
    ]
    if others:
        raise LayoutError(
            f"Build cache layouts {', '.join(others)} found in {url}, but this spack only "
            f"prunes v{current} and would delete blobs they use; aborting before writing "
            "any index."
        )


def check_index_formats(url: str, views: Dict[str, float], older_since: float) -> None:
    """Stop if any index in the mirror is in a format this spack doesn't keep up to date:
    one it doesn't know, or an older one written after older_since.

    Writing an index only replaces the index in the format this spack writes; an
    index in another format is kept (spack/spack#53094), and newer clients read
    the newest format they know. If CI runs a spack that writes a newer format than
    this one, that newer index would keep listing every spec this run prunes, for
    every client that reads it. So this spack's index format must be at least as new as
    CI's.

    The same goes for an older format that some CI still writes, and so still reads.
    Older indices that nothing writes any more are ignored.
    """
    known = buildcache_class().component_to_media_types(bindist.BuildcacheComponent.INDEX)
    unknown = {}
    in_use = []
    for view in sorted(views):
        records = index_records(url, view)
        types = sorted({record["mediaType"] for record in records} - set(known))
        if types:
            unknown[view or "(top-level)"] = types
        for record in records:
            if record["mediaType"] not in known[1:]:
                continue
            blob_url = buildcache_class().get_blob_url(url, BlobRecord.from_dict(record))
            stat = web_util.stat_url(blob_url)
            if stat is not None and stat[1] > older_since:
                in_use.append(f"{view or '(top-level)'}: {record['mediaType']}")
    if unknown:
        details = "; ".join(f"{view}: {', '.join(types)}" for view, types in unknown.items())
        raise IndexFormatError(
            f"Index formats unknown to this spack (which writes {known[0]}) found in {url}: "
            f"{details}. Update the spack commit in images/ci-prune-buildcache/Dockerfile "
            "to one that writes the newest format; aborting before writing any index."
        )
    if in_use:
        raise IndexFormatError(
            f"Index formats older than this spack writes ({known[0]}) were written recently "
            f"in {url}: {'; '.join(in_use)}. Pruning would leave them listing deleted specs; "
            "aborting before writing any index."
        )


def empty_index_checksum() -> str:
    """The checksum of the index blob _url_push_index writes for an empty database."""
    with temporary_database() as db:
        return hashlib.sha256(pathlib.Path(db._index_path).read_bytes()).hexdigest()


def view_status(
    url: str, view: str, survives_prune: Callable[[spack.spec.Spec], bool]
) -> Tuple[bool, str]:
    """Whether to keep a view that this run doesn't rebuild, and why.

    A view's name and age don't show whether its specs are about to be pruned: the
    pruner's own updates make a retired stack's view look recent, a snapshot can be
    created during the run, and develop-latest can lag behind its ref. So check that
    every spec it lists survives the prune.
    """
    with temporary_database() as db:
        if not read_view_index(db, url, view):
            return True, "it has no index"
        stale: Optional[spack.spec.Spec] = next(
            (spec for spec in listed_specs(db) if not survives_prune(spec)), None
        )
    if stale is not None:
        return False, f"it lists {stale.name}/{stale.dag_hash()[:7]}, which the prune will delete"
    return True, "every spec it lists survives the prune"


@contextlib.contextmanager
def temporary_database():
    with tempfile.TemporaryDirectory(
        dir=spack.stage.stage_root(spack.config.CONFIG)
    ) as tmpdir:
        db = bindist.BuildCacheDatabase(tmpdir)
        db._write()
        yield db


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mirror",
        required=True,
        help="name of a configured mirror",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what each view index would contain without pushing anything",
    )
    parser.add_argument(
        "--keeplist",
        required=True,
        help="keep list passed to prune.py (written by fetch_keeplists.py)",
    )
    parser.add_argument(
        "--snapshot-views",
        required=True,
        help="JSON file listing the unexpired snapshot views (written by fetch_keeplists.py)",
    )
    parser.add_argument(
        "--since-days",
        type=int,
        default=14,
        help="stop if an index in an older format was written in this many days "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "stack_dirs",
        nargs="+",
        type=pathlib.Path,
        help="directories holding a stack's environments (written by fetch_keeplists.py); "
        "each directory name is the view name",
    )
    args = parser.parse_args()

    mirror = require_mirror_name(args.mirror)
    url = mirror.push_url

    check_layouts(url)

    tty.info(f"Listing spec manifests in {url}...")
    manifest_to_mtime, _ = bindist.get_entries_from_cache(
        url, component_type=bindist.BuildcacheComponent.SPEC
    )
    tty.info(f"Found {len(manifest_to_mtime)} spec manifests")

    # What prune.py will keep: specs in the keep list, plus specs whose manifest is
    # newer than its cutoff
    keep = set(pathlib.Path(args.keeplist).read_text().split())
    pruned_before = prune_cutoff(url)
    hash_to_mtime = {manifest_hash(m): mtime for m, mtime in manifest_to_mtime.items()}

    def manifest_exists(spec: spack.spec.Spec) -> bool:
        manifest_url = buildcache_class().get_manifest_url(spec, url)
        return web_util.stat_url(manifest_url) is not None

    def survives_prune(spec: spack.spec.Spec) -> bool:
        spec_hash = spec.dag_hash()
        if spec_hash in keep:
            return True
        if spec_hash in hash_to_mtime:
            # spack prunes objects modified at or before its cutoff
            return hash_to_mtime[spec_hash] > pruned_before
        # Not in the listing: pushed since then, or already gone from the mirror
        return manifest_exists(spec)

    tty.info(f"Listing view indices in {url}...")
    views = list_view_indices(url)
    check_index_formats(url, views, time.time() - args.since_days * 24 * 60 * 60)

    stacks = {stack_dir.name: sorted(stack_dir.iterdir()) for stack_dir in args.stack_dirs}
    for view, envs in stacks.items():
        if args.dry_run:
            hashes = lockfile_hashes(envs)
            count = len(hashes & hash_to_mtime.keys())
            tty.info(f"Would update view index {view} with {count} of {len(hashes)} specs")
            continue
        tty.info(f"Updating view index {view} from {len(envs)} environments...")
        update_stack_view(args.mirror, view, envs)
        tty.info(f"Updating view index {view}... done!")

    # Empty the view indices that should no longer reference specs in the mirror
    active = set(stacks)
    snapshots = json.loads(pathlib.Path(args.snapshot_views).read_text())
    unexpired = set(snapshots["unexpired"])
    empty_checksum = empty_index_checksum()

    for view in sorted(views):
        if not view or view in active or view in unexpired:
            continue

        if is_empty_index(url, view, empty_checksum):
            tty.debug(f"View index {view} is already empty")
            continue

        keep_view, reason = view_status(url, view, survives_prune)
        if keep_view:
            tty.info(f"Leaving view index {view}: {reason}")
            continue

        if args.dry_run:
            tty.info(f"Would empty view index {view} ({reason})")
            continue

        tty.info(f"Emptying view index {view} ({reason})...")
        with temporary_database() as db:
            push_view_index(db, url, view)
        tty.info(f"Emptying view index {view} ({reason})... done!")
