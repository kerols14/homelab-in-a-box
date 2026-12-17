"""
labctl: everyday IT admin jobs for the homelab, from the command line.

    python scripts/labctl.py people                           who is in the directory, and their groups
    python scripts/labctl.py access mlopez                    what one person can open, and why
    python scripts/labctl.py review [--out FILE]              access review: every share, every person (Markdown)
    python scripts/labctl.py onboard tnguyen --name "Tom Nguyen" --group front_desk
    python scripts/labctl.py offboard tnguyen [--delete]      cut off access the same day someone leaves
    python scripts/labctl.py reset-password mlopez            give someone a new temporary password

It talks to the directory's admin API (LLDAP GraphQL) and reads the same shares.toml and Grafana
role mapping the services use, so what it reports is what people actually get. People created or
removed here are also added to or removed from directory/users/, which stays the source of truth.
Only the Python standard library is used. Run it from the homelab folder.

The admin password comes from DIRECTORY_ADMIN_PASSWORD (environment or .env), or the demo default.
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent
DIRECTORY_URL = os.environ.get("DIRECTORY_URL", "http://localhost:17170")
ADD_TO_GROUP = "mutation($u: String!, $g: Int!) { addUserToGroup(userId: $u, groupId: $g) { ok } }"
REMOVE_FROM_GROUP = "mutation($u: String!, $g: Int!) { removeUserFromGroup(userId: $u, groupId: $g) { ok } }"
SYSTEM_GROUPS = {"lldap_admin", "lldap_password_manager", "lldap_strict_readonly"}
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")  # the same rule the auth bridge enforces
WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "grove", "harbor", "indigo", "juniper", "kelp",
         "lumen", "maple", "north", "orchid", "pebble", "quartz", "river", "sage", "tidal", "umber", "violet",
         "willow", "yarrow", "zephyr")


# ------------------------------------------------------------------------------ what the services are configured to do
def load_shares(path=ROOT / "authbridge" / "shares.toml"):
    with open(path, "rb") as f:
        return [{"name": s["name"], "folder": s["folder"], "write": list(s.get("write", ())),
                 "read": list(s.get("read", ()))} for s in tomllib.load(f).get("share", [])]


def load_grafana_roles(path=ROOT / "monitoring" / "grafana" / "ldap.toml"):
    """{group: role} from Grafana's LDAP group mappings."""
    with open(path, "rb") as f:
        servers = tomllib.load(f)["servers"]
    roles = {}
    for mapping in servers[0].get("group_mappings", []):
        group = re.match(r"cn=([^,]+)", mapping["group_dn"]).group(1)
        roles[group] = mapping["org_role"] + (" (server admin)" if mapping.get("grafana_admin") else "")
    return roles


def access_for(groups, shares, admin_group="it_admins"):
    """{share name: ("write" | "read", reason)}. Mirrors the auth bridge's rule."""
    access = {}
    for share in shares:
        writers = set(groups) & set(share["write"])
        readers = set(groups) & set(share["read"])
        if admin_group in groups:
            access[share["name"]] = ("write", f"in {admin_group}")
        elif writers:
            access[share["name"]] = ("write", "in " + ", ".join(sorted(writers)))
        elif readers:
            access[share["name"]] = ("read", "in " + ", ".join(sorted(readers)))
    return access


def grafana_role(groups, roles):
    for group, role in roles.items():  # first match wins, like Grafana
        if group in groups:
            return role, f"in {group}"
    return None, "not in a group Grafana allows"


def temporary_password():
    """Easy to read out over the phone, hard to guess: three words and four digits (about 37 bits)."""
    words = [secrets.choice(WORDS).capitalize() for _ in range(3)]
    return "-".join(words) + f"-{secrets.randbelow(10_000):04d}"


# ------------------------------------------------------------------------------ the directory
def admin_password():
    if os.environ.get("DIRECTORY_ADMIN_PASSWORD"):
        return os.environ["DIRECTORY_ADMIN_PASSWORD"]
    env_file = ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("DIRECTORY_ADMIN_PASSWORD="):
                return line.split("=", 1)[1].strip().strip('"')
    return "Directory-Admin-2026"


