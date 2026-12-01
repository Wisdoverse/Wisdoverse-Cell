"""Serve synthetic GitLab revisions and content on loopback."""

from contextlib import contextmanager


@contextmanager
def serve_gitlab_source(*, delivery_children=()):
    import hashlib
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Lock, Thread
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit

    base, passing, failing, outside = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    source_path = "agents/dev_agent/app.py"
    delivery_revisions = {f"dev/wp-{wp_id}": f"{wp_id:040x}" for wp_id in delivery_children}
    pushed_branches = set()
    merge_requests = {}
    lock = Lock()
    blobs = {}
    requests = []
    fault = {"kind": ""}

    def tree(app, docs=b"original"):
        def entry(path, content=None):
            if content is None:
                return {"path": path, "mode": "040000", "type": "tree", "id": "0" * 40}
            oid = hashlib.sha1(
                b"blob %d\0" % len(content) + content, usedforsecurity=False
            ).hexdigest()
            blobs[oid] = content
            return {"path": path, "mode": "100644", "type": "blob", "id": oid}

        return [
            entry("README.md", docs),
            entry("agents"),
            entry("agents/dev_agent"),
            entry(source_path, app),
            entry("agents/dev_agent/helpers.py", b"SENTINEL = 1\n"),
            entry("agents/dev_agent/helpers"),
            entry("agents/dev_agent/helpers/parser.py", b"SENTINEL = 2\n"),
            entry("agents/dev_agent/ruff.toml", b'lint.ignore = ["F"]\n'),
            entry("agents/dev_agent/tests"),
            entry("agents/dev_agent/tests/__init__.py", b""),
            entry("shared"),
            entry("shared/pinned_fixture.py", b"sentinel = 1\n"),
        ]

    trees = {
        base: tree(b"result = 1\n"),
        passing: tree(
            b"from shared.pinned_fixture import sentinel\n"
            b"result = sentinel\n"
            b'raise RuntimeError("The acceptance runner must never execute this file.")\n'
        ),
        failing: tree(b"missing_variable\n"),
        outside: tree(b"result = 7\n", b"changed outside scope"),
    }

    for wp_id, revision in zip(delivery_children, delivery_revisions.values(), strict=True):
        trees[revision] = tree(f"result = {wp_id}\n".encode())

    def push_branch(wp_id):
        branch = f"dev/wp-{wp_id}"
        if branch not in delivery_revisions:
            raise ValueError("The fixture only writes published delivery children")
        with lock:
            pushed_branches.add(branch)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/api/v4/projects/42/merge_requests" or not delivery_revisions:
                self.send_error(404)
                return
            if self.headers.get("PRIVATE-TOKEN") != "synthetic":
                self.send_error(401)
                return
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            branch = data.get("source_branch")
            with lock:
                if branch not in pushed_branches or data.get("target_branch") != "main" or branch in merge_requests:
                    self.send_error(409)
                    return
                iid = len(merge_requests) + 1
                row = {"iid": iid, "web_url": f"https://gitlab.example.test/merge_requests/{iid}"}
                merge_requests[branch] = row
            self.respond(json.dumps(row).encode())

        def do_GET(self):
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            requests.append((path.path, query))
            assert self.headers["PRIVATE-TOKEN"] == "synthetic"
            route = path.path.removeprefix("/api/v4/projects/42/")
            kind = fault["kind"]
            if kind == "connection-closed":
                self.close_connection = True
                return
            if kind.startswith("http-"):
                self.send_error(int(kind.removeprefix("http-")))
                return
            if route == "merge_requests" and delivery_revisions:
                branch = query.get("source_branch", [None])[0]
                with lock:
                    mr = merge_requests.get(branch)
                self.respond(json.dumps([mr] if mr else []).encode())
                return
            if route.startswith("merge_requests/"):
                iid = int(route.split("/")[-1])
                source_branch = "dev/wp-42"
                if delivery_revisions:
                    with lock:
                        source_branch = next((name for name, row in merge_requests.items() if row["iid"] == iid), None)
                    if source_branch is None:
                        self.send_error(404)
                        return
                    revision = delivery_revisions[source_branch]
                else:
                    revision = {1: passing, 2: failing, 3: outside}[iid]
                payload = {
                    "iid": iid,
                    "project_id": 42,
                    "source_project_id": 43 if kind in {"fork", "fork-missing-base"} else 42,
                    "target_project_id": 42,
                    "source_branch": source_branch,
                    "target_branch": "main",
                    "state": "closed" if kind == "closed-missing-base" else "opened",
                    "sha": base if kind in {"head-mismatch", "head-mismatch-missing-base"} else revision,
                    "diff_refs": {"base_sha": base, "head_sha": revision},
                }
                if kind == "missing-refs":
                    payload.pop("diff_refs")
                elif kind == "malformed-refs":
                    payload["diff_refs"] = []
                elif kind == "malformed-base":
                    payload["diff_refs"]["base_sha"] = "invalid"
                elif kind in {"missing-head", "missing-diff-head"}:
                    if kind == "missing-head":
                        payload["sha"] = ""
                    payload["diff_refs"]["head_sha"] = None
                elif kind.endswith("missing-base"):
                    payload["diff_refs"].pop("base_sha")
                elif kind in {"late-unavailable", "late-mismatch"} and sum(
                    request_path == path.path for request_path, _ in requests
                ) > 1:
                    if kind == "late-unavailable":
                        payload["diff_refs"] = None
                    else:
                        payload["sha"] = failing
                        payload["diff_refs"]["head_sha"] = failing
                body = json.dumps(payload).encode()
            elif route == "repository/tree":
                body = json.dumps(trees[query["ref"][0]]).encode()
            elif route.startswith("repository/blobs/") and route.endswith("/raw"):
                if fault["kind"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/outside")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = blobs[route.split("/")[-2]]
                if fault["kind"] == "incomplete":
                    body += b"!"
            else:
                self.send_error(404)
                return
            content_type = "application/octet-stream" if route.endswith("/raw") else "application/json"
            self.respond(body, content_type=content_type)

        def respond(self, body, *, content_type="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(
            url=f"http://127.0.0.1:{server.server_port}/api/v4",
            base=base, passing=passing, failing=failing, outside=outside,
            source_path=source_path, requests=requests, fault=fault, push_branch=push_branch,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
