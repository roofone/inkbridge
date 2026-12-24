"""One pass at a time: the poll loop and the status page's "do it now" requests share Notion
pages, Drive files and state, and two at once could write the same thing twice."""

from __future__ import annotations

import threading

PASS = threading.RLock()
