# -*- coding: utf-8 -*-
"""
UI側の実行ライフサイクルを画面なしで駆動するテスト。

本物のgitリポジトリに対して DiffCopyJob をワーカースレッドで走らせ、
UIポンプ（update_log 相当）を回して、
「正常終了・中断・エラー・確認でいいえ」のすべての経路で
画面が必ず待機状態(IDLE)に戻ることを検証する。

0.3.2 ではこのうち「確認ダイアログ」の経路でワーカーが固着し、
全ボタンが非活性のまま操作不能になっていた。

Phase 3 以降、コピー処理そのものの検証は test_job.py が受け持つ。
ここで見るのは「ジョブの通知を受けてUIが待機状態に戻るか」だけ。
"""

import threading
import time

import pytest

import difftool
from conftest import drain, make_fake_app
from core.confirm import ConfirmRequest
from core.job import DiffCopyJob
from core.run_state import RunState

#: UIポンプの待ち上限（秒）。固着したらここで必ずテストが落ちる。
PUMP_TIMEOUT = 20


def pump_until_idle(app, timeout=PUMP_TIMEOUT, on_confirm=None):
    """
    update_log 相当のUIポンプを回し、待機状態に戻るまで待つ。

    通知の振り分けは実物の _handle_worker_event に任せる。

    Args:
        app: 擬似アプリ
        timeout (float): 上限秒数
        on_confirm (callable | None): ConfirmRequest を受けたときの応答関数。
            None なら応答しない（固着しないことの確認に使う）。

    Returns:
        bool: 待機状態に戻ったか
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while not app.ui_queue.empty():
            item = app.ui_queue.get()
            if isinstance(item, ConfirmRequest) and on_confirm is not None:
                item.answer(on_confirm(item))
            else:
                app._handle_worker_event(item)
        app._watch_worker()
        if app.state is RunState.IDLE:
            return True
        time.sleep(0.02)
    return False


def make_job_for(app, diff_file, **kwargs):
    """擬似アプリのキューとイベントに繋いだジョブを作る"""
    params = dict(
        repo_path=app.repo_path,
        diff_dir=app.diff_dir,
        diff_file=diff_file,
        out_queue=app.ui_queue,
        cancel_event=app.cancel_event,
        pause_event=app.paused,
        exclude_paths=[],
        confirm_limit=None,
        local_dir_name=difftool.const.LOCAL_CHANGE,
    )
    params.update(kwargs)
    return DiffCopyJob(**params)


def _start(app, target, *args):
    """execute() と同じ流れでワーカーを開始する"""
    thread = threading.Thread(target=target, args=args, daemon=True)
    app.worker_thread = thread
    app.state = RunState.RUNNING
    app._apply_state(RunState.RUNNING)
    thread.start()
    return thread


def start_revisions(app, diff_file, rev1="HEAD~1", rev2="HEAD", **kwargs):
    job = make_job_for(app, diff_file, **kwargs)
    return _start(app, job.run_revisions, rev1, rev2)


def start_local(app, diff_file, **kwargs):
    job = make_job_for(app, diff_file, **kwargs)
    return _start(app, job.run_local)


def make_app_for(repo, out_dir, **attrs):
    return make_fake_app(repo_path=str(repo), diff_dir=str(out_dir), **attrs)


def assert_idle_and_operable(app):
    """待機状態に戻り、すべての操作系ウィジェットが有効であること"""
    assert app.state is RunState.IDLE, "待機状態に戻っていない"
    for widget in app._settings_widgets:
        assert widget.state == "normal", f"{widget.name} が操作できない"
    assert app._execute_widgets[0].state == "normal", "実行ボタンが操作できない"
    for widget in app._log_tool_widgets:
        assert widget.state == "normal", f"{widget.name} が操作できない"
    assert app._pause_widgets[0].state == "disabled"
    assert app._stop_widgets[0].state == "disabled"
    assert app.pause_button.text == difftool.const.BUTTON_PAUSE
    assert app.paused.is_set(), "一時停止の状態が残っている"


@pytest.fixture
def out_dir(tmp_path):
    path = tmp_path / "out 日本語"
    path.mkdir()
    return path


class TestNormalCompletion:
    def test_ブランチコミット間比較が正常終了して待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"))
        assert pump_until_idle(app), "待機状態に戻らなかった（固着）"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        logs = drain(app.log_queue)
        assert any("完了しました" in m for m in logs), logs
        assert not any("エラーが発生した" in m for m in logs), logs
        # 日本語ファイルが実際にコピーされている
        assert (out_dir / "HEAD" / "日本語フォルダ" / "テスト.txt").exists()

    def test_未コミット比較が正常終了して待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        (tricky_repo / "日本語フォルダ" / "テスト.txt").write_text(
            "local\n", encoding="utf-8", newline="\n"
        )
        (tricky_repo / "未追跡 ファイル.txt").write_text(
            "new\n", encoding="utf-8", newline="\n"
        )
        app = make_app_for(tricky_repo, out_dir)
        thread = start_local(app, str(out_dir / "diff_local.txt"))
        assert pump_until_idle(app), "待機状態に戻らなかった（固着）"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        assert any("完了しました" in m for m in drain(app.log_queue))
        assert (out_dir / "local_change" / "未追跡 ファイル.txt").exists()

    def test_完了ダイアログが表示される(
        self, ascii_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(ascii_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"))
        assert pump_until_idle(app)
        thread.join(timeout=5)
        assert any(
            "作業フォルダを開きますか" in message for _, message in stub_messagebox
        )

    def test_ログは通知経由でUIスレッドに届く(
        self, ascii_repo, out_dir, stub_messagebox
    ):
        """ジョブはログを直接書かず、LogEvent として積むだけ"""
        app = make_app_for(ascii_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"))
        assert pump_until_idle(app)
        thread.join(timeout=5)
        logs = drain(app.log_queue)
        assert any("差分ファイル出力" in m for m in logs), logs


class TestAbort:
    def test_中断すると待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        # 実行前から中断要求を立てておく（コピー開始前に中断される）
        app.cancel_event.set()
        thread = start_revisions(app, str(out_dir / "diff.txt"))
        assert pump_until_idle(app), "待機状態に戻らなかった（固着）"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        logs = drain(app.log_queue)
        assert any("中断されました" in m for m in logs), logs
        assert not any("完了しました" in m for m in logs), logs

    def test_中断時は完了ダイアログを出さない(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        app.cancel_event.set()
        thread = start_revisions(app, str(out_dir / "diff.txt"))
        assert pump_until_idle(app)
        thread.join(timeout=5)
        assert not any("作業フォルダ" in str(m) for m in stub_messagebox)

    def test_一時停止中の中断で解放されて待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        # 一時停止状態で開始する（ワーカーは最初の中断確認で待機する）
        app.paused.clear()
        thread = start_revisions(app, str(out_dir / "diff.txt"))
        time.sleep(0.3)
        assert thread.is_alive(), "一時停止中に待機していない"
        assert app.state is RunState.RUNNING

        # stop() と同じ順序で中断する
        app.cancel_event.set()
        app.paused.set()

        assert pump_until_idle(app), "一時停止からの中断で固着した"
        thread.join(timeout=5)
        assert_idle_and_operable(app)


class TestError:
    def test_gitが失敗しても待機状態に戻る(
        self, ascii_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(ascii_repo, out_dir)
        thread = start_revisions(
            app, str(out_dir / "diff.txt"), "no-such-rev-a", "no-such-rev-b"
        )
        assert pump_until_idle(app), "エラー後に待機状態に戻らなかった（固着）"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        logs = drain(app.log_queue)
        assert any("実行エラー" in m for m in logs), logs
        assert any("エラーが発生したため" in m for m in logs), logs
        assert not any("完了しました" in m for m in logs), logs

    def test_出力先が書けなくても待機状態に戻る(
        self, ascii_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(ascii_repo, out_dir)
        # ディレクトリをパスに指定して open を失敗させる
        thread = start_revisions(app, str(out_dir))
        assert pump_until_idle(app), "エラー後に待機状態に戻らなかった（固着）"
        thread.join(timeout=5)
        assert_idle_and_operable(app)
        assert any("実行エラー" in m for m in drain(app.log_queue))

    def test_エラー時は完了ダイアログを出さない(
        self, ascii_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(ascii_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"), "bad-a", "bad-b")
        assert pump_until_idle(app)
        thread.join(timeout=5)
        assert not any("作業フォルダ" in str(m) for m in stub_messagebox)


class TestConfirmDialog:
    """
    0.3.2 の固着バグの経路。
    閾値を1件にして必ず確認ダイアログを通す。
    """

    def test_はいを選ぶと続行して正常終了する(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"), confirm_limit=1)
        assert pump_until_idle(app, on_confirm=lambda req: True), "固着した"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        logs = drain(app.log_queue)
        assert any("完了しました" in m for m in logs), logs
        assert (out_dir / "HEAD" / "日本語フォルダ" / "テスト.txt").exists()

    def test_いいえを選ぶと中断して待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"), confirm_limit=1)
        assert pump_until_idle(app, on_confirm=lambda req: False), "固着した"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        logs = drain(app.log_queue)
        assert any("中断されました" in m for m in logs), logs
        # コピーは行われない
        assert not (out_dir / "HEAD").exists()

    def test_応答せず中断しても固着しない(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        """
        0.3.2 でアプリが操作不能になっていた経路そのもの。
        ダイアログに応答しないまま中断しても待機状態に戻ること。
        """
        app = make_app_for(tricky_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"), confirm_limit=1)

        # 確認要求が出るまで待ち、応答しない
        deadline = time.monotonic() + 10
        request = None
        while request is None and time.monotonic() < deadline:
            if not app.ui_queue.empty():
                item = app.ui_queue.get()
                if isinstance(item, ConfirmRequest):
                    request = item
                else:
                    app._handle_worker_event(item)
            else:
                time.sleep(0.02)
        assert request is not None, "確認要求が出なかった"
        assert thread.is_alive(), "応答待ちになっていない"

        # 応答せずに中断する
        app.cancel_event.set()
        app.paused.set()

        assert pump_until_idle(app), "応答せず中断したら固着した"
        thread.join(timeout=5)
        assert_idle_and_operable(app)

    def test_確認ダイアログの表示が例外でも待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        app = make_app_for(tricky_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"), confirm_limit=1)

        def on_confirm(request):
            # _handle_confirm_request と同じく finally で必ず応答する
            try:
                raise RuntimeError("ダイアログ表示失敗")
            except RuntimeError:
                pass
            finally:
                request.answer(request.default)
            return request.default

        assert pump_until_idle(app, on_confirm=on_confirm), "固着した"
        thread.join(timeout=5)
        assert_idle_and_operable(app)

    def test_表示を実物のハンドラに任せても待機状態に戻る(
        self, tricky_repo, out_dir, stub_messagebox
    ):
        """_handle_confirm_request 経由（スタブの askyesno は False を返す）"""
        app = make_app_for(tricky_repo, out_dir)
        thread = start_revisions(app, str(out_dir / "diff.txt"), confirm_limit=1)
        assert pump_until_idle(app), "固着した"
        thread.join(timeout=5)
        assert_idle_and_operable(app)
        assert any("中断されました" in m for m in drain(app.log_queue))


class TestRepeatedRuns:
    def test_中断後に再実行できる(self, tricky_repo, out_dir, stub_messagebox):
        # 1回目: 中断
        app = make_app_for(tricky_repo, out_dir)
        app.cancel_event.set()
        thread = start_revisions(app, str(out_dir / "diff1.txt"))
        assert pump_until_idle(app)
        thread.join(timeout=5)
        assert_idle_and_operable(app)

        # 2回目: execute() と同様に状態をリセットして正常実行
        app.cancel_event.clear()
        app.paused.set()
        thread = start_revisions(app, str(out_dir / "diff2.txt"))
        assert pump_until_idle(app), "2回目の実行で固着した"
        thread.join(timeout=5)

        assert_idle_and_operable(app)
        assert any("完了しました" in m for m in drain(app.log_queue))
