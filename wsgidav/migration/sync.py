# (c) 2024 Martin Wendt and contributors; see WsgiDAV https://github.com/mar10/wsgidav
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""
File-tree replication used by the online migration.

The replication operates on plain files inside an existing directory tree
(the scope of the migration feature): regular files are copied byte for byte,
sub-directories are created as needed, and files that disappeared on the
source are removed on the destination.

The algorithm is safe to run repeatedly: every pass converges the
destination towards the source. A final pass is performed during the
cutover, while the source workspace is draining mutating requests, which
guarantees that the last confirmed write or delete is reflected exactly.
"""

import os
import shutil

from wsgidav import util

__docformat__ = "reStructuredText"

_logger = util.get_module_logger("wsgidav.migration")

#: Maximum number of incremental convergence passes before we give up.
MAX_SYNC_PASSES = 5


class MigrationSyncError(OSError):
    """Raised when a replication pass hits a non-transient I/O error."""


def _iter_entries(root):
    """Yield ``(relative_dir, dir_names, file_names)`` for every directory.

    Symlinked directories are not followed: the migration scope is the plain
    file tree below ``root``. Directories that disappear while the tree is
    being walked (a concurrent DELETE) are simply skipped.
    """

    def _on_walk_error(error):
        _logger.debug("Skipping vanished directory during sync: %s", error)

    for dirpath, dirnames, filenames in os.walk(
        root, followlinks=False, onerror=_on_walk_error
    ):
        rel = os.path.relpath(dirpath, root)
        if rel == ".":
            rel = ""
        # Stable order makes repeated runs and test assertions deterministic.
        dirnames.sort()
        filenames.sort()
        yield rel, dirnames, filenames


def _ensure_dir(path):
    os.makedirs(path, exist_ok=True)


def sync_trees(source_root, target_root, *, delete_extraneous=True):
    """Replicate the regular-file tree of ``source_root`` into ``target_root``.

    Args:
        source_root (str): workspace root to copy from.
        target_root (str): workspace root to copy into (must exist).
        delete_extraneous (bool): if True, files below ``target_root`` that
            do not exist on the source are deleted, so a source-side DELETE
            stays a delete after the cutover.

    Returns:
        dict: counters ``{"copied": n, "deleted": n, "dirs": n}``.
    """
    source_root = os.path.abspath(source_root)
    target_root = os.path.abspath(target_root)
    if not os.path.isdir(source_root):
        raise ValueError(f"Source root does not exist: {source_root}")
    _ensure_dir(target_root)

    counters = {"copied": 0, "deleted": 0, "dirs": 0}
    seen_target_files = set()

    for rel_dir, _dirnames, filenames in _iter_entries(source_root):
        src_dir = os.path.join(source_root, rel_dir) if rel_dir else source_root
        dst_dir = os.path.join(target_root, rel_dir) if rel_dir else target_root
        _ensure_dir(dst_dir)
        counters["dirs"] += 1

        for name in filenames:
            src_file = os.path.join(src_dir, name)
            dst_file = os.path.join(dst_dir, name)
            try:
                if _needs_copy(src_file, dst_file):
                    _copy_file(src_file, dst_file)
                    counters["copied"] += 1
                seen_target_files.add(os.path.normpath(dst_file))
            except FileNotFoundError:
                # The file (or a parent directory) was removed on the source
                # while this pass was running. The next pass -- or the final,
                # drained cutover pass -- converges the deletion. Nothing is
                # added to seen_target_files, so a stale target copy gets
                # deleted below/on the next pass.
                _logger.debug("Source file vanished during sync: %s", src_file)
            except OSError as error:
                raise MigrationSyncError(
                    f"Failed to copy {src_file!r} during sync: {error}"
                ) from error

    if delete_extraneous:
        for rel_dir, _dirnames, filenames in _iter_entries(target_root):
            dst_dir = (
                os.path.join(target_root, rel_dir) if rel_dir else target_root
            )
            for name in filenames:
                dst_file = os.path.join(dst_dir, name)
                if os.path.normpath(dst_file) not in seen_target_files:
                    try:
                        os.unlink(dst_file)
                        counters["deleted"] += 1
                    except FileNotFoundError:
                        # Already removed by a concurrent cleanup.
                        pass

    return counters


def _needs_copy(src_file, dst_file):
    """Return True if ``dst_file`` is missing or differs from ``src_file``.

    Size and modification time give a cheap exact-enough change test for the
    migration use case; when in doubt we copy. A source file that vanishes
    between the directory walk and this check propagates the FileNotFoundError
    so the caller can skip it and converge on the next pass.
    """
    if not os.path.isfile(dst_file):
        return True
    src_stat = os.stat(src_file)
    dst_stat = os.stat(dst_file)
    if src_stat.st_size != dst_stat.st_size:
        return True
    if int(src_stat.st_mtime) != int(dst_stat.st_mtime):
        return True
    # Same size and mtime: compare content to be certain.
    return not _files_equal(src_file, dst_file)


def _files_equal(path_a, path_b):
    with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
        while True:
            chunk_a = fa.read(1024 * 1024)
            chunk_b = fb.read(1024 * 1024)
            if chunk_a != chunk_b:
                return False
            if not chunk_a:
                return True


def _copy_file(src_file, dst_file):
    _ensure_dir(os.path.dirname(dst_file))
    # tmp + rename makes the appearance of the target file atomic for
    # readers on the destination side.
    tmp_file = f"{dst_file}.migrate-{os.getpid()}.tmp"
    try:
        with open(src_file, "rb") as fsrc, open(tmp_file, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst, length=1024 * 1024)
        shutil.copystat(src_file, tmp_file)
        os.replace(tmp_file, dst_file)
    finally:
        if os.path.exists(tmp_file):
            try:
                os.unlink(tmp_file)
            except OSError:
                pass


def converge(source_root, target_root):
    """Run sync passes until the trees match (or :data:`MAX_SYNC_PASSES`).

    Returns the accumulated counters and the number of passes performed.
    """
    total = {"copied": 0, "deleted": 0, "dirs": 0}
    passes = 0
    for passes in range(1, MAX_SYNC_PASSES + 1):
        counters = sync_trees(source_root, target_root)
        for key in total:
            total[key] += counters[key]
        if counters["copied"] == 0 and counters["deleted"] == 0:
            return total, passes
    _logger.warning(
        "Migration convergence did not settle after %d passes", MAX_SYNC_PASSES
    )
    return total, passes
