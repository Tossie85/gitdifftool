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


class TestHandleWorkerEvent:
    """
    T-UI-06: ワーカーからの通知の振り分け

    ジョブはUIに触らず通知を積むだけなので、
    ここで取りこぼすと画面が更新されない／戻らなくなる。
    """

    def test_ログ通知がログに流れる(self):
        app = make_app()
        GitDiffApp._handle_worker_event(app, difftool.LogEvent("やあ"))
        assert drain(app.log_queue) == ["やあ"]

    def test_終了通知で待機状態に戻る(self, monkeypatch):
        monkeypatch.setattr(
            difftool,
            "messagebox",
            types.SimpleNamespace(askyesno=lambda *a, **k: False),
        )
        app = make_app()
        app.state = RunState.RUNNING
        GitDiffApp._handle_worker_event(
            app, difftool.FinishedEvent(difftool.OUTCOME_COMPLETED)
        )
        assert app.state is RunState.IDLE

    def test_確認要求がダイアログに渡る(self, monkeypatch):
        monkeypatch.setattr(
            difftool,
            "messagebox",
            types.SimpleNamespace(askyesno=lambda *a, **k: True),
        )
        app = make_app()
        request = difftool.ConfirmRequest("続行しますか？")
        GitDiffApp._handle_worker_event(app, request)
        assert request.wait(timeout=1) == (True, True)

    def test_呼び出し可能オブジェクトはそのまま実行される(self):
        app = make_app()
        called = []
        GitDiffApp._handle_worker_event(app, lambda: called.append(True))
        assert called == [True]

    def test_未知の通知はログに残して落ちない(self):
        app = make_app()
        GitDiffApp._handle_worker_event(app, 12345)
        assert any("不明な通知" in m for m in drain(app.log_queue))


class TestAfterExecution:
    """T-UI-07: 実行終了後のUI処理"""

    def _silence(self, monkeypatch, answer=False):
        calls = []
        monkeypatch.setattr(
            difftool,
            "messagebox",
            types.SimpleNamespace(
                askyesno=lambda *a, **k: (calls.append(a), answer)[1]
            ),
        )
        return calls

    @pytest.mark.parametrize(
        "outcome,expected",
        [
            (difftool.OUTCOME_COMPLETED, "完了しました"),
            (difftool.OUTCOME_ERROR, "エラーが発生したため処理を終了しました"),
            ("aborted", "処理が中断されました"),
        ],
    )
    def test_結果に応じたログが出る(self, monkeypatch, outcome, expected):
        self._silence(monkeypatch)
        app = make_app()
        app.state = RunState.RUNNING
        GitDiffApp._after_execution(app, outcome)
        assert expected in drain(app.log_queue)

    @pytest.mark.parametrize(
        "outcome", [difftool.OUTCOME_COMPLETED, difftool.OUTCOME_ERROR, "aborted"]
    )
    def test_どの結果でも待機状態に戻り一時停止も解除される(
        self, monkeypatch, outcome
    ):
        self._silence(monkeypatch)
        app = make_app()
        app.state = RunState.PAUSED
        app.paused.clear()
        GitDiffApp._after_execution(app, outcome)
        assert app.state is RunState.IDLE
        assert app.paused.is_set(), "一時停止の状態が残っている"

    def test_正常終了以外では完了ダイアログを出さない(self, monkeypatch):
        calls = self._silence(monkeypatch)
        app = make_app()
        app.state = RunState.RUNNING
        GitDiffApp._after_execution(app, difftool.OUTCOME_ERROR)
        assert calls == []

    def test_ダイアログが例外でも待機状態に戻っている(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("ダイアログ表示失敗")

        monkeypatch.setattr(
            difftool, "messagebox", types.SimpleNamespace(askyesno=boom)
        )
        app = make_app()
        app.state = RunState.RUNNING
        with pytest.raises(RuntimeError):
            GitDiffApp._after_execution(app, difftool.OUTCOME_COMPLETED)
        assert app.state is RunState.IDLE, "ダイアログの例外で画面が固着する"


class TestBuildJob:
    """
    T-UI-08: ジョブの組み立て

    除外パスと閾値はUIスレッドでDBから1回だけ読む。
    （0.4.0 まではコピー処理がファイル1件ごとにDBへ問い合わせていた）
    """

    def test_除外パスはDBの値と既定値を合わせたものになる(self, stub_db):
        created = stub_db(excluded=["node_modules", "dist"])
        app = make_app()
        app.repo_path = "repo"
        app.diff_dir = "out"
        app.ws_name = "ws"
        job = GitDiffApp._build_job(app, "out/diff.txt")

        assert "node_modules" in job.exclude_paths
        assert "dist" in job.exclude_paths
        for default in difftool.const.EXCEPT_PATH:
            assert default in job.exclude_paths
        assert created["excluded"].call_count == 1, "DBを複数回読んでいる"

    def test_DBの除外パスを壊さない(self, stub_db):
        """取得結果に既定値を追記してDB側のリストを汚さないこと"""
        created = stub_db(excluded=["keep"])
        app = make_app()
        app.repo_path, app.diff_dir, app.ws_name = "repo", "out", "ws"
        GitDiffApp._build_job(app, "out/diff.txt")
        assert created["excluded"].paths == ["keep"]

    def test_閾値はユーザー設定が優先される(self, stub_db):
        stub_db(settings={difftool.const.US_KEY_DIFF_FILE_NUM: "7"})
        app = make_app()
        app.repo_path, app.diff_dir, app.ws_name = "repo", "out", "ws"
        job = GitDiffApp._build_job(app, "out/diff.txt")
        assert job.confirm_limit == 7

    def test_ユーザー設定がなければ比較前アラートの既定値を使う(self, stub_db):
        stub_db()
        app = make_app()
        app.repo_path, app.diff_dir, app.ws_name = "repo", "out", "ws"
        job = GitDiffApp._build_job(app, "out/diff.txt")
        assert job.confirm_limit == int(difftool.const.DIFF_FILE_CONFIRM_LINES)

    def test_ジョブはUIのキューとイベントに繋がる(self, stub_db):
        stub_db()
        app = make_app()
        app.repo_path, app.diff_dir, app.ws_name = "repo", "out", "ws"
        job = GitDiffApp._build_job(app, "out/diff.txt")
        assert job.out_queue is app.ui_queue
        assert job.cancel_event is app.cancel_event
        assert job.pause_event is app.paused
        assert job.local_dir_name == difftool.const.LOCAL_CHANGE
