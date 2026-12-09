# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Read-only WebDAV provider exposing sealed drafts at ``/drafts/<id>/...``.

The provider builds a *virtual tree* from each draft's immutable manifest
(the file paths and blob ids captured at seal time).  It never touches the
live editor tree, so later overwrites/deletes cannot affect a draft.

Every file GET opens the immutable blob through
:meth:`ReviewManager.open_blob_reader`, which re-checks the draft is still
active and returns a lease-tracked file object.  Withdrawal flips the draft
status under the manager lock; GC may unlink the blob directory entry while a
stream is in flight, but the open file descriptor keeps the inode (and the
full bytes) alive until the download finishes.
"""

import os

from wsgidav import util
from wsgidav.dav_error import HTTP_FORBIDDEN, HTTP_NOT_FOUND, DAVError
from wsgidav.dav_provider import DAVCollection, DAVNonCollection, DAVProvider

__docformat__ = "reStructuredText"


class _DraftResourceMixin:
    """Shared metadata helpers for draft resources."""

    def _draft_created(self):
        draft = getattr(self, "draft", None)
        if draft is None:
            return None
        return float(draft.get("created_at") or 0.0) or None

    def get_creation_date(self):
        return self._draft_created()

    def get_last_modified(self):
        entry = getattr(self, "entry", None)
        if entry and entry.get("mtime_ns"):
            return float(entry["mtime_ns"]) / 1_000_000_000.0
        return self._draft_created()

    def get_display_name(self):
        return self.name


class DraftIndexResource(_DraftResourceMixin, DAVCollection):
    """Virtual collection listing all currently active draft numbers."""

    def __init__(self, path, environ, manager):
        super().__init__(path, environ)
        self.manager = manager
        self.name = "drafts"

    def get_member_names(self):
        return list(self.manager.list_draft_refs())

    def get_member(self, name):
        node = self.manager.resolve_dav_node("/" + name)
        if node is None or node["kind"] != "draft_root":
            return None
        return DraftCollectionResource(
            "/" + name, self.environ, self.manager, node["draft"], dir_rel=""
        )


class DraftCollectionResource(_DraftResourceMixin, DAVCollection):
    """A directory inside a sealed draft (synthesized from manifest paths)."""

    def __init__(self, path, environ, manager, draft, *, dir_rel):
        super().__init__(path, environ)
        self.manager = manager
        self.draft = draft
        self.dir_rel = dir_rel
        self.name = util.to_str(os.path.basename(path.rstrip("/")) or draft["id"])

    def get_member_names(self):
        return [name for name, _is_dir in self.manager.list_children(
            self.draft, self.dir_rel
        )]

    def get_member(self, name):
        child_rel = (self.dir_rel + "/" + name) if self.dir_rel else name
        url_path = "/" + self.draft["id"] + "/" + child_rel
        node = self.manager.resolve_dav_node(url_path)
        if node is None:
            return None
        if node["kind"] == "dir":
            return DraftCollectionResource(
                url_path, self.environ, self.manager,
                node["draft"], dir_rel=node["dir"],
            )
        if node["kind"] == "file":
            return DraftFileResource(
                url_path, self.environ, self.manager,
                node["draft"], node["entry"],
            )
        return None

    # Read-only: explicit refusal (the provider is readonly as well).
    def create_collection(self, name):
        raise DAVError(HTTP_FORBIDDEN, "Review drafts are read-only")

    def create_empty_resource(self, name):
        raise DAVError(HTTP_FORBIDDEN, "Review drafts are read-only")

    def delete(self):
        raise DAVError(HTTP_FORBIDDEN, "Review drafts are read-only")


class DraftFileResource(_DraftResourceMixin, DAVNonCollection):
    """A single immutable file inside a sealed draft."""

    def __init__(self, path, environ, manager, draft, entry):
        super().__init__(path, environ)
        self.manager = manager
        self.draft = draft
        self.entry = entry
        self.name = util.to_str(os.path.basename(entry["path"]))

    def get_content_length(self):
        return int(self.entry["size"])

    def get_content_type(self):
        return util.guess_mime_type(self.path, self.environ.get("wsgidav.config") or {})

    def get_etag(self):
        # Stable for this sealed entry; the blob id is immutable.
        return f'{self.entry["blob_id"]}-{self.entry["size"]}'

    def support_etag(self):
        return True

    def support_ranges(self):
        return True

    def get_content(self):
        return self.manager.open_blob_reader(self.draft, self.entry)

    def begin_write(self, *, content_type=None):
        raise DAVError(HTTP_FORBIDDEN, "Review drafts are read-only")

    def delete(self):
        raise DAVError(HTTP_FORBIDDEN, "Review drafts are read-only")

    def copy_move_single(self, dest_path, *, is_move):
        raise DAVError(HTTP_FORBIDDEN, "Review drafts are read-only")


class DraftShareProvider(DAVProvider):
    """DAV provider mounted at the ``/drafts`` URL share."""

    def __init__(self, manager):
        super().__init__()
        self.manager = manager
        # WsgiDAV's write-permission checks consult is_readonly().
        self.readonly = True

    def __repr__(self):
        return f"DraftShareProvider(manager={self.manager.state_root!r})"

    def get_resource_inst(self, path, environ):
        self._count_get_resource_inst += 1
        node = self.manager.resolve_dav_node(path)
        if node is None:
            return None
        kind = node["kind"]
        if kind == "index":
            return DraftIndexResource(path if path else "/", environ, self.manager)
        if kind == "draft_root":
            return DraftCollectionResource(
                path or "/" + node["draft"]["id"],
                environ, self.manager, node["draft"], dir_rel="",
            )
        if kind == "dir":
            return DraftCollectionResource(
                path, environ, self.manager, node["draft"], dir_rel=node["dir"]
            )
        if kind == "file":
            return DraftFileResource(
                path, environ, self.manager, node["draft"], node["entry"]
            )
        raise DAVError(HTTP_NOT_FOUND, f"Unknown draft path: {path!r}")
