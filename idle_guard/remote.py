"""跨实例总线：收到别的实例的请求、把请求转发给负责它的实例、等它出结果。

从 `supervisor.py` 拆出来的（那个文件原本 2000+ 行）。方法都以 `Supervisor` 的成员身份
运行。几条硬约束值得记住：

- 收到 action 请求必须**立刻应答**（休眠要几十秒，请求方只等总线超时），
  真正的执行转后台，请求方靠轮询状态确认；
- 广播请求时**必须排除自己**，否则本实例先回一句"不负责 X"会把真结果盖掉。
"""
from __future__ import annotations

import time
from typing import Optional, Tuple

from .models import ServerView, State, safe_player_name, safe_sound_id


class RemoteMixin:
    def _mark_sender_alive(self, message: dict) -> None:
        """对端主动发来一条消息 = 它刚刚还活着，顺手刷新它的健康度。

        为什么要在这里做：对端健康度以前只有一个来源（心跳的 `_poll_peers`），而心跳
        （`state_tick`）可以被配置关掉；`live_views` 里那条 "刚通过话才算心跳" 的分支
        读的是缓存里的 `fresh_probe`，而缓存写入时那个标志恒为 False —— 等于死代码
        （IG-A-12）。现在真正的"刚通过话"信号就是这条入站消息本身：消息里带上了对端的
        实例名（新版本对端才会带，老版本不带就不动，保持原行为）。
        """
        instance = message.get('instance')
        if isinstance(instance, str) and instance:
            self._mark_peer_alive(instance)

    def _on_bus_message(self, message: dict) -> Optional[dict]:
        mtype = message.get('type')
        if mtype == 'announce':
            self._mark_sender_alive(message)
            kind = message.get('kind')
            if kind == 'state':
                # 对端只是说"我这台子服的状态变了"：与玩家可见文案无关的独立通道
                # （announce.enabled 为假时 `_announce` 直接 return，以前连这条广播都没有，
                #  于是 state_tick ≤ 0 的实例上对端快照再没有更新来源）
                self.note_peer_state_change()
                return {'ok': True}
            text = str(message.get('text') or '')
            if kind == 'tell':
                player = str(message.get('player') or '')
                self._tell_local(player, text)
                return {'ok': True, 'delivered': self._has_player(player)}
            if kind == 'sound':
                player = str(message.get('player') or '')
                sound = str(message.get('sound') or '')
                # ⚠️ player 与 sound 都是**对端给的字符串**，而它们会被拼进
                # `execute at P run playsound SOUND ...` 交给服务端控制台执行 ——
                # 换行即第二条控制台命令。所以这里先过一遍本地同款守卫再落命令；
                # 故意**不**调 play_sound()：那会把同一条音效再广播回对端，
                # 两台实例互发就成了消息风暴（_say_local / _tell_local 同理）。
                safe_player = safe_player_name(player)
                if not safe_player or not safe_sound_id(sound):
                    self._logger.warning(
                        f'丢弃对端发来的音效请求（玩家名或音效 id 不合法）：'
                        f'player={player!r} sound={sound!r}'
                    )
                    return {'ok': True, 'delivered': False}
                self._play_local(safe_player, sound)
                return {'ok': True, 'delivered': self._has_player(safe_player)}
            # 对端在说某台子服的状态变了：立刻补一次对端查询，别等下一个心跳
            # （默认 5 秒，这期间状态表会显示旧状态、开关列也跟着慢一拍）
            self.note_peer_state_change()
            self._say_local(text)
            return {'ok': True}
        if mtype == 'state':
            # 对端在**主动**问我们的状态：这就是一次"刚通过话"，顺手刷新它的健康度
            self._mark_sender_alive(message)
            return {
                'ok': True,
                'instance': self.instance_name,
                'servers': [v.to_dict() for v in self.local_views()],
            }
        if mtype == 'action':
            return self._handle_remote_action(message)
        return {'ok': False, 'reason': f'未知消息类型 {mtype!r}'}

    def _handle_remote_action(self, message: dict) -> dict:
        """处理别的实例发来的操作请求。

        ⚠️ 必须**立刻应答**：休眠要等服务端停稳 + 端口移交（几十秒），
        而请求方等应答只有总线超时那么久（默认 3 秒）。以前在这里同步执行，
        于是请求方等到超时、什么也没收到（结果就是那句误报"本实例不负责 X"）。
        真正的执行放到后台线程，请求方靠轮询状态确认结果（见 _wait_remote_state）。
        """
        action = message.get('action')
        name = message.get('server')
        by = str(message.get('by') or self.tr('command.source.remote'))
        managed = self._managed.get(name)
        not_managed = (False, self.tr('action.not_managed', server=name))

        #: 这次请求有没有**真的动它**：对端回"已经开着了 / 不用再休眠了"时为 False，
        #: 请求方据此直接回报对端原话，而不是去等一个永远不会发生的状态变化
        changed = False
        if action in ('wake', 'sleep'):
            if managed is None:
                ok, detail = not_managed
            elif managed.action_in_progress:
                ok, detail = True, self.tr('action.accepted')
                changed = True          # 已经有一次在进行，请求方继续等结果
            elif action == 'sleep':
                # ⚠️ 先**同步**过一遍"现在到底能不能休眠"再转后台：
                # 以前这里不检查、直接回"已受理"，`_can_sleep` 的拒绝只留在本实例日志里，
                # 请求方于是对着状态干等到 `_wait_remote_state` 超时（线上反馈：
                # 玩家在别的服敲了 !!ig sleep，只看到"正在休眠…"，三分钟后才等到"等待超时"，
                # 真正的原因"这台服上还有人"从没回到他那边）。
                allowed, why_not = self.precheck_sleep(name)
                if allowed:
                    ok, detail = self._sleep_in_background(name, reason='remote', by=by)
                    changed = True
                else:
                    ok, detail = False, why_not
                    self._logger.info(f'{name}: 拒绝休眠（remote，{by}）—— {why_not}')
            else:
                # 已经在运行的服：wake_server 会回"已经开着了"，这次没真的动它
                changed = managed.state != State.RUNNING
                ok, detail = self.wake_server(name, reason='remote', by=by)
        elif action in ('lock', 'unlock'):
            if managed is None:
                ok, detail = not_managed
            else:
                managed.locked = (action == 'lock')
                if not managed.locked:
                    managed.wake_failures = 0
                ok, detail = True, self.tr('action.locked' if managed.locked else 'action.unlocked',
                                           server=name)
                changed = True
        else:
            ok, detail = False, self.tr('action.unknown_op', action=repr(action))
        return {
            'ok': ok, 'reason': detail, 'instance': self.instance_name,
            'changed': changed, 'managed': managed is not None,
        }

    def request_action(self, action: str, server: str, by: str = 'console',
                       wait: bool = False) -> Tuple[bool, str]:
        """执行一个操作（sleep / wake / lock / unlock）。

        ``wait=True`` 时会等到操作真正有结果（服务端停稳 / 启动就绪，或远程实例报出新状态）
        再返回 —— 命令层把它放在后台线程里调用，所以不会卡住 MCDR。
        """
        if server in self._managed:
            if action == 'wake':
                return self.wake_server(server, reason='manual', by=by, blocking=wait)
            if action == 'sleep':
                return self.sleep_server(server, reason='manual', by=by)
            if action in ('lock', 'unlock'):
                managed = self._managed[server]
                if action == 'lock':
                    managed.locked = True
                else:
                    managed.locked = False
                    managed.wake_failures = 0
                return True, self.tr('action.locked' if managed.locked else 'action.unlocked', server=server)
            return False, self.tr('action.unknown_op', action=repr(action))

        # 广播给**别的**实例，只有负责该服的实例会应答 ok。
        # ⚠️ 必须排除自己：否则本实例会先回一句"本实例不负责 X"，
        # 而远端真正执行休眠/唤醒要几十秒、早就超过总线超时了 —— 于是那句误报会盖掉真正的结果
        # （线上真实踩到：`!!ig sleep Creative` 明明生效了，却回"本实例不负责 Creative"）。
        # 用 broadcast 并行发起：以前是逐个 send 的串行循环，对端越多、管理员等得越久
        # （每个不可达对端都把超时等满），而且同一个地址还可能因为两次取列表而不同。
        addresses = self._peer_addresses()
        replies = self._bus.broadcast(
            addresses, {'type': 'action', 'action': action, 'server': server, 'by': by},
        )
        accepted = next((reply for reply in replies if reply.get('ok')), None)
        if accepted is not None:
            detail = str(accepted.get('reason') or self.tr('action.accepted'))
            # 对端说"这次没真的动它"（已经开着了 / 不用再休眠了）：直接回报它的原话。
            # 以前一律走进 `_wait_remote_state`，等状态变化再回一句统一的"已开启…" ——
            # 更准确的答案被换掉了，管理员还会以为刚开过一次（端到端里就是这个现象）。
            # 老版本对端不带这个字段，按"动了"处理（保持原行为）。
            if not wait or action in ('lock', 'unlock') or accepted.get('changed') is False:
                return True, detail
            return self._wait_remote_state(server, action)
        if replies:
            # 优先采纳真正负责该服的实例给出的拒绝理由（例如"还有玩家在线"），
            # 避免被旁观实例的"本实例不负责 X"盖掉。
            owner = self._owner_name.get(server, '')
            chosen = (
                next((r for r in replies if r.get('managed') is True), None)
                or (next((r for r in replies if r.get('instance') == owner), None) if owner else None)
                or next((r for r in replies if r.get('managed') is not False), None)
                or replies[0]
            )
            return False, str(chosen.get('reason') or self.tr('action.failed'))

        # 一个应答都没有：负责它的实例不在线，或者这条没配总线地址
        # （addresses 直接复用上面那份：以前这里又取了一次，两次结果理论上可以不同）
        entry = next((e for e in self._config.servers if e.name == server), None)
        role = entry.role if entry is not None else 'watch'
        # 提示要说对病因：role 已经是 auto 时，再劝人"把 role 改成 auto"是废话
        # （线上真踩到过：管理员照做了，结果提示一字未变）
        hint = self.tr('action.hint_auto' if role == 'auto' else 'action.hint_own',
                       server=server, role=role)
        # 连失败原因一起记：只说"没人应答"没法排查，得看清是连不上、鉴权失败还是对端没回
        last_error = self._bus.last_error
        tried = []
        for address in addresses:
            reason = last_error(address)
            tried.append(f'{address}（{reason}）' if reason else address)
        self._logger.warning(self.tr('action.no_owner_none_answered', server=server, action=action,
                                      addresses='、'.join(tried) if tried else '无'))
        if entry is not None and not entry.bus:
            return False, self.tr('action.no_remote_bus', server=server, hint=hint)
        return False, self.tr('action.no_owner', server=server, hint=hint)

    def _wait_remote_state(self, server: str, action: str) -> Tuple[bool, str]:
        """等远程实例上的目标状态出现（或快速失败 / 超时）。"""
        timeout = (self._config.startup_timeout if action == 'wake' else self._config.stop_timeout) + 30.0
        wanted = {State.RUNNING.value} if action == 'wake' else {State.SLEEPING.value, State.OFFLINE.value}
        initial = self._lookup_view(server)
        initial_state = initial.state if initial is not None else ''
        initial_detail = initial.detail if initial is not None else ''
        saw_transition = False
        started = time.monotonic()
        deadline = started + timeout
        while time.monotonic() < deadline and not self._stopping.is_set():
            view = self._lookup_view(server)
            if view is not None:
                if view.state in wanted:
                    if action == 'wake':
                        return True, self.tr('action.wake_done_simple', server=server)
                    return True, self.tr('action.sleep_stopped', server=server)
                if action == 'wake':
                    if view.state == State.STARTING.value:
                        saw_transition = True
                    elif view.locked:
                        return False, self.tr('action.wake_failed', server=server,
                                              detail=view.detail or '?')
                    elif saw_transition and view.state in (
                        State.OFFLINE.value, State.SLEEPING.value, State.STOPPED.value
                    ):
                        return False, self.tr('action.wake_failed', server=server,
                                              detail=view.detail or '?')
                    elif (initial_state == State.SLEEPING.value
                          and view.state == State.OFFLINE.value):
                        return False, self.tr('action.wake_failed', server=server,
                                              detail=view.detail or '?')
                    elif (time.monotonic() - started >= 15.0 and view.detail
                          and view.detail != initial_detail
                          and view.state in (State.OFFLINE.value, State.SLEEPING.value)):
                        return False, self.tr('action.wake_failed', server=server,
                                              detail=view.detail)
                elif action == 'sleep':
                    if view.state == State.STOPPING.value:
                        saw_transition = True
                    elif saw_transition and view.state == State.RUNNING.value:
                        return False, view.detail or self.tr('action.sleep_timeout', server=server)
            self._stopping.wait(2.0)
        return False, self.tr('action.wait_timeout', server=server, seconds=int(timeout))

    def _lookup_view(self, server: str) -> Optional[ServerView]:
        return self.status_views().get(server)

