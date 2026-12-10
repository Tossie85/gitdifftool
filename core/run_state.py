# -*- coding: utf-8 -*-
"""
実行状態の状態機械。

tkinter / DB / subprocess に依存しない純粋なモジュールなので、
画面を起動せずに単体テストできる。

== なぜ状態機械にするのか ==

0.3.2 では実行状態を is_running / is_abandoned / paused(Event) の
3つのフラグで表現しており、UIスレッドとワーカースレッドの双方から
排他なしで書き換えていた。

  - stop()                   : UIスレッドが is_running と is_abandoned を書く
  - _confirm_get_diff_files(): ワーカースレッドが同じ2つを書く
  - _finish_execution()      : ワーカースレッドが is_running と paused を書く

さらにウィジェットの活性状態は _set_execute_status() と
_set_waiting_status() が20個以上のウィジェットを順番に config するだけで、
途中で1つでも例外が出れば残りは非活性のまま取り残された。

本モジュールでは「状態は1つの列挙値」「画面はその状態から導出」に統一し、
状態の正本をUIスレッドだけが持つようにする。
"""

from enum import Enum


class RunState(Enum):
    """実行状態"""

    #: 待機中（操作可能）
    IDLE = "idle"
    #: 実行中
    RUNNING = "running"
    #: 一時停止中
    PAUSED = "paused"
    #: 中断を受け付け、ワーカーの終了を待っている
    STOPPING = "stopping"
    #: ブランチ/コミット一覧の更新中（一時停止の概念がないため一時停止は不可）
    UPDATING = "updating"


class Action(Enum):
    """状態を遷移させる操作"""

    #: 実行開始
    EXECUTE = "execute"
    #: ブランチ/コミット一覧の更新開始
    UPDATE = "update"
    #: 一時停止
    PAUSE = "pause"
    #: 再開
    RESUME = "resume"
    #: 中断
    STOP = "stop"
    #: ワーカーの終了（正常終了・中断・エラーのいずれも）
    FINISH = "finish"


# 許可された遷移のみを定義する。
# ここに無い組み合わせは「操作を無視する」（例外にはしない）。
_TRANSITIONS = {
    (RunState.IDLE, Action.EXECUTE): RunState.RUNNING,
    (RunState.RUNNING, Action.PAUSE): RunState.PAUSED,
    (RunState.PAUSED, Action.RESUME): RunState.RUNNING,
    (RunState.RUNNING, Action.STOP): RunState.STOPPING,
    (RunState.PAUSED, Action.STOP): RunState.STOPPING,
    (RunState.RUNNING, Action.FINISH): RunState.IDLE,
    (RunState.PAUSED, Action.FINISH): RunState.IDLE,
    (RunState.STOPPING, Action.FINISH): RunState.IDLE,
    # ブランチ/コミット更新も実行と同じ枠で扱い、実行との二重起動を防ぐ
    (RunState.IDLE, Action.UPDATE): RunState.UPDATING,
    (RunState.UPDATING, Action.STOP): RunState.STOPPING,
    (RunState.UPDATING, Action.FINISH): RunState.IDLE,
}


def next_state(current, action):
    """
    遷移先の状態を返す。

    Args:
        current (RunState): 現在の状態
        action (Action): 操作

    Returns:
        RunState | None: 遷移先。許可されていない操作なら None
    """
    return _TRANSITIONS.get((current, action))


def is_busy(state):
    """実行に関わる処理が進行中か（待機中以外か）"""
    return state is not RunState.IDLE


class StateView:
    """
    ある状態における画面の見え方。

    tkinterの定数には依存せず真偽値で表現する。
    UI層が True を tk.NORMAL に、False を tk.DISABLED に変換する。
    """

    __slots__ = ("settings", "execute", "log_tools", "pause", "stop", "show_resume_label")

    def __init__(self, settings, execute, log_tools, pause, stop, show_resume_label):
        #: Gitフォルダ/出力フォルダ/ブランチ/コミット/比較方法 の各ウィジェット
        self.settings = settings
        #: 実行ボタン
        self.execute = execute
        #: 結果を開く/ログクリア/ログ保存
        self.log_tools = log_tools
        #: 一時停止（再開）ボタン
        self.pause = pause
        #: 中断ボタン
        self.stop = stop
        #: 一時停止ボタンのラベルを「再開」にするか
        self.show_resume_label = show_resume_label

    def as_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}


# 0.3.2 の _set_execute_status() / _set_waiting_status() の内容を
# 1対1で書き起こしたもの。IDLE が「待機状態」、RUNNING が「実行時状態」に対応する。
# PAUSED は RUNNING と同じだが一時停止ボタンのラベルだけが異なる。
# STOPPING は 0.3.2 の stop() が一時停止/中断ボタンを先に非活性にしていた挙動に対応する。
_VIEWS = {
    RunState.IDLE: StateView(
        settings=True,
        execute=True,
        log_tools=True,
        pause=False,
        stop=False,
        show_resume_label=False,
    ),
    RunState.RUNNING: StateView(
        settings=False,
        execute=False,
        log_tools=False,
        pause=True,
        stop=True,
        show_resume_label=False,
    ),
    RunState.PAUSED: StateView(
        settings=False,
        execute=False,
        log_tools=False,
        pause=True,
        stop=True,
        show_resume_label=True,
    ),
    RunState.STOPPING: StateView(
        settings=False,
        execute=False,
        log_tools=False,
        pause=False,
        stop=False,
        show_resume_label=False,
    ),
    # 一覧更新中。git呼び出しの途中で一時停止できる余地がないため一時停止は不可。
    # 中断は、大きなリポジトリで時間がかかる場合の逃げ道として有効にする。
    RunState.UPDATING: StateView(
        settings=False,
        execute=False,
        log_tools=False,
        pause=False,
        stop=True,
        show_resume_label=False,
    ),
}


def view_for(state):
    """
    状態に対応する画面の見え方を返す。

    Args:
        state (RunState): 状態

    Returns:
        StateView: 画面の見え方

    Raises:
        KeyError: 未定義の状態を渡した場合
    """
    return _VIEWS[state]