class Directory:
    def __init__(self, url=DIRECTORY_URL, username="admin", password=None):
        self.url = url.rstrip("/")
        body = json.dumps({"username": username, "password": password or admin_password()}).encode()
        try:
            self.token = self._post("/auth/simple/login", body)["token"]
        except urllib.error.HTTPError as e:
            raise SystemExit(f"The directory refused the admin sign-in (HTTP {e.code}). "
                             "Check DIRECTORY_ADMIN_PASSWORD.") from None
        except OSError as e:
            raise SystemExit(f"Can't reach the directory at {self.url} ({e}). Is the homelab running?") from None

    def _post(self, path, body, headers=None):
        req = urllib.request.Request(self.url + path, data=body, method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)

    def graphql(self, query, **variables):
        out = self._post("/api/graphql", json.dumps({"query": query, "variables": variables}).encode(),
                         {"Authorization": "Bearer " + self.token})
        if out.get("errors"):
            raise SystemExit("Directory error: " + "; ".join(e["message"] for e in out["errors"]))
        return out["data"]

    def people(self):
        users = self.graphql("{ users { id displayName email creationDate groups { id displayName } } }")["users"]
        return sorted(users, key=lambda u: u["id"])

    def person(self, uid):
        for p in self.people():
            if p["id"] == uid:
                return p
        raise SystemExit(f"Nobody called {uid!r} in the directory. Try: labctl.py people")

    def groups(self):
        return {g["displayName"]: g["id"] for g in self.graphql("{ groups { id displayName } }")["groups"]}

    def set_password(self, uid, password):
        # The directory only takes passwords through its own secure protocol (OPAQUE), which its
        # lldap_set_password tool speaks. The password travels in an environment variable, not
        # on the command line, so it doesn't show up in the process list.
        env = {**os.environ, "LLDAP_USER_PASSWORD": password}
        subprocess.run(["docker", "compose", "exec", "-T", "-e", "LLDAP_USER_PASSWORD", "directory",
                        "/app/lldap_set_password", "--base-url", "http://localhost:17170",
                        "--token", self.token, "--username", uid],
                       cwd=ROOT, env=env, check=True, capture_output=True)


# ------------------------------------------------------------------------------ commands
def human_groups(person):
    return sorted(g["displayName"] for g in person["groups"] if g["displayName"] not in SYSTEM_GROUPS)


def cmd_people(d, args):
    print(f"{'Username':<12} {'Name':<28} {'Groups':<20} Created")
    for p in d.people():
        if p["id"] == "admin":
            continue
        groups = human_groups(p) or (["(service account)"] if p["id"].startswith("svc_") else ["(none)"])
        print(f"{p['id']:<12} {p['displayName']:<28} {', '.join(groups):<20} {p['creationDate'][:10]}")


def describe_access(groups, shares, roles):
    lines = []
    access = access_for(groups, shares)
    for share in shares:
        level, why = access.get(share["name"], (None, ""))
        label = "can change files" if level == "write" else "read only" if level else "no access"
        lines.append(f"  {share['name']:<12} {label:<17} {why}")
    role, why = grafana_role(groups, roles)
    lines.append(f"  {'Grafana':<12} {role or 'no access':<17} {why}")
    return lines


def cmd_access(d, args):
    p = d.person(args.username)
    groups = human_groups(p)
    print(f"{p['displayName']} ({p['id']}), groups: {', '.join(groups) or 'none'}")
    print(f"  {'Home folder':<12} {'can change files':<17} everyone gets their own")
    print("\n".join(describe_access(groups, load_shares(), load_grafana_roles())))


def build_review(people, shares, roles, managed_ids, today=None):
    """The access review as Markdown. Pure function, so it is easy to test."""
    today = today or date.today().isoformat()
    staff = [p for p in people if p["id"] != "admin" and not p["id"].startswith("svc_")]
    out = [f"# Access review, {today}", "",
           "Generated by `scripts/labctl.py review` from the live directory and the services' configuration.",
           "Sign off each row, or fix it in the directory and run the review again.", ""]
    out += ["## Shared folders", "", "| Folder | Can change files | Read only |", "|---|---|---|"]
    for share in shares:
        writers, readers = [], []
        for p in staff:
            level = access_for(human_groups(p), shares).get(share["name"], (None,))[0]
            (writers if level == "write" else readers if level == "read" else []).append(p["id"])
        out.append(f"| {share['name']} | {', '.join(writers) or '-'} | {', '.join(readers) or '-'} |")
    out += ["", "## People", "", "| Person | Groups | Folders | Grafana |", "|---|---|---|---|"]
    for p in staff:
        groups = human_groups(p)
        access = access_for(groups, shares)
        folders = [f"{name}{'' if lvl == 'write' else ' (read)'}" for name, (lvl, _) in access.items()]
        role, _ = grafana_role(groups, roles)
        cells = [f"{p['id']} {p['displayName']}", ", ".join(groups) or "-",
                 ", ".join(folders) or "home only", role or "-"]
        out.append("| " + " | ".join(cells) + " |")
    findings = []
    admins = [p["id"] for p in staff if "it_admins" in human_groups(p)]
    if len(admins) > 2:
        findings.append(f"{len(admins)} people are IT admins ({', '.join(admins)}). Two is usually enough.")
    for p in staff:
        if not human_groups(p):
            findings.append(f"{p['id']} is in no groups. Offboarded and not deleted yet? "
                            f"Run `labctl.py offboard {p['id']} --delete`.")
        elif p["id"] not in managed_ids:
            findings.append(f"{p['id']} was created by hand and isn't in directory/users/, "
                            "so a rebuild would lose them.")
    out += ["", "## Findings", ""] + ([f"- {f}" for f in findings] or ["- Nothing to fix."])
    return "\n".join(out) + "\n"


