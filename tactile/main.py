"""命令行入口：本地文件回放或接入正在运行的 bench.py 回放服务。

示例：
  python3 -m tactile.main --policy policy.json --scene observations.ndjson
  python3 bench.py --listen 8765 &
  python3 -m tactile.main --url http://127.0.0.1:8765
  python3 -m tactile.main --policy policy.json --scene scenes/class_b/observations.ndjson \
      --resume J1 --on loan
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .client import ReplayClient
from .runner import build_engine, build_engine_from_policy, render_report, replay_local, replay_remote


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, help="policy.json 路径（文件回放时必填）")
    parser.add_argument("--scene", type=Path, help="观测 ndjson 路径")
    parser.add_argument("--url", help="回放服务地址，如 http://127.0.0.1:8765")
    parser.add_argument("--resume", help="会话号：输出借板续读计划")
    parser.add_argument("--on", dest="on_device", help="续读所用的目标板")
    parser.add_argument("--trace", nargs=2, metavar=("PAGE", "ANCHOR"),
                        help="输出某文本锚点的逐格证据链")
    args = parser.parse_args()

    if args.url:
        client = ReplayClient(args.url)
        engine = build_engine_from_policy(client.policy())
        replay_remote(engine, args.url)
    else:
        if not args.policy or not args.scene:
            parser.error("文件回放需要 --policy 与 --scene；或改用 --url")
        engine = build_engine(args.policy)
        replay_local(engine, args.scene)

    print(render_report(engine))

    if args.trace:
        page, anchor = args.trace
        print("\n【文本锚点证据链】")
        for row in engine.anchor_trace(page, anchor):
            print(json.dumps(row, ensure_ascii=False))

    if args.resume and args.on_device:
        plan = engine.resume_plan(args.resume, args.on_device)
        print("\n【借板续读计划（仅含已确认锚点之后的内容）】")
        print(json.dumps(plan, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
