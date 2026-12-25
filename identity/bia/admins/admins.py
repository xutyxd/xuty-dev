"""Converge the administrators of Bia in Keto to admins.json. Idempotent.

    Application:<application>#app.configure -> Role:<role> -> members_user (id of the identity)

Admins are declared by Kratos username. One without an account yet is skipped and picked up by a later
run. Git is the source of truth: a direct member of the role that is not in the list is removed, even if
it was added from the panel.

Keto stores ids, not usernames: it is the lookup that decides who becomes an administrator. It must
return one single, active identity whose username is exactly the declared one. Standard library only.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KRATOS = os.environ["KRATOS_ADMIN_URL"].rstrip("/")
KETO_READ = os.environ["KETO_READ_URL"].rstrip("/")
KETO_WRITE = os.environ["KETO_WRITE_URL"].rstrip("/")

with open(os.environ.get("SETTINGS", "/config/admins.json")) as f:
    SETTINGS = json.load(f)

ROLE = {"namespace": "Role", "object": SETTINGS["role"], "relation": "members_user"}
GRANT = {"namespace": "Application", "object": SETTINGS["application"], "relation": "app.configure"}


def call(method, url, query=None, body=None):
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:500]
        raise RuntimeError(f"{method} {url} -> {err.code}: {detail}") from None


def wait_until_ready():
    # Also covers the first seconds of a new pod, when the NetworkPolicy controller may still block it.
    pending = [KRATOS, KETO_READ, KETO_WRITE]
    last = None
    for _ in range(24):
        try:
            while pending:
                with urllib.request.urlopen(pending[0] + "/health/ready", timeout=5):
                    pending.pop(0)
            return
        except Exception as err:  # noqa: BLE001 - any failure means "not yet"
            last = err
        time.sleep(5)
    raise RuntimeError(f"{pending[0]} is not ready: {last}")


def identity_id(username):
    found = call("GET", f"{KRATOS}/admin/identities", {"credentials_identifier": username})
    found = [i for i in found or [] if i["traits"].get("username") == username]
    if len(found) > 1:
        raise RuntimeError(f"admin {username}: {len(found)} identities have this username, refusing to choose")
    if not found:
        print(f"admin {username}: no account yet, skipped")
        return None
    if found[0]["state"] != "active":
        print(f"admin {username}: the account is not active, skipped")
        return None
    return found[0]["id"]


def tuples(query):
    found, token = [], ""
    while True:
        page = call("GET", f"{KETO_READ}/relation-tuples", {**query, "page_size": 100, "page_token": token})
        found += page["relation_tuples"]
        token = page.get("next_page_token")
        if not token:
            return found


def converge_grant():
    """The role can configure the application, with exactly one tuple."""
    subject = {"namespace": "Role", "object": SETTINGS["role"], "relation": ""}
    query = {**GRANT, **{f"subject_set.{key}": value for key, value in subject.items()}}
    copies = len(tuples(query))
    if copies == 1:
        return
    if copies:
        # DELETE removes every copy. Not in a single PATCH with the insert: Keto deletes last, so none would
        # be left. If the PUT fails, the next run finds no tuple and writes it.
        call("DELETE", f"{KETO_WRITE}/admin/relation-tuples", query)
    call("PUT", f"{KETO_WRITE}/admin/relation-tuples", body={**GRANT, "subject_set": subject})
    print(f"role {SETTINGS['role']}: " + (f"{copies} copies of its grant, left one" if copies else "granted"))


def main():
    wait_until_ready()

    wanted = {}
    for username in SETTINGS["admins"]:
        found = identity_id(username)
        if found:
            wanted[found] = username

    # Keto does not prevent duplicates: every PUT adds a copy, so only what is missing is written
    converge_grant()

    members = {t["subject_id"] for t in tuples(ROLE) if t.get("subject_id")}
    for member, username in wanted.items():
        if member not in members:
            call("PUT", f"{KETO_WRITE}/admin/relation-tuples", body={**ROLE, "subject_id": member})
        print(f"admin {username} ({member}): {'up to date' if member in members else 'granted'}")
    for member in members - set(wanted):
        call("DELETE", f"{KETO_WRITE}/admin/relation-tuples", {**ROLE, "subject_id": member})
        print(f"{member}: not in the list, revoked")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(1)
