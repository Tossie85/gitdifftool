# -*- coding: utf-8 -*-
"""
T-UPD: ブランチ/コミット一覧の更新（#18）

0.4.0 までは UIスレッドで git を同期実行していたため、
大きなリポジトリでは更新中にウィンドウが固まっていた。
Phase 3 でワーカースレッドに移し、更新中は UPDATING 状態にする。

重点:
  - 成功・中断・エラーのどの経路でも必ず待機状態(IDLE)に戻る
  - コンボボックスの更新はUIスレッドに依頼される（ワーカーが直接触らない）
  - 更新中は実行や設定変更ができない
"""

import types

import pytest

import difftool
from conftest import drain, make_fake_app
from core.run_state import Action, RunState
from difftool import GitDiffApp


class FakeBranchDb:
    def __init__(self):
        self.saved = []

    def update_branches(self, ws_name, branches):
        self.saved.append((ws_name, list(branches)))


class FakeCommitDb:
    def __init__(self, stored=None):
        self.saved = []
        self.stored = stored if stored is not None else ["c1", "c2"]

    def update_commit_logs(self, ws_name, commits):
        self.saved.append((ws_name, [list(c) for c in commits]))

    def get_commits(self, ws_name):
        return list(self.stored)


@pytest.fixture
def stub_update(monkeypatch):
    """GitService とDBを差し替える"""

    def install(branches=None, log_lines=None, error=None, commit_stored=None):
        state = {
            "branch_db": FakeBranchDb(),
            "commit_db": FakeCommitDb(commit_stored),
        }

        class FakeGitService:
            def __init__(self, repo_path):
                state["repo_path"] = repo_path

            def list_branches(self):
                if error:
                    raise error
                return list(branches or [])

            def commit_log(self, options):
                state["options"] = list(options)
                if error:
                    raise error
                return list(log_lines or [])

        monkeypatch.setattr(difftool, "GitService", FakeGitService)
        monkeypatch.setattr(
            difftool,
            "dbbr",
            types.SimpleNamespace(DbBranch=lambda: state["branch_db"]),
        )
        monkeypatch.setattr(
            difftool,
            "dbco",
            types.SimpleNamespace(DbCommit=lambda: state["commit_db"]),
        )
        return state

    return install


def make_app(**attrs):
    attrs.setdefault("repo_path", "repo")
    attrs.setdefault("ws_name", "ws")
    return make_fake_app(**attrs)


def pump(app):
    """ui_queue に積まれた通知をUIスレッド役として処理する"""
    while not app.ui_queue.empty():
        app._handle_worker_event(app.ui_queue.get())


class TestBranchUpdate:
    def test_成功すると候補が入り待機状態に戻る(self, stub_update):
        state = stub_update(branches=["main", "feature/日本語"])
        app = make_app()
        app.state = RunState.UPDATING

        GitDiffApp._update_branches_worker(app, "repo", "ws")
        pump(app)

        assert app.branch1_combo["values"] == ["main", "feature/日本語"]
        assert app.branch2_combo["values"] == ["main", "feature/日本語"]
        assert state["branch_db"].saved == [("ws", ["main", "feature/日本語"])]
        assert app.state is RunState.IDLE
        assert any("ブランチ一覧を更新しました" in m for m in drain(app.log_queue))

    def test_エラーでも待機状態に戻る(self, stub_update, stub_messagebox):
        stub_update(error=RuntimeError("git失敗"))
        app = make_app()
        app.state = RunState.UPDATING

        GitDiffApp._update_branches_worker(app, "repo", "ws")
        pump(app)

        assert app.state is RunState.IDLE, "エラー後に画面が戻らない"
        assert any("ブランチ取得エラー" in m for m in drain(app.log_queue))
        assert any("showerror" == c[0] for c in stub_messagebox), (
            "エラーダイアログが出ていない"
        )

    def test_中断されたらDBに書かず待機状態に戻る(self, stub_update):
        state = stub_update(branches=["main"])
        app = make_app()
        app.state = RunState.UPDATING
        app.cancel_event.set()

        GitDiffApp._update_branches_worker(app, "repo", "ws")
        pump(app)

        assert state["branch_db"].saved == [], "中断後にDBへ書いている"
        assert app.state is RunState.IDLE
        assert any("中断しました" in m for m in drain(app.log_queue))

    def test_ワーカーはウィジェットに直接触らない(self, stub_update):
        """コンボボックスの更新はUIスレッドに依頼される"""
        stub_update(branches=["main"])
        app = make_app()
        app.state = RunState.UPDATING

        GitDiffApp._update_branches_worker(app, "repo", "ws")
        # ポンプを回す前は候補が入っていない
        assert app.branch1_combo.options == {}
        pump(app)
        assert app.branch1_combo["values"] == ["main"]


