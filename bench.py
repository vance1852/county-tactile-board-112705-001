"""以原始顺序回放本机的合成设备观测。"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent


def read_rows(path=None):
    path = path or ROOT / "observations.ndjson"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    for i, row in enumerate(rows, 1):
        if row["seq"] != i or not row["kind"] or not row["device"]:
            raise ValueError("观测序号或来源无效")
    return rows


def read_policy():
    return json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))


def serve(rows, port):
    policy = read_policy()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/policy":
                self.reply(200, policy)
            elif url.path == "/observations":
                try:
                    params = parse_qs(url.query)
                    after = int(params.get("after", [0])[0])
                    limit = int(params.get("limit", [16])[0])
                    if after < 0 or not 1 <= limit <= 100:
                        raise ValueError
                except ValueError:
                    self.reply(400, {"error": "游标或页长无效"})
                    return
                page = rows[after:after + limit]
                self.reply(200, {"events": page, "cursor": page[-1]["seq"] if page else after})
            else:
                self.reply(404, {"error": "路径不存在"})

        def do_POST(self):
            if self.path != "/intents":
                self.reply(404, {"error": "路径不存在"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16384:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                if not all(isinstance(data[k], str) and data[k] for k in ("device","id","action")):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self.reply(400, {"error": "设备命令格式无效"})
                return
            self.reply(202, {"device": data["device"], "id": data["id"], "receipt": "transport"})

        def log_message(self, fmt, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scene", type=Path)
    parser.add_argument("--listen", type=int)
    cli = parser.parse_args()
    rows = read_rows(cli.scene)
    if cli.listen is None:
        print(f"已读取 {len(rows)} 条原始观测，来自 {len({r['device'] for r in rows})} 类端点")
        return
    with serve(rows, cli.listen) as server:
        print(f"监听 127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
