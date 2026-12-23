"""Converge the permissions of the container registry in Keto to permissions.json. Idempotent.

    Resource:registry/<repository>  parents -> Resource:registry
    owners  (pull, push, delete)    owners_user  -> ServiceAccount:<client_id>
    editors (pull, push)            editors_user -> ServiceAccount:<client_id>
    viewers (pull)                  viewers_user -> ServiceAccount:<client_id>

"all" holds relations on the parent, Resource:registry: they apply to every repository. Git is the source of
truth: any other relation on these objects is removed. Changes are sent in a single transaction, so nobody
loses access in between. Standard library only.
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
RELATIONS = {"owners": "owners_user", "editors": "editors_user", "viewers": "viewers_user"}
ROOT = "registry"

with open(os.environ.get("SETTINGS", "/config/permissions.json")) as f:
    SETTINGS = json.load(f)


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


def wanted():
    """Set of (object, relation, subject namespace, subject object)."""
    tuples = set()

    def grant(obj, roles):
        for role, clients in roles.items():
            tuples.update((obj, RELATIONS[role], "ServiceAccount", client) for client in clients)

    grant(ROOT, SETTINGS["all"])
    for name, roles in SETTINGS["repositories"].items():
        tuples.add((f"{ROOT}/{name}", "parents", "Resource", ROOT))
        grant(f"{ROOT}/{name}", roles)
    return tuples


def current():
    """Every relation on the registry, as Keto returns it, by the same key as wanted()."""
    tuples, token = {}, ""
    while True:
        query = urllib.parse.urlencode({"namespace": "Resource", "page_size": 250, "page_token": token})
        page = call("GET", f"{KETO_READ}/relation-tuples?{query}")
        for item in page["relation_tuples"]:
            obj = item["object"]
            if obj != ROOT and not obj.startswith(ROOT + "/"):
                continue
            subject = item.get("subject_set")
            if subject and not subject.get("relation"):
                key = (obj, item["relation"], subject["namespace"], subject["object"])
            else:  # never written by this script: always removed
                key = (obj, item["relation"], json.dumps(subject), item.get("subject_id"))
            tuples[key] = item
        token = page.get("next_page_token")
        if not token:
            return tuples


def main():
    wait_until_ready()
    target, existing = wanted(), current()
    changes = [{"action": "delete", "relation_tuple": item} for key, item in existing.items() if key not in target]
    for obj, relation, namespace, subject in sorted(target - set(existing)):
        changes.append({"action": "insert", "relation_tuple": {
            "namespace": "Resource",
            "object": obj,
            "relation": relation,
            "subject_set": {"namespace": namespace, "object": subject, "relation": ""},
        }})
    if changes:
        call("PATCH", f"{KETO_WRITE}/admin/relation-tuples", changes)
    for change in changes:
        item = change["relation_tuple"]
        subject = item.get("subject_id") or item["subject_set"]["object"]
        print(f"{change['action']}: {item['object']} {item['relation']} {subject}")
    print(f"registry permissions: {len(target)} relations, {len(changes)} changes")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(1)
