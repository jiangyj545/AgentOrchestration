"""Storage — Blob store with orphaned artifact cleanup."""

import hashlib
import json
import os
import time
import threading
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import uuid4


class BlobStore:
    """Simple file-based blob storage with metadata tracking."""

    def __init__(self, base_path: Optional[str] = None):
        self._base_path = base_path or os.path.join(os.getcwd(), ".blobs")
        self._meta_path = os.path.join(self._base_path, "metadata")
        self._lock = threading.Lock()
        os.makedirs(self._base_path, exist_ok=True)
        os.makedirs(self._meta_path, exist_ok=True)
        # In-memory index: blob_id -> metadata dict
        self._index: Dict[str, Dict] = {}
        self._load_index()

    def _load_index(self) -> None:
        """Load existing metadata index from disk."""
        idx_file = os.path.join(self._meta_path, "index.json")
        if os.path.exists(idx_file):
            try:
                with open(idx_file, "r") as f:
                    self._index = json.load(f)
            except (json.JSONDecodeError, IOError):
                self._index = {}

    def _save_index(self) -> None:
        """Persist metadata index to disk."""
        idx_file = os.path.join(self._meta_path, "index.json")
        tmp_file = idx_file + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(self._index, f, indent=2)
        os.replace(tmp_file, idx_file)

    def put(self, data: bytes, task_id: str = "", run_id: str = "",
            content_type: str = "application/octetet-stream") -> str:
        """Store a blob and tag it with task/run metadata."""
        blob_id = hashlib.sha256(data).hexdigest()[:20]
        blob_path = os.path.join(self._base_path, blob_id)
        if not os.path.exists(blob_path):
            with open(blob_path, "wb") as f:
                f.write(data)

        meta = {
            "blob_id": blob_id,
            "task_id": task_id,
            "run_id": run_id,
            "content_type": content_type,
            "size": len(data),
            "created_at": time.time(),
            "finalized": False,
        }
        with self._lock:
            self._index[blob_id] = meta
            self._save_index()
        return blob_id

    def get(self, blob_id: str) -> Optional[bytes]:
        """Retrieve a blob by ID."""
        blob_path = os.path.join(self._base_path, blob_id)
        if os.path.exists(blob_path):
            with open(blob_path, "rb") as f:
                return f.read()
        return None

    def finalize(self, blob_id: str) -> None:
        """Mark a blob as finalized (referenced by a completed task)."""
        with self._lock:
            if blob_id in self._index:
                self._index[blob_id]["finalized"] = True
                self._index[blob_id]["finalized_at"] = time.time()
                self._save_index()

    def delete(self, blob_id: str) -> int:
        """Delete a blob. Returns size freed."""
        meta = self._index.get(blob_id)
        size = meta.get("size", 0) if meta else 0

        blob_path = os.path.join(self._base_path, blob_id)
        if os.path.exists(blob_path):
            os.remove(blob_path)

        with self._lock:
            self._index.pop(blob_id, None)
            self._save_index()
        return size


class OrphanedBlobCleanup:
    """
    Sweeps for orphaned blobs (intermediate artifacts from failed tasks)
    and removes them after a grace period.

    A blob is considered orphaned when:
    - It has task_id/run_id metadata (uploaded by a worker)
    - It is NOT marked as finalized (not referenced by a completed task)
    - Its age exceeds the grace period
    """

    # Default grace period: 1 hour (3600 seconds)
    DEFAULT_GRACE_PERIOD = 3600
    # Default sweep interval: 30 minutes
    DEFAULT_SWEEP_INTERVAL = 1800

    def __init__(self, store: BlobStore,
                 grace_period: float = DEFAULT_GRACE_PERIOD):
        self._store = store
        self._grace_period = grace_period
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self, interval: float = DEFAULT_SWEEP_INTERVAL) -> None:
        """Start the background sweep loop."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, args=(interval,),
                                       daemon=True, name="blob-cleanup")
        self._thread.start()

    def stop(self) -> None:
        """Stop the background sweep loop."""
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def _loop(self, interval: float) -> None:
        """Background sweep loop."""
        while self._running:
            time.sleep(interval)
            try:
                self.sweep()
            except Exception:
                pass

    def sweep(self) -> Dict[str, Any]:
        """
        Run one sweep cycle. Returns report with orphan count and deleted bytes.
        """
        now = time.time()
        orphans: List[str] = []
        referenced: Set[str] = set()
        total_freed = 0

        with self._store._lock:
            for blob_id, meta in list(self._store._index.items()):
                # Skip finalized blobs — they are referenced by completed tasks
                if meta.get("finalized"):
                    referenced.add(blob_id)
                    continue

                # Skip blobs without task metadata (system blobs)
                if not meta.get("task_id"):
                    continue

                age = now - meta.get("created_at", now)
                if age > self._grace_period:
                    orphans.append(blob_id)

            # Delete orphans
            for blob_id in orphans:
                size = self._store.delete(blob_id)
                total_freed += size

        return {
            "orphans_found": len(orphans),
            "orphans_deleted": len(orphans),
            "bytes_freed": total_freed,
            "referenced_blobs": len(referenced),
            "timestamp": time.time(),
        }

    @staticmethod
    def format_report(report: Dict[str, Any]) -> str:
        """Human-readable cleanup report."""
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(report["timestamp"]))
        return (
            f"Blob Cleanup Report:\n"
            f"  Orphans found:    {report['orphans_found']}\n"
            f"  Orphans deleted:  {report['orphans_deleted']}\n"
            f"  Bytes freed:      {report['bytes_freed']:,}\n"
            f"  Referenced blobs: {report['referenced_blobs']}\n"
            f"  Timestamp:        {ts}"
        )


# 2026-05-25T12:00:00 update
