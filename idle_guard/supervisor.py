"""
调度核心：侦察玩家数、空闲休眠、按需唤醒、跨服通知

状态机（每个由本实例负责的子服一个 ManagedServer）：

        启动完成                    空闲超时 / !!ig sleep
  STARTING ──► RUNNING ──────────────────────► STOPPING ──► SLEEPING
      ▲            ▲                                          │
      │            └────────── 假服务端收到连接尝试 ◄──────────┘
      │                          （或 !!ig wake）
      └── 启动失败 / 超时 ──────────────────────────────────► SLEEPING（回退，等下一次尝试）

- RUNNING：真实服务端在跑；用 MCDR 事件精确统计本服玩家（role=self）
- SLEEPING：真实服务端已停；假服务端顶替端口，负责"劝退 + 触发唤醒"
- 空闲判定采用双信号（MCDR 事件 + 状态查询），两者不一致时宁可不休眠
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Set, Tuple

from mcdreforged.api.types import PluginServerInterface

from . import i18n
from . import velocity as velocity_module
from .bus import Bus, parse_address
from .config import (
    BUS_TOKEN_PLACEHOLDER_PREFIX, FAKE_SERVER_BIND, LEGACY_BUS_TOKEN, VALID_ROLES, Config,
    ServerEntry, default_servers, sanitize_numbers,
)
from .mcproto import PingResult, bind_error, port_open, status_ping
from .remote import RemoteMixin
from .takeover import TakeoverMixin
from .models import (
    MANAGED_ROLES, MAX_SOUND_ID_LENGTH, STALE_PLAYER_SECONDS, ManagedServer, PendingAction,
    ServerView, StartupSample, State, _parse_startup_sample, safe_player_name, safe_sound_id,
)
from .stats import Stats, load_json_or_quarantine, write_json_atomic



#: 实测启动耗时的落盘文件名（放在 MCDR 给本插件的 data 目录，即 config/idle_guard/）
#: 有了它，插件重载/重启之后给玩家报的"预计 xx 秒"仍然基于这台服的真实历史
_STARTUP_STATS_FILE = 'startup_seconds.json'

#: 每个子服最多留多少个启动耗时样本（ETA 取这些样本的中位数）
_STARTUP_SAMPLES_MAX = 8

#: shutdown 时等轮询线程收尾的上限（秒）。
#: 一轮侦察最坏能到十几秒（多个不可达目标各自等满超时；`_ping_all` 的 as_completed 上限是 15 秒），
#: 而 shutdown 之后旧线程仍在跑的话，它还会去 `_ensure_fake_server` 把端口抢回来 ——
#: 表现成"插件已经卸下了，端口上却还挂着假服务端"。所以这里给足时间；
#: 真超时的那些由 `_ensure_fake_server` 入口处的 `_stopping` 守卫收手。
_POLL_JOIN_TIMEOUT = 20.0

#: 状态探测线程池的 worker 数（只跑 status_ping，超时 3 秒）
_PING_POOL_WORKERS = 8
#: 对端实例探测线程池的 worker 数。
#: ⚠️ 与状态探测**分池**是刻意的：两者以前共用一个 8 worker 的池，而对端探测是可被
#: 总线消息反复提交的长任务（每个对端 1.5 秒），于是"对端多且慢"会把池占满，
#: 让状态探测的 as_completed 到点抛 TimeoutError、整轮侦察被丢掉（见 `_ping_all` 的注释）。
_PEER_POOL_WORKERS = 4

#: 单次 status_ping 的超时（秒），也是下面预算公式里的"每个目标最坏多久"
_PING_PER_TARGET = 3.0

#: 轮询循环里 `Event.wait()` 的硬上限（秒）：数值校验之外的兜底夹取
_MAX_POLL_WAIT = 3600.0

#: 端口接管的后台重试退避序列（秒）与总时长上限（秒）。
#: 见 `_takeover_retry_loop`：没有上限时，端口被"不响应协议探测"的东西占着就会永远重试。
_TAKEOVER_RETRY_STEPS = (0.25, 0.5, 1.0, 2.0, 5.0)
_TAKEOVER_RETRY_MAX_SECONDS = 300.0


def _ping_budget(count: int, workers: int = _PING_POOL_WORKERS,
                 per_target: float = _PING_PER_TARGET) -> float:
    """一轮状态查询的 `as_completed` 预算（秒）。

    以前这里写死 15 秒，等于假设"目标数 ≤ worker 数 × 5"：目标一多（或者池被别的任务占着），
    预算到点就抛 TimeoutError，把整轮侦察的副作用（状态刷新、假服务端维护、空闲判定）全部丢掉。
    现在按"目标数 / worker 数"估批次数：每批最坏 `per_target` 秒，再多给 5 秒余量；
    下限仍是 15 秒（目标少时保持原来的宽松度）。预算只决定"记不记一条 warning"，
    已收到的结果一律保留（见 `_ping_all`）。
    """
    if count <= 0:
        return 0.0
    batches = -(-count // max(1, workers))
    return max(15.0, batches * per_target + 5.0)


_LEADING_FLAGS_RE = re.compile(r'^\(\?([aiLmsux]+)\)')


def _compile_combined_regex(patterns: List[re.Pattern]) -> Optional[re.Pattern]:
    """把多条正则合成一条单次扫描的正则，用于高频日志热路径快筛；合成失败时返回 None。"""
    if not patterns:
        return None
    parts: List[str] = []
    for compiled in patterns:
        src = compiled.pattern
        match = _LEADING_FLAGS_RE.match(src)
        if match:
            parts.append(f'(?{match.group(1)}:{src[match.end():]})')
        else:
            parts.append(f'(?:{src})')
    try:
        return re.compile('|'.join(parts))
    except re.error:
        return None


def _median(values: List[float]) -> float:
    """中位数（不动入参）。"""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def token_fingerprint(token: Optional[str]) -> str:
    """总线口令的短指纹（8 位十六进制；空口令返回空串）。

    口令本身不该出现在日志、截图或贴出来的排错文本里，但多实例排障时需要"能一眼看出
    两边口令是否一致"（口令不一致与"那台实例没运行"表现完全一样，都是连不上）。
    抽成模块级函数是为了让 `__init__.py` 在 Supervisor 还没建起来时（首次生成配置那一刻）
    也能印同一个指纹，而不必复制这段算法。
    """
    text = token or ''
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:8] if text else ''


#: 迁移过的旧键：写回配置时不要再让它们长回来
_LEGACY_CONFIG_KEYS: Tuple[str, ...] = ('velocity_config',)


def _is_default_sample(entry: ServerEntry, template: Dict[str, ServerEntry]) -> bool:
    """这一条是否还是默认配置里的示例（同名，且每个字段都与示例相同）。

    只有"用户一个字没改"的示例条目才允许被 velocity.toml 改写或删除 ——
    判据是逐字段相等：改过任何一格（哪怕只是端口）就不再算示例，自动同步不会碰它。
    """
    sample = template.get(entry.name)
    return sample is not None and entry.serialize() == sample.serialize()


def _read_json_object(path: str) -> dict:
    """读一个 JSON 对象；文件不存在或不是对象时返回空 dict（调用方只需拿到"旧内容"）。"""
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _merge_unknown_keys(old: dict, new: dict) -> dict:
    """把旧配置里**本插件不认识**的键合并回新内容（重写配置文件时不能把它们丢掉）。

    背景：MCDR 的 `Serializable` 只认 dataclass 上声明过的字段，所以用户自己加的键
    （或旧版本留下、现已删除的字段）在 `serialize()` 时就没了。而 `_save_config()`
    是**整份覆盖**，且会在从 velocity.toml 自动补子服时被触发 —— 不加这一步，
    用户手写进 config.json 的东西会在某次重启后静默消失。
    """
    for key, value in old.items():
        if key not in new:
            new[key] = value
        elif isinstance(value, dict) and isinstance(new[key], dict):
            for sub_key, sub_value in value.items():
                new[key].setdefault(sub_key, sub_value)
    return new


class Supervisor(TakeoverMixin, RemoteMixin):
    def __init__(self, mcdr: PluginServerInterface, config: Config, plugin_id: str = 'idle_guard',
                 plugin_version: str = ''):
        self._mcdr = mcdr
        self._logger = mcdr.logger
        self._config = config
        self.plugin_id = plugin_id
        #: 顶栏要印的版本号（由插件入口传进来，避免 commands 反向导入包）
        self.plugin_version = plugin_version
        self._language = self._resolve_language()
        self._stopping = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        #: 状态探测用的**常驻**线程池。以前每个心跳周期都 `with ThreadPoolExecutor(...)`
        #: 新建一个：默认 state_tick=5 秒，等于每天上万次线程创建/销毁，每个探测连接还会
        #: 留下一批 TIME_WAIT。只在轮询线程里提交任务，shutdown 时统一关掉。
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=_PING_POOL_WORKERS, thread_name_prefix='IdleGuard-Ping')
        #: 对端实例探测单独一把池：它由总线消息（对端状态变化）反复提交，且每个对端要等
        #: 1.5 秒，和状态探测挤在一起会把上面那把池占满（详见 _PEER_POOL_WORKERS 的注释）。
        self._peer_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=_PEER_POOL_WORKERS, thread_name_prefix='IdleGuard-Peer')
        #: 对端探测的 in-flight 去重：总线补刷只做 1 秒去抖，挡不住"上一批还没跑完又来一批"，
        #: 于是同一个对端地址会被排队探测很多次、把探测池与对端都压住。
        self._peer_poll_lock = threading.Lock()
        self._peer_poll_running = False

        self._managed: Dict[str, ManagedServer] = {}
        self._views: Dict[str, ServerView] = {}      # 所有子服（含只监视的）最新快照
        self._last_ping: Dict[str, PingResult] = {}
        #: 子服名 -> "最近一次见到是谁在管它"（从对端应答里学到的）
        self._owner_name: Dict[str, str] = {}
        #: 对端实例的健康度：总线地址 -> {ok, at, instance, error}
        self._peer_health: Dict[str, dict] = {}
        self._peer_health_lock = threading.Lock()
        #: 对端快照缓存：{总线地址: {at, instance, servers}}。
        #: 心跳（`_poll_peers`）本来就每 `state_tick` 秒问一次对端状态，这里把应答里的快照留下，
        #: 于是 `!!ig status/diag/check` 渲染时**不必再在 MCDR 的命令线程上**发起一次网络往返
        #: （对端被防火墙丢包时，那种同步等待能把命令线程卡到十几秒）。
        #: 只在轮询线程里写、命令线程里读；每次整体替换一个 dict，靠 GIL 就够，不必再加锁。
        self._peer_snapshots: Dict[str, dict] = {}
        #: 上次"因为对端广播了状态变化而立刻补刷"的时间（做 1 秒去抖用）
        self._last_peer_refresh = 0.0
        #: 为什么认定"本实例负责这台服"（给 !!ig diag 展示，省得管理员猜）
        self._claim_reason: str = ''
        #: 最近的状态变化（`!!ig diag` 的"最近事件"），只留最后若干条。
        #: 它被任意线程 append（`_set_state`）、在命令线程里迭代（`recent_events`），
        #: 而 deque 的迭代器一旦被并发修改会直接抛 "deque mutated during iteration" ——
        #: 那样 `!!ig diag` 整页都出不来。所以两边共用这把锁。
        self._recent: Deque[Tuple[float, str]] = deque(maxlen=12)
        self._recent_lock = threading.Lock()
        #: 启动耗时样本落盘用的锁（每个 _do_wake 线程都会写同一个文件）
        self._startup_lock = threading.RLock()
        self.instance_name = ''
        #: 发起人 -> 待二次确认的动作（每个管理员各存一份，避免互相顶掉）
        self._pending: Dict[str, PendingAction] = {}
        self._pending_lock = threading.Lock()
        #: 各子服最近的实测启动耗时（秒）列表；内存 + 落盘，ETA 取它的中位数
        self._data_dir = self._resolve_data_dir()
        self._startup_seconds: Dict[str, List[StartupSample]] = self._load_startup_seconds()
        #: 休眠 / 唤醒的累计计数（落盘），`!!ig stats` 用
        self._stats = Stats(os.path.join(self._data_dir, 'stats.json')
                            if self._data_dir else None,
                            logger=self._logger)

        # 数值配置的范围校验放在最前面：一个 `check_interval: 0` 或 `1e400`（= inf）会让
        # 轮询线程忙转 / 直接死掉，后面的角色判定、总线解析全都没机会发挥作用。
        self._number_problems: List[Tuple[str, object, object]] = []
        self._sanitize_numbers()
        #: 非法 role 的条目（已归一化成 auto），供 `!!ig check` 点名
        self._invalid_roles: List[Tuple[str, object]] = []

        self._ignore_patterns: List[re.Pattern] = []
        for pattern in config.ignore_players:
            try:
                self._ignore_patterns.append(re.compile(pattern))
            except re.error as exc:
                self._logger.warning(f'ignore_players 中的正则 {pattern!r} 无效：{exc}')

        self._busy_patterns: List[re.Pattern] = []
        for pattern in config.busy_patterns:
            try:
                self._busy_patterns.append(re.compile(pattern))
            except re.error as exc:
                self._logger.warning(f'busy_patterns 中的正则 {pattern!r} 无效：{exc}')
        self._busy_re: Optional[re.Pattern] = _compile_combined_regex(self._busy_patterns)
        self._has_self_managed: bool = False
        self._own_names: frozenset = frozenset()

        # 先按 velocity.toml 补齐子服清单，再做角色判定（判 role=auto 要靠这些条目）
        self._sync_servers_from_velocity()
        self._compile_config()
        self._bus_bind = self._resolve_bus_bind()
        self._bus = Bus(
            bind_address=self._bus_bind,
            token=config.bus.token,
            handler=self._on_bus_message,
            logger=self._logger,
            timeout=config.bus.timeout,
        )

    # ================================================================== 多语言

    def _resolve_language(self) -> str:
        """解析出本次运行使用的语言（config.language = auto 时跟随 MCDR）。"""
        mcdr_language = None
        getter = getattr(self._mcdr, 'get_mcdr_language', None)
        if callable(getter):
            try:
                mcdr_language = getter()
            except Exception as exc:  # noqa: BLE001
                self._logger.debug(f'读取 MCDR 语言设置失败：{type(exc).__name__}: {exc}')
        language, warning = i18n.resolve(self._config.language, mcdr_language)
        for error in i18n.pop_errors():
            self._logger.warning(i18n.translate('language.file_broken', language, detail=error))
        if warning:
            self._logger.warning(warning)
        if self._config.language != 'auto':
            self._logger.debug(f'界面语言：{language}（配置指定）')
        else:
            self._logger.debug(f'界面语言：{language}（跟随 MCDR 的 language 设置）')
        return language

    def tr(self, key: str, **kwargs) -> str:
        """按当前语言取一条文案。命令层、通知文案、提示都用它。"""
        return i18n.translate(key, self._language, **kwargs)

    @property
    def language(self) -> str:
        return self._language

    def state_text(self, state) -> str:
        value = state.value if isinstance(state, State) else str(state)
        return self.tr(f'state.{value}')

    # ---------------------------------------------------------------- 只读查询
    # 下面几个是给 `!!ig diag` / `!!ig stats` 这类"展示用途"准备的只读接口，
    # 不参与任何状态流转。

    @property
    def bus_bind(self) -> Optional[str]:
        """本实例监听的总线地址（没配置时为 None）。"""
        return self._bus_bind

    def bus_bind_state(self) -> Tuple[str, str]:
        """总线为什么没起来（给诊断页 / 自检用）：(状态, 细节)。

        - `'ok'`：起来了（`bus_bind` 有值）；
        - `'auto_no_bus'`：`bus.bind` 是 auto（或没填 / 留空，二者等价），本实例也确实负责着子服，
          但那些条目上都没写 `bus` —— auto 的取值方式就是"照抄自己负责那条的地址"，照抄不到自然起不来。
          细节 = 条目名；
        - `'auto_nothing'`：同上是 auto，但本实例不负责任何子服（纯监视实例）。
          这是**正常**的，不该当成配置错误去吓人，所以细节为空、自检也不报它；
        - `'invalid'`：`bus.bind` 填了具体值但不是合法地址（形如 `127.0.0.1:25600`）。细节 = 原值。

        光说一句"总线未配置"没法排查，这几种的处理方式完全不同。
        """
        if self._bus_bind:
            return 'ok', ''
        bind = self._config.bus.bind
        text = bind.strip() if isinstance(bind, str) else ''
        if text and text.lower() != 'auto':
            return 'invalid', text
        owned = [m for m in self._managed.values() if m.role in MANAGED_ROLES]
        if not owned:
            return 'auto_nothing', ''
        missing = [m.name for m in owned if not m.entry.bus]
        return 'auto_no_bus', '、'.join(missing or [m.name for m in owned])

    def bus_token_fingerprint(self) -> str:
        """当前总线口令的短指纹（8 位十六进制，空口令返回空串）。

        给多实例对照用：口令本身不必印出来，但两边对不上时要能一眼看出是"口令不一致"
        而不是"那台实例没运行"（这两种的表现都是连不上，很难分）。
        """
        return token_fingerprint(self._config.bus.token)

    def _sanitize_numbers(self) -> None:
        """把越界 / 非有限的数值配置改回默认值（原因见 `config.NUMERIC_LIMITS`）。

        只做"改回默认值 + 记一次 warning + 进自检"，不改用别的插值策略：这些值语义各不相同
        （有的是秒、有的是次数），把 inf 夹到 86400 与直接退回默认值相比，后者更容易解释。
        """
        for name, value, default in sanitize_numbers(self._config):
            self._number_problems.append((name, value, default))
            self._logger.warning(
                f'配置项 {name} 的值 {value!r} 不在允许范围内'
                f'（必须是范围内的有限数）—— 本次按默认值 {default!r} 运行'
            )

    def config_warnings(self) -> List[str]:
        """配置自检：返回一串「能一眼看懂、能直接照做」的问题说明（没问题就是空列表）。

        为什么要它：有些配置问题插件**一直知道**，但只在启动时往日志里说一句，埋在两三百行里
        根本看不见 —— 线上真踩过：`bus.bind: auto` 取不到值让整个跨实例协作失效，表现却是
        "某个子服一直是只监视"，排查花了两轮。启动时主动报出来，就不必等用户去敲 diag。

        只做**静态可判**的检查：不去连对端（那要等网络往返，不适合放在启动路径上），
        也不猜"你想开几个 MCDR"。
        """
        tr = self.tr
        out: List[str] = []

        # ① 总线起不来：跨实例协作会整个失效，最要紧的一条放最前
        state, detail = self.bus_bind_state()
        if state == 'auto_no_bus':
            out.append(tr('check.bus.auto_no_bus', server=detail or '?'))
        elif state == 'invalid':
            out.append(tr('check.bus.invalid', value=detail or '?'))

        # ② 口令：空口令下总线**等于没有鉴权**（Bus.start 会拒绝启动），历史默认值与示例占位串
        #    同理。跨机器部署时口令是唯一的防线，而留空是很容易发生的（删值、只留引号）。
        token = str(self._config.bus.token or '')
        stripped_token = token.strip()
        if not stripped_token:
            out.append(tr('check.bus.empty_token'))
        elif stripped_token == LEGACY_BUS_TOKEN:
            out.append(tr('check.bus.default_token'))
        elif stripped_token.upper().startswith(BUS_TOKEN_PLACEHOLDER_PREFIX):
            out.append(tr('check.bus.placeholder_token', value=stripped_token))

        # ③ 两条填了同一个总线地址：它们会互相抢端口（同一实例上的多个 role=command 共用总线属正常）
        seen: Dict[str, Tuple[str, str]] = {}
        for entry in self._config.servers:
            if not entry.bus:
                continue
            first = seen.get(entry.bus)
            if first:
                first_name, first_role = first
                same_cmd_host = (
                    (entry.role == 'command' and first_role == 'command')
                    or (entry.name in self._managed and first_name in self._managed
                        and 'command' in (entry.role, first_role))
                )
                if not same_cmd_host:
                    out.append(tr('check.bus.duplicated', address=entry.bus,
                                  first=first_name, second=entry.name))
            else:
                seen[entry.bus] = (entry.name, entry.role)

        # ④ 两条子服用了同一个名字：`_managed` 以名字为键，后一条会**静默覆盖**前一条，
        #    而状态表按配置顺序渲染会列出两行同名（管理员以为配了两台，实际只有一台受管）
        counted: Dict[str, int] = {}
        for entry in self._config.servers:
            if entry.name:
                counted[entry.name] = counted.get(entry.name, 0) + 1
        for name, count in counted.items():
            if count > 1:
                out.append(tr('check.server.duplicated_name', server=name, count=count))

        # ⑤ 配了自动休眠、却不会有任何一个实例去关它
        for entry in self._config.servers:
            managed = self._managed.get(entry.name)
            role = managed.role if managed is not None else entry.role
            if role in MANAGED_ROLES or entry.always_on or not entry.auto_sleep:
                continue
            if entry.role == 'watch':
                # 明确写成只监视、却又开着自动休眠 —— 这两条自相矛盾
                out.append(tr('check.unowned.watch', server=entry.name))
            elif not entry.bus:
                # role=auto 期望"端口与它一致的那台 MCDR"来管，可没人知道去哪找它
                out.append(tr('check.unowned.no_bus', server=entry.name))

        # ⑥ 每条子服的地址与端口：越界端口不是"探测失败"，而是连 socket 都不接受 ——
        #    它会以 OverflowError 的形式在 bind / connect 处炸出来，打断整轮侦察。
        for entry in self._config.servers:
            if not str(entry.host or '').strip():
                out.append(tr('check.server.host', server=entry.name or '?'))
            port = entry.port
            if not (isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535):
                out.append(tr('check.server.port', server=entry.name or '?', port=port))

        # ⑦ 越界的数值配置：已经改回默认值运行了，但用户得知道"你写的那个没生效"
        for name, value, default in self._number_problems:
            out.append(tr('check.value.out_of_range', name=name, value=value, default=default))

        # ⑧ 非法的 role：已按 auto 处理，同时点出来（否则 diag 里会打出原始键名）
        for server, role in self._invalid_roles:
            out.append(tr('check.role.invalid', server=server, role=role))

        return out

    def _report_config_warnings(self) -> None:
        """启动时把配置问题主动报出来（一次，不刷屏）。"""
        problems = self.config_warnings()
        if not problems:
            return
        self._logger.warning(f'配置自检发现 {len(problems)} 个问题（随时敲 !!ig check 重看）：')
        for index, text in enumerate(problems, start=1):
            self._logger.warning(f'  {index}. {text}')

    @property
    def claim_reason(self) -> str:
        """为什么认定"本实例负责某台服"（给诊断页展示）。"""
        return self._claim_reason

    def managed_names(self) -> List[str]:
        """本实例负责的子服名（按配置顺序）。"""
        return [entry.name for entry in self._config.servers
                if entry.name in self._managed and self._managed[entry.name].role in MANAGED_ROLES]

    def server_names(self) -> List[str]:
        """配置里出现的所有子服名（按配置顺序）。"""
        return [entry.name for entry in self._config.servers if entry.name]

    def peer_health(self) -> Dict[str, dict]:
        """对端实例的健康度快照：{总线地址: {ok, at, instance, error}}。"""
        with self._peer_health_lock:
            return {address: dict(health) for address, health in self._peer_health.items()}

    def recent_events(self) -> List[str]:
        """最近的状态变化（带时间戳），最新的在后。

        与 `_set_state` 共用 `_recent_lock`：deque 的迭代器一旦被并发 append 就会抛
        "deque mutated during iteration"，那样 `!!ig diag` 整页都出不来。
        """
        now = time.monotonic()
        out = []
        with self._recent_lock:
            events = list(self._recent)
        for stamp, text in events:
            clock = time.strftime('%H:%M:%S', time.localtime(time.time() - (now - stamp)))
            out.append(f'{clock}  {text}')
        return out

    def stats_snapshot(self) -> Tuple[float, Dict[str, Dict[str, float]]]:
        """(统计起点时间戳, {子服: {sleep, wake, sleep_seconds}})。

        进行中的那一段休眠会按"到现在为止"折算进去，免得正在睡的服显示 0。
        """
        since, data = self._stats.snapshot()
        for name, values in data.items():
            ongoing = self._stats.sleeping_seconds(name)
            if ongoing:
                values['sleep_seconds'] = values.get('sleep_seconds', 0.0) + ongoing
        return since, data

    def startup_samples(self, name: str) -> List[float]:
        """某台服最近的实测启动耗时样本（秒，不含停机时长）。"""
        return [seconds for seconds, _gap in (self._startup_seconds.get(name) or [])]

    def role_text(self, role: str) -> str:
        return self.tr(f'role.{role}')

    # ---- 模块级探测函数的转发层（给拆出去的 mixin 用）----
    # 看着绕，但很有用：探测函数留在本模块里，测试（以及别的插件）打补丁
    # `supervisor.status_ping` / `supervisor.port_open` 仍然生效；
    # mixin 里通过 `self._probe_status(...)` / `self._probe_port(...)` 走这里。
    # 名字特意不叫 `_status_ping` / `_port_open`：本类里已经有一个
    # `_port_open(managed)`（判断"这台的端口现在能连上吗"），重名会把它覆盖掉。
    def _probe_status(self, host: str, port: int, timeout: float = 1.5) -> PingResult:
        return status_ping(host, port, timeout)

    def _probe_port(self, host: str, port: int, timeout: float = 0.6) -> bool:
        return port_open(host, port, timeout)

    # ================================================================== 生命周期

    def start(self) -> None:
        self._bus.start()
        for managed in self._managed.values():
            self._ensure_fake_server(managed, retry=True)
        self._poll_thread = threading.Thread(target=self._poll_loop, name='IdleGuard-Poll', daemon=True)
        self._poll_thread.start()
        names = ', '.join(self._managed) or '无'
        self._logger.info(f'空闲守卫已启动：实例 {self.instance_name}，负责 {names}')
        if not self._managed:
            self._logger.warning(
                '没有任何子服被判定为「本实例负责」（role=self/command 都没能匹配上）。'
                '本实例目前只会监视玩家数，不会休眠任何服务端。'
            )
        self._report_config_warnings()

    def shutdown(self) -> None:
        self._stopping.set()
        thread = self._poll_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=_POLL_JOIN_TIMEOUT)
        self._poll_thread = None
        # 常驻探测池：不再接收新任务，也不等已在跑的那几个（它们最长 3 秒就自己结束）
        self._pool.shutdown(wait=False)
        self._peer_pool.shutdown(wait=False)
        for managed in self._managed.values():
            if managed.fake is not None:
                managed.fake.stop()
                managed.fake = None
        self._bus.stop()

    def _resolve_bus_bind(self) -> Optional[str]:
        """解析 bus.bind：默认的 `"auto"` 会照抄「本实例负责的那条子服」上写的总线地址，
        这样同一份配置可以直接复制到每个实例，不需要为每台机器改一个端口。

        解析不出来时按情形分级别记日志 —— 别把"这台实例本来就用不上总线"也当成配置错误来吓人。

        `null` / `""` 与 `"auto"` 等价（都表示"没设置，走自动规则"）：以前这个字段默认就是空的，
        让旧配置升级后自动获得正确行为，比让用户先读懂"auto"这个约定再手改要靠谱。
        """
        bind = self._config.bus.bind
        text = bind.strip() if isinstance(bind, str) else ''
        if text and text.lower() != 'auto':
            # 显式填了地址：用它，但先校验一下格式 —— 不然要等到 Bus.start() 才报错，
            # 而那条错误藏在启动日志里，用户只会看到"跨实例不工作"
            if parse_address(text) is None:
                self._logger.warning(f'bus.bind 的值 {bind!r} 不是有效地址（应形如 127.0.0.1:25600，'
                                     f'或留空 / 写 auto 让它自动取）—— 本次不启动总线')
                return None
            return text

        # 优先 role=self（MCDR 自己管的服务端），其次本实例负责的任意一条
        # （例如全靠 role=command 的一台实例 —— 那种情况没有 self 条目，但也该有地址）
        for need_self in (True, False):
            for managed in self._managed.values():
                if managed.role not in MANAGED_ROLES or not managed.entry.bus:
                    continue
                if need_self and managed.role != 'self':
                    continue
                self._logger.info(f'bus.bind 为 auto，按本实例负责的 {managed.name} 取其总线地址 {managed.entry.bus}')
                return managed.entry.bus

        owned = [m for m in self._managed.values() if m.role in MANAGED_ROLES]
        if not owned:
            self._logger.info('bus.bind 未填（按 auto 处理），本实例也没有负责任何子服 —— 不启动总线'
                              '（只做监视）。若希望参与跨实例协作，请在「负责它的那条」servers[] 上填 bus')
        else:
            names = '、'.join(m.name for m in owned)
            self._logger.warning(f'bus.bind 未填（按 auto 处理），但本实例负责的 {names} 那格也没写 bus —— '
                                 f'总线不会启动：跨实例通知与远程启停都用不了（补上那一格的地址即可）')
        return None

    # ================================================================== 配置解析

    def _sync_servers_from_velocity(self) -> None:
        """按 `velocity.toml` 的 `[servers]` 段同步子服清单。

        读到可用的 `[servers]` 时，这份清单就是**权威来源**：

        - 配置里缺的子服补进来；
        - 默认配置自带、用户一个字没改的**示例**条目（`lobby` / `survival`）按它改写或删除 ——
          否则真实清单会和这两条示例混在一起，而且示例的假端口还会挡住同名子服的真实地址；
        - 用户改过的条目一律不动：`role` / `auto_sleep` / `bus` 是按本机情况手写的，
          地址对不上时只提醒一句。
        """
        if not self._config.velocity.enabled:
            self._velocity_status = {'state': 'disabled'}
            return
        setting = (self._config.velocity.path or '').strip()
        if setting.lower() in velocity_module.OFF_VALUES:
            self._velocity_status = {'state': 'disabled'}
            return
        try:
            path, found, skipped = velocity_module.load_servers_detailed(setting, os.getcwd())
        except Exception as exc:  # noqa: BLE001
            self._velocity_status = {'state': 'error', 'error': f'{type(exc).__name__}: {exc}'}
            self._logger.warning(f'读取 Velocity 配置出错（跳过同步）：{type(exc).__name__}: {exc}')
            return
        if path is None:
            if setting.lower() == 'auto':
                self._velocity_status = {'state': 'not_found',
                                         'candidates': list(velocity_module.DEFAULT_CANDIDATES)}
                self._logger.debug('没找到 velocity.toml（用 !!ig check 看试过哪些路径），跳过子服同步')
            else:
                self._velocity_status = {'state': 'missing_path', 'path': setting}
                self._logger.warning(f'velocity.path 填的 {setting!r} 不是一个存在的文件，跳过子服同步')
            return
        if not found:
            self._velocity_status = {'state': 'empty', 'path': path, 'skipped': len(skipped)}
            self._logger.info(f'读到了 {path}，但里面没有可用的 [servers] 条目，跳过同步')
            return
        self._velocity_status = {'state': 'ok', 'path': path, 'count': len(found),
                                 'skipped': len(skipped)}
        if skipped:
            # 被丢掉的行必须能看见：以前它们一声不响地消失，管理员只能自己数 velocity.toml
            self._logger.debug(f'{path} 的 [servers] 段里有 {len(skipped)} 行没被采用：'
                               + ' | '.join(skipped[:10]))
            self._logger.info(f'{path} 的 [servers] 段里有 {len(skipped)} 行读不懂已跳过'
                              f'（开启 debug 可看原文；!!ig check 也会带上这个计数）')

        template = {entry.name: entry for entry in default_servers()}
        source = os.path.basename(path)
        kept: List[ServerEntry] = []
        dropped: List[str] = []
        refreshed: List[str] = []
        for entry in self._config.servers:
            if _is_default_sample(entry, template):
                address = found.get(entry.name)
                if address is None:
                    dropped.append(entry.name)
                    continue
                # 示例条目整条按 velocity.toml 重建：示例里的 bus 是编的，留着会看起来像配好了
                entry = ServerEntry(name=entry.name, host=address[0], port=address[1])
                refreshed.append(entry.name)
            elif entry.name in found:
                host, port = found[entry.name]
                if entry.port != port or entry.host != host:
                    self._logger.warning(
                        f'配置里 {entry.name} 写的是 {entry.host}:{entry.port}，'
                        f'而 {source} 里是 {host}:{port}；保留你的配置，'
                        f'想跟着 Velocity 走就改掉这一条'
                    )
            kept.append(entry)

        known = {entry.name for entry in kept}
        added: List[str] = []
        for name, (host, port) in sorted(found.items()):
            if name not in known:
                kept.append(ServerEntry(name=name, host=host, port=port))
                added.append(name)

        # 自己生成的条目要带上总线地址：默认配置以前每条都有，空着我们同步出来就不好看也不可用。
        # 只处理本次新增 / 重建的条目，用户手填的（包括特意留空的）一律不碰。
        generated = {entry.name for entry in kept if entry.name in set(added) | set(refreshed)}
        # 先把最终清单落定，再补地址：否则被删掉的示例条目（25600 / 25601）会被算成"已占用"，
        # 新条目从 25602 起跳，日志与跨实例一致性都对不上。
        self._config.servers = kept
        filled = self._fill_missing_bus([entry for entry in kept if entry.name in generated])

        if not (dropped or refreshed or added or filled):
            self._logger.debug(f'{os.path.basename(path)} 里的 {len(found)} 个子服都已在配置中')
            return

        if dropped:
            self._logger.info(
                f'已删除默认配置里的示例条目：{", ".join(dropped)}（它们不在 {source} 中）'
            )
        if refreshed:
            self._logger.info(f'已按 {source} 改写示例条目：{", ".join(refreshed)}')
        if added:
            self._logger.info(f'已从 {source} 补进 {len(added)} 个子服：{", ".join(added)}')
        if filled:
            self._logger.info(
                f'已自动填入总线地址（127.0.0.1:25600 起，按名字排序）：{", ".join(filled)}；'
                f'跨机器部署时把 IP 改成对方机器的'
            )
        no_bus = [entry.name for entry in kept if entry.bus is None]
        if no_bus:
            self._logger.warning(
                '这些子服还没指定负责它的实例（bus 为空），跨服通知与远程操作不可用：'
                f'{", ".join(no_bus)}；用 !!ig check 看详情'
            )
        self._save_config()

    def _fill_missing_bus(self, entries: List[ServerEntry]) -> List[str]:
        """给这些条目自动补一个本机总线地址，返回 "名字 地址" 列表。

        默认配置里每个子服都带 bus（lobby 25600 / survival 25601），而从 velocity.toml
        同步进来的条目以前是 null —— 生成的配置看着像"没配好"，跨实例功能也确实用不了。
        这里按**名字**排序取端口（不是配置顺序），这样同一台子服在每个实例上拿到的地址一致，
        即使各实例 `servers` 的顺序不同也不会错位；已被占用的端口会跳过。
        只填空值，且调用方只传"本次同步自己生成的条目"，用户手填或特意留空的都不动。
        """
        taken = {entry.bus for entry in self._config.servers if entry.bus}
        filled: List[str] = []
        port = 25600
        for entry in sorted(entries, key=lambda item: item.name):
            if entry.bus or port > 65535:
                continue
            while port <= 65535 and f'127.0.0.1:{port}' in taken:
                port += 1
            if port > 65535:
                break
            entry.bus = f'127.0.0.1:{port}'
            taken.add(entry.bus)
            filled.append(f'{entry.name} {entry.bus}')
            port += 1
        return filled

    def velocity_status(self) -> Dict[str, object]:
        """velocity.toml 同步的状态，供 `!!ig check` 回显（读了哪个文件、读到几个子服）。

        `state` 取值：`ok` / `disabled` / `not_found` / `missing_path` / `empty` / `error`。
        `_sync_servers_from_velocity()` 在构造时就跑过，且每条路径都会写下这个属性。
        """
        return dict(self._velocity_status)

    def _save_config(self) -> None:
        """把当前配置写回 config.json（自动补过子服时用，好让管理员看得见改动）。

        ⚠️ 这是**整份覆盖**，所以必须先把文件里本插件不认识的键捞出来原样带回
        （见 `_merge_unknown_keys`）：MCDR 的 Serializable 只认声明过的字段，
        用户手写进去的键会在重写时被静默丢掉 —— 而重写是自动发生的。
        """
        if self._data_dir is None:
            return
        path = os.path.join(self._data_dir, 'config.json')
        try:
            payload = _merge_unknown_keys(_read_json_object(path), self._config.serialize())
            for legacy in _LEGACY_CONFIG_KEYS:  # 已迁移掉的旧键，别让它又长回文件里
                payload.pop(legacy, None)
            write_json_atomic(path, payload, indent=4)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(f'配置写回失败（不影响本次运行）：{type(exc).__name__}: {exc}')

    def _compile_config(self) -> None:
        """把配置解析成运行时结构：判定 role、建立 ManagedServer、确定实例名。"""
        entries = list(self._config.servers)
        self_name = self._resolve_self(entries)

        # 端口匹配上了"我的服务端"，但条目 role 写成了 watch —— 这会让本实例谁都不管，
        # 用户只会看到「!!ig sleep xxx 无效」。这里把原因讲清楚（这是真实踩过的坑）。
        # 注意 role=auto 不属于这种情况：下面会把它解析成 self（自己的服务端就该自己管）。
        matched = next((e for e in entries if e.name == self_name), None) if self_name else None
        if matched is not None and matched.role == 'watch':
            self._logger.warning(
                f'提示：本实例的服务端是 {matched.name}（server-port={matched.port}），'
                f'但配置里它的 role="watch"，因此本实例只会监视它、不会启停它。'
                f'若希望由本实例管理，请把该条目的 role 改成 "self"（或直接写 "auto"）'
            )

        for entry in entries:
            # 非法取值在这里就**归一化**成 auto（而不是只记一句 warning 把原值放过去）：
            # 原值留在条目上会让两块屏给出不同结论 —— status 的白名单降级显示"只监视"，
            # 而 diag 会把原始键名 `role.nonsense` 直接打出来（i18n 缺键就退回键名本身）。
            if entry.role not in VALID_ROLES:
                self._logger.warning(f'服务器 {entry.name} 的 role={entry.role!r} 非法，按 auto 处理')
                self._invalid_roles.append((entry.name, entry.role))
                entry.role = 'auto'
            # 上面已经归一到 VALID_ROLES，这里直接用
            role = entry.role
            if role == 'auto':
                role = 'self' if entry.name == self_name else 'watch'
            elif role == 'self' and self_name and entry.name != self_name:
                role = 'watch'
            if role in MANAGED_ROLES:
                if entry.role == 'command' and not entry.start_command:
                    self._logger.warning(f'服务器 {entry.name} 是 role=command 但没写 start_command，只能监视')
                    role = 'watch'
                if entry.name in self._managed:
                    # 同一个名字出现两次：_managed 以名字为键，后一条会**静默覆盖**前一条，
                    # 而状态表按配置顺序渲染会列出两行同名、指向同一份数据 ——
                    # 管理员以为自己配了两台，实际只有一台受管（`!!ig check` 也会报这一条）。
                    self._logger.warning(f'servers[] 里有两条都叫 {entry.name}，后一条会覆盖前一条，'
                                         f'请把名字改成互不相同')
                self._managed[entry.name] = ManagedServer(entry, role)
                managed = self._managed[entry.name]
                if managed.entry.idle_timeout is None:
                    managed.entry.idle_timeout = self._config.idle_timeout
            else:
                if entry.role == 'self':
                    self._logger.warning(f'服务器 {entry.name} 声明为 role=self 但不是本实例管理的那个')
        self._has_self_managed = any(m.role == 'self' for m in self._managed.values())
        self._own_names = frozenset(
            name for name, m in self._managed.items() if m.role in MANAGED_ROLES
        )
        if self_name:
            self._logger.info(f'本实例负责的子服：{self_name}')
        self.instance_name = (
            self_name if self._config.instance_name == 'auto' or not self._config.instance_name
            else self._config.instance_name
        )

    def _resolve_self(self, entries: List[ServerEntry]) -> Optional[str]:
        explicit = [e for e in entries if e.role == 'self']
        if len(explicit) == 1:
            self._claim_reason = f'配置里 {explicit[0].name} 的 role 写成了 self'
            return explicit[0].name
        if len(explicit) > 1:
            self._logger.warning('配置里有多个 role=self，将按 server.properties 的端口来判定')

        own_port = self._read_own_server_port()
        if own_port is not None:
            matched = [e for e in entries if e.port == own_port]
            if len(matched) == 1:
                self._logger.info(f'按 server.properties 的 server-port={own_port} 判定本实例负责 {matched[0].name}')
                self._claim_reason = f'server.properties 的 server-port={own_port} 匹配到 {matched[0].name}'
                return matched[0].name
            if len(matched) > 1:
                self._logger.warning(f'有多个子服都填了端口 {own_port}，无法自动判定，请显式指定 role=self')
                self._claim_reason = f'有多个条目都写了端口 {own_port}（无法自动判定）'
                return explicit[0].name if explicit else None
            self._logger.warning(f'没有任何子服条目匹配 server.properties 的 server-port={own_port}，'
                                 f'请检查配置中的端口')
            self._claim_reason = (f'server.properties 的 server-port={own_port} '
                                  f'没有匹配到任何条目（本实例谁都不管）')
        elif explicit:
            self._claim_reason = '读不到 server.properties，退回用 role=self 的条目'
        else:
            self._claim_reason = '读不到 server.properties，也没有 role=self 的条目'
        return explicit[0].name if explicit else None

    def _read_own_server_port(self) -> Optional[int]:
        """从 MCDR 工作目录下的 server.properties 里读出本服务端的端口。"""
        candidates: List[str] = []
        try:
            mcdr_config = self._mcdr.get_mcdr_config()
            working_directory = mcdr_config.get('working_directory')
            if working_directory:
                candidates.append(os.path.join(working_directory, 'server.properties'))
        except Exception:  # noqa: BLE001 - 取不到配置不是致命错误
            pass
        candidates.extend([
            os.path.join('server', 'server.properties'),
            'server.properties',
        ])
        for path in candidates:
            try:
                if not os.path.isfile(path):
                    continue
                with open(path, 'r', encoding='utf-8', errors='replace') as handle:
                    for line in handle:
                        line = line.strip()
                        if line.startswith('server-port') and '=' in line:
                            value = line.split('=', 1)[1].strip()
                            if value.isdigit():
                                return int(value)
            except OSError:
                continue
        return None

    # ================================================================== 轮询主循环

    def _poll_loop(self) -> None:
        """一个线程跑两个节拍：

        - **侦察**（每 check_interval 秒）：查所有子服的协议状态、维护假服务端、判定空闲；
        - **状态心跳**（每 state_tick 秒）：只对**本实例负责**的子服做一次短超时状态查询，
          把状态刷新到秒级。

        为什么要拆开：状态原先只在侦察里算，于是"服务端刚关掉"要等到下一个侦察周期
        （默认 10 分钟）才反映出来 —— 线上反馈就是"关了还显示运行中、开好了还显示启动中"。
        心跳只碰自己负责的那一两台，成本很低，不会因为别的子服连不上而变慢。
        """
        # 启动后先等一会，避开 MCDR/服务端自身的启动阶段
        if self._stopping.wait(2.0):
            return
        tick = self._config.state_tick
        # ≤0 = 关掉心跳（退回"只有侦察周期才更新状态"）；正数则至少 0.2 秒，别把 CPU 烧了
        interval = max(0.2, tick) if tick > 0 else self._config.check_interval
        # 上界夹取：数值校验（_sanitize_numbers）已经挡掉了 0 / inf / nan，下界不必再夹一遍，
        # 这里只负责不让 Event.wait() 一次睡过 _MAX_POLL_WAIT。
        interval = min(interval, _MAX_POLL_WAIT)
        # 对端探测自己的节拍：**不能**挂在"心跳"上。tick ≤ 0 时下面 `full` 恒为真，
        # `_tick_states` 一次都不会跑，于是对端快照 / 健康度再没有更新来源 ——
        # 状态表里别人负责的服永远退回本地旧快照，跨实例等待状态也只能白等到超时。
        peer_interval = self._peer_poll_interval()
        next_full = 0.0                      # 立刻先做一次完整侦察
        next_peer = 0.0
        while not self._stopping.is_set():
            full = time.monotonic() >= next_full
            try:
                if full:
                    self.poll_once()
                else:
                    self._tick_states()
                if time.monotonic() >= next_peer:
                    self._submit_peer_poll()
                    next_peer = time.monotonic() + peer_interval
            except Exception as exc:  # noqa: BLE001 - 轮询线程必须活着
                self._logger.error(f'轮询时出现异常：{type(exc).__name__}: {exc}', exc_info=True)
                if full:
                    # ⚠️ 失败时也要推进 next_full，否则它永远停在过去 —— 每一轮（默认 5 秒）
                    # 都会重试同一个失败并打一条带堆栈的错误日志，把真正的问题淹掉。
                    # 按整轮侦察的间隔退避，给它更多冷却时间。
                    next_full = time.monotonic() + self._config.check_interval
            else:
                if full:
                    next_full = time.monotonic() + self._config.check_interval
            try:
                if self._stopping.wait(interval):
                    return
            except (OverflowError, ValueError) as exc:
                # `Event.wait()` 对 inf / nan / 极大的值抛 OverflowError。这条以前在 try 之外，
                # 于是轮询线程**静默死亡**：自动休眠、唤醒、假服务端维护全部停止，
                # 而 MCDR 日志里没有任何记录（数值校验已经挡住了配置来源，这里是最后一道）。
                self._logger.error(f'轮询间隔 {interval!r} 不可用（{type(exc).__name__}: {exc}），'
                                   f'改用 60 秒继续；请检查 check_interval / state_tick')
                if self._stopping.wait(60.0):
                    return

    def _tick_states(self) -> None:
        """状态心跳：把每一行子服的状态都刷到秒级。

        - 本实例负责的：短超时状态查询 + 状态机 + 空闲计时；
        - 只监视的（别的实例负责 / 没人负责）：也做一次短超时查询刷新缓存快照。

        为什么连"只监视"的也要刷：状态表上那一行在没有可信来源时用的是这份缓存快照，
        而缓存原先只在侦察周期里更新 —— 对方实例挂了/那台服被外部关掉之后，
        状态表会拿着几分钟前的旧数据说"运行中"（线上反馈之一）。
        """
        managed = list(self._managed.values())
        # 已有新鲜对端快照的子服不必再由本实例重复做 SLP 探测
        live_from_peers = {
            data.get('name')
            for snapshot in self._collect_peer_snapshots()
            for data in snapshot['servers']
            if isinstance(data, dict) and data.get('role') in MANAGED_ROLES
        }
        watched = [e for e in self._config.servers
                   if e.name and e.name not in self._managed and e.name not in live_from_peers]
        targets = [m.entry for m in managed] + watched
        if not targets:
            return

        results: Dict[str, PingResult] = {}
        futures = {self._pool.submit(status_ping, e.host, e.port, 1.0): e for e in targets}
        budget = _ping_budget(len(futures), per_target=1.0)
        try:
            for future in concurrent.futures.as_completed(futures, timeout=budget):
                entry = futures[future]
                try:
                    results[entry.name] = future.result()
                except Exception as exc:  # noqa: BLE001
                    self._logger.debug(f'心跳查询 {entry.name} 失败：{type(exc).__name__}: {exc}')
        except concurrent.futures.TimeoutError:
            self._logger.debug(f'心跳状态查询超过 {int(budget)} 秒，保留已完成部分')

        for managed_server in managed:
            ping = results.get(managed_server.name)
            if ping is not None:
                self._last_ping[managed_server.name] = ping
            self._update_managed(managed_server, ping)
            if managed_server.role == 'self':
                # 本实例负责：玩家数来自 MCDR 的进出事件，永远是新鲜的，所以空闲计时
                # 也可以在这里跟着刷新（role=command 的人数靠状态查询，交给侦察就好）
                self._check_idle(managed_server)
        for entry in watched:
            ping = results.get(entry.name)
            if ping is not None:
                self._last_ping[entry.name] = ping
            self._views[entry.name] = self._build_view(entry, ping)
        for managed_server in managed:
            self._ensure_fake_server(managed_server, retry=True)
        # 对端探测**不在这里**做：它的节拍归 `_poll_loop`（每 state_tick 秒；心跳被关掉时
        # 也照样跑）。挂在这里就会漏掉 `state_tick ≤ 0` 那种配置 —— 那时轮询循环里
        # `full` 恒为真，`_tick_states` 一次都不会执行（IG-A-07）。
        self._reconcile_sleep_stats()

    def poll_once(self) -> None:
        """侦察一轮：更新所有子服状态、维护假服务端、判定空闲。"""
        results = self._ping_all()
        self._last_ping = results
        for entry in self._config.servers:
            self._views[entry.name] = self._build_view(entry, results.get(entry.name))

        for managed in self._managed.values():
            self._update_managed(managed, results.get(managed.name))
        for managed in self._managed.values():
            self._ensure_fake_server(managed, retry=True)
        for managed in self._managed.values():
            self._check_idle(managed)
        self._reconcile_sleep_stats()

    def _reconcile_sleep_stats(self) -> None:
        """按"当前确实在休眠"的集合校正统计里的休眠起点（见 `Stats.reconcile`）。

        插件重载会重建 Stats：正在睡的那台服在内存里没有起点，于是"已休眠时长"从重载那一刻
        起一直是 0，整段都不算。这里在每轮侦察 / 心跳后补一个起点。
        """
        self._stats.reconcile(managed.name for managed in self._managed.values()
                              if managed.state == State.SLEEPING)

    def _ping_all(self) -> Dict[str, PingResult]:
        entries = [e for e in self._config.servers if e.name]
        results: Dict[str, PingResult] = {}
        if not entries:
            return results
        futures = {
            self._pool.submit(status_ping, e.host, e.port, _PING_PER_TARGET): e
            for e in entries
        }
        budget = _ping_budget(len(futures))
        pending = set(futures)
        try:
            for future in concurrent.futures.as_completed(futures, timeout=budget):
                pending.discard(future)
                entry = futures[future]
                try:
                    results[entry.name] = future.result()
                except Exception as exc:  # noqa: BLE001
                    results[entry.name] = PingResult(online=False, error=f'{type(exc).__name__}: {exc}')
        except concurrent.futures.TimeoutError:
            # ⚠️ 这里以前会让 TimeoutError 直接冒出去，后果是**整轮侦察的副作用全丢**：
            # 状态刷新、假服务端维护、空闲判定一个都没跑，_poll_loop 记一条 ERROR 并把下一轮
            # 推后一整个 check_interval（默认 10 分钟）—— 自动休眠对全部子服停摆 10 分钟。
            # 现在：已经收到的结果照常保留（下面照旧逐台处理），没完成的按"这一轮没有数据"
            # 降级，并记一条能看出是哪几台的 warning。
            unfinished = sorted(futures[future].name for future in pending)
            self._logger.warning(
                f'状态查询未在 {int(budget)} 秒内全部完成（{len(pending)}/{len(futures)} 个未返回：'
                f'{", ".join(unfinished)}）—— 这些子服本轮按"没有数据"处理，其余照常刷新。'
                f'若反复出现，检查是否有大量子服不可达或本机线程池被占满'
            )
        return results

    def _build_view(self, entry: ServerEntry, ping: Optional[PingResult]) -> ServerView:
        managed = self._managed.get(entry.name)
        view = ServerView(
            name=entry.name, host=entry.host, port=entry.port,
            role=managed.role if managed else ('watch' if entry.role in ('auto', 'watch') else entry.role),
            # 只有"负责它"的实例才写实例名；只监视的实例留空，等真正负责它的那边报上来
            instance=self.instance_name if managed is not None else '',
            local=managed is not None,
        )
        ping = ping or PingResult()
        view.auto_sleep = bool(entry.auto_sleep)
        view.always_on = bool(entry.always_on)
        if managed is not None:
            view.state = managed.state.value
            view.locked = managed.locked
            view.detail = managed.detail
            view.players = self._display_players(managed)
            view.players_max = ping.players_max if ping.players_max >= 0 else -1
            view.idle_timeout = float(managed.entry.idle_timeout or self._config.idle_timeout)
            if managed.empty_since is not None and managed.state == State.RUNNING:
                view.idle_seconds = max(0.0, time.monotonic() - managed.empty_since)
        else:
            view.idle_timeout = float(entry.idle_timeout or self._config.idle_timeout)
            if ping.online and not ping.is_fake:
                view.state = State.RUNNING.value
                view.players = ping.players_online
                view.players_max = ping.players_max
            else:
                view.state = State.SLEEPING.value if ping.is_fake else State.OFFLINE.value
                view.players = 0 if ping.is_fake else -1
                view.detail = ping.error if not ping.online else ''
        return view

    def _display_players(self, managed: ManagedServer) -> int:
        """展示用的人数：优先用状态查询结果（和玩家在服务器列表里看到的一致）。"""
        if managed.slp.online and not managed.slp.is_fake and managed.slp.players_online >= 0:
            return managed.slp.players_online
        if managed.role == 'self':
            with managed.players_lock:
                players = set(managed.players)
            return len(self._filter_ignored(players))
        return -1

    # ================================================================== 状态维护

    def _update_managed(self, managed: ManagedServer, ping: Optional[PingResult]) -> None:
        managed.slp = ping or PingResult()
        now = time.monotonic()
        if managed.slp.online and not managed.slp.is_fake:
            # 记下"这次查询是什么时候做出来的"：它是唯一能纠正 MCDR 漏报离开的凭据
            managed.slp_at = now
            if managed.slp.players_online == 0:
                if managed.slp_zero_since is None:
                    managed.slp_zero_since = now
            else:
                managed.slp_zero_since = None
            with managed.players_lock:
                seen_sample = any(name in managed.players for name in (managed.slp.sample or []))
            if seen_sample:
                managed.players_seen_at = now
        else:
            # 查不通就不算"连续 0 人"（不能拿一个失败的结果去证明没人）
            managed.slp_zero_since = None
        if managed.action_in_progress:
            # 本实例正在执行休眠/唤醒动作：状态由动作线程负责，这里只做超时兜底
            if now - managed.state_since > self._config.startup_timeout + self._config.stop_timeout + 60:
                managed.action_in_progress = False
                self._set_state(managed, State.OFFLINE, self.tr('detail.state_timeout'))
            return

        if managed.role == 'self':
            running = self._mcdr.is_server_running()
            if running:
                new_state = State.RUNNING if self._is_ready(managed, ping) else State.STARTING
                if new_state == State.RUNNING and managed.started_at is None:
                    managed.started_at = now
                    managed.empty_since = None
            else:
                if managed.external_stop:
                    # 被后台 stop 关掉的：这是"已停止"，插件不接管端口（否则又变成"休眠"）
                    new_state = State.STOPPED
                elif managed.fake and managed.fake.running:
                    new_state = State.SLEEPING
                else:
                    new_state = State.OFFLINE
            self._settle_if_running(managed, new_state)
            self._set_state(managed, new_state)
        else:
            if managed.slp.online and not managed.slp.is_fake:
                new_state = State.RUNNING
                if managed.started_at is None:
                    managed.started_at = now
                    managed.empty_since = None
            elif managed.fake and managed.fake.running:
                new_state = State.SLEEPING
            else:
                new_state = State.OFFLINE
            # role=command 的子服由状态查询转 RUNNING，不经过 _do_wake —— 这正是
            # "外部唤醒不结算休眠时长"与"永不写 last_stopped_at"的另一半（见两个 helper）
            self._settle_if_running(managed, new_state)
            self._note_external_stop(managed, new_state)
            self._set_state(managed, new_state)

        if self._config.debug:
            players, note = self._effective_players(managed)
            idle = '-'
            if managed.empty_since is not None:
                idle = f'{int(now - managed.empty_since)}s'
            self._logger.debug(
                f'[侦察] {managed.name}: state={managed.state.value} players={players} '
                f'idle={idle} locked={managed.locked} ({note})'
            )

    def _settle_if_running(self, managed: ManagedServer, new_state: State) -> None:
        """状态即将变成 RUNNING，而它此前不是在跑：结算上一段休眠。

        入口必须覆盖**所有**"服务端确实起来了"的路径，而不是只有 `_do_wake`：
        - 管理员从 MCDR 控制台 / 脚本直接开服（`on_server_startup`）；
        - `role=command` 的子服由状态查询转 RUNNING。
        这两条都不经过 `note_wake`，而 `note_wake` 是唯一会 pop `_sleeping_since` 的地方 ——
        少了结算，`!!ig stats` 的"已休眠时长"会从那一刻起一直涨（每小时多算 3600 秒）。
        `settle()` 只结算时长、不加唤醒计数，且对同一台服重复调用是幂等的。
        """
        if new_state != State.RUNNING or managed.state == State.RUNNING:
            return
        seconds = self._stats.settle(managed.name)
        if seconds:
            self._logger.info(f'{managed.name}: 已恢复运行（非插件唤醒），本次休眠 {int(seconds)} 秒')
        # 它又跑起来了：上一段"停机"到此为止（下次唤醒时才算得出停机时长）
        managed.last_stopped_at = None

    def _note_external_stop(self, managed: ManagedServer, new_state: State) -> None:
        """由在线转离线时补一次 `last_stopped_at`（覆盖"外部停服"）。

        `last_stopped_at` 原先只在 `on_server_stop` 里写，而那个函数被 `role == 'self'`
        收在分支内；`role=command` 的子服只能等本实例发停止命令，没人记账 —— 于是
        `_down_seconds()` 恒为 None、样本的 gap 恒为 None，冷 / 热启动分桶对它们永久失效
        （纯 role=command 正是本插件主推的部署形态之一）。
        """
        if managed.state != State.RUNNING or new_state == State.RUNNING:
            return
        if managed.last_stopped_at is None:
            managed.last_stopped_at = time.monotonic()

    def _is_ready(self, managed: ManagedServer, ping: Optional[PingResult]) -> bool:
        """服务端是否已经可供玩家连接。

        三个信号，任一成立即算就绪（不同服务端的日志格式差异很大，单一信号不够）：
        1. MCDR 的「启动完成」标志；
        2. 协议层状态查询能通（端口已经在收玩家）；
        3. MCDR 说进程活着、且端口能接受 TCP 连接 —— 给"服务端关掉了 enable-status、
           状态查询不通"的情况兜底。进程活着时假服务端不会占端口（有反向守卫），
           所以端口能连上就说明是真实服务端。
        """
        try:
            if self._mcdr.is_server_startup():
                return True
        except Exception as exc:  # noqa: BLE001
            self._logger.debug(f'查询 MCDR 启动标志失败：{type(exc).__name__}: {exc}')
        ready = bool(ping is not None and ping.online and not ping.is_fake)
        if not ready and self._process_alive(managed):
            ready = self._port_open(managed)
            if ready and not managed.ready_fallback_logged:
                managed.ready_fallback_logged = True
                self._logger.info(f'{managed.name}: 进程在跑且端口已能连接，按"已就绪"处理')
            return ready
        if ready and not managed.ready_fallback_logged:
            managed.ready_fallback_logged = True
            self._logger.info(f'{managed.name}: MCDR 未报告启动完成，但状态查询已可用，按"已就绪"处理')
        return ready

    def _process_alive(self, managed: ManagedServer) -> bool:
        """MCDR 管的那个服务端进程是否还活着（role=command 的子服问不了）。"""
        if managed.role != 'self':
            return False
        try:
            return bool(self._mcdr.is_server_running())
        except Exception:  # noqa: BLE001
            return False

    def _port_open(self, managed: ManagedServer) -> bool:
        """便宜的"端口能不能连上"探测（不做完整的协议状态查询）。"""
        # port_open 的契约是"不抛异常"（越界端口也已被它转成 False）
        return port_open(managed.entry.host or '127.0.0.1', managed.entry.port, 1.0)

    def _set_state(self, managed: ManagedServer, state: State, detail: str = '') -> None:
        if managed.state == state and managed.detail == detail:
            return
        old = managed.state
        managed.state = state
        managed.state_since = time.monotonic()
        if detail:
            managed.detail = detail
        elif state not in (State.OFFLINE, State.UNKNOWN, State.STOPPED):
            # OFFLINE / UNKNOWN / STOPPED 保留上一次的说明：心跳每几秒就重设一次状态，
            # 若在这里清空，玩家在浮窗里就再也看不到"为什么没跑"了
            managed.detail = ''
        if old != state:
            self._logger.info(f'{managed.name}: {old.value} -> {state.value}'
                              + (f'（{detail}）' if detail else ''))
            with self._recent_lock:
                self._recent.append(
                    (time.monotonic(),
                     f'{managed.name}: {old.value} -> {state.value}'
                     + (f'（{detail}）' if detail else '')))
            if state != State.RUNNING:
                managed.empty_since = None
            # 告诉对端"我这台子服的状态变了"。它与玩家可见的通知是**两条通道**：
            # 以前这件事靠 `_announce(...)` 的文案顺带做，于是 `announce.enabled = false`
            # 时连总线广播都不发，对端的快照与健康度再没有更新来源（配合 state_tick ≤ 0
            # 就是彻底不更新）。
            self._broadcast_peer_state_change()

    def _broadcast_peer_state_change(self) -> None:
        """只通知对端"状态变了"（不走本地喊话，也不受 announce.enabled 影响）。"""
        addresses = self._peer_addresses()
        if not addresses:
            return
        try:
            self._bus.broadcast_async(addresses, {'type': 'announce', 'kind': 'state',
                                                  'instance': self.instance_name})
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响状态机
            self._logger.debug(f'广播状态变化失败：{type(exc).__name__}: {exc}')

    # ================================================================== 空闲判定

    def _effective_players(self, managed: ManagedServer) -> Tuple[Optional[int], str]:
        """返回 (用于空闲判定的玩家数, 说明)；None 表示当前无法可信判断，此时绝不休眠。"""
        slp_ok = managed.slp.online and not managed.slp.is_fake
        slp_count = managed.slp.players_online if slp_ok else -1

        if managed.role == 'self':
            self._drop_stale_players(managed)
            with managed.players_lock:
                players = set(managed.players)
            filtered = self._filter_ignored(players)
            if len(filtered) > 0:
                return len(filtered), f'MCDR 事件计数 {len(filtered)}'
            if slp_count > 0:
                # 事件说没人、查询说有人：可能是假人（被 ignore_players 忽略）或服务端隐藏了玩家列表
                sample = managed.slp.sample
                if sample and slp_count <= len(sample) and all(self._is_ignored(n) for n in sample):
                    return 0, f'查询到 {slp_count} 人但均为 ignore_players 指定的假人'
                return None, f'事件计数 0 但状态查询显示 {slp_count} 人，计数不一致'
            return 0, f'事件计数 0 / 查询 {slp_count}'

        if slp_count < 0:
            return None, '状态查询不可用'
        return slp_count, f'查询 {slp_count}'

    def _check_idle(self, managed: ManagedServer) -> None:
        """维护"连续无人多久"，并在到阈值时休眠。

        ⚠️ 空闲计时与"要不要自动休眠"是两件独立的事：
        以前这里一进门就把 `auto_sleep=False` / 已锁定的子服 `empty_since` 清成 None，
        于是那些子服的"空闲"永远显示 `-`（用户反馈"从来没见过这里有数字"就是这个）。
        现在**照常计时**（状态表/浮窗要显示这个数），只是不据此关服而已。
        """
        now = time.monotonic()
        if managed.state != State.RUNNING:
            managed.empty_since = None
            return

        players, note = self._effective_players(managed)
        if players is None:
            # 数不清人：既不改计时、也不关服（宁可不动，也不要拿不可信的数据做判断）
            if managed.empty_since is not None:
                self._logger.debug(f'{managed.name}: {note}，暂不累计空闲时间')
            return
        if players > 0:
            if managed.empty_since is not None:
                self._logger.info(f'{managed.name}: 有玩家进入，空闲计时清零')
            managed.empty_since = None
            return

        if managed.empty_since is None:
            managed.empty_since = now
            self._logger.info(f'{managed.name}: 已无玩家，开始空闲计时（阈值 {int(managed.idle_timeout)} 秒）')
            return

        timeout = managed.idle_timeout or self._config.idle_timeout
        sleep_allowed = (managed.role in MANAGED_ROLES
                         and managed.entry.auto_sleep and not managed.locked
                         and not managed.entry.always_on)
        if not sleep_allowed:
            return                      # 只计时，不管服（浮窗里仍然能看到空闲多久）

        if managed.busy_until > now:
            # 服务端正在忙（备份 / 保存）：这一轮先不动它，空闲计时照常累计 ——
            # 等它忙完，下一轮就会照常关服
            self._logger.debug(f'{managed.name}: 服务端正在忙，延后自动休眠'
                               f'（还剩 {int(managed.busy_until - now)} 秒）')
            return

        idle = now - managed.empty_since
        if idle < timeout:
            return                      # 还没到点，继续计时

        # 保护期检查：服务端就绪后这段时间内不判定空闲（被唤醒的场景同样由它保护）
        if managed.started_at is not None and now - managed.started_at < self._config.min_uptime:
            return

        self._logger.info(f'{managed.name}: 连续 {int(idle)} 秒无人，转入后台自动休眠（{note}）')
        # ⚠️ 不在轮询线程里同步跑 sleep_server：它要等到服务端停稳（`stop_timeout` 默认 180 秒），
        # 而它是 poll_once / _tick_states 的一部分 —— 那期间本实例的状态心跳、假服务端维护、
        # 其它子服的空闲判定全部停摆（实测 stop_timeout=3.0 就阻塞 3.05 秒；默认配置下是 3 分钟）。
        # 命令层与远程动作早就把这两件事丢后台了，只有自动休眠这条路径还是同步的。
        self._sleep_in_background(managed.name, reason='idle', by='system')
        # 立刻清掉空闲计时：动作线程会把它推进 STOPPING，而 _check_idle 只在 RUNNING 时计时 ——
        # 不清的话，动作失败后下一轮会拿着同一个 empty_since 再判一次（日志会被刷满）。
        managed.empty_since = None

    # ================================================================== 休眠

    @contextlib.contextmanager
    def _action(self, managed: ManagedServer):
        """标记「本实例正在执行休眠/唤醒动作」，期间不让轮询线程改写状态。"""
        managed.action_in_progress = True
        try:
            yield
        finally:
            managed.action_in_progress = False

    def _drop_stale_players(self, managed: ManagedServer) -> List[str]:
        """清掉"MCDR 没报告它离开、但服务端自己说没人在线"的那些名字。

        ⚠️ 线上真实踩到：新版本 Minecraft 把进出消息写成 `System chat: Pau1am left the game`，
        而 MCDR 的 vanilla_handler 对 `X left the game` 用的是 **fullmatch**，前缀对不上 →
        `on_player_left` 永远不触发。后果：玩家早就退了，插件还认为他在线，
        于是**空闲计时不开始、`!!ig sleep` 一直被拒**（用户反馈就是这个）。

        这里用"服务端自己的状态查询"兜底，但动手条件很严（宁可不动）：
        1. 那次查询成功、且不是假服务端答的；
        2. 查询说这台服 **0 人在线**，而且是**连续** `STALE_PLAYER_SECONDS` 秒都这么说
           —— 一次"0 人"可能只是玩家刚进来那一瞬间的旧结论，不能拿它把人踢掉；
        3. 这台服"变空"是发生在"最后一次确认有人"**之后**的 —— 否则那是玩家还没进来时的
           空服结论，拿它当"人已经走了"就可能把有人的服关掉。
        满足三条才清，并记一条 warning 方便排查（正常的服务端不会走到这里）。
        """
        with managed.players_lock:
            if not managed.players:
                return []
        if not (managed.slp.online and not managed.slp.is_fake):
            return []
        if managed.slp.players_online != 0:
            return []
        zero_since = managed.slp_zero_since
        if zero_since is None or time.monotonic() - zero_since < STALE_PLAYER_SECONDS:
            return []
        if managed.players_seen_at >= zero_since:
            return []
        with managed.players_lock:
            if not managed.players:
                return []
            gone = sorted(managed.players)
            managed.players.clear()
        age = max(0, int(time.monotonic() - managed.slp_at))
        self._logger.warning(
            f'{managed.name}: 状态查询已经连续 {int(STALE_PLAYER_SECONDS)} 秒以上报"0 人在线"'
            f'（最近一次是 {age} 秒前做的），但 MCDR 没有报告 {", ".join(gone)} 离开 —— '
            f'已按查询结果清掉。多半是 MCDR 没解析出这台服务端的"离开"消息'
            f'（例如 `System chat: X left the game`）'
        )
        return gone

    def _player_names(self, managed: ManagedServer) -> List[str]:
        """能拿到名字就给出名字（用于"还有谁在线"的提示）。"""
        if managed.role == 'self':
            with managed.players_lock:
                players = set(managed.players)
            names = self._filter_ignored(players)
            if names:
                return sorted(names)
        sample = [name for name in (managed.slp.sample or []) if not self._is_ignored(name)]
        return sorted(sample)

    def _can_sleep(self, managed: ManagedServer) -> Tuple[bool, str]:
        """能不能休眠这台子服。

        用户要求：**不能休眠还有玩家的服务器**（手动指令也拒绝）。计数不可信时同样不放行 ——
        `_effective_players` 在"事件说没人、查询说有人"这类矛盾场景下会返回 None，
        这种情况下宁可不动它。

        配成常驻（`always_on`）的子服直接拒，跟有没有人玩无关。
        """
        if managed.entry.always_on:
            return False, self.tr('action.always_on', server=managed.name)
        players, note = self._effective_players(managed)
        if players == 0:
            return True, ''
        if players is None:
            return False, self.tr('action.sleep_unknown_players', server=managed.name, detail=note)
        names = self._player_names(managed)
        if names:
            shown = ', '.join(names[:8]) + ('…' if len(names) > 8 else '')
            return False, self.tr('action.sleep_has_players', server=managed.name,
                                  count=players, players=shown)
        return False, self.tr('action.sleep_has_players_anon', server=managed.name, count=players)

    def sleep_checklist(self, name: str) -> List[Tuple[bool, str]]:
        """列出"现在能不能休眠这台服"的逐条判定（给 `!!ig diag` 用）。

        返回 [(是否通过, 说明)]，顺序就是判定的顺序：管理员一眼能看出**卡在哪一条**，
        不用去翻日志猜（线上反馈："为什么它还不休眠"是个答不上来的问题）。
        """
        tr = self.tr
        managed = self._managed.get(name)
        if managed is None:
            return [(False, tr('diag.check.owner.fail'))]
        checks: List[Tuple[bool, str]] = []
        managed_here = managed.role in MANAGED_ROLES
        checks.append((managed_here, tr('diag.check.owner.ok' if managed_here
                                         else 'diag.check.owner.fail')))
        if not managed_here:
            return checks
        running = managed.state == State.RUNNING
        checks.append((running, tr('diag.check.state.ok' if running else 'diag.check.state.fail',
                                   state=self.state_text(managed.state))))

        # 开关类：常驻 / 关掉了自动休眠 / 被锁定 —— 只要有一条成立就不会自动关它
        if managed.entry.always_on:
            switch_ok, switch_key = False, 'diag.check.switch.always_on'
        elif not managed.entry.auto_sleep:
            switch_ok, switch_key = False, 'diag.check.switch.auto_off'
        elif managed.locked:
            switch_ok, switch_key = False, 'diag.check.switch.locked'
        else:
            switch_ok, switch_key = True, 'diag.check.switch.ok'
        checks.append((switch_ok, tr(switch_key)))

        players, note = self._effective_players(managed)
        if players is None:
            checks.append((False, tr('diag.check.players.unknown', detail=note)))
        elif players > 0:
            checks.append((False, tr('diag.check.players.some', count=players)))
        else:
            checks.append((True, tr('diag.check.players.none')))

        busy_left = managed.busy_until - time.monotonic()
        checks.append((busy_left <= 0,
                       tr('diag.check.busy' if busy_left > 0 else 'diag.check.busy.ok',
                          seconds=int(max(0.0, busy_left)))))

        if managed.state == State.RUNNING:
            limit = int((managed.idle_timeout or self._config.idle_timeout) // 60)
            if managed.empty_since is None:
                checks.append((False, tr('diag.check.idle.none', limit=limit)))
            else:
                idle = int((time.monotonic() - managed.empty_since) // 60)
                reached = (time.monotonic() - managed.empty_since) >= (managed.idle_timeout
                                                                       or self._config.idle_timeout)
                checks.append((reached, tr('diag.check.idle.reached' if reached
                                           else 'diag.check.idle.waiting',
                                           idle=idle, limit=limit)))
        return checks

    def sleep_server(self, name: str, reason: str = 'manual', by: str = 'system') -> Tuple[bool, str]:
        """休眠一个由本实例负责的子服（阻塞直到停止完成或超时）。

        ⚠️ 这个函数会阻塞（最坏几十秒），**不要在 MCDR 的命令回调里直接调用** ——
        命令层已经把它放到后台线程里执行（否则 MCDR 会报"TaskExecutor 线程十秒没有响应"）。
        """
        managed = self._managed.get(name)
        if managed is None:
            return False, self.tr('action.not_managed', server=name)
        with managed.action_lock, self._action(managed):
            if managed.state != State.RUNNING:
                return False, self.tr('action.sleep_not_needed', server=name,
                                      state=self.state_text(managed.state))
            if reason == 'idle' and (managed.locked or not managed.entry.auto_sleep):
                return False, self.tr('action.sleep_disabled', server=name)

            allowed, why_not = self._can_sleep(managed)
            if not allowed:
                self._logger.info(f'{name}: 拒绝休眠（{reason}，{by}）—— {why_not}')
                return False, why_not

            idle_minutes = 0
            if managed.empty_since is not None:
                idle_minutes = int((time.monotonic() - managed.empty_since) // 60)

            self._set_state(managed, State.STOPPING, self.tr('detail.sleep_reason', reason=reason, by=by))
            try:
                if managed.role == 'self':
                    managed.stop_event.clear()
                    self._mcdr.stop()
                else:
                    self._run_command(managed.entry.stop_command, managed.entry.working_directory,
                                      'internal.what_stop_command', name)
            except Exception as exc:  # noqa: BLE001
                self._set_state(managed, State.RUNNING, self.tr('action.stop_failed', error=exc))
                return False, self.tr('action.stop_failed', error=exc)

            if not self._wait_stopped(managed, self._config.stop_timeout):
                self._set_state(managed, State.RUNNING, self.tr('detail.wait_stop_timeout'))
                return False, self.tr('action.sleep_timeout', server=name)

            if managed.role != 'self':
                # role=command 的子服不经过 on_server_stop（那是 MCDR 事件，只有 role=self 才有），
                # 所以"停机时刻"必须在这里记：少了它，_down_seconds 恒为 None、样本的 gap 恒为
                # None，冷 / 热启动分桶对它们永久失效（纯 role=command 是本插件主推形态之一）。
                managed.last_stopped_at = time.monotonic()

            # 端口彻底释放后交给假服务端接管（等太久就转后台线程，见 _take_over_port）
            self._take_over_port(managed, timeout=min(5.0, self._config.port_release_timeout))
            if managed.fake is not None and managed.fake.running:
                self._set_state(managed, State.SLEEPING, self.tr('detail.sleeping_ready'))
            else:
                self._set_state(managed, State.OFFLINE, self.tr('detail.stopped_no_fake'))
            self._announce(self.tr(
                'announce.sleeping',
                server=name, minutes=idle_minutes,
                seconds=int(managed.idle_timeout or self._config.idle_timeout),
                detail=reason,
            ))
            self._logger.info(f'{name} 已休眠（{reason}，{by}）')
            self._stats.note_sleep(name)
            managed.started_at = None
            return True, self.tr('action.sleep_stopped', server=name)

    def _takeover_retry_loop(self, managed: ManagedServer) -> None:
        """后台持续抢端口，直到接管、被唤醒、或者**到点放弃**。

        为什么要有"到点放弃"与退避：循环条件只有 `_stopping` 与"状态变成 STARTING/RUNNING"。
        当端口被一个**不响应 Minecraft 状态查询**的东西占着（`enable-status=false` 的真实服务端、
        卡死的残留监听、别的服务）时，"可以强接管"成立而 bind 又未必成功，于是永不放弃：
        实测 5 秒内 20 次判定（每次都含最长 1 秒的协议探测），而只有第一次有 warning，
        之后没有任何"我放弃了"的可诊断信号。
        """
        started = time.monotonic()
        attempt = 0
        while not self._stopping.is_set():
            if managed.state in (State.STARTING, State.RUNNING):
                return          # 有人把它唤醒了，端口要留给真实服务端
            # 协议探测（最长 1 秒）降频：每 3 轮才做一次，其余轮次只重试 bind
            force = self._can_force_take_over(managed) if attempt % 3 == 0 else False
            self._ensure_fake_server(managed, force=force)
            if managed.fake is not None and managed.fake.running:
                self._logger.info(f'{managed.name}: 假服务端已接管 {managed.entry.port}，'
                                  f'玩家连接现在能触发自动唤醒')
                return
            elapsed = time.monotonic() - started
            if elapsed >= _TAKEOVER_RETRY_MAX_SECONDS:
                reason = managed.fake.last_error if managed.fake else '端口一直被占用'
                self._logger.warning(
                    f'{managed.name}: 已连续 {int(elapsed)} 秒没能把端口 {managed.entry.port} '
                    f'交给假服务端（{reason}）—— 放弃后台重试。这期间玩家连接会被拒绝；'
                    f'请检查端口上到底是谁在监听（netstat / lsof），或下次唤醒后再试'
                )
                if managed.state == State.OFFLINE:
                    managed.detail = self.tr('detail.takeover_give_up',
                                             port=managed.entry.port, seconds=int(elapsed))
                return
            attempt += 1
            delay = _TAKEOVER_RETRY_STEPS[min(attempt - 1, len(_TAKEOVER_RETRY_STEPS) - 1)]
            self._stopping.wait(delay)

    def _wait_stopped(self, managed: ManagedServer, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stopping.is_set():
            if managed.role == 'self':
                if managed.stop_event.wait(0.5):
                    # 进程退出后端口可能还没释放，交给 _ensure_fake_server 重试
                    return True
                if not self._mcdr.is_server_running():
                    return True
            else:
                if not port_open(managed.entry.host, managed.entry.port, 0.5):
                    return True
                self._stopping.wait(0.5)
        return False

    # ================================================================== 唤醒

    def wake_server(self, name: str, reason: str = 'manual', by: str = 'system',
                    trigger_player: Optional[str] = None, blocking: bool = False) -> Tuple[bool, str]:
        """唤醒一个休眠中的子服。默认异步执行（启动可能要几十秒）。

        blocking=True 时会等到服务端就绪（或失败）再返回，并给出最终结果 ——
        命令层用它来"先回一句正在启动，完成后再说结果"。
        """
        managed = self._managed.get(name)
        if managed is None:
            return False, self.tr('action.not_managed', server=name)
        with managed.wake_lock:
            if managed.locked:
                return False, self.tr('action.wake_locked', server=name, count=managed.wake_failures)
            if managed.state == State.RUNNING:
                return True, self.tr('action.already_running', server=name)
            if managed.state == State.STARTING:
                return True, self.tr('action.starting', server=name)
            if managed.state == State.STOPPING:
                return False, self.tr('action.stopping_wait', server=name)
            if reason == 'connect' and not managed.entry.auto_wake:
                return False, self.tr('action.wake_disabled', server=name)

            now = time.monotonic()
            if reason == 'connect' and now - managed.last_wake_ts < self._config.wake_cooldown:
                return True, self.tr('action.wake_cooldown', server=name)
            managed.last_wake_ts = now

        thread = threading.Thread(
            target=self._do_wake,
            args=(managed, reason, by, trigger_player),
            name=f'IdleGuard-Wake-{name}',
            daemon=True,
        )
        thread.start()
        if not blocking:
            return True, self.tr('action.wake_started', server=name)

        thread.join(timeout=self._config.startup_timeout + self._config.port_release_timeout + 10)
        return self._wake_result(managed)

    def _wake_result(self, managed: ManagedServer) -> Tuple[bool, str]:
        """把唤醒线程的最终状态翻译成给命令来源的结果。"""
        name = managed.name
        if managed.state == State.RUNNING:
            seconds = int(managed.last_startup_seconds or 0)
            if seconds > 0:
                return True, self.tr('action.wake_done', server=name, seconds=seconds)
            return True, self.tr('action.wake_done_simple', server=name)
        if managed.state in (State.STARTING, State.STOPPING):
            return True, self.tr('action.starting', server=name)
        return False, self.tr('action.wake_failed', server=name, detail=managed.detail or '?')

    def _do_wake(self, managed: ManagedServer, reason: str, by: str,
                 trigger_player: Optional[str]) -> None:
        """唤醒线程体（`wake_server` 用它起线程）。

        ⚠️ 这里必须兜住**所有**异常：未捕获的线程异常只会走 `threading.excepthook`，
        MCDR 日志里一句都没有；而此刻状态已经被置成 STARTING、假服务端也已经撤下 ——
        表现是"这台服永远显示启动中、`!!ig sleep` 被正在启动中拒绝、自动休眠对它失效"，
        管理员完全无从下手（线上就是这么踩的）。所以：记 error + 走 `_wake_failed`
        把状态机和假服务端放回可用状态。
        """
        try:
            self._do_wake_inner(managed, reason, by, trigger_player)
        except Exception as exc:  # noqa: BLE001
            self._logger.error(
                f'{managed.name} 唤醒过程中出现未预期异常：{type(exc).__name__}: {exc}',
                exc_info=True,
            )
            with contextlib.suppress(Exception):
                self._wake_failed(managed, detail=f'{type(exc).__name__}: {exc}')

    def _do_wake_inner(self, managed: ManagedServer, reason: str, by: str,
                       trigger_player: Optional[str]) -> None:
        with managed.action_lock:
            if self._stopping.is_set() or managed.locked:
                return
            if managed.state in (State.RUNNING, State.STARTING, State.STOPPING):
                return
            if reason == 'connect' and not managed.entry.auto_wake:
                return
            with self._action(managed):
                self._do_wake_locked(managed, reason, by, trigger_player)

    def _do_wake_locked(self, managed: ManagedServer, reason: str, by: str,
                        trigger_player: Optional[str]) -> None:
        name = managed.name
        # 本实例要把它重新管起来了（下面是"启服务端 / 接管端口"的动作），
        # 之前那次"被外部停止"的结论作废
        managed.external_stop = False
        self._set_state(managed, State.STARTING, self.tr('detail.wake_reason', reason=reason, by=by))
        self._announce(self.tr(
            'announce.waking',
            server=name,
            player=trigger_player or '有人',
            eta=int(self._eta(managed)),
        ))

        # 1) 先把假服务端撤下来，等端口彻底空闲，否则真实服务端会绑定失败
        if managed.fake is not None and managed.fake.running:
            managed.fake.stop()
        if not self._wait_port_free(managed, self._config.port_release_timeout):
            self._wake_failed(managed, 'detail.wake_port_busy')
            return

        # 2) 启动
        managed.launch_started = time.monotonic()
        managed.startup_event.clear()
        try:
            if managed.role == 'self':
                self._mcdr.start()
            else:
                self._run_command(managed.entry.start_command, managed.entry.working_directory,
                                  'internal.what_start_command', name)
        except Exception as exc:  # noqa: BLE001
            self._wake_failed(managed, 'detail.wake_start_failed', error=exc)
            return

        # 3) 等待就绪
        timeout = self._config.startup_timeout
        if not self._wait_ready(managed, timeout):
            if self._stopping.is_set():
                return
            self._wake_failed(managed, 'detail.wake_ready_timeout', seconds=int(timeout))
            return

        # 4) 成功
        elapsed = time.monotonic() - (managed.launch_started or time.monotonic())
        # 记下这次的真实耗时（落盘）：下次给玩家的"预计 xx 秒"就照这次写
        self._remember_startup_seconds(name, elapsed, self._down_seconds(managed))
        managed.wake_failures = 0
        managed.started_at = time.monotonic()
        managed.last_stopped_at = None
        managed.empty_since = None
        self._set_state(managed, State.RUNNING, '')
        slept = self._stats.note_wake(name)
        self._logger.info(f'{name} 已就绪，本次启动耗时 {elapsed:.1f} 秒'
                          + (f'（本次休眠 {int(slept)} 秒）' if slept else ''))
        self._announce(self.tr(
            'announce.opened', server=name, seconds=int(elapsed), player=trigger_player or '',
        ))

        # 单独提醒刚才被挡回去的玩家（顺便给个音效：他多半已经切去做别的事了，
        # 只看聊天栏容易漏掉这条"服开好了"）
        if self._config.announce.tell_attempt_players:
            sound = self._config.announce.sound
            now = time.monotonic()
            window = self._config.player_attempt_window
            for player in managed.attempt_players(now, window):
                if self._has_player(player):
                    self.tell_player(player, self.tr(
                        'announce.tell_player', server=name, seconds=int(elapsed),
                    ))
                    self.play_sound(player, sound)
                else:
                    # 他还不在任何服务端里（被挡回客户端了）：此刻 tell 发不出去，
                    # 先记下来，等他真正进服时再补（见 on_player_joined）
                    managed.remember_greeting(player, now + window)

    def _wait_port_free(self, managed: ManagedServer, timeout: float) -> bool:
        """等端口上的监听者退干净，好让真实服务端能绑上。

        判据是「还有没有人在监听」，而不是「本机能不能 bind 上」：假服务端刚撤下时，
        端口上常挂着几次状态查询留下的 TIME_WAIT —— POSIX 上不带 SO_REUSEADDR 的 bind
        会因此失败，但它并不妨碍真实服务端起来。拿 bind 当判据会白等到超时（CI 上
        一整批唤醒相关的测试就是这么挂的）。真有人在监听（服务端还没退干净）时才会
        继续等，而那正是要拦住的情况。
        """
        host = managed.entry.host
        port = managed.entry.port
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stopping.is_set():
            if not port_open(host, port, 0.5):
                return True
            self._stopping.wait(0.5)
        self._logger.warning(
            f'{managed.name}: 端口 {host}:{port} 上一直有监听者，放弃本轮唤醒'
            f'（本机 bind 探测结果：{bind_error(FAKE_SERVER_BIND, port)}）'
        )
        return False

    def _wait_ready(self, managed: ManagedServer, timeout: float) -> bool:
        """等待服务端真正可被玩家连接：优先 MCDR 的启动完成事件，辅以状态查询。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stopping.is_set():
            if managed.role == 'self':
                if managed.startup_event.wait(0.5):
                    return True
                if self._mcdr.is_server_startup():
                    return True
                if not self._mcdr.is_server_running():
                    managed.detail = self.tr('detail.process_exited')
                    return False
            result = status_ping(managed.entry.host, managed.entry.port, 1.5)
            if result.online and not result.is_fake:
                return True
            if managed.role != 'self':
                self._stopping.wait(0.5)
        return False

    def _wake_failed(self, managed: ManagedServer, detail_key: Optional[str] = None, **args) -> None:
        """唤醒失败：记状态、放回假服务端、广播失败，并在连续失败过多时锁定。

        detail_key 为文案键；为空时用 args['detail'] 里的原始文本。
        """
        detail = self.tr(detail_key, **args) if detail_key else str(args.get('detail') or '')
        managed.wake_failures += 1
        # 这次尝试已经结束（而且失败了），把冷却时间戳清掉：否则接下来 wake_cooldown
        # （默认 15 秒）里玩家再连进来会被挡下，还会收到一句与事实不符的「正在启动中」
        # —— 状态其实已经被放回"未运行"。重试风暴由 action_lock 串行化 + 连续失败
        # max_wake_failures 次之后的自动锁定兜住，不需要靠这条冷却。
        managed.last_wake_ts = 0.0
        self._logger.error(f'{managed.name} 唤醒失败（第 {managed.wake_failures} 次）：{detail}')
        self._set_state(managed, State.OFFLINE, detail)
        self._ensure_fake_server(managed, retry=True)
        self._announce(self.tr('announce.failed', server=managed.name, detail=detail))
        if managed.wake_failures >= self._config.max_wake_failures:
            managed.locked = True
            # 状态说明里点明"已锁定"（这条文案以前是零引用的死键）：状态表/浮窗上
            # 只看到"未运行"时，管理员不知道还要先 !!ig unlock
            managed.detail = self.tr('detail.locked_after_failures')
            self._announce(self.tr('announce.locked', server=managed.name, count=managed.wake_failures))
            self._logger.error(f'{managed.name} 连续 {managed.wake_failures} 次启动失败，已锁定自动唤醒')

    # ---- 实测启动耗时（用来给玩家报 ETA）----

    def _resolve_data_dir(self) -> Optional[str]:
        """MCDR 给插件的 data 目录（`config/idle_guard`）；拿不到就不落盘，只留内存。"""
        getter = getattr(self._mcdr, 'get_data_folder', None)
        if not callable(getter):
            return None
        try:
            return os.path.abspath(getter())
        except Exception as exc:  # noqa: BLE001
            self._logger.debug(f'拿不到插件数据目录，启动耗时不落盘：{type(exc).__name__}: {exc}')
            return None

    def _load_startup_seconds(self) -> Dict[str, List[StartupSample]]:
        if self._data_dir is None:
            return {}
        path = os.path.join(self._data_dir, _STARTUP_STATS_FILE)
        data = load_json_or_quarantine(
            path,
            on_error=lambda exc: self._logger.warning(
                f'启动耗时记录读取失败（已隔离为 .corrupt，本次从零开始）：'
                f'{type(exc).__name__}: {exc}'
            ),
        )
        result: Dict[str, List[StartupSample]] = {}
        if isinstance(data, dict):
            for name, value in data.items():
                if not isinstance(name, str):
                    continue
                # 新格式：{"survival": [[11.7, 45.0], [12.4, 3600.0]]}（耗时 + 停机时长）；
                # 旧格式：{"survival": 11.7} 或 {"survival": [11.7, 12.4]} —— 照样能读，
                # 老用户的文件不用手动改，跑几次之后样本自然攒成新格式
                raw = value if isinstance(value, list) else [value]
                samples = [parsed for parsed in (_parse_startup_sample(item) for item in raw)
                           if parsed is not None]
                if samples:
                    result[name] = samples[-_STARTUP_SAMPLES_MAX:]
        return result

    def _remember_startup_seconds(self, name: str, seconds: float,
                                  down_seconds: Optional[float] = None) -> None:
        """记下这次实测的启动耗时（内存 + 落盘），ETA 用这些样本的中位数。

        `down_seconds` = 距上次停止过了多久，用来把样本分成冷 / 热启动两桶。
        落盘与 `Stats.save()` 同一套做法：**锁内浅拷贝 + 写 .tmp + os.replace**。
        以前是 `open(path, 'w') + json.dump`，而写者来自每个 `_do_wake` 线程 ——
        两个子服同时唤醒就会互相截断（实测 40 轮并发写里 7 轮产出 `json.load` 读不动的文件），
        读端又只记一条 debug 就返回 {}，于是**全部**子服的启动耗时样本清零。
        """
        seconds = max(0.5, round(float(seconds), 1))
        if down_seconds is not None:
            down_seconds = max(0.0, round(float(down_seconds), 1))
        with self._startup_lock:
            samples = self._startup_seconds.setdefault(name, [])
            samples.append((seconds, down_seconds))
            del samples[:-_STARTUP_SAMPLES_MAX]
            payload = {server: [list(sample) for sample in values]
                       for server, values in self._startup_seconds.items()}
        managed = self._managed.get(name)
        if managed is not None:
            managed.last_startup_seconds = seconds
        shown = ' / '.join(f'{value[0]:.1f}' for value in samples)
        cold_hot = ''
        if down_seconds is not None:
            cold_hot = ('（热启动：停机 {:.0f} 秒）' if down_seconds <= self._config.hot_startup_window
                        else '（冷启动：停机 {:.0f} 秒）').format(down_seconds)
        self._logger.info(
            f'{name}: 启动耗时 {seconds:.1f} 秒{cold_hot}'
            f'（最近 {len(samples)} 次 {shown}），'
            f'下次报 ETA 用中位数 {_median([value[0] for value in samples]):.1f} 秒'
        )
        if self._data_dir is None:
            return
        path = os.path.join(self._data_dir, _STARTUP_STATS_FILE)
        try:
            write_json_atomic(path, payload, indent=2)
        except Exception as exc:  # noqa: BLE001
            # 提到 warning：写不进去意味着"下次给玩家的 ETA 会退回兜底值"，
            # 以前这条是 debug，管理员在默认日志级别下永远看不到
            self._logger.warning(f'启动耗时记录写入失败（本次样本只在内存里）：'
                                 f'{type(exc).__name__}: {exc}')

    def _eta(self, managed: Optional[ManagedServer]) -> float:
        """预计启动耗时：取最近若干次实测的**中位数**。

        为什么不是"上一次"：服务端的启动耗时抖动很大（世界加载、mod 初始化、磁盘缓存冷热），
        照搬上一次经常差出好几倍，玩家看到的就是"说 12 秒，结果快 1 分钟"。
        中位数对个别离谱样本不敏感，报出来更接近"通常要等多久"。
        一个样本都没有时才退到配置里的兜底值。
        """
        samples = self._startup_seconds.get(managed.name) if managed is not None else None
        if not samples:
            return self._config.fallback_startup_seconds
        # 最大的变量是"世界数据还在不在系统缓存里" —— 按停机时长分冷 / 热两桶，
        # 当前情境对应的桶里样本够（≥2 个）就用它，否则退回全体中位数
        down = self._down_seconds(managed)
        hot_window = self._config.hot_startup_window
        if down is not None and hot_window > 0:
            want_hot = down <= hot_window
            bucket = [seconds for seconds, gap in samples
                      if gap is not None and (gap <= hot_window) == want_hot]
            if len(bucket) >= 2:
                return _median(bucket)
        return _median([seconds for seconds, _gap in samples])

    def _down_seconds(self, managed: Optional[ManagedServer]) -> Optional[float]:
        """这台服已经停了多久（秒）；不知道（本次会话里没停过）就返回 None。

        判的是 None 而不是 `<= 0`：哨兵要是用 0 表达"没停过"，就会和真实时刻
        挤在同一条数轴上 —— 刚启动的容器里 `monotonic()` 可能还不到 7200 秒，
        `monotonic() - 7200` 是负数，会被误判成"没停过"，冷 / 热分桶就失效了。
        """
        if managed is None or managed.last_stopped_at is None:
            return None
        return max(0.0, time.monotonic() - managed.last_stopped_at)

    def eta_of(self, server: str) -> float:
        """给玩家看的"预计启动耗时"：优先用实测值，否则用配置里的兜底值。"""
        return self._eta(self._managed.get(server))

    # ================================================================== 通知

    def _peer_addresses(self) -> List[str]:
        """计算要联系的对端实例地址：`servers[]` 里填了 bus、且**不是本实例自己那座**的那些。

        ⚠️ 必须连「本实例负责的条目」一起排除，不能只按地址比：`bus.bind` 没解析出来时
        `own` 是空的，只比地址就会把**自己**当成对端去连 —— 症状是 diag 里多出一条永远
        连不上的对端，让人误以为"那台实例挂了"（线上真踩到过）。
        """
        bind = self._bus_bind
        own_names = self._own_names
        return [entry.bus for entry in self._config.servers
                if entry.bus and entry.bus != bind and entry.name not in own_names]

    def _announce(self, text: str) -> None:
        if not self._config.announce.enabled or not text:
            return
        self._say_local(text)
        self._bus.broadcast_async(self._peer_addresses(), {
            'type': 'announce', 'kind': 'say', 'text': text, 'instance': self.instance_name,
        })

    def tell_player(self, player: str, text: str) -> None:
        if not text:
            return
        self._tell_local(player, text)
        self._bus.broadcast_async(self._peer_addresses(), {
            'type': 'announce', 'kind': 'tell', 'player': player, 'text': text,
            'instance': self.instance_name,
        })

    def play_sound(self, player: str, sound: str) -> None:
        """给某个玩家放一个音效（这玩家在哪个子服就由那个实例来放）。

        用来提醒"你刚才想进的服已经开好了" —— 玩家很可能已经切到别的界面，
        光有聊天栏文字容易被漏掉。
        """
        if not sound:
            return
        # 音效 id 来自配置（也会经总线到达对端），而它会被拼进服务端控制台命令：
        # 这里挡不合法值，`_play_local` 那道是纵深防御（远程路径也走它）。
        if not safe_sound_id(sound):
            self._logger.warning(
                f'拒绝播放音效：{sound!r} 不是合法的音效 id'
                f'（只允许 [a-z0-9_.:-]，长度不超过 {MAX_SOUND_ID_LENGTH}）'
            )
            return
        self._play_local(player, sound)
        self._bus.broadcast_async(self._peer_addresses(), {
            'type': 'announce', 'kind': 'sound', 'player': player, 'sound': sound,
            'instance': self.instance_name,
        })

    def _play_local(self, player: str, sound: str) -> None:
        # 纵深防御：调用方可能漏了校验（`_on_bus_message` 那条路径尤其危险 ——
        # player 与 sound 都是对端给的字符串）。这里再挡一道，非法就丢弃并记 warning。
        safe_player = safe_player_name(player)
        safe_sound = safe_sound_id(sound)
        if not safe_player or not safe_sound:
            self._logger.warning(
                f'拒绝播放音效（玩家名或音效 id 不合法）：player={player!r} sound={sound!r}'
            )
            return
        if not self._has_player(safe_player):
            return
        # 在他自己的位置放，否则控制台执行时声源在世界原点，距离一远就听不见了
        command = (f'execute at {safe_player} run playsound {safe_sound} '
                   f'master {safe_player} ~ ~ ~ 1 1')
        try:
            self._mcdr.execute(command)
            self._logger.debug(f'已向 {safe_player} 播放音效 {safe_sound}')
        except Exception as exc:  # noqa: BLE001 - 放音效失败不能影响别的事
            self._logger.debug(f'给 {safe_player} 放音效失败：{type(exc).__name__}: {exc}')

    def _say_local(self, text: str) -> None:
        self._logger.info(f'[通知] {text}'.replace('§', '&'))
        try:
            if self._mcdr.is_server_running():
                self._mcdr.say(text)
        except Exception as exc:  # noqa: BLE001
            self._logger.debug(f'本服广播失败：{type(exc).__name__}: {exc}')

    def _tell_local(self, player: str, text: str) -> None:
        if not safe_player_name(player) or not self._has_player(player):
            return
        try:
            self._mcdr.tell(player, text)
        except Exception as exc:  # noqa: BLE001
            self._logger.debug(f'提醒玩家 {player} 失败：{type(exc).__name__}: {exc}')

    def _has_player(self, player: str) -> bool:
        """判断玩家是否在本实例能看到的某个子服里（决定要不要用 tellraw 通知他）。"""
        if not player:
            return False
        lowered = player.lower()
        for managed in self._managed.values():
            if managed.role == 'self':
                with managed.players_lock:
                    players = tuple(managed.players)
                if any(name.lower() == lowered for name in players):
                    return True
        for ping in list(self._last_ping.values()):
            if ping.online and not ping.is_fake:
                if any(name.lower() == lowered for name in ping.sample):
                    return True
        return False

    # ================================================================== 总线

    def precheck_sleep(self, name: str) -> Tuple[bool, str]:
        """**不阻塞**地判断"现在到底能不能休眠"，返回 (可以, 不能的理由)。

        与 ``sleep_server`` 开头那几项检查保持一致（重复检查无害：真正执行时还会在
        action_lock 里再查一遍）。远程请求必须靠它**立刻**拿到真实结果，
        否则请求方只能等 `_wait_remote_state` 超时，玩家看不到真正的原因。
        """
        managed = self._managed.get(name)
        if managed is None:
            return False, self.tr('action.not_managed', server=name)
        if managed.state != State.RUNNING:
            return False, self.tr('action.sleep_not_needed', server=name,
                                  state=self.state_text(managed.state))
        return self._can_sleep(managed)

    def _sleep_in_background(self, name: str, reason: str, by: str) -> Tuple[bool, str]:
        """把休眠丢到后台线程执行，立刻回一句"已受理"。"""
        def run() -> None:
            try:
                self.sleep_server(name, reason, by)
            except Exception as exc:  # noqa: BLE001
                self._logger.error(
                    f'{name} 后台休眠出现未预期异常：{type(exc).__name__}: {exc}',
                    exc_info=True,
                )

        threading.Thread(
            target=run,
            name=f'IdleGuard-Sleep-{name}',
            daemon=True,
        ).start()
        return True, self.tr('action.accepted')

    # ================================================================== 对外查询

    def local_views(self) -> List[ServerView]:
        """本实例视角下的所有子服状态。

        本实例负责的子服**实时**生成快照（刚执行完 `!!ig sleep` 就能看到"已休眠"，
        不必等下一轮侦察）；其它子服用最近一次侦察的快照。
        """
        views: List[ServerView] = []
        for entry in self._config.servers:
            managed = self._managed.get(entry.name)
            if managed is not None:
                views.append(self._build_view(entry, self._last_ping.get(entry.name)))
                continue
            view = self._views.get(entry.name)
            views.append(view if view is not None else self._build_view(entry, None))
        return views

    def status_views(self) -> Dict[str, ServerView]:
        """返回所有子服的最新状态（见 live_views）。"""
        return self.live_views()[0]

    def live_views(self) -> Tuple[Dict[str, ServerView], Set[str]]:
        """返回 (全部子服快照, 其中"数据可信"的子服名集合)。

        可信 = 这份数据是刚算出来的，而不是"上一次侦察留下的旧快照"：

        - 本实例负责的子服：实时生成（本实例就是权威）；
        - 别的实例负责的子服：**整体采用**对方应答里的那一份（状态/人数/空闲都是对方刚算的）。
          以前这里只借对方的"实例名"、数据继续用本地旧快照，于是出现线上那个问题：
          刚把某台子服休眠掉，`!!ig status` 里它还是"运行中" + 开关仍然是 [休眠]
          —— 因为本地那份快照是上一轮侦察（默认 10 分钟前）拍的。
        - 对方没应答（实例不在线）时才退回本地旧快照，且**不算**可信数据，
          这样命令层就不会拿陈旧状态去拒绝一个其实该执行的操作。

        数据来源优先是**心跳缓存**（`_collect_peer_snapshots`）：心跳每 `state_tick` 秒在后台
        问过对端并留下了快照，所以这里通常不必再等网络。只有"完全没缓存"的地址才会现场问一次。
        """
        merged: Dict[str, ServerView] = {v.name: v for v in self.local_views()}
        live: Set[str] = {name for name, view in merged.items() if view.role in MANAGED_ROLES}
        for snapshot in self._collect_peer_snapshots():
            instance = snapshot['instance']
            for data in snapshot['servers']:
                if not isinstance(data, dict):
                    continue
                view = ServerView.from_dict(data)
                target = merged.get(view.name)
                if view.role in MANAGED_ROLES:
                    view.instance = instance
                    known = self._owner_name.get(view.name, '')
                    if known and instance and known != instance:
                        # 同一个子服被两台实例同时认领：只信最先报上来的那台。
                        # 共享同一口令的对端（或同一份配置多开的副本）不该能把归属抢走 ——
                        # 抢走的后果是本实例以为"这台不归我管"，于是拒绝休眠/唤醒它，
                        # 状态表还会把管理员指向错误的机器。
                        self._logger.warning(
                            f'{view.name} 被 @{known} 与 @{instance} 同时认领，保留 @{known}（忽略后者）'
                        )
                        continue
                    # 对方说"我在管它" —— 它才是权威，整份采用
                    view.local = False
                    merged[view.name] = view
                    live.add(view.name)
                    if instance:
                        self._owner_name[view.name] = instance
                        # 注意：这里**不**刷新对端健康度。缓存里的快照最多可以是
                        # `_snapshot_ttl()` 秒前拍的，拿它当"刚通过话"会
                        # 给一个已经挂掉的实例续命。真正的"刚通过话"信号是入站总线消息
                        # （remote._mark_sender_alive）与 `_poll_peers` 的成功分支。
                else:
                    # 旁观对端只监视它，不是负责人：不标实例名，也不覆写本地目标的负责人
                    view.instance = ''
                    if target is None:
                        merged[view.name] = view
        self._apply_owner_health(merged)
        return merged, live

    def _apply_owner_health(self, merged: Dict[str, ServerView]) -> None:
        """给"别人负责的服"补上负责人，并标出那个实例是否还联系得上。

        为什么需要：没有这层的话，「这台服根本没人管」与「管它的实例掉线了」在状态表里
        长得一模一样（都是"只监视" + 备注 `-`），管理员看不出该去启动哪台 MCDR
        （线上真踩到过：另一台实例没运行，这边的回复却是"没有实例负责 xxx"）。
        """
        for name, view in merged.items():
            if view.role in MANAGED_ROLES:
                continue                      # 自己负责的，在线状态就是自己
            owner = view.instance or self._owner_name.get(name, '')
            if not owner:
                continue                      # 从来没见谁管过它：保持原样，备注显示 `-`
            view.instance = owner
            view.owner_online = self._is_instance_online(owner)

    def _mark_peer_alive(self, instance: str) -> None:
        """刚跟这台实例通过话（用于 live_views 这种临时查询的结果）。"""
        now = time.monotonic()
        with self._peer_health_lock:
            for health in self._peer_health.values():
                if health.get('instance') == instance:
                    health.update(ok=True, at=now, error='')
                    return
            self._peer_health[f'?{instance}'] = {'ok': True, 'at': now,
                                                 'error': '', 'instance': instance}

    def _is_instance_online(self, instance: str) -> bool:
        """那台实例现在还能联系上吗。

        注意：**从没跟它打过交道的，不当成离线**（否则插件刚启动时会满屏误报）。
        """
        with self._peer_health_lock:
            seen = [health for health in self._peer_health.values()
                    if health.get('instance') == instance]
        if not seen:
            return True
        return any(health.get('ok') for health in seen)

    def note_peer_state_change(self) -> None:
        """对端广播了状态变化（已休眠 / 已开启 / 正在启动）—— 立刻补一次对端查询。

        状态表读的是心跳缓存，默认每 `sleep.state_tick` 秒（5 秒）才刷新一次：
        对端刚休眠完，本实例最多会显示 5 秒的旧状态（"关完还显示运行中、开关还写着[休眠]"）。
        对端的状态变化本来就会在总线上广播，收到就顺手补一次查询，显示与命令预检就能立刻跟上。

        1 秒内最多补一次：广播可能连着来（启动中 → 已开启），别把对端问爆。
        提交到探测线程池执行，所以既不阻塞总线连接线程，也不阻塞任何命令。
        是否已有同类任务在跑由 `_poll_peers` 自己按 in-flight 去重（去抖挡不住这个）。
        """
        now = time.monotonic()
        if now - self._last_peer_refresh < 1.0:
            return
        self._last_peer_refresh = now
        self._submit_peer_poll()

    def _submit_peer_poll(self) -> None:
        """把一次对端探测丢进对端探测池（不在调用者线程里等）。

        去重放在 `_poll_peers` 里做，所以这里重复提交是安全的：已有一批在跑时后面的直接返回。
        """
        try:
            self._peer_pool.submit(self._poll_peers)
        except RuntimeError as exc:      # 线程池已经关了（插件正在卸载）
            self._logger.debug(f'补刷对端状态时线程池已关闭：{exc}')

    def _poll_peers(self) -> None:
        """心跳里顺便问一句对端实例在不在。

        状态表要能区分「没人管」与「管它的实例掉线了」，就得有个持续的健康检查；
        顺便把失败原因（`Bus.last_error`）记下来，`!!ig diag` 直接展示。

        另外顺手把应答里的**对端快照**缓存下来：读命令（`!!ig status` 等）要用的就是它，
        以前它们会在命令线程上再问一遍（每个对端最多同步等 2 秒）。

        三条约束，都是踩过坑之后加的：
        - **并行广播**（`Bus.broadcast_map`）：以前逐个 `send()`，成本是 1.5 秒 × 对端数，
          4 个黑洞对端就是 6 秒；这既是心跳变慢的原因，也是把探测池占满的原因；
        - **in-flight 去重**：补刷只做 1 秒去抖，同一批任务会被反复提交，池会被排队占满；
        - 探测与状态查询**分池**（见 `_PEER_POOL_WORKERS`）。
        """
        if not self._begin_peer_poll():
            self._logger.debug('已有一次对端探测在进行，跳过本次')
            return
        try:
            addresses = self._peer_addresses()
            if not addresses:
                return
            # 带上自己的实例名：对端收到这次**活的**请求后会把它记成"刚通过话"
            # （见 remote._on_bus_message 里的 _mark_peer_alive）
            replies = self._bus.broadcast_map(
                addresses, {'type': 'state', 'instance': self.instance_name}, timeout=1.5)
            now = time.monotonic()
            for address in addresses:
                reply = replies.get(address)
                with self._peer_health_lock:
                    entry = self._peer_health.setdefault(address, {})
                    if reply and reply.get('ok'):
                        entry.update(
                            ok=True, at=now, error='',
                            instance=str(reply.get('instance') or entry.get('instance', '')),
                        )
                        known_instance = ''
                    else:
                        reason = self._bus.last_error(address)
                        entry.update(ok=False, at=now, error=reason or '对端没有应答')
                        known_instance = str(entry.get('instance') or '')
                if reply and reply.get('ok'):
                    self._remember_peer_snapshot(address, reply)
                else:
                    # 记一个"刚问过、但它不在线"的标记（servers 为空）：这样读命令知道
                    # "这个地址没有可用数据"，不必再同步去问一次 —— 它会退回本地旧快照，
                    # 并把那些行标成**不可信**（与以前"对端没应答"时的行为一致）。
                    self._peer_snapshots[address] = {
                        'at': now, 'instance': known_instance, 'servers': [],
                    }
        finally:
            self._finish_peer_poll()

    def _begin_peer_poll(self) -> bool:
        """尝试占住"对端探测"这一个名额；已有人占着则返回 False。"""
        with self._peer_poll_lock:
            if self._peer_poll_running:
                return False
            self._peer_poll_running = True
            return True

    def _finish_peer_poll(self) -> None:
        with self._peer_poll_lock:
            self._peer_poll_running = False

    # ------------------------------------------------------------------ 对端快照
    @staticmethod
    def _snapshot_from_reply(reply) -> Optional[dict]:
        """把对端 `state` 应答整理成一份快照；不可用时返回 None。"""
        if not isinstance(reply, dict) or not reply.get('ok'):
            return None
        servers = reply.get('servers')
        if not isinstance(servers, list):
            return None
        return {'at': time.monotonic(), 'instance': str(reply.get('instance') or ''),
                'servers': servers}

    def _remember_peer_snapshot(self, address: str, reply) -> None:
        """缓存心跳拿到的对端快照。"""
        snapshot = self._snapshot_from_reply(reply)
        if snapshot is not None:
            self._peer_snapshots[address] = snapshot

    def _peer_poll_interval(self) -> float:
        """对端探测的实际周期（秒）：state_tick ≤ 0 时退回折中值（5~60 秒）。"""
        tick = self._config.state_tick
        return (max(0.2, tick) if tick > 0
                else min(60.0, max(5.0, self._config.check_interval)))

    def _snapshot_ttl(self) -> float:
        """缓存被认为"还新鲜"的时长（秒）：由实际对端探测周期推导，避免下次探测前提前过期。"""
        peer_interval = self._peer_poll_interval()
        return max(15.0, min(120.0, peer_interval * 2.0 + 5.0))

    def _collect_peer_snapshots(self) -> List[dict]:
        """取对端快照：**优先用心跳缓存**，只为"完全没缓存"的地址现场问一次。

        为什么这么绕：心跳每 `state_tick` 秒已经在后台问过对端同一句 `{'type': 'state'}`，
        并把完整快照拿回来了（以前直接丢掉）。读命令再用它就不必同步等网络 ——
        否则对端不可达时（连接被防火墙丢包而不是干脆拒绝），每台要等满 2 秒，
        命令线程会被卡到 MCDR 报「TaskExecutor 线程已经 10 秒没有响应了」。
        """
        now = time.monotonic()
        ttl = self._snapshot_ttl()
        ready: List[dict] = []
        missing: List[str] = []
        for address in self._peer_addresses():
            snapshot = self._peer_snapshots.get(address)
            if snapshot is not None and now - snapshot['at'] <= ttl:
                ready.append(snapshot)
            else:
                missing.append(address)
        if not missing:
            return ready
        # 读路径**绝不**发起网络请求。这里以前会对"完全没有缓存"的地址现场问一次
        # （broadcast(timeout=2.0)），而 !!ig status / diag / check 以及 sleep/wake 的前置检查
        # 都在 MCDR 的命令线程上调用本函数 —— 对端被防火墙丢包（不是干脆拒绝）时每个地址要等满
        # 约 2 秒，几个死对端就足以触发「TaskExecutor 线程已经 10 秒没有响应」。
        # 更糟的是把 state_tick 设为 0（配置里明确支持"关掉心跳"）时缓存永远不新鲜，
        # 于是每次命令都要重来一遍。
        # 现在：没有新鲜缓存就把该地址当作"这一轮没有数据"（调用方会退回本地旧快照，
        # 并把那些行标成不可信），探测一律交给心跳 _poll_peers —— 它在后台线程里跑，慢一点无所谓。
        self._logger.debug(
            f'{len(missing)} 个对端地址没有新鲜快照，本次不发起同步探测（等心跳）：'
            + ', '.join(missing)
        )
        return ready

    # ================================================================== 事件入口

    def on_server_startup(self) -> None:
        """MCDR 报告本服启动完成。"""
        for managed in self._managed.values():
            if managed.role != 'self':
                continue
            managed.startup_event.set()
            # 服务端起来了 —— 之前那次"被外部停止"的结论作废，本实例重新接管它
            managed.external_stop = False
            # MCDR 都说了"启动完成"，状态就没必要再等下一轮心跳/侦察（线上反馈：
            # 服务端明明开好了，状态表还显示"启动中"好几分钟）
            if not managed.action_in_progress and managed.state != State.RUNNING:
                self._logger.info(f'{managed.name}: MCDR 报告启动完成，状态直接置为运行中')
                managed.started_at = time.monotonic()
                managed.empty_since = None
                # 管理员从控制台 / 脚本开服也走这里：它就是"服务端确实起来了"，
                # 所以这一段休眠要在这里结算（否则 !!ig stats 的已休眠时长会一直涨）
                self._settle_if_running(managed, State.RUNNING)
                self._set_state(managed, State.RUNNING, '')

    def on_server_stop(self, return_code: int) -> None:
        if self._stopping.is_set():
            # MCDR 正在退出，此时服务端停止属于正常流程，不需要通知
            return
        for managed in self._managed.values():
            if managed.role == 'self':
                managed.stop_event.set()
                with managed.players_lock:
                    managed.players.clear()
                managed.started_at = None
                managed.last_stopped_at = time.monotonic()
                if managed.state == State.STOPPING or (
                    managed.state == State.STARTING and managed.action_in_progress
                ):
                    # sleep_server / _do_wake 会接着做后续处理
                    continue
                if return_code == 0:
                    # 正常退出（后台敲 stop、或服务端自己优雅退出）——这是"已停止"，不是"休眠"。
                    # 插件不接管端口，也不阻止 MCDR 按默认行为随服务端一起退出：
                    # 以前这里一律当"意外停止"处理，于是 stop 之后端口被假服务端占住、
                    # 状态显示"已休眠"、MCDR 还被强行留住，管理员发现 stop 关不掉了。
                    self._logger.info(f'{managed.name}: 服务端被正常停止（返回码 0），'
                                      f'按"已停止"处理 —— 插件不接管端口，'
                                      f'玩家连接不会被自动开服（要休眠请用 !!ig sleep）')
                    managed.external_stop = True
                    if managed.fake is not None and managed.fake.running:
                        managed.fake.stop()
                    self._set_state(managed, State.STOPPED,
                                    self.tr('detail.server_stopped_manual', code=return_code))
                    if self._config.announce.enabled:
                        self._announce(self.tr('announce.stopped_manual', server=managed.name))
                    continue
                # 异常退出（崩溃 / 被外部强杀）：立刻让假服务端接管，等待玩家唤醒
                self._logger.warning(f'{managed.name} 意外停止（返回码 {return_code}），'
                                     f'将保持休眠状态，有人连接时自动启动')
                managed.external_stop = False
                self._keep_mcdr_alive(managed)
                self._set_state(managed, State.OFFLINE,
                                self.tr('detail.server_stopped', code=return_code))
                self._ensure_fake_server(managed, retry=True)
                if self._config.announce.enabled:
                    self._announce(self.tr('announce.stopped', server=managed.name))

    def _keep_mcdr_alive(self, managed: ManagedServer) -> None:
        """服务端意外停止时，别让 MCDR 跟着退出。

        MCDR 在**每次服务端启动**时都会打上 `EXIT_AFTER_STOP` 标记（官方文档原话：
        "The flag value will be set to True everytime when the server starts"），
        于是服务端一停 MCDR 就退出 —— 崩溃/被外部关掉时，假服务端也跟着没了，
        "玩家连接自动开服"这条链就断了（状态表在别的实例上也只能显示过期数据）。

        插件自己停服走的是 `mcdr.stop()`（MCDR 会清掉那个标记，所以那种情况 MCDR 是活的）。
        这里只在"插件确实要接管端口并自动唤醒"时清一次标记，其余情况不动 MCDR 的默认行为。
        """
        if not (self._config.fake_server.enabled and managed.entry.auto_wake):
            return
        setter = getattr(self._mcdr, 'set_exit_after_stop_flag', None)
        if setter is None:
            return
        try:
            setter(False)
            self._logger.info(f'{managed.name}: 已阻止 MCDR 随服务端退出（假服务端继续接管端口，'
                              f'玩家连接时可自动启动）')
        except Exception as exc:  # noqa: BLE001
            self._logger.debug(f'清除 EXIT_AFTER_STOP 标记失败：{type(exc).__name__}: {exc}')

    def on_player_joined(self, player: str) -> None:
        now = time.monotonic()
        for managed in self._managed.values():
            if managed.role == 'self':
                with managed.players_lock:
                    managed.players.add(player)
                managed.players_seen_at = now
                self._greet_after_wake(managed, player, now)

    def _greet_after_wake(self, managed: ManagedServer, player: str, now: float) -> None:
        """他进服了 —— 如果这台服是他刚才触发唤醒的那台，就补一句"已经开好了"。

        为什么需要补：唤醒完成的提示是在服务端内部广播 + 单独 tell 的，而那时他刚被
        假服务端挡回客户端，既不在这个服务端里、也不在任何服务端里，两条消息他都收不到
        （线上反馈："启动好后并没有给我任何提示"）。
        """
        expiry = managed.pop_greeting(player)
        if expiry is None:
            return
        managed.drop_expired_greetings(now)
        if now > expiry:
            return      # 太久之后才进来，就不补了（免得莫名其妙弹一句）
        self.tell_player(player, self.tr(
            'announce.joined_after_wake', server=managed.name,
            seconds=int(managed.last_startup_seconds or 0),
        ))
        self.play_sound(player, self._config.announce.sound)

    def on_player_left(self, player: str) -> None:
        for managed in self._managed.values():
            if managed.role == 'self':
                with managed.players_lock:
                    managed.players.discard(player)

    #: 服务端自己打印的进出消息。
    #: ⚠️ 为什么还要自己解析：MCDR 的 vanilla_handler 用的是 `(?P<name>[^ ]+) left the game`
    #: 配 **fullmatch**，而新版 Minecraft 把这类消息写成 `System chat: Pau1am left the game`，
    #: 前缀一多就完全对不上 → `on_player_left` 永不触发（线上实测：玩家退出后插件一直以为
    #: 有人在，空闲计时不开始、`!!ig sleep` 被无限拒绝）。进服那边 MCDR 走的是
    #: `X[ip] logged in with entity id N at (...)` 那条，所以只有"离开"会漏。
    _ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')
    _PLAYER_NAME = r'[A-Za-z0-9_]{1,16}'
    _LEFT_PATTERNS = (
        re.compile(r'^(?:System chat: )?(?P<name>' + _PLAYER_NAME + r') left the game$'),
        re.compile(r'^(?:System chat: )?(?P<name>' + _PLAYER_NAME + r') lost connection: .*$'),
    )
    _JOINED_PATTERNS = (
        re.compile(r'^(?:System chat: )?(?P<name>' + _PLAYER_NAME + r') joined the game$'),
    )

    def on_server_output(self, info) -> None:
        """从服务端输出里自己识别玩家进/退，补 MCDR 可能漏掉的那条。

        只在"服务端自己打印的进出消息"上动作：玩家的聊天/命令行（`info.is_user` /
        `info.is_player`）一律跳过，免得有人把这句话打进聊天里就能操纵计数。
        与 MCDR 自己的事件重复时是幂等的（set 的 add/discard）。
        """
        try:
            if info is None or getattr(info, 'is_user', False) or getattr(info, 'is_player', False):
                return
            raw = str(getattr(info, 'content', '') or '')
            content = (self._ANSI_RE.sub('', raw) if '\x1b' in raw else raw).strip()
        except Exception as exc:  # noqa: BLE001
            self._logger.debug(f'解析服务端输出失败：{type(exc).__name__}: {exc}')
            return
        if not content:
            return
        # ⚠️ 忙碌（备份 / 保存）的解析必须排在"本实例有没有 role=self"的早返回**之前**：
        # 全靠 role=command 的部署里一个 role=self 都没有，而那些子服同样需要备份保护。
        self._note_busy_output(content)
        if not self._has_self_managed:
            return
        if 'joined the game' in content:
            for pattern in self._JOINED_PATTERNS:
                matched = pattern.match(content)
                if matched:
                    self.on_player_joined(matched.group('name'))
                    return
        if 'left the game' in content or 'lost connection: ' in content:
            for pattern in self._LEFT_PATTERNS:
                matched = pattern.match(content)
                if matched:
                    self.on_player_left(matched.group('name'))
                    return

    def _note_busy_output(self, content: str) -> None:
        """服务端说"我在备份/保存"时，记下"先别关它"。"""
        patterns = self._busy_patterns
        if not patterns:
            return
        if self._busy_re is not None and not self._busy_re.search(content):
            return
        for pattern in patterns:
            if pattern.search(content):
                now = time.monotonic()
                hold = self._config.busy_hold_seconds
                # 覆盖**所有由本实例启停**的子服（self 与 command 两种角色）：
                # 以前这里只写 role=self，于是纯 role=command 的部署里备份保护是空的 ——
                # 而那类子服同样会被自动休眠打断备份。
                for managed in self._managed.values():
                    if managed.role not in MANAGED_ROLES:
                        continue
                    managed.busy_until = now + hold
                    managed.busy_reason = content[:120]
                    self._logger.info(
                        f'{managed.name}: 服务端正在忙（匹配到 {pattern.pattern!r}），'
                        f'延后自动休眠判定 {int(hold)} 秒'
                    )
                return

    # ================================================================== 工具

    def _filter_ignored(self, players) -> List[str]:
        result = []
        for name in players:
            if not any(pattern.search(name) for pattern in self._ignore_patterns):
                result.append(name)
        return result

    def _is_ignored(self, name: str) -> bool:
        return any(pattern.search(name) for pattern in self._ignore_patterns)

    def _run_command(self, command: Optional[str], working_directory: Optional[str],
                     what_key: str, server: str) -> None:
        what = self.tr(what_key, server=server)
        if not command:
            raise ValueError(self.tr('internal.missing_command', what=what))
        cwd = working_directory or None
        self._logger.info(f'执行{what}：{command}（工作目录 {cwd or os.getcwd()}）')
        # 三个 DEVNULL 是必要的：不重定向的话子进程会继承 MCDR 的 stdio（占住控制台管道），
        # 而且 Popen 的返回值以前被直接丢掉 —— 命令不存在 / 权限不足这类错误只会留下一行 info，
        # POSIX（用户的真实服务端就在 macOS 上）上反复启停还会攒僵尸进程。
        # 这里保存句柄、1.5 秒后回收一次：立刻 poll 会把"正在运行的正常进程"也当成失败。
        proc = subprocess.Popen(  # noqa: S602 - 命令来自管理员自己的配置
            command, cwd=cwd, shell=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._reap_command(proc, what, is_start=(what_key == 'internal.what_start_command'))

    def _reap_command(self, proc: subprocess.Popen, what: str, *, is_start: bool = True) -> None:
        """后台回收命令进程：短等以尽早发现启动失败，长驻进程则继续等待直到退出以防僵尸进程。"""
        def wait_and_check() -> None:
            try:
                code = proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                # 还在跑：继续阻塞等待回收，避免 POSIX 下留下僵尸进程
                try:
                    proc.wait()
                except Exception as exc:  # noqa: BLE001
                    self._logger.debug(f'回收{what}进程时出错：{type(exc).__name__}: {exc}')
                return
            except Exception as exc:  # noqa: BLE001
                self._logger.debug(f'回收{what}进程时出错：{type(exc).__name__}: {exc}')
                return
            if code != 0:
                self._logger.error(f'{what}进程已退出，返回码 {code} —— 请检查命令与工作目录')
            elif is_start:
                self._logger.warning(f'{what}进程立刻正常退出（返回码 0）：若服务端没起来，检查命令是否为后台驻留式')

        threading.Thread(target=wait_and_check, name='IdleGuard-CmdReap', daemon=True).start()

    # ---- 供命令模块使用的操作入口（会自行广播到其它实例） ----

    def state_of(self, server: str) -> Optional[ManagedServer]:
        return self._managed.get(server)

    # ================================================================== 二次确认

    def confirm_ttl(self) -> float:
        return max(5.0, float(self._config.confirm_timeout))

    def set_pending_action(self, who: str, action: str, server: str) -> PendingAction:
        """登记一个"等你确认"的动作（`!!ig confirm` 才真正执行）。"""
        pending = PendingAction(action=action, server=server, by=who,
                                deadline=time.monotonic() + self.confirm_ttl())
        with self._pending_lock:
            self._pending[who] = pending
        return pending

    def take_pending_action(self, who: str) -> Tuple[Optional[PendingAction], bool]:
        """取出并清除待确认动作；第二个返回值表示"它是不是已经过期了"。"""
        with self._pending_lock:
            pending = self._pending.pop(who, None)
        if pending is None:
            return None, False
        return pending, time.monotonic() > pending.deadline

    def clear_pending_action(self, who: str) -> Optional[PendingAction]:
        with self._pending_lock:
            return self._pending.pop(who, None)

    def reload_plugin(self, plugin_id: Optional[str] = None) -> None:
        """让 MCDR 重新加载本插件（配置热重载）。"""
        self._mcdr.reload_plugin(plugin_id or self.plugin_id)

    @property
    def config(self) -> Config:
        return self._config
