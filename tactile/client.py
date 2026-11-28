"""回放客户端：从 bench.py 提供的本地 HTTP 通道拉取合成观测、投递显示意图。

/intents 的 202 只是“传输凭据”，实际是否生效完全由后续设备观测证实，
客户端绝不把它当作显示成功。
"""
from __future__ import annotations

import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .events import Observation


class ReplayClient:
    def __init__(self, base_url: str, timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get_json(self, path: str) -> dict:
        with urlopen(self.base_url + path, timeout=self.timeout) as response:
            return json.load(response)

    def policy(self) -> dict:
        return self._get_json("/policy")

    def fetch_batch(self, after: int, limit: int = 16) -> tuple[list[Observation], int]:
        query = urlencode({"after": after, "limit": limit})
        payload = self._get_json(f"/observations?{query}")
        events = [
            Observation(
                seq=row["seq"], at=row.get("at", 0),
                device=row["device"], kind=row["kind"], raw=row,
            )
            for row in payload["events"]
        ]
        return events, int(payload["cursor"])

    def stream(self, limit: int = 16):
        """游标式按 seq 顺序产出全部观测。"""
        cursor = 0
        while True:
            events, cursor = self.fetch_batch(cursor, limit)
            if not events:
                return
            for event in events:
                yield event

    def post_intent(self, device: str, intent_id: str, action: str, **extra) -> dict:
        body = {"device": device, "id": intent_id, "action": action, **extra}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = Request(self.base_url + "/intents", data=data,
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=self.timeout) as response:
            receipt = json.load(response)
        receipt["note"] = "仅为传输凭据，不构成显示证据"
        return receipt
