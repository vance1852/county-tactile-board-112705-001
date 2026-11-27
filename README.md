# 共享触读板的实际点阵确认与续读

仓库提供合成的本地设备观测和回放程序。设备能力见 policy.json，原始记录和时钟约定见 [资料协议](protocol.md)。

使用 Python 3.11 标准库。项目根目录运行 python3 bench.py 浏览回放并检查行序。python3 -m unittest discover -s tests -v 用于核对资料关系和本机回放通道。python3 bench.py --listen 8765 在回环地址提供回放，--scene 可改用结构相同的记录。
