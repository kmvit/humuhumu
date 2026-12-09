"""Transfer the stopped systemd queue to the Compose volume exactly once."""
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from evotor_queue.cloud_queue import Queue


def snapshot(source, path):
    with path.open("xb"):
        pass
    with closing(sqlite3.connect(path)) as target:
        source.backup(target)
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite integrity check failed")


def main():
    os.umask(0o077)
    state = subprocess.check_output(
        ["systemctl", "show", "evotor-demo-probe", "-p", "ActiveState", "--value"], text=True
    ).strip()
    if state != "inactive":
        raise SystemExit("Stop the old queue before starting the migration")
    old = Path("/var/lib/padacha-evotor-cloud/queue.sqlite3").resolve(strict=True)
    directory = Path(os.getenv("EVOTOR_QUEUE_STATE_DIR", "/var/lib/padacha-evotor-queue"))
    directory.mkdir(mode=0o700)
    target = directory / "queue.sqlite3"
    backup = Path("/opt/backups") / datetime.now().strftime("evotor-%Y%m%d-%H%M%S.sqlite3")
    with closing(sqlite3.connect(old.as_uri() + "?mode=ro", uri=True)) as source:
        snapshot(source, backup)
        print("Backup:", backup, flush=True)
        if source.execute("SELECT 1 FROM venue_settings WHERE device_id <> ''").fetchone():
            raise SystemExit("Review selected cash registers before switching")
        snapshot(source, target)
    queue = Queue(target)
    if queue.pending_results() or queue.pending_refunds():
        raise SystemExit("Review pending receipt results before switching")
    uid = int(os.getenv("EVOTOR_QUEUE_UID", "10001"))
    gid = int(os.getenv("EVOTOR_QUEUE_GID", "10001"))
    os.chown(target, uid, gid)
    os.chown(directory, uid, gid)
    print("Queue ready:", target)


if __name__ == "__main__":
    main()
