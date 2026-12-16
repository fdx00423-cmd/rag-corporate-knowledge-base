"""Local-only record/replay proxy for byte-level RAG regression, no auth persisted.

python eval/recording_proxy.py --port 19495 --store <private-work-dir> --mode record
Use the same store with --mode replay; request misses fail closed (HTTP 409).
"""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import requests


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--mode', choices=['record', 'replay'], required=True)
    parser.add_argument('--upstream', default='http://127.0.0.1:11434')
    args = parser.parse_args()
    args.store.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    offsets = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            canonical = json.dumps(json.loads(body), sort_keys=True, ensure_ascii=False, separators=(',', ':'))
            key = hashlib.sha256((self.path + '\n' + canonical).encode()).hexdigest()
            with lock:
                count = offsets.get(key, 0)
                offsets[key] = count + 1
            prefix = args.store / f'{key}-{count}'
            try:
                if args.mode == 'replay':
                    meta = json.loads(prefix.with_suffix('.json').read_text(encoding='utf-8'))
                    response = prefix.with_suffix('.bin').read_bytes()
                    self.send_response(meta['status'])
                    self.send_header('Content-Type', meta['content_type'])
                    self.end_headers()
                    self.wfile.write(response)
                else:
                    res = requests.post(args.upstream + self.path, data=body,
                                        headers={'Content-Type': 'application/json'}, stream=True, timeout=180)
                    self.send_response(res.status_code)
                    kind = res.headers.get('Content-Type', 'application/json')
                    self.send_header('Content-Type', kind)
                    self.end_headers()
                    pieces = []
                    for piece in res.iter_content(chunk_size=None):
                        pieces.append(piece)
                        self.wfile.write(piece)
                        self.wfile.flush()
                    prefix.with_suffix('.bin').write_bytes(b''.join(pieces))
                    prefix.with_suffix('.json').write_text(json.dumps(dict(path=self.path,request=json.loads(body),status=res.status_code,content_type=kind),ensure_ascii=False,indent=2),encoding='utf-8')
                    res.close()
            except FileNotFoundError:
                self.send_error(409, 'recorded request not found')
            except (requests.RequestException, BrokenPipeError):
                self.close_connection = True

    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