class TestCommitUpdate:
    def test_成功すると候補が入り待機状態に戻る(self, stub_update):
        state = stub_update(
            log_lines=["abc1234|||2026-12-10 10:00:00|||一件目|||作者"],
            commit_stored=["abc1234 一件目"],
        )
        app = make_app()
        app.state = RunState.UPDATING

        GitDiffApp._update_commits_worker(app, "repo", "ws", ["--all"])
        pump(app)

        assert state["commit_db"].saved == [
            ("ws", [["abc1234", "2026-12-10 10:00:00", "一件目", "作者"]])
        ]
        assert app.commit1_combo["values"] == ["abc1234 一件目"]
        assert app.state is RunState.IDLE

    def test_該当コミットなしでも待機状態に戻る(self, stub_update):
        state = stub_update(log_lines=[])
        app = make_app()
        app.state = RunState.UPDATING

        GitDiffApp._update_commits_worker(app, "repo", "ws", ["--all"])
        pump(app)

        assert state["commit_db"].saved == []
        assert app.state is RunState.IDLE
        assert any("条件に合うコミット" in m for m in drain(app.log_queue))

    def test_エラーでも待機状態に戻る(self, stub_update, stub_messagebox):
        stub_update(error=RuntimeError("git失敗"))
        app = make_app()
        app.state = RunState.UPDATING

        GitDiffApp._update_commits_worker(app, "repo", "ws", ["--all"])
        pump(app)

        assert app.state is RunState.IDLE
        assert any("コミットログ取得エラー" in m for m in drain(app.log_queue))

    def test_中断されたらDBに書かず待機状態に戻る(self, stub_update):
        state = stub_update(log_lines=["abc|||d|||s|||a"])
        app = make_app()
        app.state = RunState.UPDATING
        app.cancel_event.set()

        GitDiffApp._update_commits_worker(app, "repo", "ws", ["--all"])
        pump(app)

        assert state["commit_db"].saved == []
        assert app.state is RunState.IDLE


class TestUpdatingState:
    """更新中の画面の状態"""

    def test_更新中は設定変更と実行ができない(self):
        app = make_fake_app()
        app._transition(Action.UPDATE)
        assert app.state is RunState.UPDATING
        for widget in app._settings_widgets:
            assert widget.state == "disabled"
        assert app._execute_widgets[0].state == "disabled"

    def test_更新中は一時停止できず中断はできる(self):
        app = make_fake_app()
        app._transition(Action.UPDATE)
        assert app._pause_widgets[0].state == "disabled"
        assert app._stop_widgets[0].state == "normal"

    def test_更新終了で操作可能に戻る(self):
        app = make_fake_app()
        app._transition(Action.UPDATE)
        app._finish_update()
        assert app.state is RunState.IDLE
        for widget in app._settings_widgets:
            assert widget.state == "normal"
        assert app._execute_widgets[0].state == "normal"
        assert app.paused.is_set()


class TestCommitLogOptions:
    """git log のオプション組み立て（UIスレッドでユーザー設定を読む）"""

    def _app(self):
        app = make_fake_app()
        app._build_commit_log_options = types.MethodType(
            GitDiffApp._build_commit_log_options, app
        )
        return app

    def test_既定ではマージ指定が付かない(self, stub_db):
        stub_db()
        options = self._app()._build_commit_log_options()
        assert "--no-merges" not in options
        assert "--merges" not in options
        assert "--all" in options

    def test_マージ除外設定が反映される(self, stub_db):
        stub_db(
            settings={
                difftool.const.US_KEY_MERGE_OPTION: str(
                    difftool.const.WITHOUT_MERGE_COMMITS
                )
            }
        )
        assert "--no-merges" in self._app()._build_commit_log_options()

    def test_マージのみ設定が反映される(self, stub_db):
        stub_db(
            settings={
                difftool.const.US_KEY_MERGE_OPTION: str(
                    difftool.const.ONLY_MERGE_COMMITS
                )
            }
        )
        assert "--merges" in self._app()._build_commit_log_options()

    def test_取得件数はユーザー設定が優先される(self, stub_db):
        stub_db(settings={difftool.const.US_KEY_COMMIT_NUM: "5"})
        assert "-n 5" in self._app()._build_commit_log_options()

    def test_取得件数の既定値が使われる(self, stub_db):
        stub_db()
        options = self._app()._build_commit_log_options()
        assert f"-n {difftool.const.DIFF_FILE_NUM_LIMIT}" in options

    def test_書式オプションが含まれる(self, stub_db):
        stub_db()
        options = self._app()._build_commit_log_options()
        assert "--pretty=format:%h|||%cd|||%s|||%an" in options
        assert "--date=format:%Y-%m-%d %H:%M:%S" in options
