"""
Unit tests for the backup service: taking, verifying, pruning and restoring backups.
They need no Docker. Each test builds a small fake office in a temporary folder.
"""
import io
import json
import os
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backup"))

import backup  # noqa: E402


def make_office(tmp_path, people=3):
    directory = tmp_path / "src" / "directory"
    files = tmp_path / "src" / "files"
    directory.mkdir(parents=True)
    (files / "shares" / "front-desk").mkdir(parents=True)
    (files / "shares" / "empty-share").mkdir(parents=True)
    db = sqlite3.connect(directory / "users.db")
    db.execute("CREATE TABLE users (user_id TEXT)")
    db.executemany("INSERT INTO users VALUES (?)", [(f"person{i}",) for i in range(people)])
    db.commit()
    db.close()
    (directory / "lldap_config.toml").write_text("key = 'value'\n", encoding="utf-8")
    (files / "shares" / "front-desk" / "schedule.csv").write_text("time,chair\n08:00,1\n", encoding="utf-8")
    return backup.Config(sources={"directory": directory, "files": files}, dest=tmp_path / "backups", keep=3)


def test_backup_is_written_and_verified(tmp_path):
    service = backup.BackupService(make_office(tmp_path))
    result = service.run()
    assert result["ok"], result
    assert result["files"] == 3 and result["people"] == 3
    archives = list((tmp_path / "backups").glob("riverbend-*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0]) as tar:
        names = tar.getnames()
        manifest = json.load(tar.extractfile("manifest.json"))
    assert "directory/users.db" in names and "files/shares/front-desk/schedule.csv" in names
    assert {"files/shares/empty-share", "files/shares"} <= {f["path"] for f in manifest["files"] if f["kind"] == "dir"}
    assert all(len(f["sha256"]) == 64 for f in manifest["files"] if f["kind"] != "dir")


def test_live_database_is_snapshotted_consistently(tmp_path):
    config = make_office(tmp_path)
    writer = sqlite3.connect(config.sources["directory"] / "users.db")
    writer.execute("BEGIN IMMEDIATE")  # someone is in the middle of writing
    writer.execute("INSERT INTO users VALUES ('half-written')")
    result = backup.BackupService(config).run()
    writer.rollback()
    writer.close()
    assert result["ok"] and result["people"] == 3  # the unfinished write is not in the backup


def test_tampered_archive_fails_verification(tmp_path):
    service = backup.BackupService(make_office(tmp_path))
    archive = tmp_path / "backups" / service.run()["archive"]
    rebuilt = tmp_path / "rebuilt.tar.gz"
    with tarfile.open(archive) as src, tarfile.open(rebuilt, "w:gz") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read()
            if member.name.endswith("schedule.csv"):
                data = data.replace(b"08:00", b"09:00")  # one changed byte
            member.size = len(data)
            dst.addfile(member, io.BytesIO(data))
    with pytest.raises(backup.VerifyError, match="checksum"):
        backup.verify(rebuilt, "directory/users.db")


def test_empty_directory_database_fails_the_restore_check(tmp_path):
    result = backup.BackupService(make_office(tmp_path, people=0)).run()
    assert not result["ok"] and "no people" in result["error"]
    assert list((tmp_path / "backups").iterdir()) == []  # a backup that didn't verify is not kept


def test_missing_source_is_a_failed_run_not_a_crash(tmp_path):
    config = make_office(tmp_path)
    config.sources["gone"] = tmp_path / "does-not-exist"
    service = backup.BackupService(config)
    result = service.run()
    assert not result["ok"] and "missing" in result["error"]
    assert service.metrics.runs == {"success": 0, "failed": 1}
    assert "homelab_backup_last_run_ok 0" in service.render_metrics()


def test_old_backups_are_pruned(tmp_path):
    config = make_office(tmp_path)
    clock = iter(range(1_800_000_000, 1_800_000_000 + 10_000, 60))
    service = backup.BackupService(config, now=lambda: next(clock))
    for _ in range(5):
        assert service.run()["ok"]
    assert len(list(config.dest.glob("riverbend-*.tar.gz"))) == config.keep
    assert service.metrics.stored == config.keep


def test_restore_puts_files_and_empty_folders_back(tmp_path):
    config = make_office(tmp_path)
    service = backup.BackupService(config)
    archive = config.dest / service.run()["archive"]
    files = config.sources["files"]
    (files / "shares" / "front-desk" / "schedule.csv").unlink()           # the accident
    (files / "shares" / "empty-share").rmdir()
    (files / "shares" / "front-desk" / "new-after-backup.txt").write_text("x", encoding="utf-8")
    restored = backup.restore(archive, {"files": files})
    assert restored == {"files": 1}
    assert (files / "shares" / "front-desk" / "schedule.csv").read_text(encoding="utf-8").startswith("time,chair")
    assert (files / "shares" / "empty-share").is_dir()
    assert not (files / "shares" / "front-desk" / "new-after-backup.txt").exists()  # back to the backup exactly


def test_restore_refuses_a_damaged_backup_and_leaves_data_alone(tmp_path):
    config = make_office(tmp_path)
    archive = config.dest / backup.BackupService(config).run()["archive"]
    archive.write_bytes(archive.read_bytes()[:200])  # cut short, like a full disk would
    files = config.sources["files"]
    with pytest.raises(backup.VerifyError, match="damaged or incomplete"):
        backup.restore(archive, {"files": files})
    assert (files / "shares" / "front-desk" / "schedule.csv").exists()


def test_restore_refuses_a_part_the_backup_does_not_have(tmp_path):
    config = make_office(tmp_path)
    archive = config.dest / backup.BackupService(config).run()["archive"]
    target = tmp_path / "elsewhere"
    target.mkdir()
    with pytest.raises(backup.VerifyError, match="nothing for"):
        backup.restore(archive, {"mail": target})


def test_metrics_and_restart_remember_the_last_backup(tmp_path):
    config = make_office(tmp_path)
    first = backup.BackupService(config)
    first.run()
    text = first.render_metrics()
    assert 'homelab_backup_runs_total{result="success"} 1' in text
    assert "homelab_backup_restore_check_people 3" in text
    again = backup.BackupService(config)  # the container restarted
    assert again.metrics.last_success > 0 and again.metrics.stored == 1


def test_config_from_env():
    config = backup.config_from_env({"BACKUP_SOURCES": "directory=/a, files=/b", "BACKUP_KEEP": "0",
                                     "BACKUP_EVERY_HOURS": "6"})
    assert config.sources == {"directory": Path("/a"), "files": Path("/b")}
    assert config.keep == 1 and config.every_hours == 6
    with pytest.raises(ValueError):
        backup.config_from_env({"BACKUP_SOURCES": "no-equals-sign"})
