# -*- coding: utf-8 -*-
"""
difftool.py の状態管理メソッドを画面なしで駆動するテスト。

GitDiffApp は tk.Tk のサブクラスだが、状態管理に関わるメソッドは
ウィジェットを「config(state=...) を持つオブジェクト」としてしか
扱っていないため、擬似selfにバインドして呼び出せる。

0.3.2 で発生していた以下の不具合の回帰防止が目的。
  - 確認ダイアログでワーカーが固着し、ボタンが戻らず操作不能になる
  - ウィジェット更新の途中で例外が出ると残りが非活性のまま残る
  - 中断後に状態とボタン表示がずれる
"""

import queue
import threading
import time
import types

import pytest

import difftool
from conftest import drain, make_fake_app
from core.run_state import Action, RunState

GitDiffApp = difftool.GitDiffApp


def make_app(settings_count=3, broken=None):
    """conftest の共通実装への薄いラッパ"""
    return make_fake_app(settings_count=settings_count, broken=broken)


def states_of(widgets):
    return [w.state for w in widgets]


class TestApplyState:
    def test_待機状態では操作系が有効(self):
        app = make_app()
        GitDiffApp._apply_state(app, RunState.IDLE)
        assert states_of(app._settings_widgets) == ["normal"] * 3
        assert states_of(app._execute_widgets) == ["normal"]
        assert states_of(app._log_tool_widgets) == ["normal", "normal"]
        assert states_of(app._pause_widgets) == ["disabled"]
        assert states_of(app._stop_widgets) == ["disabled"]
        assert app.pause_button.text == difftool.const.BUTTON_PAUSE

    def test_実行中は設定系と実行が無効(self):
        app = make_app()
        GitDiffApp._apply_state(app, RunState.RUNNING)
        assert states_of(app._settings_widgets) == ["disabled"] * 3
        assert states_of(app._execute_widgets) == ["disabled"]
        assert states_of(app._pause_widgets) == ["normal"]
        assert states_of(app._stop_widgets) == ["normal"]
        assert app.pause_button.text == difftool.const.BUTTON_PAUSE

    def test_一時停止中はラベルが再開になる(self):
        app = make_app()
        GitDiffApp._apply_state(app, RunState.PAUSED)
        assert app.pause_button.text == difftool.const.BUTTON_RESUME
        assert states_of(app._pause_widgets) == ["normal"]

    def test_中断受付中は一時停止と中断が無効(self):
        app = make_app()
        GitDiffApp._apply_state(app, RunState.STOPPING)
        assert states_of(app._pause_widgets) == ["disabled"]
        assert states_of(app._stop_widgets) == ["disabled"]

    def test_1つのウィジェットが失敗しても残りは反映される(self):
        """
        0.3.2 最大の固着要因の回帰防止。
        途中で例外が出ても残りのウィジェットが非活性のまま残ってはならない。
        """
        app = make_app(settings_count=3, broken="settings1")
        GitDiffApp._apply_state(app, RunState.IDLE)

        assert app._settings_widgets[0].state == "normal"
        assert app._settings_widgets[2].state == "normal", "失敗後のウィジェットが更新されていない"
        assert states_of(app._execute_widgets) == ["normal"]
        assert states_of(app._log_tool_widgets) == ["normal", "normal"]
        # 失敗はログに出る
        assert any("画面更新エラー" in m for m in drain(app.log_queue))

    def test_一時停止ボタンのラベル更新が失敗しても例外にならない(self):
        app = make_app(broken="pause")
        GitDiffApp._apply_state(app, RunState.IDLE)
        assert states_of(app._execute_widgets) == ["normal"]


class TestTransition:
    def test_許可された遷移は状態と画面を更新する(self):
        app = make_app()
        assert GitDiffApp._transition(app, Action.EXECUTE) is True
        assert app.state is RunState.RUNNING
        assert states_of(app._execute_widgets) == ["disabled"]

    def test_許可されない遷移は何もしない(self):
        app = make_app()
        GitDiffApp._apply_state(app, RunState.IDLE)
        assert GitDiffApp._transition(app, Action.PAUSE) is False
        assert app.state is RunState.IDLE
        assert states_of(app._execute_widgets) == ["normal"]

    def test_ログメッセージが出力される(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE, "開始しました")
        assert "開始しました" in drain(app.log_queue)

    def test_遷移できないときはログを出さない(self):
        app = make_app()
        GitDiffApp._transition(app, Action.PAUSE, "一時停止しました")
        assert drain(app.log_queue) == []