def managed_ids():
    return {p.stem for p in (ROOT / "directory" / "users").glob("*.json")}


def cmd_review(d, args):
    text = build_review(d.people(), load_shares(), load_grafana_roles(), managed_ids())
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
        print(f"Wrote the access review to {args.out}")
    else:
        print(text, end="")


def cmd_onboard(d, args):
    uid = args.username
    if not USERNAME.match(uid):
        raise SystemExit("Usernames are lowercase letters, digits, dots, dashes and underscores, like tnguyen.")
    if uid in {p["id"] for p in d.people()}:
        raise SystemExit(f"{uid} already exists.")
    known = d.groups()
    for g in args.group:
        if g not in known or g in SYSTEM_GROUPS:
            raise SystemExit(f"No group {g!r}. Groups: {', '.join(sorted(set(known) - SYSTEM_GROUPS))}")
    first, _, last = args.name.partition(" ")
    email = args.email or f"{uid}@riverbend.lan"
    d.graphql("mutation($u: CreateUserInput!) { createUser(user: $u) { id } }",
              u={"id": uid, "email": email, "displayName": args.name, "firstName": first, "lastName": last})
    for g in args.group:
        d.graphql(ADD_TO_GROUP, u=uid, g=known[g])
    password = temporary_password()
    d.set_password(uid, password)
    # Keep directory/users/ the source of truth. No password goes in the file.
    record = {"id": uid, "email": email, "displayName": args.name, "firstName": first, "lastName": last,
              "groups": args.group}
    path = ROOT / "directory" / "users" / f"{uid}.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"Created {args.name} ({uid}) in {', '.join(args.group)}.")
    print(f"Temporary password: {password}")
    print("Give it to them in person or by phone, not by email.")
    print("\n".join(describe_access(args.group, load_shares(), load_grafana_roles())))
    print(f"Saved directory/users/{uid}.json")


def cmd_offboard(d, args):
    p = d.person(args.username)
    uid = p["id"]
    if uid == "admin" or uid.startswith("svc_"):
        raise SystemExit("That's a system account. Leave it alone.")
    groups = human_groups(p)
    print(f"Offboarding {p['displayName']} ({uid}). They could open:")
    print("\n".join(describe_access(groups, load_shares(), load_grafana_roles())))
    # 1. A random password nobody knows ends every future sign-in right away.
    d.set_password(uid, secrets.token_urlsafe(32))
    print("  done  password replaced with a random one nobody knows")
    # 2. Removing the groups takes away the shared folders and Grafana at their next sign-in attempt.
    ids = {g["displayName"]: g["id"] for g in p["groups"]}
    for g in groups:
        d.graphql(REMOVE_FROM_GROUP, u=uid, g=ids[g])
    print(f"  done  removed from {', '.join(groups) or 'no groups'}")
    # 3. Stop the next restart from bringing them back.
    record = ROOT / "directory" / "users" / f"{uid}.json"
    if record.exists():
        record.unlink()
        print(f"  done  deleted directory/users/{uid}.json")
    if args.delete:
        d.graphql("mutation($u: String!) { deleteUser(userId: $u) { ok } }", u=uid)
        print("  done  deleted the account")
    print("Still to do by hand: hand their home folder (fileserver data/home/" + uid + ") to their manager,"
          " and collect keys and badges.")


def cmd_reset_password(d, args):
    p = d.person(args.username)
    password = temporary_password()
    d.set_password(p["id"], password)
    print(f"New temporary password for {p['displayName']}: {password}")
    print("Give it to them in person or by phone, not by email.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("people", help="list people and their groups")
    p = sub.add_parser("access", help="what one person can open, and why")
    p.add_argument("username")
    p = sub.add_parser("review", help="access review of every share and person, as Markdown")
    p.add_argument("--out", help="write to this file instead of the screen")
    p = sub.add_parser("onboard", help="create someone, put them in groups and give them a temporary password")
    p.add_argument("username")
    p.add_argument("--name", required=True, help='full name, like "Tom Nguyen"')
    p.add_argument("--group", action="append", required=True, help="a directory group (repeatable)")
    p.add_argument("--email")
    p = sub.add_parser("offboard", help="cut off someone's access")
    p.add_argument("username")
    p.add_argument("--delete", action="store_true",
                   help="also delete the account (default: keep it, locked, for the record)")
    p = sub.add_parser("reset-password", help="give someone a new temporary password")
    p.add_argument("username")
    args = parser.parse_args(argv)
    commands = {"people": cmd_people, "access": cmd_access, "review": cmd_review, "onboard": cmd_onboard,
                "offboard": cmd_offboard, "reset-password": cmd_reset_password}
    commands[args.command](Directory(), args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
