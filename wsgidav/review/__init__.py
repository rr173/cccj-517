# (c) 2026 Pointwise task
# Licensed under the MIT license:
# http://www.opensource.org/licenses/mit-license.php
"""Optional immutable review-draft (sealed snapshot) feature for WsgiDAV.

The package adds a *review draft* plane to a single-instance WsgiDAV share:

* Editors keep using the original WebDAV URL (``/``) for GET/PUT/DELETE of
  ordinary files under pre-existing directories.
* An administrator seals the current committed file group and receives a
  monotonic draft number (``D000001``, ...).
* Reviewers read a draft through the read-only WebDAV address
  ``/drafts/<draft-id>/<path>`` (plus a few alias prefixes); the request still
  passes through the share's normal authentication.
* Drafts are immutable content-addressed/hard-linked snapshots: later
  overwrites or deletes of the live tree never change them.
* Drafts can be withdrawn (new requests get 404; already streaming downloads
  keep their open file descriptor) and historical space can be reclaimed by a
  resumable background garbage collector.

The on-disk metadata is a SQLite database with atomic transactions and all
data files are published via temp-file + fsync + atomic rename / hard-link, so
a sudden process exit can never leave a half-applied seal/withdraw/GC as an
effective operation.
"""

from wsgidav.review.app import ReviewServerApp, build_review_app
from wsgidav.review.manager import ReviewManager
from wsgidav.review.store import ReviewStore

__all__ = [
    "ReviewManager",
    "ReviewStore",
    "ReviewServerApp",
    "build_review_app",
]

__version__ = "1.0.0"