class TestPauseResumeStop:
    def test_一時停止で待機イベントが解除される(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.pause(app)
        assert app.state is RunState.PAUSED
        assert app.paused.is_set() is False
        assert app.pause_button.text == difftool.const.BUTTON_RESUME

    def test_再開で待機イベントが戻りボタンが有効なまま(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.pause(app)
        GitDiffApp.resume(app)
        assert app.state is RunState.RUNNING
        assert app.paused.is_set() is True
        assert app.pause_button.text == difftool.const.BUTTON_PAUSE
        assert states_of(app._pause_widgets) == ["normal"]
        assert states_of(app._stop_widgets) == ["normal"]

    def test_トグルが状態に従って切り替わる(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.toggle_pause(app)
        assert app.state is RunState.PAUSED
        GitDiffApp.toggle_pause(app)
        assert app.state is RunState.RUNNING

    def test_待機中のトグルは何も起きない(self):
        app = make_app()
        GitDiffApp.toggle_pause(app)
        assert app.state is RunState.IDLE

    def test_中断受付中のトグルは何も起きない(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.stop(app)
        GitDiffApp.toggle_pause(app)
        assert app.state is RunState.STOPPING

    def test_中断で中断要求が立ち待機が解除される(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.pause(app)
        GitDiffApp.stop(app)
        assert app.state is RunState.STOPPING
        assert app.cancel_event.is_set() is True
        assert app.paused.is_set() is True, "一時停止中のワーカーが解放されていない"
        assert states_of(app._pause_widgets) == ["disabled"]
        assert states_of(app._stop_widgets) == ["disabled"]

    def test_中断後の終了で待機状態に戻る(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.stop(app)
        GitDiffApp._transition(app, Action.FINISH)
        assert app.state is RunState.IDLE
        assert states_of(app._settings_widgets) == ["normal"] * 3
        assert states_of(app._execute_widgets) == ["normal"]

    def test_待機中に中断しても何も起きない(self):
        app = make_app()
        GitDiffApp.stop(app)
        assert app.state is RunState.IDLE
        assert app.cancel_event.is_set() is False


class TestShouldAbort:
    def test_通常は中断しない(self):
        app = make_app()
        assert GitDiffApp._should_abort(app) is False

    def test_中断要求があれば中断する(self):
        app = make_app()
        app.cancel_event.set()
        assert GitDiffApp._should_abort(app) is True

    def test_一時停止中は解除まで待つ(self):
        app = make_app()
        app.paused.clear()
        result = {}

        def worker():
            result["value"] = GitDiffApp._should_abort(app)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.1)
        assert thread.is_alive(), "一時停止中に待機していない"

        app.paused.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert result["value"] is False

    def test_一時停止中の中断で解放され中断と判定される(self):
        app = make_app()
        app.paused.clear()
        result = {}

        def worker():
            result["value"] = GitDiffApp._should_abort(app)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.1)

        # stop() と同じ順序で中断する
        app.cancel_event.set()
        app.paused.set()

        thread.join(timeout=5)
        assert not thread.is_alive(), "一時停止中の中断でワーカーが解放されていない"
        assert result["value"] is True


class TestWatchWorker:
    """ワーカーが終了処理を残さず死んだ場合の保険"""

    def test_待機中は何もしない(self):
        app = make_app()
        GitDiffApp._watch_worker(app)
        assert app.state is RunState.IDLE
        assert drain(app.log_queue) == []

    def test_ワーカーが生きている間は待機状態に戻さない(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        running = threading.Event()
        app.worker_thread = threading.Thread(target=running.wait, daemon=True)
        app.worker_thread.start()

        for _ in range(difftool.DEAD_WORKER_GRACE_TICKS * 2):
            GitDiffApp._watch_worker(app)
        assert app.state is RunState.RUNNING

        running.set()
        app.worker_thread.join(timeout=5)

    def test_ワーカーが死んでいれば猶予後に待機状態へ戻す(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        app.worker_thread = threading.Thread(target=lambda: None, daemon=True)
        app.worker_thread.start()
        app.worker_thread.join(timeout=5)

        # 猶予の手前では戻さない
        for _ in range(difftool.DEAD_WORKER_GRACE_TICKS - 1):
            GitDiffApp._watch_worker(app)
        assert app.state is RunState.RUNNING

        GitDiffApp._watch_worker(app)
        assert app.state is RunState.IDLE
        assert states_of(app._execute_widgets) == ["normal"]
        assert any("待機状態に戻します" in m for m in drain(app.log_queue))

    def test_スレッド未設定でも待機状態へ戻す(self):
        """スレッド起動自体に失敗したケース"""
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        app.worker_thread = None
        for _ in range(difftool.DEAD_WORKER_GRACE_TICKS):
            GitDiffApp._watch_worker(app)
        assert app.state is RunState.IDLE

    def test_中断受付中に死んだ場合も待機状態へ戻す(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        GitDiffApp.stop(app)
        app.worker_thread = None
        for _ in range(difftool.DEAD_WORKER_GRACE_TICKS):
            GitDiffApp._watch_worker(app)
        assert app.state is RunState.IDLE

    def test_生存を確認すると猶予カウントがリセットされる(self):
        app = make_app()
        GitDiffApp._transition(app, Action.EXECUTE)
        app.worker_thread = None
        GitDiffApp._watch_worker(app)
        assert app._dead_worker_ticks == 1

        running = threading.Event()
        app.worker_thread = threading.Thread(target=running.wait, daemon=True)
        app.worker_thread.start()
        GitDiffApp._watch_worker(app)
        assert app._dead_worker_ticks == 0
        running.set()
        app.worker_thread.join(timeout=5)


class FakeUserSettings:
    def __init__(self, stored=None):
        self.stored = stored or {}

    def exists_user_setting_info(self, key):
        return key in self.stored

    def get_user_setting(self, key):
        return self.stored.get(key, "")


@pytest.fixture
def stub_settings(monkeypatch):
    """difftool.dbus を差し替えて実DBに触らないようにする"""

    def install(stored=None):
        fake_module = types.SimpleNamespace(
            DbUserSettings=lambda: FakeUserSettings(stored)
        )
        monkeypatch.setattr(difftool, "dbus", fake_module)

    return install


class TestConfirmGetDiffFiles:
    """確認ダイアログの要求/応答チャネル（0.3.2 の固着バグの修正）"""

    def test_閾値未満なら確認せず続行する(self, stub_settings):
        stub_settings()
        app = make_app()
        assert GitDiffApp._confirm_get_diff_files(app, 1) is True
        assert app.ui_queue.empty(), "確認要求を出すべきではない"

    def test_既定の閾値は比較前アラートの定数を使う(self, stub_settings):
        """
        0.3.2 はコミット取得数の上限(DIFF_FILE_NUM_LIMIT=50)を
        誤って使っていた。正しくは DIFF_FILE_CONFIRM_LINES(20)。
        """
        stub_settings()
        limit = difftool.const.DIFF_FILE_CONFIRM_LINES
        assert limit != difftool.const.DIFF_FILE_NUM_LIMIT

        app = make_app()
        assert GitDiffApp._confirm_get_diff_files(app, limit - 1) is True
        assert app.ui_queue.empty()

        app = make_app()
        app.cancel_event.set()  # 待たずに抜ける
        GitDiffApp._confirm_get_diff_files(app, limit)
        assert not app.ui_queue.empty(), "閾値に達したら確認要求を出すべき"

    def test_ユーザー設定の閾値が優先される(self, stub_settings):
        stub_settings({difftool.const.US_KEY_DIFF_FILE_NUM: "100"})
        app = make_app()
        assert GitDiffApp._confirm_get_diff_files(app, 99) is True
        assert app.ui_queue.empty()

    @pytest.mark.parametrize("answer, expected", [(True, True), (False, False)])
    def test_UIスレッドの応答が返る(self, stub_settings, monkeypatch, answer, expected):
        stub_settings()
        app = make_app()
        result = {}

        def worker():
            result["value"] = GitDiffApp._confirm_get_diff_files(app, 999)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        # UIスレッド役: キューから要求を取り出して応答する
        monkeypatch.setattr(
            difftool,
            "messagebox",
            types.SimpleNamespace(askyesno=lambda *a, **k: answer),
        )
        request = app.ui_queue.get(timeout=5)
        GitDiffApp._handle_confirm_request(app, request)

        thread.join(timeout=5)
        assert not thread.is_alive()
        assert result["value"] is expected

    def test_応答せず中断してもデッドロックしない(self, stub_settings):
        """
        0.3.2 ではここでワーカーが Tk のモーダル内に捕まり、
        finally に到達せず画面が固着して操作不能になっていた。
        """
        stub_settings()
        app = make_app()
        result = {}

        def worker():
            result["value"] = GitDiffApp._confirm_get_diff_files(app, 999)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        app.ui_queue.get(timeout=5)  # 要求だけ受け取り、応答しない

        app.cancel_event.set()
        thread.join(timeout=5)
        assert not thread.is_alive(), "中断してもワーカーが解放されていない"
        assert result["value"] is False

    def test_確認要求のメッセージに件数が含まれる(self, stub_settings):
        stub_settings()
        app = make_app()
        app.cancel_event.set()
        GitDiffApp._confirm_get_diff_files(app, 777)
        request = app.ui_queue.get(timeout=5)
        assert "777" in request.message


class TestHandleConfirmRequest:
    def test_応答がワーカーに伝わる(self, monkeypatch):
        app = make_app()
        monkeypatch.setattr(
            difftool,
            "messagebox",
            types.SimpleNamespace(askyesno=lambda *a, **k: True),
        )
        request = difftool.ConfirmRequest("続行しますか？")
        GitDiffApp._handle_confirm_request(app, request)
        assert request.is_answered() is True
        assert request.wait(timeout=1) == (True, True)

    def test_ダイアログが例外を出してもワーカーを解放する(self, monkeypatch):
        """
        解放し忘れるとワーカーが応答待ちのまま残り、画面が固着する。
        """

        def boom(*args, **kwargs):
            raise RuntimeError("ダイアログ表示失敗")

        app = make_app()
        monkeypatch.setattr(
            difftool, "messagebox", types.SimpleNamespace(askyesno=boom)
        )
        request = difftool.ConfirmRequest("続行しますか？", default=False)

        with pytest.raises(RuntimeError):
            GitDiffApp._handle_confirm_request(app, request)

        assert request.is_answered() is True, "例外時にワーカーが解放されていない"
        assert request.wait(timeout=1) == (True, False)
