# 共享触读板的实际点阵确认与续读

仓库提供合成的本地设备观测和回放程序，并在此之上实现 `tactile/` 接入项目：把课堂页面、
触读板与教师端接在一起。**全程使用合成触点资料，不需要真实触读设备**，仅依赖 Python 3.11
标准库。

## 资料与回放

设备能力见 `policy.json`，原始记录和时钟约定见 [资料协议](protocol.md)。

- `python3 bench.py`：本地浏览回放并检查行序。
- `python3 bench.py --listen 8765`：在回环地址提供回放（`--scene` 可换用结构相同的记录）。
- `python3 -m unittest discover -s tests -v`：核对资料关系、回放通道与全部接入不变量。

## 接入项目结构（tactile/）

| 模块 | 职责 |
| --- | --- |
| `model.py` | 领域模型：设备能力、分页布局、证据、确认审计、隔离原因等枚举 |
| `material.py` | 解析教材与设备声明；按行列/装订方向/坏格/出厂空格生成物理分页 |
| `events.py` | ndjson 观测的结构校验，行/块回报展开（块可扫过坏格，掩码只对应可用格） |
| `engine.py` | 核心引擎：证据积累、boot fencing、确认账本、刷新冲突、续读计划、审计回溯 |
| `client.py` | 回放 HTTP 客户端；`/intents` 的 202 只当传输凭据，绝不视为显示成功 |
| `runner.py` | 文件/远程两种回放编排与课堂状态报告 |
| `main.py` | 命令行入口 |

## 关键语义如何落地

- **只有物理回报是证据**：`received` 与 `/intents` 凭据只登记不采信；`apply` 的点码、
  `blank` 的独立清除才进入版本证据。点码为 0 是“实际空白”，与“已下发但尚未刷新”严格区分。
- **设备回报决定同一次页面**：每个显示版本由 `(boot, rev)` 标识，触键必须携带同一 boot/rev；
  旧 boot 晚到消息、未登记 rev、旧修订版迟到回报一律隔离并留痕。
- **坏格与出厂空格不承载内容**：按设备声明从内容槽位剔除，缺失的格不会被字符空间顶替，
  也不会被报告为“已读到”；触键落在坏格直接拒收。
- **不确认自己没看到的内容**：触区处于待确认时，`confirm`/`next` 被拒，报告同时给出
  待确认触区与可继续阅读的前缀；整段未证实完不能跳到下一段。
- **新显示不静默改写学生位置**：覆盖未确认触区会产生显式刷新冲突；教师宣布翻页只更新
  课堂目标，学生确认光标保持不动。
- **换板续读**：只携带会话账本里最后确认的文本锚点；未确认旧格不随板转移，新使用者账本为空。
  重用设备前必须由 `blank` 证明旧触点已清，否则 `ready` 被拒。
- **可审计**：每次确认都记录设备、boot、rev、物理格、实际掩码与观测 seq，可用锚点证据链
  查清“一次确认来自哪台设备的哪版实际显示”。
- **跨尺寸/跨板边**：同一份逻辑教材按各板容量分页，注解可落在前后两次触读；reverse 装订
  按整块 180° 映射逻辑坐标。

## 用法

```bash
# 文件回放 + 状态报告
python3 -m tactile.main --policy policy.json --scene observations.ndjson

# 接入正在运行的回放服务
python3 bench.py --listen 8765 &
python3 -m tactile.main --url http://127.0.0.1:8765

# 查某文本锚点的逐格证据链
python3 -m tactile.main --policy policy.json --scene observations.ndjson --trace P1 start

# 借板续读计划（仅含已确认锚点之后的内容与下发意图）
python3 -m tactile.main --policy policy.json --scene observations.ndjson --resume J1 --on loan

# 课堂流程演示（独立合成流，作为接入其他板/页面的范例）
python3 demo.py
```

## 可重复接入其他板和页面

`scenes/class_b/` 是第二套结构相同的独立场景：不同行列、row/block 两种回报、reverse 装订、
出厂空格、实际空白、坏格触键、点码不符、覆盖冲突、陈旧 boot/rev、清除重用与跨板续读。

```bash
python3 -m tactile.main \
  --policy scenes/class_b/policy.json \
  --scene scenes/class_b/observations.ndjson \
  --resume J3 --on d2 --trace P3 start
```

新增板或页面时，只需提供同结构的 `policy.json`（设备行列、ack、orientation、bad、
factory_blank 与教材锚点掩码对）和 `observations.ndjson`，引擎与测试无需改动。
