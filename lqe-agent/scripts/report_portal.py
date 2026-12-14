"""Serve the cloud workspace's archived LQE reports on its report preview port."""
from dataclasses import dataclass
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby
from pathlib import Path
from urllib.parse import quote, urlsplit
import hashlib
import shutil

ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Report:
    path: Path
    project: str
    pair: str
    title: str
    generated: datetime

    @property
    def url(self):
        key = hashlib.sha256(str(self.path.relative_to(ROOT)).encode()).hexdigest()
        return "/download/" + key


def reports():
    locations = [(p.parent.name, p) for p in (ROOT / "phrase-lqe-projects").glob("*/lqe")]
    locations.append(("未命名项目", ROOT / "LQE报告"))
    items = []
    for project, directory in locations:
        for path in directory.rglob("LQE_*.xlsx"):
            parts = path.relative_to(directory).parts
            if len(parts) not in (2, 3) or path.resolve() != path or not path.is_file():
                continue
            pair = parts[0]
            title, sep, stamp = path.stem[4:].rpartition("_" + pair + "_")
            if not sep or len(stamp) != 10:
                continue
            try:
                generated = datetime.strptime(stamp, "%y%m%d%H%M")
            except ValueError:
                continue
            items.append(Report(path, project, pair, title, generated))
    items.sort(key=lambda r: (r.generated, r.path), reverse=True)
    return sorted(items, key=lambda r: (r.project, r.pair))


def index(items):
    sections = []
    for project, group in groupby(items, key=lambda r: r.project):
        sections.append(f'<section><h2>{escape(project)}</h2>')
        for pair, entries in groupby(group, key=lambda r: r.pair):
            sections.append(f'<h3>{escape(pair.replace("-", " → ", 1))}</h3><ul>')
            for r in entries:
                sections.append(f'<li><time>{r.generated:%Y-%m-%d %H:%M}</time>'
                                f'<span>{escape(r.title)}</span><a href="{r.url}">下载 Excel</a></li>')
            sections.append('</ul>')
        sections.append('</section>')
    body = ''.join(sections) or '<p>暂无已归档报告。</p>'
    return ('''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>LQE 报告归档</title>
<style>*{box-sizing:border-box}body{margin:0;background:#f5f6f3;color:#192820;font:16px/1.6 system-ui,sans-serif}
main{max-width:1000px;margin:48px auto;padding:0 24px}h1{font-size:36px;margin:0}header p,time{color:#545f58}
section{background:white;border:1px solid #d8dfd9;padding:20px 24px;margin:20px 0;border-radius:12px}h2{margin:0}h3{font-size:15px;color:#456957}
ul{list-style:none;margin:0;padding:0}li{display:flex;align-items:baseline;gap:18px;padding:12px 0;border-top:1px solid #e1e6e1}
time{white-space:nowrap;font-variant-numeric:tabular-nums}li span{flex:1;overflow-wrap:anywhere}
a{color:#135940;white-space:nowrap}@media(max-width:640px){li{display:block}li span{display:block}}</style>
<main><header><h1>LQE 报告归档</h1><p>生成时间按北京时间显示</p></header>''' + body + '</main></html>').encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.serve(True)

    def do_HEAD(self):
        self.serve(False)

    def serve(self, send_body):
        route = urlsplit(self.path).path
        items = reports()
        if route == '/':
            data = index(items)
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            if send_body:
                self.wfile.write(data)
            return
        report = next((item for item in items if item.url == route), None)
        if report is None:
            self.send_error(404)
            return
        with report.path.open('rb') as src:
            self.send_response(200)
            self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(report.path.name))
            self.send_header('Content-Length', str(report.path.stat().st_size))
            self.end_headers()
            if send_body:
                shutil.copyfileobj(src, self.wfile)


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 3001), Handler).serve_forever()
