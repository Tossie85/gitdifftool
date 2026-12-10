# -*- coding: utf-8 -*-
"""core/run_state.py の単体テスト（T-STATE）"""

import pytest

from core import run_state
from core.run_state import Action, RunState

IDLE = RunState.IDLE
RUNNING = RunState.RUNNING
PAUSED = RunState.PAUSED
STOPPING = RunState.STOPPING
UPDATING = RunState.UPDATING


class TestTransitions:
    """T-STATE-01〜04: 状態遷移"""

    def test_実行から一時停止再開を経て待機に戻る(self):
        state = IDLE
        for action, expected in [
            (Action.EXECUTE, RUNNING),
            (Action.PAUSE, PAUSED),
            (Action.RESUME, RUNNING),
            (Action.FINISH, IDLE),
        ]:
            state = run_state.next_state(state, action)
            assert state is expected

    def test_一時停止から中断できる(self):
        assert run_state.next_state(PAUSED, Action.STOP) is STOPPING

    def test_実行中から中断できる(self):
        assert run_state.next_state(RUNNING, Action.STOP) is STOPPING

    def test_中断受付後はワーカー終了で待機に戻る(self):
        assert run_state.next_state(STOPPING, Action.FINISH) is IDLE

    @pytest.mark.parametrize(
        "action", [Action.PAUSE, Action.RESUME, Action.STOP, Action.FINISH]
    )
    def test_待機中は実行開始以外の操作を受け付けない(self, action):
        assert run_state.next_state(IDLE, action) is None

    def test_待機中は一覧更新を開始できる(self):
        assert run_state.next_state(IDLE, Action.UPDATE) is UPDATING

    def test_一覧更新中は一覧更新を二重起動できない(self):
        for state in [RUNNING, PAUSED, STOPPING, UPDATING]:
            assert run_state.next_state(state, Action.UPDATE) is None

    def test_一覧更新は中断でき終了で待機に戻る(self):
        assert run_state.next_state(UPDATING, Action.STOP) is STOPPING
        assert run_state.next_state(UPDATING, Action.FINISH) is IDLE

    def test_一覧更新中は一時停止再開を受け付けない(self):
        assert run_state.next_state(UPDATING, Action.PAUSE) is None
        assert run_state.next_state(UPDATING, Action.RESUME) is None

    @pytest.mark.parametrize("state", [RUNNING, PAUSED, STOPPING, UPDATING])
    def test_実行中は二重起動できない(self, state):
        assert run_state.next_state(state, Action.EXECUTE) is None

    def test_中断受付中は一時停止再開を受け付けない(self):
        assert run_state.next_state(STOPPING, Action.PAUSE) is None
        assert run_state.next_state(STOPPING, Action.RESUME) is None

    def test_実行中に再開_一時停止中に一時停止は無効(self):
        assert run_state.next_state(RUNNING, Action.RESUME) is None
        assert run_state.next_state(PAUSED, Action.PAUSE) is None

    def test_中断を二重に受け付けない(self):
        assert run_state.next_state(STOPPING, Action.STOP) is None

    def test_全状態と全操作の組み合わせで例外が出ない(self):
        for state in RunState:
            for action in Action:
                result = run_state.next_state(state, action)
                assert result is None or isinstance(result, RunState)


class TestIsBusy:
    def test_待機中のみ非ビジー(self):
        assert run_state.is_busy(IDLE) is False
        for state in [RUNNING, PAUSED, STOPPING, UPDATING]:
            assert run_state.is_busy(state) is True


class TestStateView:
    """
    T-STATE-05: 各状態のウィジェット活性条件

    0.3.2 の _set_execute_status() / _set_waiting_status() から
    1対1で書き起こした内容を表として固定する（デグレ防止）。
    """

    # (settings, execute, log_tools, pause, stop, show_resume_label)
    EXPECTED = {
        IDLE: (True, True, True, False, False, False),
        RUNNING: (False, False, False, True, True, False),
        PAUSED: (False, False, False, True, True, True),
        STOPPING: (False, False, False, False, False, False),
        # 一覧更新中は一時停止できない（gitの実行を途中で止める余地がない）
        UPDATING: (False, False, False, False, True, False),
    }

    @pytest.mark.parametrize("state", list(RunState), ids=lambda s: s.name)
    def test_活性条件が表どおり(self, state):
        view = run_state.view_for(state)
        actual = (
            view.settings,
            view.execute,
            view.log_tools,
            view.pause,
            view.stop,
            view.show_resume_label,
        )
        assert actual == self.EXPECTED[state]

    def test_待機状態は0_3_2の待機状態と一致する(self):
        # 0.3.2: 設定系NORMAL / 実行NORMAL / ログ操作NORMAL
        #        一時停止DISABLED(ラベルは一時停止) / 中断DISABLED
        view = run_state.view_for(IDLE)
        assert view.settings and view.execute and view.log_tools
        assert not view.pause and not view.stop
        assert not view.show_resume_label

    def test_実行状態は0_3_2の実行時状態と一致する(self):
        # 0.3.2: 設定系DISABLED / 実行DISABLED / ログ操作DISABLED
        #        一時停止NORMAL(ラベルは一時停止) / 中断NORMAL
        view = run_state.view_for(RUNNING)
        assert not view.settings and not view.execute and not view.log_tools
        assert view.pause and view.stop
        assert not view.show_resume_label

    def test_一時停止中は実行状態とラベルだけが異なる(self):
        running = run_state.view_for(RUNNING).as_dict()
        paused = run_state.view_for(PAUSED).as_dict()
        differences = {k for k in running if running[k] != paused[k]}
        assert differences == {"show_resume_label"}

    def test_中断受付中は一時停止と中断が非活性(self):
        # 0.3.2 の stop() が「中断を受け付けたことがわかるように」
        # 先にこの2つを非活性にしていた挙動に対応する
        view = run_state.view_for(STOPPING)
        assert not view.pause and not view.stop

    @pytest.mark.parametrize("state", list(RunState), ids=lambda s: s.name)
    def test_実行中は設定変更と実行ができない(self, state):
        view = run_state.view_for(state)
        if state is IDLE:
            return
        assert not view.settings, "実行中に設定を変更できてはならない"
        assert not view.execute, "実行中に再実行できてはならない"

    def test_全状態にビューが定義されている(self):
        for state in RunState:
            assert run_state.view_for(state) is not None
