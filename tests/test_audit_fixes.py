"""审计修复项与优化项的专项回归测试。"""
from __future__ import annotations

import json
import socket
import time

import pytest

from idle_guard import commands as cmd_mod
from idle_guard import diag as diag_mod
from idle_guard import supervisor as supervisor_module
from idle_guard import ui
from idle_guard import velocity as velocity_mod
from idle_guard.config import (
    AnnounceConfig,
    BusConfig,
    Config,
    FakeServerConfig,
    ServerEntry,
    sanitize_numbers,
)
from idle_guard.mcproto import ConnReader, PingResult, decode_varint, encode_varint
from idle_guard.models import ServerView, State
from idle_guard.supervisor import Supervisor
from mc_test_utils import StubMCDR, free_port


class ChatSource:
    is_console = False
    player = 'Steve'

    def __init__(self) -> None:
        self.replies: list = []
        self.widgets: list = []

    def reply(self, text) -> None:
        self.widgets.append(text)
        self.replies.append(text.to_plain_text() if hasattr(text, 'to_plain_text') else str(text))

    def has_permission(self, level: int) -> bool:
        return True


def _build(servers=None, *, state_tick: float = 5.0, check_interval: float = 600.0,
           confirm_timeout: float = 45.0):
    entries = list(servers) if servers is not None else [
        ServerEntry(name='Survival', host='127.0.0.1', port=free_port(), role='self',
                    bus='127.0.0.1:25600'),
        ServerEntry(name='Creative', host='127.0.0.1', port=free_port(), role='watch',
                    bus='127.0.0.1:25601'),
    ]
    config = Config(
        instance_name='Survival',
        language='zh_cn',
        check_interval=check_interval,
        state_tick=state_tick,
        confirm_timeout=confirm_timeout,
        idle_timeout=3600.0,
        min_uptime=0.0,
        bus=BusConfig(bind='127.0.0.1:25600', token='secret-token', timeout=0.5),
        fake_server=FakeServerConfig(enabled=False),
        announce=AnnounceConfig(enabled=False),
        servers=entries,
    )
    stub = StubMCDR()
    return Supervisor(stub, config, plugin_version='test'), stub


# --------------------------------------------------------------------------- #
# 1. confirm help hover 格式化 {seconds}
# --------------------------------------------------------------------------- #

def test_confirm_help_hover_formats_seconds():
    supervisor, _stub = _build(confirm_timeout=45.0)
    try:
        source = ChatSource()
        cmd_mod._line_help(source, supervisor, '!!ig')
        payloads = [json.dumps(w.to_json_object(), ensure_ascii=False)
                    for w in source.widgets if hasattr(w, 'to_json_object')]
        confirm_payloads = [p for p in payloads if '!!ig confirm' in p]
        assert confirm_payloads, payloads
        joined = '\n'.join(confirm_payloads)
        assert '{seconds}' not in joined, joined
        assert '45' in joined, joined
    finally:
        supervisor.shutdown()


# --------------------------------------------------------------------------- #
# 2. 并发唤醒：_do_wake_inner 在 action_lock 内复查状态与锁定
# --------------------------------------------------------------------------- #

def test_do_wake_inner_rechecks_running_and_locked_inside_lock():
    supervisor, stub = _build()
    try:
        managed = supervisor.state_of('Survival')
        managed.state = State.RUNNING
        supervisor._do_wake_inner(managed, reason='manual', by='test', trigger_player=None)
        assert managed.state == State.RUNNING, '并发唤醒不该把 RUNNING 改成 STARTING/OFFLINE'
        assert stub.start_calls == 0

        managed.state = State.OFFLINE
        managed.locked = True
        supervisor._do_wake_inner(managed, reason='connect', by='player', trigger_player='Steve')
        assert managed.state == State.OFFLINE, '已锁定时不该再启动服务端'
        assert stub.start_calls == 0
    finally:
        supervisor.shutdown()


# --------------------------------------------------------------------------- #
# 3. live_views 不把旁观对端误标成 watch 子服的负责人
# --------------------------------------------------------------------------- #

