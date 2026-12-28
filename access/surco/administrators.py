"""Give the first administrators of Surco their profile in Keto, from administrators.json. Idempotent.

    Application:surco     app.use, app.configure -> Role:surco/<profile>
    Resource:surco/<area> editors_role           -> Role:surco/<profile>
    Role:surco/<profile>  members_user           -> id of the identity

It only adds. The rest of the people, and what each profile gives, are managed in Surco: the profiles are written only
while there is none, and nobody loses one here. The profile of an administrator of the list does come back.

Administrators are declared by Kratos username. One without an account yet is picked up by a later run. Keto stores ids,
so the lookup must return one single, active identity whose username is exactly the declared one. Standard library only.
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

with open(os.environ.get("SETTINGS", "/config/administrators.json")) as f:
    SETTINGS = json.load(f)

APPLICATION = SETTINGS["application"]


def call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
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


def exists(item):
    query = {key: value for key, value in item.items() if key != "subject_set"}
    query.update({f"subject_set.{key}": value for key, value in item.get("subject_set", {}).items()})
    return bool(call("GET", f"{KETO_READ}/relation-tuples?{urllib.parse.urlencode(query)}")["relation_tuples"])


def has_profiles():
    token = ""
    while True:
        query = {"namespace": "Application", "object": APPLICATION, "page_size": 250, "page_token": token}
        page = call("GET", f"{KETO_READ}/relation-tuples?{urllib.parse.urlencode(query)}")
        for item in page["relation_tuples"]:
            subject = item.get("subject_set") or {}
            if subject.get("namespace") == "Role" and subject["object"].startswith(APPLICATION + "/"):
                return True
        token = page.get("next_page_token")
        if not token:
            return False


def gives(profile):
    settings = SETTINGS["profiles"][profile]
    role = {"namespace": "Role", "object": f"{APPLICATION}/{profile}", "relation": ""}
    for permission in ["use"] + (["configure"] if settings.get("configure") else []):
        yield {"namespace": "Application", "object": APPLICATION, "relation": f"app.{permission}", "subject_set": role}
    for area in settings.get("manage", []):
        yield {
            "namespace": "Resource",
            "object": f"{APPLICATION}/{area}",
            "relation": "editors_role",
            "subject_set": role,
        }


def identity_id(username):
    query = urllib.parse.urlencode({"credentials_identifier": username})
    found = call("GET", f"{KRATOS}/admin/identities?{query}")
    found = [i for i in found or [] if i["traits"].get("username") == username]
    if len(found) > 1:
        raise RuntimeError(f"administrator {username}: {len(found)} identities have this username, refusing to choose")
    if not found or found[0]["state"] != "active":
        print(f"administrator {username}: {'the account is not active' if found else 'no account yet'}, skipped")
        return None
    return found[0]["id"]


def main():
    wait_until_ready()
    profile = SETTINGS["administrators"]["profile"]
    wanted = [item for name in SETTINGS["profiles"] for item in gives(name)] if not has_profiles() else []

    # Whoever is in the list can always enter and administrate, even if the profile was changed in Surco
    wanted += [item for item in gives(profile) if item not in wanted]
    for username in SETTINGS["administrators"]["usernames"]:
        found = identity_id(username)
        if found:
            role = f"{APPLICATION}/{profile}"
            wanted.append({"namespace": "Role", "object": role, "relation": "members_user", "subject_id": found})

    # Keto does not prevent duplicates. In a single transaction, so nothing is left in the middle
    missing = [item for item in wanted if not exists(item)]
    if missing:
        changes = [{"action": "insert", "relation_tuple": item} for item in missing]
        call("PATCH", f"{KETO_WRITE}/admin/relation-tuples", changes)
    for item in missing:
        subject = item.get("subject_id") or item["subject_set"]["object"]
        print(f"insert: {item['namespace']}:{item['object']} {item['relation']} {subject}")
    print(f"{APPLICATION} administrators: {len(missing)} added")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(1)
