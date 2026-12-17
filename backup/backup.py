"""
Backup service: nightly, verified backups of the directory and the file server.

Every BACKUP_EVERY_HOURS (and once at start) it
  1. snapshots each SQLite database with SQLite's online backup API, so a database that is
     being written to is still copied consistently, and copies every other file as is,
  2. packs everything into one .tar.gz in /backups with a manifest of SHA-256 checksums,
  3. VERIFIES the archive like a restore would: reads it back, checks every checksum, opens each
     database and runs PRAGMA integrity_check, and counts the people in the directory database,
  4. keeps the newest BACKUP_KEEP archives and deletes older ones.

A backup only counts as a success once the verification passes. Prometheus reads GET /metrics,
and an alert fires when there has been no verified backup for over a day.

  GET  /metrics   numbers for Prometheus
  GET  /backups   the archives on disk, newest first (JSON)
  POST /run       take a backup now and answer with the result (JSON)
  GET  /healthz   liveness

Only the Python standard library is used.
"""
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("backup")

SQLITE_MAGIC = b"SQLite format 3\x00"
PREFIX = "riverbend-"


@dataclass(frozen=True)
class Config:
    sources: dict            # name in the archive -> folder to back up
    dest: Path
    keep: int = 7
    every_hours: float = 24.0
    people_db: str = "directory/users.db"   # used by the restore check


def config_from_env(env=os.environ):
    sources = {}
    for item in env.get("BACKUP_SOURCES", "directory=/source/directory").split(","):
        name, _, path = item.strip().partition("=")
        if not name or not path:
            raise ValueError(f"BACKUP_SOURCES item {item!r} must look like name=/path")
        sources[name] = Path(path)
    return Config(
        sources=sources,
        dest=Path(env.get("BACKUP_DEST", "/backups")),
        keep=max(1, int(env.get("BACKUP_KEEP", "7"))),
        every_hours=float(env.get("BACKUP_EVERY_HOURS", "24")),
        people_db=env.get("BACKUP_PEOPLE_DB", "directory/users.db"),
    )


# ------------------------------------------------------------------------------ taking a backup
def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def snapshot_sqlite(src, dst):
    """Copy a live SQLite database consistently, without writing to the source."""
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def stage(config, staging):
    """Copy every source into the staging folder. Returns the manifest entries."""
    files = []
    for name, root in config.sources.items():
        if not root.is_dir():
            raise FileNotFoundError(f"backup source {name} ({root}) is missing")
        for d in sorted(p for p in root.rglob("*") if p.is_dir() and not p.is_symlink()):
            st = d.stat()  # folders are recorded so empty ones and their owners come back too
            files.append({"path": (Path(name) / d.relative_to(root)).as_posix(), "kind": "dir",
                          "uid": st.st_uid, "gid": st.st_gid, "mode": st.st_mode & 0o777})
        for src in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
            if src.name.endswith(("-wal", "-shm", "-journal")):
                continue  # folded into the snapshot of the database itself
            rel = Path(name) / src.relative_to(root)
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if is_sqlite(src):
                snapshot_sqlite(src, dst)
                kind = "sqlite"
            else:
                shutil.copy2(src, dst)
                kind = "file"
            st = src.stat()
            files.append({"path": rel.as_posix(), "bytes": dst.stat().st_size, "sha256": sha256(dst), "kind": kind,
                          "uid": st.st_uid, "gid": st.st_gid, "mode": st.st_mode & 0o777})
    return files


def write_archive(staging, files, archive):
    manifest = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "files": files}
    data = json.dumps(manifest, indent=2).encode()
    partial = archive.with_suffix(archive.suffix + ".partial")
    with tarfile.open(partial, "w:gz") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size, info.mtime = len(data), int(time.time())
        tar.addfile(info, io.BytesIO(data))
        for f in files:
            if f["kind"] != "dir":
                tar.add(staging / f["path"], arcname=f["path"])
    partial.rename(archive)  # an archive only appears under its real name once it is complete


# ------------------------------------------------------------------------------ verifying (a test restore)
class VerifyError(Exception):
    pass


