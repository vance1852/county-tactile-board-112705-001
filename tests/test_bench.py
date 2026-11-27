"""检查合成资料与回环消息。"""
import json
import threading
import unittest
from urllib.request import Request, urlopen

from bench import read_policy, read_rows, serve


class TestBench(unittest.TestCase):
    def test_round_trip(self):
        rows = read_rows()
        with serve(rows, 0) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            root = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(root + "/observations?after=2&limit=3", timeout=4) as response:
                    self.assertEqual(json.load(response), {"events": rows[2:5], "cursor": 5})
                with urlopen(root + "/policy", timeout=4) as response:
                    self.assertEqual(json.load(response), read_policy())
                payload = json.dumps({"device": rows[0]["device"], "id":"trace-1", "action":"probe"}).encode()
                with urlopen(Request(root + "/intents", data=payload), timeout=4) as response:
                    self.assertEqual(response.status, 202)
                    self.assertEqual(json.load(response)["receipt"], "transport")
            finally:
                server.shutdown()
                worker.join()

    def test_evidence_relationship(self):
        rows = read_rows()
        self.assertTrue(rows[7]['rev'] == rows[9]['rev'] and rows[12]['boot'] != rows[14]['boot'])
