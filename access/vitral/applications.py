"""Converge the applications that keep their files in Vitral, in Keto, to applications.json. Idempotent.

    Role:vitral/<profile>  members_user -> ServiceAccount:<client_id>

Git is the source of truth for the service accounts: one that is not in the list loses its profile. People
are never touched, they are managed in Vitral. The profiles are of Vitral too, so nothing is changed if one
of them does not exist. Changes are sent in a single transaction. Standard library only.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KETO_READ = os.environ["KETO_READ_URL"].rstrip("/")
KETO_WRITE = os.environ["KETO_WRITE_URL"].rstrip("/")

with open(os.environ.get("SETTINGS", "/config/applications.json")) as f:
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
    pending = [KETO_READ, KETO_WRITE]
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


def relations(**query):
    token = ""
    while True:
        params = urllib.parse.urlencode({**query, "page_size": 250, "page_token": token})
        page = call("GET", f"{KETO_READ}/relation-tuples?{params}")
        yield from page["relation_tuples"]
        token = page.get("next_page_token")
        if not token:
            return


def main():
    wait_until_ready()
    target = {(f"{APPLICATION}/{profile}", client) for client, profile in SETTINGS["profiles"].items()}

    # The profiles that let somebody enter
    uses = relations(namespace="Application", object=APPLICATION, relation="app.use")
    known = {(item.get("subject_set") or {}).get("object") for item in uses}
    missing = {role for role, _ in target} - known
    if missing:
        raise RuntimeError(f"there is no profile {', '.join(sorted(missing))} that lets enter: create it in Vitral")

    existing = set()
    for item in relations(namespace="Role", relation="members_user"):
        subject = item.get("subject_set") or {}
        if item["object"].startswith(APPLICATION + "/") and subject.get("namespace") == "ServiceAccount":
            existing.add((item["object"], subject["object"]))

    changes = [
        {"action": action, "relation_tuple": {
            "namespace": "Role",
            "object": role,
            "relation": "members_user",
            "subject_set": {"namespace": "ServiceAccount", "object": client, "relation": ""},
        }}
        for action, pairs in (("delete", existing - target), ("insert", target - existing))
        for role, client in sorted(pairs)
    ]
    if changes:
        call("PATCH", f"{KETO_WRITE}/admin/relation-tuples", changes)
    for change in changes:
        item = change["relation_tuple"]
        print(f"{change['action']}: {item['object']} {item['subject_set']['object']}")
    print(f"vitral applications: {len(target)} relations, {len(changes)} changes")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(1)
