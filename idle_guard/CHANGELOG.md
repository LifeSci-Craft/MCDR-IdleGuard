# CHANGELOG

本插件所有值得一提的变更都记录在此。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

**本文件只保留最新一个版本的条目**，更早版本的记录见
[GitHub Releases](https://github.com/LifeSci-Craft/MCDR-IdleGuard/releases)。

---

## v1.2.4

### 修复

- **`!!ig confirm` 帮助悬停提示修复**：补传 `{seconds}` 参数，不再在游戏内显示原始占位符。
- **消除并发重复唤醒竞态**：`_do_wake_inner()` 获取 `action_lock` 后重新校验 `state` 与 `locked`，防止并发唤醒把已正常启动的服务端误判为 `OFFLINE`。
- **多实例归属与远端拒绝原因修正**：`live_views()` 仅对真实托管角色标注负责实例，不再把旁观节点标为 `role=watch` 子服的负责人；多节点远端操作优先采纳负责节点的拒绝原因，并仅缓存本机托管名而非过期对端总线地址。
- **快照缓存 TTL 与轮询周期对齐**：修复 `state_tick <= 0` 或较大值时缓存 TTL 与实际轮询间隔错配、快照频繁过期的问题。
- **总线与协议边界修复**：修复 `Bus.start()` 硬编码 IPv4 导致 IPv6 绑定失败、POSIX 下 `0.0.0.0` 缺少 `SO_REUSEADDR` 及停止时活跃连接计数减为负数的问题；统一 VarInt 5 字节上限与 32 位符号扩展；修复启动期停止事件竞态、超时未清 `action_in_progress` 与子进程回收问题。

### 性能与优化

- 已有有效对端快照的 `role=watch` 子服跳过重复本地 SLP 状态查询；`status_ping()` 默认跳过未使用的 `0x01` Ping/Pong 延迟往返。
- `Bus` 广播与连接处理改用复用线程池，大幅降低高频 OS 线程创建销毁开销。
- 日志热路径增加 ANSI / 关键字快速短路并合并 `busy_patterns` 正则；等待循环改用事件等待以加快重载退出。
- 抽取共享连接限流模块 `connlimit.py` 与原子 JSON 写入工具，清理死代码并补充回归测试。

### 打包与工程

- 打包器剥离类属性 docstring、启用 `compresslevel=9` 并去除包内 JSON 多余空白；移除多余的 `idle_guard/requirements.txt`，且不再将 `CHANGELOG.md` 打入 `.mcdr`（产物由 72,664 B 缩减至 72,205 B）。
- CI 为 Python 3.9 矩阵固定 `ubuntu-24.04`。

### 验证

- CI 单元与集成测试全部通过（Python 3.9 / 3.12 / 3.13，含最低 MCDR 2.13.0 与压测 smoke）。
- 变异检查 **9 条全部被抓**。
- 跨 MCDR 版本测试（**2.13.0 / 2.14.1 / 2.15.0 / 2.15.7 / 2.16.0**）全部通过。
- 产物按 `tools/build.py` 重建可复现，通过 `tools/check_artifact.py` 自检。
