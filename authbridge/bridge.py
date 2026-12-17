"""
Auth bridge: lets people sign in to the file server (SFTPGo) with their directory (LDAP) account.

SFTPGo calls POST /auth for every password sign-in. The bridge
  1. looks the person up in the directory with a read-only service account,
  2. checks the password by signing in to the directory as that person,
  3. turns their directory groups into file server folders and permissions (see shares.toml),
  4. answers with the SFTPGo user, or refuses.

It also serves GET /metrics for Prometheus (sign-ins by result, so Grafana can show them and an
alert can fire on password guessing) and GET /healthz.

Only the Python standard library and ldap3 are used.
"""
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tomllib

log = logging.getLogger("authbridge")

USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RESULTS = ("success", "bad_password", "unknown_user", "invalid_request", "directory_error")


# ------------------------------------------------------------------------------ configuration
@dataclass(frozen=True)
class Share:
    name: str                    # shown to people, e.g. "Front Desk"
    folder: str                  # on disk, e.g. "front-desk"
    write: tuple = ()            # groups that can change files
    read: tuple = ()             # groups that can only open files


@dataclass(frozen=True)
class Config:
    ldap_url: str
    base_dn: str
    bind_dn: str
    bind_password: str
    shares: tuple
    admin_group: str = "it_admins"
    data_root: str = "/srv/sftpgo/data"

    @property
    def people_dn(self):
        return "ou=people," + self.base_dn


def load_shares(path):
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    shares = []
    for s in raw.get("share", []):
        if not re.fullmatch(r"[a-z0-9-]+", s["folder"]):
            raise ValueError(f"share folder {s['folder']!r} must be lowercase letters, digits and dashes")
        shares.append(Share(s["name"], s["folder"], tuple(s.get("write", ())), tuple(s.get("read", ()))))
    return tuple(shares)


def config_from_env(env=os.environ):
    base_dn = env.get("LDAP_BASE_DN", "dc=riverbend,dc=lan")
    return Config(
        ldap_url=env.get("LDAP_URL", "ldap://directory:3890"),
        base_dn=base_dn,
        bind_dn=env.get("LDAP_BIND_DN", f"uid=svc_lookup,ou=people,{base_dn}"),
        bind_password=env["LDAP_BIND_PASSWORD"],
        shares=load_shares(env.get("SHARES_FILE", os.path.join(os.path.dirname(__file__), "shares.toml"))),
        admin_group=env.get("ADMIN_GROUP", "it_admins"),
        data_root=env.get("DATA_ROOT", "/srv/sftpgo/data"),
    )


# ------------------------------------------------------------------------------ the directory
@dataclass
class Person:
    uid: str
    display_name: str
    email: str
    groups: list = field(default_factory=list)


class AuthError(Exception):
    def __init__(self, result):
        super().__init__(result)
        self.result = result             # one of RESULTS


class LdapDirectory:
    """Looks people up and checks passwords against an LDAP server."""

    def __init__(self, config):
        self.config = config

    def _server(self):
        import ldap3
        # get_info=NONE: don't download the server's schema. LLDAP's schema is minimal, and ldap3
        # would otherwise refuse attribute names it can't find there.
        return ldap3.Server(self.config.ldap_url, connect_timeout=5, get_info=ldap3.NONE)

    def authenticate(self, username, password):
        import ldap3
        from ldap3.core.exceptions import LDAPException
        from ldap3.utils.conv import escape_filter_chars
        try:
            with ldap3.Connection(self._server(), self.config.bind_dn, self.config.bind_password,
                                  auto_bind=True, receive_timeout=5) as conn:
                conn.search(self.config.people_dn, f"(uid={escape_filter_chars(username)})",
                            attributes=["uid", "cn", "mail", "memberOf"])
                if len(conn.entries) != 1:
                    raise AuthError("unknown_user")
                entry = conn.entries[0]
            dn = entry.entry_dn
            # The real password check: sign in to the directory as this person.
            user_conn = ldap3.Connection(self._server(), dn, password, receive_timeout=5)
            if not user_conn.bind():
                raise AuthError("bad_password")
            user_conn.unbind()
        except LDAPException as e:
            log.error("directory error: %s", e)
            raise AuthError("directory_error") from e
        attrs = entry.entry_attributes_as_dict
        groups = [m.split(",", 1)[0].split("=", 1)[1] for m in attrs.get("memberOf", [])]
        first = lambda key: (attrs.get(key) or [""])[0]  # noqa: E731
        return Person(uid=first("uid") or username, display_name=first("cn") or username,
                      email=first("mail"), groups=sorted(groups))

    def healthy(self):
        import ldap3
        try:
            with ldap3.Connection(self._server(), self.config.bind_dn, self.config.bind_password,
                                  auto_bind=True, receive_timeout=3):
                return True
        except Exception:                # any failure means "not healthy"; the reason is in the logs
            log.exception("health check failed")
            return False


