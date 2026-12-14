"""Local synthetic TMS for entry-point tests. No credentials or external requests."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import urlsplit, parse_qs

JOBS = {"jobExample": ("Tutorial-UI.xlsx", 2), "jobLarge": ("Large.xlsx", 83), "jobOther": ("Other.xlsx", 2)}
PROJECT = "projectExample"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, data, status=200):
        if isinstance(data, bytes):
            kind = "application/xml"
        else:
            data = json.dumps(data).encode()
            kind = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self, method):
        path = urlsplit(self.path).path
        if self.headers.get("Authorization") != "ApiToken local-fixture":
            return self.send({}, 401)
        if path.endswith("/auth/whoAmI"):
            return self.send({"user": {"uid": "fixture-user", "role": "LINGUIST"}, "organization": {"uid": "fixture-org"}})
        project = {"uid": PROJECT, "name": "Synthetic UI"}
        if path.endswith("/users/fixture-user/jobs"):
            return self.send({"content": [{"uid": uid, "project": project} for uid in JOBS], "totalPages": 1})
        if path.endswith("/projects"):
            return self.send({"content": [project], "totalPages": 1})
        base = "/projects/" + PROJECT
        if path.endswith(base):
            return self.send(project)
        if path.endswith(base + "/jobs"):
            if "/v2/" not in path:
                return self.send({}, 404)
            return self.send({"content": [{"uid": uid} for uid in JOBS], "totalPages": 1})
        uid = path.split("/")[-1]
        if uid in JOBS and path.endswith(base + "/jobs/" + uid):
            return self.send({"uid": uid, "project": project, "sourceLang": "en", "targetLang": "ru",
                              "filename": JOBS[uid][0], "dateCreated":"2025-10-10T12:00:00Z"})
        if method == "POST" and path.endswith(base + "/jobs/bilingualFile"):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if set(body) != {"jobs"} or parse_qs(urlsplit(self.path).query).get("format") != ["MXLF"]:
                return self.send({}, 400)
            uid = body["jobs"][0]["uid"]
            rows = []
            for i in range(1, JOBS[uid][1]+1):
                src, tgt = ("Do not open the gate.", "Откройте ворота.") if i == 1 else ("Close the window.", "Закройте окно.")
                if i > 2:
                    src, tgt = "Slot %d" % i, "Ячейка %d" % i
                rows.append('<trans-unit id="seg-%d"><source>%s</source><target>%s</target></trans-unit>' % (i, src, tgt))
            return self.send(("<xliff><file><body>" + "".join(rows) + "</body></file></xliff>").encode())
        if path.endswith(("/segments", "/conversations", "/qualityAssurances/run")):
            return self.send({})
        return self.send({}, 404)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("port", type=int)
    args = ap.parse_args()
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
