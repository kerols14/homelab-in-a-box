"""
Unit tests for the auth bridge and the config files. They need no Docker and no LDAP server.

    pip install pytest ldap3
    python -m pytest -q
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "authbridge"))

from bridge import AuthError, Bridge, Config, Person, access_for, load_shares, make_handler, sftpgo_user  # noqa: E402

SHARES = load_shares(os.path.join(ROOT, "authbridge", "shares.toml"))
CONFIG = Config(ldap_url="ldap://test", base_dn="dc=riverbend,dc=lan", bind_dn="uid=svc", bind_password="x",
                shares=SHARES)
PEOPLE = {
    "mlopez": Person("mlopez", "Maria Lopez", "mlopez@riverbend.lan", ["front_desk"]),
    "radams": Person("radams", "Rachel Adams", "radams@riverbend.lan", ["management"]),
    "scarter": Person("scarter", "Sam Carter", "scarter@riverbend.lan", ["it_admins"]),
    "newhire": Person("newhire", "New Hire", "", []),
}


class FakeDirectory:
    def __init__(self, down=False):
        self.down = down

    def authenticate(self, username, password):
        if self.down:
            raise AuthError("directory_error")
        if username not in PEOPLE:
            raise AuthError("unknown_user")
        if password != "right":
            raise AuthError("bad_password")
        return PEOPLE[username]

    def healthy(self):
        return not self.down


def names(access):
    return {share.name: level for share, level in access.items()}


# ------------------------------------------------------------------------------ groups -> folders
def test_front_desk_gets_its_share_and_everyone():
    assert names(access_for(PEOPLE["mlopez"], CONFIG)) == {"Front Desk": "write", "Everyone": "write"}


def test_management_reads_front_desk_but_writes_only_its_own():
    assert names(access_for(PEOPLE["radams"], CONFIG)) == {
        "Front Desk": "read", "Management": "write", "Everyone": "write"}


def test_it_admins_write_everywhere():
    access = names(access_for(PEOPLE["scarter"], CONFIG))
    assert set(access) == {s.name for s in SHARES} and set(access.values()) == {"write"}


def test_someone_with_no_groups_only_gets_a_home_folder():
    user = sftpgo_user(PEOPLE["newhire"], CONFIG)
    assert user["virtual_folders"] == [] and user["permissions"] == {"/": ["*"]}


def test_sftpgo_user_shape():
    user = sftpgo_user(PEOPLE["radams"], CONFIG)
    assert user["username"] == "radams" and user["status"] == 1
    assert user["home_dir"] == "/srv/sftpgo/data/home/radams"
    assert user["permissions"]["/Front Desk"] == ["list", "download"]
    assert user["permissions"]["/Management"] == ["*"]
    folder = next(f for f in user["virtual_folders"] if f["virtual_path"] == "/Front Desk")
    assert folder == {"name": "front-desk", "mapped_path": "/srv/sftpgo/data/shares/front-desk",
                      "virtual_path": "/Front Desk"}
    assert "FTP" in user["filters"]["denied_protocols"]          # plain FTP sends passwords unencrypted


# ------------------------------------------------------------------------------ the auth hook
def auth(bridge, **request):
    return bridge.handle_auth(json.dumps(request).encode())


def test_good_password_returns_the_user_and_counts_it():
    bridge = Bridge(CONFIG, FakeDirectory())
    status, body = auth(bridge, username="MLopez", password="right", ip="10.0.0.5", protocol="DAV")
    assert status == 200 and body["username"] == "mlopez"            # user names are not case sensitive
    assert bridge.metrics.logins["success"] == 1


@pytest.mark.parametrize("request_, result", [
    ({"username": "mlopez", "password": "wrong"}, "bad_password"),
    ({"username": "ghost", "password": "right"}, "unknown_user"),
    ({"username": "mlopez", "password": ""}, "invalid_request"),      # public key sign-ins are not for the directory
    ({"username": "*)(uid=*", "password": "right"}, "invalid_request"),   # LDAP filter injection attempt
    ({"username": "", "password": "right"}, "invalid_request"),
])
def test_refusals_are_401_with_an_empty_user_and_are_counted(request_, result):
    bridge = Bridge(CONFIG, FakeDirectory())
    status, body = auth(bridge, **request_)
    assert status == 401 and body == {"username": ""}
    assert bridge.metrics.logins[result] == 1


def test_directory_outage_is_counted_separately():
    bridge = Bridge(CONFIG, FakeDirectory(down=True))
    assert auth(bridge, username="mlopez", password="right")[0] == 401
    assert bridge.metrics.logins["directory_error"] == 1


def test_garbage_body_is_refused():
    bridge = Bridge(CONFIG, FakeDirectory())
    assert bridge.handle_auth(b"not json")[0] == 401


# ------------------------------------------------------------------------------ over HTTP
@pytest.fixture()
def server():
    bridge = Bridge(CONFIG, FakeDirectory())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(bridge))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", bridge
    httpd.shutdown()


def call(url, data=None):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never via a proxy
    try:
        with opener.open(urllib.request.Request(url, data=data), timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_http_endpoints(server):
    url, _ = server
    status, body = call(url + "/auth", json.dumps({"username": "scarter", "password": "right"}).encode())
    assert status == 200 and json.loads(body)["username"] == "scarter"
    assert call(url + "/auth", json.dumps({"username": "scarter", "password": "no"}).encode())[0] == 401
    status, metrics = call(url + "/metrics")
    assert status == 200
    assert 'homelab_fileserver_logins_total{result="success"} 1' in metrics
    assert 'homelab_fileserver_logins_total{result="bad_password"} 1' in metrics
    assert call(url + "/healthz")[0] == 200
    assert call(url + "/nothing")[0] == 404


# ------------------------------------------------------------------------------ config files agree
def test_every_share_folder_is_created_by_the_file_server():
    with open(os.path.join(ROOT, "fileserver", "folders.json"), encoding="utf-8") as f:
        folders = {x["name"]: x["mapped_path"] for x in json.load(f)["folders"]}
    assert folders == {s.folder: f"/srv/sftpgo/data/shares/{s.folder}" for s in SHARES}


def read_json(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return json.load(f)


def directory_groups():
    return {read_json("directory", "groups", g)["name"] for g in os.listdir(os.path.join(ROOT, "directory", "groups"))}


def test_directory_people_belong_to_known_groups():
    groups = directory_groups() | {"lldap_strict_readonly", "lldap_admin"}
    for name in os.listdir(os.path.join(ROOT, "directory", "users")):
        person = read_json("directory", "users", name)
        assert person["id"] + ".json" == name
        assert set(person["groups"]) <= groups, name


def test_shares_only_name_real_groups():
    groups = directory_groups()
    for share in SHARES:
        assert set(share.write) | set(share.read) <= groups, share.name


def test_lookup_password_matches_env_example():
    with open(os.path.join(ROOT, "directory", "users", "svc_lookup.json"), encoding="utf-8") as f:
        password = json.load(f)["password"]
    with open(os.path.join(ROOT, ".env.example"), encoding="utf-8") as f:
        assert f"LOOKUP_SERVICE_PASSWORD={password}" in f.read()


def test_dashboard_is_valid_and_has_unique_panel_ids():
    with open(os.path.join(ROOT, "monitoring", "grafana", "dashboards", "homelab.json"), encoding="utf-8") as f:
        dash = json.load(f)
    ids = [p["id"] for p in dash["panels"]]
    assert dash["uid"] == "riverbend-homelab" and len(ids) == len(set(ids))


def test_bad_share_folder_names_are_rejected(tmp_path):
    bad = tmp_path / "shares.toml"
    bad.write_text('[[share]]\nname = "X"\nfolder = "../etc"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_shares(bad)
    assert tomllib.loads(bad.read_text(encoding="utf-8"))  # the file itself is valid TOML; the name is the problem
