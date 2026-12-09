#!/usr/bin/env python3
"""Convenience entry point for the review-draft enabled WsgiDAV service.

With no arguments it serves the shipped sample configuration
(``/workspace/review_wsgidav.yaml``).  Any arguments are forwarded to the
``wsgidav-review serve`` CLI, e.g.::

    python3 review_server.py /path/to/config.yaml --port 8080
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from wsgidav.review.cli import main  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) == 1:
        default_config = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "review_wsgidav.yaml"
        )
        sys.argv = ["wsgidav-review", "serve", default_config]
    main(sys.argv[1:])
