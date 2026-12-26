"""Interception: how actions get into the journal.

- files: a workspace watcher that diffs the sandbox file tree, used both by
  the wrapped file tools and after every command the sandbox runs.
- network: a recording HTTP proxy, plus direct recording for broker calls.
- database: a sqlite3 wrapper that records every statement with the
  compensating statements needed to undo it.
"""

from .database import JournaledConnection
from .files import FileTools, WorkspaceWatcher
from .network import RecordingProxy

__all__ = ["FileTools", "JournaledConnection", "RecordingProxy", "WorkspaceWatcher"]