# ------------------------------------------------------------------------------ groups -> file server user
def access_for(person, config):
    """{share: "write" | "read"} for the shares this person can use."""
    access = {}
    admin = config.admin_group in person.groups
    for share in config.shares:
        if admin or set(person.groups) & set(share.write):
            access[share] = "write"
        elif set(person.groups) & set(share.read):
            access[share] = "read"
    return access


def sftpgo_user(person, config):
    """The SFTPGo user object for a person who signed in successfully."""
    full = ["*"]
    read_only = ["list", "download"]
    permissions = {"/": full}                                  # their own home folder
    folders = []
    for share, level in access_for(person, config).items():
        path = "/" + share.name
        permissions[path] = full if level == "write" else read_only
        folders.append({"name": share.folder, "mapped_path": f"{config.data_root}/shares/{share.folder}",
                        "virtual_path": path})
    return {
        "status": 1,
        "username": person.uid,
        "email": person.email,
        "description": f"{person.display_name} ({', '.join(person.groups) or 'no groups'}). Managed by the directory.",
        "home_dir": f"{config.data_root}/home/{person.uid}",
        "permissions": permissions,
        "virtual_folders": folders,
        "filters": {"denied_protocols": ["FTP"]},
        "additional_info": "Signed in through the directory auth bridge",
    }


# ------------------------------------------------------------------------------ metrics
class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.logins = {r: 0 for r in RESULTS}
        self.last_success = 0.0

    def count(self, result):
        with self.lock:
            self.logins[result] += 1
            if result == "success":
                self.last_success = time.time()

    def render(self):
        with self.lock:
            lines = ["# HELP homelab_fileserver_logins_total File server sign-in attempts, by result.",
                     "# TYPE homelab_fileserver_logins_total counter"]
            lines += [f'homelab_fileserver_logins_total{{result="{r}"}} {n}' for r, n in self.logins.items()]
            lines += ["# HELP homelab_fileserver_last_success_timestamp_seconds When someone last signed in.",
                      "# TYPE homelab_fileserver_last_success_timestamp_seconds gauge",
                      f"homelab_fileserver_last_success_timestamp_seconds {self.last_success}"]
        return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------ the HTTP service
class Bridge:
    def __init__(self, config, directory=None):
        self.config = config
        self.directory = directory or LdapDirectory(config)
        self.metrics = Metrics()

    def handle_auth(self, body):
        """Returns (http_status, response_dict) for one SFTPGo auth request."""
        try:
            request = json.loads(body or b"{}")
        except ValueError:
            request = {}
        username = str(request.get("username", "")).strip().lower()
        password = request.get("password") or ""
        where = f"ip={request.get('ip', '?')} protocol={request.get('protocol', '?')}"
        try:
            if not USERNAME.match(username) or not password:
                raise AuthError("invalid_request")     # only password sign-ins go through the directory
            person = self.directory.authenticate(username, password)
        except AuthError as e:
            self.metrics.count(e.result)
            log.warning("sign-in refused user=%s result=%s %s", username or "-", e.result, where)
            return 401, {"username": ""}
        self.metrics.count("success")
        log.info("sign-in ok user=%s groups=%s %s", person.uid, ",".join(person.groups), where)
        return 200, sftpgo_user(person, self.config)


def make_handler(bridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = "authbridge"

        def _send(self, status, body, content_type="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path != "/auth":
                return self._send(404, {"error": "not found"})
            length = min(int(self.headers.get("Content-Length") or 0), 65536)
            status, body = bridge.handle_auth(self.rfile.read(length))
            self._send(status, body)

        def do_GET(self):
            if self.path == "/metrics":
                return self._send(200, bridge.metrics.render(), "text/plain; version=0.0.4")
            if self.path == "/healthz":
                ok = bridge.directory.healthy()
                return self._send(200 if ok else 503, {"directory": "ok" if ok else "unreachable"})
            self._send(404, {"error": "not found"})

        def log_message(self, fmt, *args):     # sign-ins are logged by the bridge; skip access logs
            pass

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bridge = Bridge(config_from_env())
    port = int(os.environ.get("PORT", "8000"))
    log.info("auth bridge listening on :%d, %d shares", port, len(bridge.config.shares))
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(bridge)).serve_forever()


if __name__ == "__main__":
    main()
