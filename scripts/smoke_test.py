"""
End-to-end check of the running homelab. Uses only the Python standard library.

    docker compose up -d
    python scripts/smoke_test.py            # about 20 seconds
    python scripts/smoke_test.py --outage   # also stops the file server and waits for the alert email (about 3 minutes)
    python scripts/smoke_test.py --restore  # also deletes a file, restores it from backup and reads it back

Every check prints PASS or FAIL. The exit code is the number of failures.
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOST = "localhost"
PASSWORD = "Riverbend-Demo-2026"
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    return ok


def http(method, url, user=None, password=PASSWORD, body=None, headers=None):
    """(status, body text). Never raises for HTTP errors."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    if user:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except OSError as e:
        return 0, str(e)


def dav(path):
    return f"http://{HOST}:8090/" + urllib.parse.quote(path)


def prom(query):
    status, body = http("GET", f"http://{HOST}:9090/api/v1/query?" + urllib.parse.urlencode({"query": query}))
    return json.loads(body)["data"]["result"] if status == 200 else []


def labctl(*args):
    """Run scripts/labctl.py and return what it printed."""
    done = subprocess.run([sys.executable, "scripts/labctl.py", *args], capture_output=True, text=True)
    return done.stdout + done.stderr


def wait_for(name, test, timeout, every=5):
    start = time.time()
    while time.time() - start < timeout:
        if test():
            return check(f"{name} (after {time.time() - start:.0f}s)", True)
        time.sleep(every)
    return check(name, False, f"not seen within {timeout}s")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--outage", action="store_true", help="stop the file server and wait for the alert email")
    parser.add_argument("--restore", action="store_true", help="delete a file, restore it from backup, read it back")
    args = parser.parse_args()

    print("Services")
    wait_for("Prometheus sees every service up", lambda: (r := prom("probe_success")) and len(r) >= 8
             and all(x["value"][1] == "1" for x in r), timeout=120)
    rules = json.loads(http("GET", f"http://{HOST}:9090/api/v1/rules")[1])["data"]["groups"]
    check("alert rules are loaded", sum(len(g["rules"]) for g in rules) >= 6)
    check("start page loads", http("GET", f"http://{HOST}:8080/")[0] == 200)

    print("Directory")
    status, body = http("POST", f"http://{HOST}:17170/auth/simple/login",
                        body=json.dumps({"username": "admin", "password": "Directory-Admin-2026"}).encode(),
                        headers={"Content-Type": "application/json"})
    if check("directory admin can sign in", status == 200, f"HTTP {status}"):
        token = json.loads(body)["token"]
        status, body = http("POST", f"http://{HOST}:17170/api/graphql",
                            body=json.dumps({"query": "{users {id groups {displayName}}}"}).encode(),
                            headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        users = {u["id"]: [g["displayName"] for g in u["groups"]] for u in json.loads(body)["data"]["users"]}
        check("the 6 people and the lookup account exist", {"scarter", "mlopez", "jpark", "lbennett", "ohughes",
                                                           "radams", "svc_lookup"} <= set(users))
        check("people are in the right groups", users.get("mlopez") == ["front_desk"]
              and users.get("scarter") == ["it_admins"])

    print("File server: directory accounts and group folders")
    stamp = time.strftime("%H%M%S")
    note = f"Front desk checklist, saved {stamp}".encode()
    status, _ = http("PUT", dav(f"Front Desk/checklist-{stamp}.txt"), "mlopez", body=note)
    check("front desk (mlopez) can save to Front Desk", status in (200, 201, 204), f"HTTP {status}")
    status, body = http("GET", dav(f"Front Desk/checklist-{stamp}.txt"), "mlopez")
    check("and read it back", status == 200 and body == note.decode(), f"HTTP {status}")
    status, listing = http("PROPFIND", dav(""), "mlopez", headers={"Depth": "1"})
    check("mlopez sees Front Desk and Everyone, not Clinical",
          "Front%20Desk" in listing and "Everyone" in listing and "Clinical" not in listing, f"HTTP {status}")
    status, _ = http("PUT", dav(f"Front Desk/from-clinical-{stamp}.txt"), "lbennett", body=b"x")
    check("clinical (lbennett) can't write to Front Desk", status in (403, 404, 405, 409), f"HTTP {status}")
    status, body = http("GET", dav(f"Front Desk/checklist-{stamp}.txt"), "radams")
    check("management (radams) can open Front Desk files", status == 200, f"HTTP {status}")
    status, _ = http("PUT", dav(f"Front Desk/from-management-{stamp}.txt"), "radams", body=b"x")
    check("but can't change them (read only)", status in (403, 405), f"HTTP {status}")
    status, _ = http("PUT", dav(f"Clinical/admin-check-{stamp}.txt"), "scarter", body=b"x")
    check("IT admin (scarter) can write to every share", status in (200, 201, 204), f"HTTP {status}")
    status, _ = http("PROPFIND", dav(""), "mlopez", password="wrong-password", headers={"Depth": "0"})
    check("a wrong password is refused", status == 401, f"HTTP {status}")
    status, _ = http("PROPFIND", dav(""), "nobody", headers={"Depth": "0"})
    check("an unknown account is refused", status == 401, f"HTTP {status}")

    for path, user in [(f"Front Desk/checklist-{stamp}.txt", "mlopez"),
                       (f"Clinical/admin-check-{stamp}.txt", "scarter")]:
        http("DELETE", dav(path), user)  # tidy up, so repeated runs don't fill the shares

    print("Joiners and leavers (scripts/labctl.py)")
    temp_user = f"smoke{stamp}"
    out = labctl("onboard", temp_user, "--name", "Smoke Test", "--group", "front_desk")
    found = re.search(r"Temporary password: (\S+)", out)
    if check("onboard creates the account with a temporary password", bool(found), out[-200:]):
        temp_pw = found.group(1)
        status, listing = http("PROPFIND", dav(""), temp_user, password=temp_pw, headers={"Depth": "1"})
        sees_share = status == 207 and "Front%20Desk" in listing
        check("the new starter signs in and sees Front Desk", sees_share, f"HTTP {status}")
        labctl("offboard", temp_user, "--delete")
        status, _ = http("PROPFIND", dav(""), temp_user, password=temp_pw, headers={"Depth": "0"})
        check("after offboarding the same password is refused", status == 401, f"HTTP {status}")
        check("and they are gone from the directory and directory/users/",
              temp_user not in labctl("people") and not os.path.exists(f"directory/users/{temp_user}.json"))

    print("Backups")
    status, body = http("POST", f"http://{HOST}:9200/run")
    result = json.loads(body) if status in (200, 500) else {}
    check("a backup can be taken on demand and passes its test restore", status == 200 and result.get("ok"),
          f"HTTP {status} {body[:120]}")
    check("the test restore found every person in the directory backup", result.get("people", 0) >= 7,
          str(result.get("people")))
    wait_for("Prometheus sees the backup", lambda: any(float(x["value"][1]) > time.time() - 600
                                                      for x in prom("homelab_backup_last_success_timestamp_seconds")),
             timeout=45)

    print("Grafana: directory sign-in and roles")
    status, body = http("GET", f"http://{HOST}:3000/api/user", "scarter")
    check("IT admin (scarter) signs in as a Grafana admin", status == 200 and json.loads(body).get("isGrafanaAdmin"),
          f"HTTP {status}")
    status, body = http("GET", f"http://{HOST}:3000/api/user/orgs", "radams")
    check("management (radams) signs in as a viewer", status == 200 and json.loads(body)[0]["role"] == "Viewer",
          f"HTTP {status} {body[:80]}")
    status, _ = http("GET", f"http://{HOST}:3000/api/user", "mlopez")
    check("front desk (mlopez) can't open monitoring", status == 401, f"HTTP {status}")
    status, body = http("GET", f"http://{HOST}:3000/api/dashboards/uid/riverbend-homelab", "radams")
    check("the homelab dashboard is provisioned", status == 200, f"HTTP {status}")

    print("Monitoring sees the sign-ins")
    wait_for("Prometheus counted successful and failed sign-ins",
             lambda: (r := {x["metric"]["result"]: float(x["value"][1])
                            for x in prom("homelab_fileserver_logins_total")}).get("success", 0) > 0
             and r.get("bad_password", 0) > 0, timeout=45)

    if args.outage:
        print("Outage drill: stop the file server, wait for the alert email, start it again")
        before = json.loads(http("GET", f"http://{HOST}:8025/api/v1/messages")[1]).get("messages_count", 0)
        subprocess.run(["docker", "compose", "stop", "fileserver"], check=True, capture_output=True)
        try:
            wait_for("ServiceDown alert email arrived in the inbox", lambda: any(
                ("is down" in m["Subject"] or "ServiceDown" in m["Subject"]) for m in
                json.loads(http("GET", f"http://{HOST}:8025/api/v1/messages")[1])["messages"][: 10])
                and json.loads(http("GET", f"http://{HOST}:8025/api/v1/messages")[1])["messages_count"] > before,
                timeout=240, every=10)
        finally:
            subprocess.run(["docker", "compose", "start", "fileserver"], check=True, capture_output=True)
        wait_for("file server is back up", lambda: all(x["value"][1] == "1" for x in prom("probe_success")), timeout=90)

    if args.restore:
        print("Restore drill: delete a file, restore the shared files from the newest backup, read it back")
        drill = f"Management/restore-drill-{stamp}.txt"
        http("PUT", dav(drill), "radams", body=b"Budget numbers that must survive")
        http("POST", f"http://{HOST}:9200/run")
        status, _ = http("DELETE", dav(drill), "radams")
        check("the file is deleted (the accident)", status == 204 and http("GET", dav(drill), "radams")[0] == 404)
        started = time.time()
        subprocess.run([sys.executable, "scripts/restore.py", "latest", "--only", "files", "--yes"],
                       check=True, capture_output=True)
        wait_for("the file server is back after the restore",
                 lambda: http("GET", dav(drill), "radams")[0] == 200, timeout=90, every=2)
        status, body = http("GET", dav(drill), "radams")
        check(f"the file is back, unchanged ({time.time() - started:.0f}s from restore to readable)",
              body == "Budget numbers that must survive", body[:80])
        status, _ = http("PUT", dav(f"Front Desk/after-restore-{stamp}.txt"), "mlopez", body=b"x")
        check("and people can still save files (owners and permissions came back too)", status in (200, 201, 204),
              f"HTTP {status}")
        http("DELETE", dav(f"Front Desk/after-restore-{stamp}.txt"), "mlopez")
        http("DELETE", dav(drill), "radams")

    print(f"\n{'All checks passed.' if not failures else f'{failures} check(s) failed.'}")
    return failures


if __name__ == "__main__":
    sys.exit(main())
