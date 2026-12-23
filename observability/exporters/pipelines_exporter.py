"""Publish the last pipelines of every public repository of Forgejo as metrics.

Forgejo does not have metrics about Actions. This asks its API, without any account, each time
VictoriaMetrics visits it:

  forgejo_pipeline_started_timestamp_seconds{repository, workflow, run, title, event, status, url}
  forgejo_pipeline_duration_seconds{...}        only finished ones
  forgejo_pipelines_up                          0 if Forgejo does not answer
"""

import datetime
import http.server
import json
import os
import urllib.parse
import urllib.request

FORGEJO = os.environ["FORGEJO_URL"]
RUNS = 20  # per repository


def get(path, **query):
    url = f"{FORGEJO}/api/v1/{path}?{urllib.parse.urlencode(query)}"
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def timestamp(value):
    seconds = datetime.datetime.fromisoformat(value).timestamp() if value else 0
    return max(seconds, 0)  # Forgejo sends the year 1 for "not yet"


def labels(**values):
    def escape(value):
        return str(value).replace("\\", "\\\\").replace("\n", " ").replace('"', '\\"')

    return ",".join(f'{name}="{escape(value)}"' for name, value in values.items())


def collect():
    started, duration = [], []
    for repository in get("repos/search", limit=50)["data"]:
        if not repository["has_actions"]:
            continue
        name = repository["full_name"]
        for run in get(f"repos/{name}/actions/runs", limit=RUNS)["workflow_runs"] or []:
            series = labels(
                repository=name, workflow=run["workflow_id"], run=run["index_in_repo"],
                title=run["title"][:120], event=run["event"], status=run["status"], url=run["html_url"],
            )
            begin, end = timestamp(run["started"]), timestamp(run["stopped"])
            started.append(f"forgejo_pipeline_started_timestamp_seconds{{{series}}} {begin or timestamp(run['created'])}")
            if end:
                duration.append(f"forgejo_pipeline_duration_seconds{{{series}}} {end - begin}")
    return [
        "# TYPE forgejo_pipeline_started_timestamp_seconds gauge", *started,
        "# TYPE forgejo_pipeline_duration_seconds gauge", *duration,
    ]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        lines = []
        if self.path == "/metrics":
            try:
                lines, up = collect(), 1
            except (OSError, ValueError, KeyError) as err:
                print(f"Forgejo: {err!r}", flush=True)
                up = 0
            lines += ["# TYPE forgejo_pipelines_up gauge", f"forgejo_pipelines_up {up}"]
        body = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, *_):
        pass


http.server.ThreadingHTTPServer(("", 9000), Handler).serve_forever()