def verify(archive, people_db):
    """Restore the archive into a temporary folder and prove it is usable. Returns what was found."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        try:
            with tarfile.open(archive, "r:gz") as tar:
                tar.extractall(out, filter="data")  # the "data" filter refuses absolute paths and ../ tricks
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        except (tarfile.TarError, EOFError, OSError, ValueError) as e:
            raise VerifyError(f"the archive is damaged or incomplete ({e})") from e
        for f in manifest["files"]:
            if f["kind"] == "dir":
                continue
            path = out / f["path"]
            if not path.is_file():
                raise VerifyError(f"{f['path']} is in the manifest but not in the archive")
            if sha256(path) != f["sha256"]:
                raise VerifyError(f"{f['path']} does not match its checksum")
            if f["kind"] == "sqlite":
                db = sqlite3.connect(path)
                try:
                    result = db.execute("PRAGMA integrity_check").fetchone()[0]
                finally:
                    db.close()
                if result != "ok":
                    raise VerifyError(f"{f['path']} failed the database integrity check: {result}")
        people = 0
        if people_db and (out / people_db).is_file():
            db = sqlite3.connect(out / people_db)
            try:
                people = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            finally:
                db.close()
            if people == 0:
                raise VerifyError("the directory database in the backup has no people in it")
        return {"files": sum(f["kind"] != "dir" for f in manifest["files"]), "people": people}


# ------------------------------------------------------------------------------ restoring
def restore(archive, targets, people_db=None):
    """Put the chosen parts of a backup back. targets maps a source name to the folder to restore into.

    The archive is verified first, so a damaged backup never overwrites good data. Each target folder
    is emptied and refilled, and every file gets back its original owner and permissions.
    """
    verify(archive, people_db)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(out, filter="data")
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        restored = {}
        for name, target in targets.items():
            entries = [f for f in manifest["files"] if f["path"].split("/", 1)[0] == name]
            if not entries:
                raise VerifyError(f"the backup has nothing for {name}")
            target = Path(target)
            owner = target.stat()  # folders the manifest doesn't list get the same owner as the volume itself
            for child in target.iterdir():
                shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
            # Folders come first in the manifest, so each file lands in a folder that already exists.
            for f in entries:
                dst = target / f["path"].split("/", 1)[1]
                if f["kind"] == "dir":
                    dst.mkdir(parents=True, exist_ok=True)
                else:
                    for folder in reversed(dst.relative_to(target).parents[:-1]):
                        if not (target / folder).is_dir():
                            (target / folder).mkdir()
                            if os.geteuid() == 0:
                                os.chown(target / folder, owner.st_uid, owner.st_gid)
                    shutil.copyfile(out / f["path"], dst)
                os.chmod(dst, f["mode"])
                if os.geteuid() == 0:  # only root can hand files back to their owner
                    os.chown(dst, f["uid"], f["gid"])
            restored[name] = sum(f["kind"] != "dir" for f in entries)
    return restored


def prune(dest, keep):
    archives = sorted(dest.glob(f"{PREFIX}*.tar.gz"), reverse=True)
    for old in archives[keep:]:
        old.unlink()
        log.info("deleted old backup %s", old.name)
    for partial in dest.glob(f"{PREFIX}*.partial"):
        partial.unlink()  # left behind by a backup that was interrupted


def list_backups(dest):
    out = []
    for p in sorted(dest.glob(f"{PREFIX}*.tar.gz"), reverse=True):
        st = p.stat()
        out.append({"name": p.name, "bytes": st.st_size,
                    "created": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")})
    return out


# ------------------------------------------------------------------------------ metrics and the run loop
@dataclass
class Metrics:
    runs: dict = field(default_factory=lambda: {"success": 0, "failed": 0})
    last_success: float = 0.0
    last_duration: float = 0.0
    last_bytes: int = 0
    last_files: int = 0
    last_people: int = 0
    last_ok: int = 0          # 1 if the most recent run succeeded
    stored: int = 0


class BackupService:
    def __init__(self, config, now=time.time):
        self.config = config
        self.now = now
        self.metrics = Metrics()
        self.lock = threading.Lock()
        config.dest.mkdir(parents=True, exist_ok=True)
        # Pick up where we left off after a restart, so the "last backup" age stays right.
        existing = list(config.dest.glob(f"{PREFIX}*.tar.gz"))
        if existing:
            newest = max(existing, key=lambda p: p.stat().st_mtime)
            self.metrics.last_success = newest.stat().st_mtime
            self.metrics.last_bytes = newest.stat().st_size
        self.metrics.stored = len(existing)

    def run(self):
        """Take one verified backup. Never raises: the result says what happened."""
        with self.lock:
            started = self.now()
            stamp = datetime.fromtimestamp(started, timezone.utc).strftime("%Y%m%d-%H%M%S")
            archive = self.config.dest / f"{PREFIX}{stamp}.tar.gz"
            m = self.metrics
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    files = stage(self.config, Path(tmp))
                    write_archive(Path(tmp), files, archive)
                found = verify(archive, self.config.people_db)
            except Exception as e:  # noqa: BLE001 - any failure is a failed backup, and is reported
                for leftover in (archive, archive.with_suffix(archive.suffix + ".partial")):
                    leftover.unlink(missing_ok=True)  # never keep a backup that did not verify
                m.runs["failed"] += 1
                m.last_ok = 0
                m.last_duration = self.now() - started
                log.error("backup failed: %s", e)
                return {"ok": False, "error": str(e)}
            prune(self.config.dest, self.config.keep)
            m.runs["success"] += 1
            m.last_ok = 1
            m.last_success = self.now()
            m.last_duration = m.last_success - started
            m.last_bytes = archive.stat().st_size
            m.last_files = found["files"]
            m.last_people = found["people"]
            m.stored = len(list(self.config.dest.glob(f"{PREFIX}*.tar.gz")))
            log.info("backup %s: %d files, %d bytes, %d people, verified in %.1fs",
                     archive.name, m.last_files, m.last_bytes, m.last_people, m.last_duration)
            return {"ok": True, "archive": archive.name, "bytes": m.last_bytes, "files": m.last_files,
                    "people": m.last_people, "seconds": round(m.last_duration, 2)}

    def render_metrics(self):
        m = self.metrics
        lines = [
            "# HELP homelab_backup_runs_total Backup runs by result.",
            "# TYPE homelab_backup_runs_total counter",
            *(f'homelab_backup_runs_total{{result="{r}"}} {n}' for r, n in m.runs.items()),
            "# HELP homelab_backup_last_success_timestamp_seconds When the last verified backup finished (0 = never).",
            "# TYPE homelab_backup_last_success_timestamp_seconds gauge",
            f"homelab_backup_last_success_timestamp_seconds {m.last_success:.0f}",
            "# HELP homelab_backup_last_run_ok 1 if the most recent backup run succeeded and verified.",
            "# TYPE homelab_backup_last_run_ok gauge",
            f"homelab_backup_last_run_ok {m.last_ok}",
            "# HELP homelab_backup_last_duration_seconds How long the last run took, verification included.",
            "# TYPE homelab_backup_last_duration_seconds gauge",
            f"homelab_backup_last_duration_seconds {m.last_duration:.3f}",
            "# HELP homelab_backup_last_size_bytes Size of the newest backup archive.",
            "# TYPE homelab_backup_last_size_bytes gauge",
            f"homelab_backup_last_size_bytes {m.last_bytes}",
            "# HELP homelab_backup_last_files Files in the newest verified backup.",
            "# TYPE homelab_backup_last_files gauge",
            f"homelab_backup_last_files {m.last_files}",
            "# HELP homelab_backup_restore_check_people "
            "People found in the directory database during the test restore.",
            "# TYPE homelab_backup_restore_check_people gauge",
            f"homelab_backup_restore_check_people {m.last_people}",
            "# HELP homelab_backup_archives Backup archives kept on disk.",
            "# TYPE homelab_backup_archives gauge",
            f"homelab_backup_archives {m.stored}",
        ]
        return "\n".join(lines) + "\n"

    def loop(self, stop):
        while not stop.is_set():
            self.run()
            stop.wait(self.config.every_hours * 3600)


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body, content_type="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/metrics":
                self._send(200, service.render_metrics(), "text/plain; version=0.0.4")
            elif self.path == "/backups":
                self._send(200, list_backups(service.config.dest))
            elif self.path == "/healthz":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path == "/run":
                result = service.run()
                self._send(200 if result["ok"] else 500, result)
            else:
                self._send(404, {"error": "not found"})

        def log_message(self, fmt, *args):
            pass  # Prometheus scrapes every 15 seconds; keep the log for backups

    return Handler


def restore_cli(args, config):
    """python backup.py restore <archive|latest> name=/folder [name=/folder ...]"""
    if len(args) < 2:
        raise SystemExit("usage: backup.py restore <archive|latest> name=/folder [name=/folder ...]")
    choice, pairs = args[0], args[1:]
    backups = list_backups(config.dest)
    if not backups:
        raise SystemExit("there are no backups to restore")
    name = backups[0]["name"] if choice == "latest" else Path(choice).name
    archive = config.dest / name
    if not archive.is_file():
        raise SystemExit(f"no backup called {name}; have: {', '.join(b['name'] for b in backups)}")
    targets = dict(pair.split("=", 1) for pair in pairs)
    people_db = config.people_db if "directory" in targets else None
    result = restore(archive, targets, people_db)
    print(json.dumps({"restored_from": name, "files": result}))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = config_from_env()
    if argv[:1] == ["restore"]:
        return restore_cli(argv[1:], config)
    service = BackupService(config)
    stop = threading.Event()
    threading.Thread(target=service.loop, args=(stop,), daemon=True).start()
    port = int(os.environ.get("PORT", "9200"))
    log.info("backing up %s to %s every %sh, keeping %d", ", ".join(config.sources), config.dest,
             config.every_hours, config.keep)
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(service)).serve_forever()


if __name__ == "__main__":
    main()