def test_live_views_does_not_stamp_bystander_peer_as_owner():
    supervisor, _stub = _build([
        ServerEntry(name='Survival', host='127.0.0.1', port=free_port(), role='self',
                    bus='127.0.0.1:25600'),
        ServerEntry(name='Lobby', host='127.0.0.1', port=free_port(), role='watch',
                    bus='127.0.0.1:25601'),
        ServerEntry(name='Mini', host='127.0.0.1', port=free_port(), role='watch',
                    bus='127.0.0.1:25602'),
    ])
    try:
        # Lobby 只是在监视 Mini（role='watch'），不能把 Mini 的负责人标成 Lobby
        supervisor._peer_snapshots['127.0.0.1:25601'] = {
            'at': time.monotonic(),
            'instance': 'Lobby',
            'servers': [
                {'name': 'Lobby', 'role': 'self', 'state': State.RUNNING.value, 'players': 1},
                {'name': 'Mini', 'role': 'watch', 'state': State.OFFLINE.value, 'players': -1},
                {'name': 'Extra', 'role': 'watch', 'state': State.OFFLINE.value, 'players': -1},
            ],
        }
        views, _live = supervisor.live_views()
        assert views['Lobby'].instance == 'Lobby'
        assert views['Mini'].instance == '', f'旁观者被误标为负责人：{views["Mini"]}'
        assert views['Extra'].instance == '', f'旁观者新增视图不该标负责人：{views["Extra"]}'
    finally:
        supervisor.shutdown()


# --------------------------------------------------------------------------- #
# 4. remote.py：优先采纳负责方的拒绝理由 + 快速失败检测
# --------------------------------------------------------------------------- #

def test_remote_action_prefers_owner_rejection_over_bystander():
    supervisor, _stub = _build([
        ServerEntry(name='Survival', host='127.0.0.1', port=free_port(), role='self',
                    bus='127.0.0.1:25600'),
        ServerEntry(name='Lobby', host='127.0.0.1', port=free_port(), role='watch',
                    bus='127.0.0.1:25601'),
        ServerEntry(name='Creative', host='127.0.0.1', port=free_port(), role='watch',
                    bus='127.0.0.1:25602'),
    ])
    try:
        # 旁观者先回 not_managed，真正的负责方后回"还有玩家在线"
        bystander = {'ok': False, 'reason': '本实例不负责 Creative', 'instance': 'Lobby',
                     'changed': False, 'managed': False}
        owner = {'ok': False, 'reason': 'Creative 还有 2 名玩家在线', 'instance': 'Creative',
                 'changed': False, 'managed': True}
        supervisor._bus.broadcast = lambda addresses, message, timeout=None: [bystander, owner]
        ok, detail = supervisor.request_action('sleep', 'Creative', by='console')
        assert ok is False
        assert '2 名玩家在线' in detail, detail
    finally:
        supervisor.shutdown()


def test_wait_remote_state_fast_fails_when_remote_wake_reverts_to_offline(monkeypatch):
    supervisor, _stub = _build()
    try:
        sequence = iter([
            ServerView(name='Creative', state=State.SLEEPING.value),
            ServerView(name='Creative', state=State.STARTING.value),
            ServerView(name='Creative', state=State.OFFLINE.value, detail='启动失败'),
        ])
        last = ServerView(name='Creative', state=State.OFFLINE.value, detail='启动失败')

        def fake_lookup(_server):
            return next(sequence, last)

        monkeypatch.setattr(supervisor, '_lookup_view', fake_lookup)
        monkeypatch.setattr(supervisor._stopping, 'wait', lambda _t: False)
        ok, detail = supervisor._wait_remote_state('Creative', 'wake')
        assert ok is False
        assert '启动失败' in detail, detail
    finally:
        supervisor.shutdown()


# --------------------------------------------------------------------------- #
# 5. _snapshot_ttl 跟随实际 peer_interval
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize('state_tick,check_interval', [
    (0.0, 600.0),
    (-1.0, 600.0),
    (5.0, 600.0),
    (70.0, 600.0),
])
def test_snapshot_ttl_exceeds_peer_poll_interval(state_tick, check_interval):
    supervisor, _stub = _build(state_tick=state_tick, check_interval=check_interval)
    try:
        interval = supervisor._peer_poll_interval()
        ttl = supervisor._snapshot_ttl()
        assert ttl > interval, f'state_tick={state_tick}: ttl={ttl} <= peer_interval={interval}'
    finally:
        supervisor.shutdown()


# --------------------------------------------------------------------------- #
# 6. VarInt 5 字节 / 32 位有符号解码一致性
# --------------------------------------------------------------------------- #

def test_conn_reader_read_varint_matches_decode_varint_bounds_and_signed():
    a, b = socket.socketpair()
    try:
        b.sendall(encode_varint(-1) + encode_varint(300) + encode_varint(-2 ** 31))
        reader = ConnReader(a)
        assert reader.read_varint() == -1
        assert reader.read_varint() == 300
        assert reader.read_varint() == -2 ** 31
        assert decode_varint(encode_varint(-1))[0] == -1
    finally:
        a.close()
        b.close()

    for bad in (b'\xff\xff\xff\xff\xff\x01', b'\xff\xff\xff\xff\x7f', b'\x80\x80\x80\x80\x80\x01'):
        a, b = socket.socketpair()
        try:
            b.sendall(bad)
            with pytest.raises(ValueError):
                ConnReader(a).read_varint()
        finally:
            a.close()
            b.close()


