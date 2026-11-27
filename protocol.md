# 资料协议

observations.ndjson 每行一条观测，seq 是连续的回放序号，at 是协议约定单位下的事件时间，device 是来源，kind 指明观测类型。ref 或 refs 只在类型约定给出时用来关联记录。除明示的设备独立时钟外，时间都按场地共同时间处理。

GET /observations?after=0&limit=16 返回游标之后的原始消息。GET /policy 读取现场设备与用途约定。POST /intents 收到包含 device、id、action 的结构时返回待交设备的传输凭据，实际作用另由设备观测确认。回放在进程关停时结束，不改输入资料。

每个教材锚点下的点码数对均为两个格点的掩码，零为实际空白，顺序即需触读的内容和注解。设备坐标从 1 起，reverse 表示布局旋转 180 度。显示请求记录 session、boot、rev、page、anchor 和 part。apply 回报物理格范围及实际点码，blank 是独立清除的物理回报，不能把收到的指令视为已应用。touch 必须携带实际设备关联和该次 revision。换板维持文本锚点，重用设备前需可证旧触点已清。按仓库的逻辑资料可生成不同尺寸物理分页。
