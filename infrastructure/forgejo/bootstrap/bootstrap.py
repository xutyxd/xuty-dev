"""Converge Forgejo to settings.json through its API. Idempotent: safe to run again and again.

1. The organization exists, with the declared name and visibility.
2. Every machine user exists, restricted, with the password of SECRETS/users/<name>/password.
3. Every repository exists. A missing one is seeded once by migrating it from its "seed" URL (a
   plain copy, not a mirror): this is how a clean install gets its repositories back. Its Actions are
   on or off, it has the declared collaborators, and one Actions secret per file of
   SECRETS/actions/<repository>/.
4. Every repository with a "mirror" URL has a push mirror to it: Forgejo pushes each commit there.
   The mirror is a full copy: anything that only exists on the other side (tags included) is deleted.
   A GitHub token only reaches one owner: the account and token of an owner other than the default one
   are in SECRETS/mirrors/<owner>/ (username, token).
   Push mirrors to any other URL are removed, and the other side is left alone. With "mirror": null, all.
5. Every privileged user that already has an account (created on their first Ory login) is an
   administrator, unrestricted, can create repositories and is an owner of the organization. A user
   who never logged in is skipped and picked up by a later run.

Runs as the forgejo-admin machine account (HTTP Basic auth). Standard library only.
"""

import base64
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ["FORGEJO_URL"].rstrip("/")
API = BASE + "/api/v1"
AUTH = "Basic " + base64.b64encode(
    (os.environ["FORGEJO_USERNAME"] + ":" + os.environ["FORGEJO_PASSWORD"]).encode()
).decode()

with open(os.environ.get("SETTINGS", "/config/settings.json")) as f:
    SETTINGS = json.load(f)
SECRETS = pathlib.Path(os.environ.get("SECRETS", "/secrets"))
DOMAIN = os.environ["BASE_DOMAIN"]