# --------------------------------------------------------------------------- #
# 7. ui.pad_glyph 宽度 & wrap_hover 不拆分 §x
# --------------------------------------------------------------------------- #

def test_pad_glyph_uses_two_quarters_per_space():
    padded = ui.pad_glyph('ab', 16)  # 'ab' = 8 quarters, deficit = 8 -> 4 spaces
    assert padded == 'ab    '
    assert ui.glyph_width(padded) == 16

    odd = ui.pad_glyph('!', 10)  # '!' = 1 quarter, deficit = 9 -> 5 spaces (+10 = 11)
    assert ui.glyph_width(odd) >= 10
    assert ui.glyph_width(odd) - 10 <= 1


def test_wrap_hover_never_splits_section_color_codes():
    text = 'a' * 31 + '§b' + 'cde'
    wrapped = ui.wrap_hover([text], width=32)
    for line in wrapped.split('\n'):
        assert not line.endswith('§'), wrapped
    assert '§b' in wrapped


# --------------------------------------------------------------------------- #
# 8. 其他审计修复回归
# --------------------------------------------------------------------------- #

def test_sanitize_numbers_validates_per_server_idle_timeout():
    cfg = Config(servers=[
        ServerEntry(name='bad_zero', idle_timeout=0),
        ServerEntry(name='bad_inf', idle_timeout=float('inf')),
        ServerEntry(name='bad_bool', idle_timeout=True),
        ServerEntry(name='good', idle_timeout=120.0),
        ServerEntry(name='inherit', idle_timeout=None),
    ])
    changed = sanitize_numbers(cfg)
    names = {item[0] for item in changed}
    assert 'servers[bad_zero].idle_timeout' in names
    assert 'servers[bad_inf].idle_timeout' in names
    assert 'servers[bad_bool].idle_timeout' in names
    assert cfg.servers[0].idle_timeout is None
    assert cfg.servers[1].idle_timeout is None
    assert cfg.servers[2].idle_timeout is None
    assert cfg.servers[3].idle_timeout == 120.0
    assert cfg.servers[4].idle_timeout is None


def test_server_view_from_dict_rejects_bool_and_non_finite_numbers():
    view = ServerView.from_dict({
        'name': 'Creative',
        'port': True,
        'players': float('nan'),
        'players_max': float('inf'),
        'idle_seconds': float('-inf'),
        'idle_timeout': False,
    })
    assert view.port == 0
    assert view.players == -1
    assert view.players_max == -1
    assert view.idle_seconds == -1.0
    assert view.idle_timeout == 0.0


def test_velocity_relative_custom_path_resolves_against_start_dir(tmp_path):
    sub = tmp_path / 'proxy'
    sub.mkdir()
    toml = sub / 'velocity.toml'
    toml.write_text('[servers]\nSurvival = "127.0.0.1:25565"\n', encoding='utf-8')
    path, entries, _skipped = velocity_mod.load_servers_detailed('proxy/velocity.toml', str(tmp_path))
    assert path == str(toml.resolve())
    assert entries == {'Survival': ('127.0.0.1', 25565)}


def test_multiple_command_entries_sharing_same_bus_produce_no_duplicate_warning():
    supervisor, _stub = _build([
        ServerEntry(name='A', host='127.0.0.1', port=free_port(), role='command',
                    start_command='true', bus='127.0.0.1:25600'),
        ServerEntry(name='B', host='127.0.0.1', port=free_port(), role='command',
                    start_command='true', bus='127.0.0.1:25600'),
    ])
    try:
        warnings = supervisor.config_warnings()
        assert not any('同一个总线地址' in w for w in warnings), warnings
        view_a = supervisor.status_views()['A']
        assert '命令' in diag_mod._server_reason(supervisor, view_a)
    finally:
        supervisor.shutdown()


def test_tick_states_skips_slp_for_watched_server_with_fresh_peer_snapshot(monkeypatch):
    supervisor, _stub = _build()
    try:
        supervisor._peer_snapshots['127.0.0.1:25601'] = {
            'at': time.monotonic(),
            'instance': 'Creative',
            'servers': [{'name': 'Creative', 'role': 'self', 'state': State.SLEEPING.value}],
        }
        probed = []

        def fake_ping(host, port, timeout=1.5):
            probed.append(port)
            return PingResult(online=True, players_online=0, players_max=20)

        monkeypatch.setattr(supervisor_module, 'status_ping', fake_ping)
        supervisor._tick_states()
        survival_port = supervisor.config.servers[0].port
        creative_port = supervisor.config.servers[1].port
        assert survival_port in probed
        assert creative_port not in probed, '已有新鲜对端快照的子服不应再做冗余 SLP'
    finally:
        supervisor.shutdown()
