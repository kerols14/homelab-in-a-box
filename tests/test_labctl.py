"""
Unit tests for labctl's access logic and access review. No Docker needed.
The most important one checks labctl reports exactly what the auth bridge grants.
"""
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "authbridge"))

import labctl  # noqa: E402
from bridge import Config, Person  # noqa: E402
from bridge import access_for as bridge_access  # noqa: E402
from bridge import load_shares as bridge_shares  # noqa: E402

SHARES = labctl.load_shares()
ROLES = labctl.load_grafana_roles()
GROUPS = [[], ["front_desk"], ["clinical"], ["management"], ["it_admins"], ["front_desk", "management"],
          ["clinical", "front_desk"], ["unknown_group"]]


def person(uid, groups, name=None):
    return {"id": uid, "displayName": name or uid.title(),
            "groups": [{"id": i, "displayName": g} for i, g in enumerate(groups)]}


@pytest.mark.parametrize("groups", GROUPS)
def test_labctl_reports_exactly_what_the_auth_bridge_grants(groups):
    config = Config("ldap://x", "dc=x", "uid=x", "x", bridge_shares(os.path.join(ROOT, "authbridge", "shares.toml")))
    granted = {share.name: level for share, level in bridge_access(Person("x", "X", "", groups), config).items()}
    reported = {name: level for name, (level, _) in labctl.access_for(groups, SHARES).items()}
    assert reported == granted


def test_grafana_roles_come_from_ldap_toml():
    assert labctl.grafana_role(["it_admins"], ROLES)[0].startswith("Admin")
    assert labctl.grafana_role(["management"], ROLES)[0] == "Viewer"
    assert labctl.grafana_role(["front_desk"], ROLES)[0] is None


def test_temporary_password_is_readable_and_long_enough():
    seen = {labctl.temporary_password() for _ in range(50)}
    assert len(seen) == 50
    for pw in seen:
        assert re.fullmatch(r"([A-Z][a-z]+-){3}\d{4}", pw) and len(pw) >= 16


def test_access_review_lists_everyone_and_flags_problems():
    people = [person("admin", ["lldap_admin"]), person("svc_lookup", ["lldap_strict_readonly"]),
              person("mlopez", ["front_desk"]), person("radams", ["management"]),
              person("a1", ["it_admins"]), person("a2", ["it_admins"]), person("a3", ["it_admins"]),
              person("leaver", []), person("handmade", ["clinical"])]
    text = labctl.build_review(people, SHARES, ROLES, managed_ids={"mlopez", "radams", "a1", "a2", "a3", "leaver"},
                               today="2026-12-16")
    assert text.startswith("# Access review, 2026-12-16")
    assert "| Front Desk | mlopez, a1, a2, a3 | radams |" in text
    assert "admin " not in text and "svc_lookup" not in text  # system accounts are not staff
    assert "3 people are IT admins" in text
    assert "leaver is in no groups" in text
    assert "handmade was created by hand" in text


def test_clean_review_says_so():
    text = labctl.build_review([person("mlopez", ["front_desk"])], SHARES, ROLES, managed_ids={"mlopez"})
    assert "- Nothing to fix." in text


def test_onboarding_refuses_bad_usernames():
    for bad in ["Tom", "tom nguyen", "*)(uid=*", "-tom", ""]:
        assert not labctl.USERNAME.match(bad)
