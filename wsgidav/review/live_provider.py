# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Editor-facing WsgiDAV provider with atomic, seal-coordinated commits.

Editors keep using the original WebDAV root URL.  The only behavioural change
needed for review-draft correctness is that a PUT no longer truncates the
target path while the request body is still streaming:

* the body is written to a hidden temp file in the *same directory*;
* the temp file is flushed and fsync'ed;
* the commit (``os.replace`` onto the target) runs under the review manager's
  single transaction lock -- the same lock a seal holds while walking the
  tree;
* the parent directory is fsync'ed.

Therefore a seal overlapping an upload can only observe the previous complete
file or the new complete file, never partial bytes.  Deletes, mkdir and
rename are serialized by the same lock.
"""

import os
import tempfile

from wsgidav import util
from wsgidav.dav_error import HTTP_FORBIDDEN, DAVError
from wsgidav.fs_dav_provider import FileResource, FilesystemProvider, FolderResource

__docformat__ = "reStructuredText"


class AtomicUploadFile:
    """File-like sink for a PUT body that commits atomically on ``close()``."""

    def __init__(self, manager, target_path, content_type=None):
        self.manager = manager
        self.target_path = target_path
        self.content_type = content_type
        parent = os.path.dirname(target_path) or "."
        fd, tmp_path = tempfile.mkstemp(
            prefix=".review-tmp-", suffix=".part", dir=parent
        )
        self.tmp_path = tmp_path
        self._fh = os.fdopen(fd, "wb", 64 * 1024)
        self._closed = False
        self._committed = False
        self._aborted = False

    def write(self, data):
        return self._fh.write(data)

    def writelines(self, lines):
        return self._fh.writelines(lines)

    def flush(self):
        self._fh.flush()

    def fileno(self):
        return self._fh.fileno()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
        except Exception:
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._abort()
            raise
        try:
            self.manager.commit_upload(self.tmp_path, self.target_path)
            self._committed = True
        except Exception:
            self._abort()
            raise

    def abort(self):
        """Discard the temp upload without publishing it."""
        if self._aborted or self._committed:
            return
        self._aborted = True
        if not self._closed:
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass
        self.manager.discard_upload(self.tmp_path)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close()
        else:
            self.abort()


class AtomicFileResource(FileResource):
    """A live file whose writes are published via atomic temp+rename."""

    def __init__(self, path, environ, file_path, manager):
        # Bypass FileResource.__init__'s unconditional os.stat(): a brand-new
        # PUT target does not exist until the atomic commit.
        from wsgidav.dav_provider import DAVNonCollection

        DAVNonCollection.__init__(self, path, environ)
        self._file_path = file_path
        self._manager = manager
        self.name = util.to_str(os.path.basename(file_path))
        try:
            self.file_stat = os.stat(file_path)
        except OSError:
            self.file_stat = None
        self._writer = None

    # -- stats that may be requested after a new-file commit ---------------

    def _stat(self):
        if self.file_stat is None:
            self.file_stat = os.stat(self._file_path)
        return self.file_stat

    def get_content_length(self):
        return self._stat().st_size

    def get_last_modified(self):
        return self._stat().st_mtime

    def get_creation_date(self):
        return self._stat().st_ctime

    def get_etag(self):
        return util.get_file_etag(self._file_path)

    def begin_write(self, *, content_type=None):
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        self._writer = AtomicUploadFile(
            self._manager, self._file_path, content_type=content_type
        )
        return self._writer

    def end_write(self, *, with_errors):
        # Success path already closed/committed the writer in do_PUT.  On an
        # error path the writer may still be open: make sure the partial temp
        # bytes are never published.
        writer = self._writer
        if writer is not None and with_errors:
            writer.abort()
        self._writer = None

    def delete(self):
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        self._manager.delete_path(self._file_path)
        try:
            self.remove_all_properties(recursive=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.remove_all_locks(recursive=True)
        except Exception:  # noqa: BLE001
            pass

    def copy_move_single(self, dest_path, *, is_move):
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        fp_dest = self.provider._loc_to_file_path(dest_path, self.environ)
        import shutil

        with self._manager._txn:
            shutil.copy2(self._file_path, fp_dest)
        prop_man = self.provider.prop_manager
        if prop_man:
            dest_res = self.provider.get_resource_inst(dest_path, self.environ)
            if is_move:
                prop_man.move_properties(
                    self.get_ref_url(), dest_res.get_ref_url(),
                    with_children=False, environ=self.environ,
                )
            else:
                prop_man.copy_properties(
                    self.get_ref_url(), dest_res.get_ref_url(),
                    with_children=False, environ=self.environ,
                )
        if is_move:
            self._manager.delete_path(self._file_path)


class AtomicFolderResource(FolderResource):
    """A live directory with atomic create/delete/move coordination."""

    def __init__(self, path, environ, file_path, manager):
        super().__init__(path, environ, file_path)
        self._manager = manager

    def create_empty_resource(self, name):
        assert "/" not in name
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        path = util.join_uri(self.path, name)
        fp = self.provider._loc_to_file_path(path, self.environ)
        # Do NOT create the target yet: the resource is returned to do_PUT,
        # which streams into a temp file and atomically renames on close.
        return AtomicFileResource(path, self.environ, fp, self._manager)

    def create_collection(self, name):
        assert "/" not in name
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        path = util.join_uri(self.path, name)
        fp = self.provider._loc_to_file_path(path, self.environ)
        self._manager.mkdir_path(fp)

    def delete(self):
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        self._manager.remove_tree(self._file_path)
        try:
            self.remove_all_properties(recursive=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.remove_all_locks(recursive=True)
        except Exception:  # noqa: BLE001
            pass

    def copy_move_single(self, dest_path, *, is_move):
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)
        import shutil

        fp_dest = self.provider._loc_to_file_path(dest_path, self.environ)
        if not os.path.exists(fp_dest):
            self._manager.mkdir_path(fp_dest)
        with self._manager._txn:
            shutil.copystat(self._file_path, fp_dest)
        prop_man = self.provider.prop_manager
        if prop_man:
            dest_res = self.provider.get_resource_inst(dest_path, self.environ)
            if is_move:
                prop_man.move_properties(
                    self.get_ref_url(), dest_res.get_ref_url(),
                    with_children=True, environ=self.environ,
                )
            else:
                prop_man.copy_properties(
                    self.get_ref_url(), dest_res.get_ref_url(),
                    with_children=True, environ=self.environ,
                )

    def move_recursive(self, dest_path):
        if self.provider.readonly:
            raise DAVError(HTTP_FORBIDDEN)

        fp_dest = self.provider._loc_to_file_path(dest_path, self.environ)
        assert not os.path.exists(fp_dest)
        self._manager.rename_path(self._file_path, fp_dest)
        prop_man = self.provider.prop_manager
        if prop_man:
            dest_res = self.provider.get_resource_inst(dest_path, self.environ)
            prop_man.move_properties(
                self.get_ref_url(), dest_res.get_ref_url(),
                with_children=True, environ=self.environ,
            )


class ReviewLiveProvider(FilesystemProvider):
    """Root WebDAV provider for the editable live share."""

    def __init__(self, root_folder, manager, *, readonly=False, fs_opts=None):
        super().__init__(root_folder, readonly=readonly, fs_opts=fs_opts or {})
        self.manager = manager

    def get_resource_inst(self, path, environ):
        self._count_get_resource_inst += 1
        fp = self._loc_to_file_path(path, environ)

        if not os.path.exists(fp):
            return None
        if not self.fs_opts.get("follow_symlinks") and os.path.islink(fp):
            raise DAVError(HTTP_FORBIDDEN, f"Symlink support is disabled: {fp!r}")
        if os.path.isdir(fp):
            return AtomicFolderResource(path, environ, fp, self.manager)
        return AtomicFileResource(path, environ, fp, self.manager)
