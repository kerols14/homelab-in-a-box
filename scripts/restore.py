"""
Restore the homelab from one of its verified backups.

  python scripts/restore.py                         list the backups
  python scripts/restore.py latest                  restore everything from the newest backup
  python scripts/restore.py latest --only files     just the shared files (also: directory, fileserver)
  python scripts/restore.py riverbend-20261216-230038.tar.gz --yes

It stops the services that own the data, puts the backup back into their Docker volumes (after
checking the archive again, so a damaged backup never overwrites anything), and starts them.
Run it from the homelab folder. Only the Python standard library is used.
"""
import argparse
import json
import subprocess
import sys

PROJECT = "riverbend-homelab"

# What can be restored: the parts of a backup, the Docker volume each goes back into, and the
# services that must be stopped while it happens.
PARTS = {
    "directory": {"backup_names": ["directory"], "volumes": ["directory-data"], "stop": ["directory"]},
    "files": {"backup_names": ["fileserver-files"], "volumes": ["fileserver-data"], "stop": ["fileserver"]},
    "fileserver": {"backup_names": ["fileserver-files", "fileserver-config"],
                   "volumes": ["fileserver-data", "fileserver-config"], "stop": ["fileserver"]},
}
ALL = ["directory", "fileserver"]


def compose(*args, capture=False):
    cmd = ["docker", "compose", *args]
    if capture:
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    subprocess.run(cmd, check=True)


def list_backups():
    out = compose("exec", "-T", "backup", "python", "-c",
                  "import json,sys; sys.path.insert(0,'/app'); import backup; "
                  "print(json.dumps(backup.list_backups(backup.Path('/backups'))))", capture=True)
    return json.loads(out)


def plan(parts):
    """The volume mounts and backup-name=folder pairs for the chosen parts."""
    mounts, pairs, stop = [], [], []
    for part in parts:
        p = PARTS[part]
        for name, volume in zip(p["backup_names"], p["volumes"], strict=True):
            mounts += ["-v", f"{PROJECT}_{volume}:/restore/{name}"]
            pairs.append(f"{name}=/restore/{name}")
        stop += [s for s in p["stop"] if s not in stop]
    return mounts, pairs, stop


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("backup", nargs="?", help="a backup name from the list, or 'latest'")
    parser.add_argument("--only", choices=sorted(PARTS), action="append", help="restore just this part (repeatable)")
    parser.add_argument("--yes", action="store_true", help="don't ask before overwriting")
    args = parser.parse_args(argv)

    backups = list_backups()
    if not args.backup:
        if not backups:
            print("No backups yet. Take one with: curl -X POST http://localhost:9200/run")
        for b in backups:
            print(f"{b['name']}  {b['bytes'] / 1024:8.1f} KB  {b['created']}")
        return 0

    name = backups[0]["name"] if args.backup == "latest" and backups else args.backup
    parts = args.only or ALL
    mounts, pairs, stop = plan(parts)
    if not args.yes:
        answer = input(f"Replace {', '.join(parts)} with backup {name}? Current data there is overwritten. [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("Nothing changed.")
            return 1

    compose("stop", *stop)
    try:
        out = compose("run", "--rm", "--no-deps", "-T", *mounts, "backup",
                      "python", "/app/backup.py", "restore", name, *pairs, capture=True)
        print(out.strip().splitlines()[-1])
    finally:
        compose("start", *stop)  # start again even if the restore refused, so the office keeps working
    print(f"Restored {', '.join(parts)} from {name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