def call(method, path, body=None, ok=(200, 201, 204), absent=(404,)):
    """Call the API. Returns (status, json) for expected statuses, raises otherwise."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", AUTH)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        if err.code in absent:
            return err.code, None
        detail = err.read().decode(errors="replace")[:500]
        raise RuntimeError(f"{method} {path} -> {err.code}: {detail}") from None


def wait_until_healthy():
    # Also covers the first seconds of a new pod, when the NetworkPolicy controller may still block it.
    last = None
    for _ in range(60):
        try:
            with urllib.request.urlopen(BASE + "/api/healthz", timeout=5) as resp:
                if resp.status == 200:
                    return
        except Exception as err:  # noqa: BLE001 - any failure means "not yet"
            last = err
        time.sleep(5)
    raise RuntimeError(f"Forgejo is not healthy: {last}")


def ensure_org():
    org = SETTINGS["org"]
    status, _ = call("GET", f"/orgs/{org['name']}")
    if status == 404:
        call("POST", "/orgs", {
            "username": org["name"],
            "full_name": org["full_name"],
            "visibility": org["visibility"],
        })
        print(f"org {org['name']}: created")
    else:
        call("PATCH", f"/orgs/{org['name']}", {
            "full_name": org["full_name"],
            "visibility": org["visibility"],
        })
        print(f"org {org['name']}: up to date")


def ensure_machine_users():
    for username in SETTINGS["machine_users"]:
        password = (SECRETS / "users" / username / "password").read_text().strip()
        status, user = call("GET", f"/users/{username}")
        if status == 404:
            call("POST", "/admin/users", {
                "username": username,
                "email": f"{username}@{DOMAIN}",
                "password": password,
                "must_change_password": False,
                "restricted": True,
                "visibility": "limited",
            })
            print(f"machine user {username}: created")
        elif user.get("source_id", 0) != 0:
            # Somebody took the name with an Ory login before this ran: never give it any access.
            raise RuntimeError(f"machine user {username} belongs to an external login, refusing to use it")
        else:
            call("PATCH", f"/admin/users/{username}", {
                "login_name": username,
                "source_id": 0,
                "password": password,
                "must_change_password": False,
                "restricted": True,
                "admin": False,
            })
            print(f"machine user {username}: up to date")


def ensure_repos():
    owner = SETTINGS["org"]["name"]
    for repo in SETTINGS["repos"]:
        status, _ = call("GET", f"/repos/{owner}/{repo['name']}")
        if status == 404:
            call("POST", "/repos/migrate", {
                "clone_addr": repo["seed"],
                "repo_owner": owner,
                "repo_name": repo["name"],
                "private": repo["private"],
                "mirror": False,
                "service": "git",
            })
            print(f"repo {owner}/{repo['name']}: seeded from {repo['seed']}")
        else:
            print(f"repo {owner}/{repo['name']}: exists")
        path = f"/repos/{owner}/{repo['name']}"
        call("PATCH", path, {"private": repo["private"], "has_actions": repo["actions"]})
        for username, permission in repo.get("collaborators", {}).items():
            call("PUT", f"{path}/collaborators/{username}", {"permission": permission}, absent=())
            print(f"repo {owner}/{repo['name']}: {username} can {permission}")
        folder = SECRETS / "actions" / repo["name"]
        # Kubernetes mounts a Secret with hidden "..data" entries next to its keys
        for file in sorted(folder.iterdir()) if folder.is_dir() else []:
            if not file.name.startswith("."):
                call("PUT", f"{path}/actions/secrets/{file.name}", {"data": file.read_text()}, absent=())
                print(f"repo {owner}/{repo['name']}: Actions secret {file.name} set")


def mirror_credentials(target):
    owner = urllib.parse.urlsplit(target).path.split("/")[1]
    folder = SECRETS / "mirrors" / owner
    if folder.is_dir():
        return (folder / "username").read_text().strip(), (folder / "token").read_text().strip()
    return os.environ["MIRROR_USERNAME"], os.environ["MIRROR_TOKEN"]


def ensure_push_mirrors():
    owner = SETTINGS["org"]["name"]
    for repo in SETTINGS["repos"]:
        target = repo["mirror"]
        path = f"/repos/{owner}/{repo['name']}"
        _, mirrors = call("GET", f"{path}/push_mirrors", absent=())
        for mirror in mirrors or []:
            if mirror["remote_address"] != target:
                call("DELETE", f"{path}/push_mirrors/{mirror['remote_name']}")
                print(f"mirror {mirror['remote_address']}: not declared, removed")
        if not target:
            continue
        _, info = call("GET", path, absent=())
        if info["empty"]:
            # Mirroring an empty repository would delete everything on the other side.
            print(f"mirror {target}: {owner}/{repo['name']} is empty, skipped")
            continue
        healthy = False
        for mirror in mirrors or []:
            if mirror["remote_address"] != target:
                continue
            if mirror["last_error"] or healthy:
                # The API cannot update credentials: recreate it, which picks up a rotated token.
                print(f"mirror {target}: removing it, last error: {mirror['last_error'] or 'duplicate'}")
                call("DELETE", f"{path}/push_mirrors/{mirror['remote_name']}")
            else:
                healthy = True
        if healthy:
            print(f"mirror {target}: up to date")
            continue
        username, token = mirror_credentials(target)
        call("POST", f"{path}/push_mirrors", {
            "remote_address": target,
            "remote_username": username,
            "remote_password": token,
            "interval": "8h0m0s",
            "sync_on_commit": True,
        }, absent=())
        call("POST", f"{path}/push_mirrors-sync", absent=())
        print(f"mirror {target}: created, first sync requested")


def owners_team_id():
    org = SETTINGS["org"]["name"]
    _, teams = call("GET", f"/orgs/{org}/teams")
    for team in teams:
        if team["name"] == "Owners":
            return team["id"]
    raise RuntimeError(f"org {org} has no Owners team")


def ensure_privileged_users():
    team = owners_team_id()
    for username in SETTINGS["privileged_users"]:
        status, user = call("GET", f"/users/{username}")
        if status == 404:
            print(f"user {username}: no account yet (first Ory login pending), skipped")
            continue
        edit = {
            "admin": True,
            "restricted": False,
            "max_repo_creation": -1,
            # The edit endpoint wants the authentication source of the account back unchanged.
            "login_name": user.get("login_name") or username,
            "source_id": user.get("source_id", 0),
        }
        call("PATCH", f"/admin/users/{username}", edit)
        call("PUT", f"/teams/{team}/members/{username}")
        print(f"user {username}: admin, unrestricted, owner of {SETTINGS['org']['name']}")


def main():
    wait_until_healthy()
    ensure_org()
    ensure_machine_users()
    ensure_repos()
    ensure_privileged_users()
    ensure_push_mirrors()  # last: a GitHub problem must not block the rest


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(1)
