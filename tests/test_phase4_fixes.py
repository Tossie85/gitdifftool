# -*- coding: utf-8 -*-
"""
T-P4: Phase 4 の不具合修正

  - #19 リモートが複数ある場合にリモートブランチ比較が失敗する
  - #20 結果フォルダを開く処理の分岐が誤っている
  - #21 実行中にメニューからワークスペースを切り替えられる
"""

import os
import types

import pytest

import difftool
from conftest import drain, git, make_fake_app
from core.git_service import GitService
from core.run_state import Action, RunState
from difftool import GitDiffApp, MenuEntry


# ----------------------------------------------------------------------
# #19 複数リモート
# ----------------------------------------------------------------------


class FakeRemoteGit:
    def __init__(self, names=(), error=None):
        self.names = list(names)
        self.error = error

    def remote_names(self):
        if self.error:
            raise self.error
        return list(self.names)


@pytest.fixture
def stub_remote(monkeypatch):
    def install(names=(), error=None):
        monkeypatch.setattr(
            difftool, "GitService", lambda repo_path: FakeRemoteGit(names, error)
        )

    return install


class TestRemoteNamesFromGit:
    """GitService 側の取得（実リポジトリ）"""

    def test_リモートなしなら空(self, ascii_repo):
        assert GitService(str(ascii_repo)).remote_names() == []

    def test_リモートを列挙する(self, ascii_repo, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        git(ascii_repo, "remote", "add", "origin", str(other))
        git(ascii_repo, "remote", "add", "upstream", str(other))
        assert GitService(str(ascii_repo)).remote_names() == ["origin", "upstream"]


class TestGetRemoteRepositoryName:
    """
    #19: 0.4.1 までは `git remote` の出力を strip しただけだったため、
    リモートが複数あると改行入りの文字列を返していた。
    """

    def _app(self):
        app = make_fake_app(repo_path="repo")
        app._get_remote_repository_name = types.MethodType(
            GitDiffApp._get_remote_repository_name, app
        )
        return app

    def test_リモートが1つならそれを返す(self, stub_remote):
        stub_remote(names=["origin"])
        assert self._app()._get_remote_repository_name() == "origin"

    def test_リモートがなければ空を返す(self, stub_remote):
        stub_remote(names=[])
        assert self._app()._get_remote_repository_name() == ""

    def test_複数ならoriginを優先する(self, stub_remote):
        stub_remote(names=["upstream", "origin", "fork"])
        app = self._app()
        assert app._get_remote_repository_name() == "origin"

    def test_originがなければ先頭を使う(self, stub_remote):
        stub_remote(names=["upstream", "fork"])
        assert self._app()._get_remote_repository_name() == "upstream"

    def test_複数のときはどれを使ったかログに残る(self, stub_remote):
        stub_remote(names=["upstream", "origin"])
        app = self._app()
        app._get_remote_repository_name()
        logs = drain(app.log_queue)
        assert any("リモートが複数あります" in m for m in logs), logs
        assert any("origin を使用します" in m for m in logs), logs

    def test_改行を含む文字列を返さない(self, stub_remote):
        """これが #19 の原因だった"""
        stub_remote(names=["origin", "upstream"])
        name = self._app()._get_remote_repository_name()
        assert "\n" not in name
        assert name == "origin"

    def test_git失敗時は例外が呼び出し側に伝わる(self, stub_remote):
        """execute() の except でまとめて扱う（ダイアログの二重表示を避ける）"""
        stub_remote(error=RuntimeError("git失敗"))
        with pytest.raises(RuntimeError):
            self._app()._get_remote_repository_name()


# ----------------------------------------------------------------------
# #20 結果フォルダを開く
# ----------------------------------------------------------------------


class TestOpenResult:
    """
    #20: 0.4.1 までは条件の順序が誤っていて、
    パスが入っていれば存在確認をせずに os.startfile を呼んでいた。
    """

    def _app(self, diff_dir, monkeypatch):
        app = make_fake_app(diff_dir=diff_dir)
        app.open_result = types.MethodType(GitDiffApp.open_result, app)
        opened = []
        monkeypatch.setattr(os, "startfile", lambda p: opened.append(p), raising=False)
        return app, opened

    def test_存在するフォルダは開く(self, tmp_path, monkeypatch, stub_messagebox):
        app, opened = self._app(str(tmp_path), monkeypatch)
        app.open_result()
        assert opened == [str(tmp_path)]
        assert stub_messagebox == []

    def test_未比較ならまだ比較していないと伝える(
        self, monkeypatch, stub_messagebox
    ):
        app, opened = self._app("", monkeypatch)
        app.open_result()
        assert opened == [], "存在しないパスを開こうとしている"
        assert any("まだ比較をしていません" in str(c) for c in stub_messagebox)
        assert any("まだ比較をしていません" in m for m in drain(app.log_queue))

    def test_消えたフォルダでは存在しないと伝える(
        self, tmp_path, monkeypatch, stub_messagebox
    ):
        """0.4.1 では os.startfile が例外になっていた経路"""
        missing = tmp_path / "消えたフォルダ"
        app, opened = self._app(str(missing), monkeypatch)
        app.open_result()
        assert opened == [], "存在しないパスを開こうとしている"
        assert any("存在しません" in str(c) for c in stub_messagebox)

    def test_開く操作が失敗しても落ちない(
        self, tmp_path, monkeypatch, stub_messagebox
    ):
        app, _ = self._app(str(tmp_path), monkeypatch)

        def boom(path):
            raise OSError("関連付けなし")

        monkeypatch.setattr(os, "startfile", boom, raising=False)
        app.open_result()  # 例外が外に出ないこと
        assert any("開けませんでした" in m for m in drain(app.log_queue))


# ----------------------------------------------------------------------
# #21 実行中のメニュー操作
# ----------------------------------------------------------------------


class FakeMenu:
    """entryconfig だけを受け付ける擬似メニュー"""

    def __init__(self):
        self.states = {}

    def entryconfig(self, index, **kwargs):
        if "state" in kwargs:
            self.states[index] = kwargs["state"]


class TestMenuEntry:
    def test_configがentryconfigに橋渡しされる(self):
        menu = FakeMenu()
        entry = MenuEntry(menu, 2, "設定")
        entry.config(state="disabled")
        assert menu.states == {2: "disabled"}

    def test_state以外は無視される(self):
        menu = FakeMenu()
        MenuEntry(menu, 0).config(text="別の名前")
        assert menu.states == {}


class TestMenuDisabledWhileBusy:
    """メニュー項目が設定系と同じタイミングで切り替わること"""

    def _app(self):
        menu = FakeMenu()
        entries = (
            MenuEntry(menu, 0, "ワークスペース選択"),
            MenuEntry(menu, 1, "除外設定"),
            MenuEntry(menu, 2, "ユーザー設定"),
        )
        app = make_fake_app()
        app._menu_state_widgets = entries
        app._settings_widgets = app._settings_widgets + entries
        app.menu = menu
        return app

    @pytest.mark.parametrize(
        "action,expected",
        [
            (Action.EXECUTE, "disabled"),
            (Action.UPDATE, "disabled"),
        ],
    )
    def test_実行中と更新中はメニューが使えない(self, action, expected):
        app = self._app()
        app._transition(action)
        assert app.menu.states == {0: expected, 1: expected, 2: expected}

    def test_終了すると使えるようになる(self):
        app = self._app()
        app._transition(Action.EXECUTE)
        app._transition(Action.FINISH)
        assert app.menu.states == {0: "normal", 1: "normal", 2: "normal"}

    def test_中断受付中もメニューは使えない(self):
        app = self._app()
        app._transition(Action.EXECUTE)
        app._transition(Action.STOP)
        assert app.state is RunState.STOPPING
        assert set(app.menu.states.values()) == {"disabled"}


class TestRejectIfBusy:
    """メニューの非活性をすり抜けた場合の保険"""

    def _app(self, state):
        app = make_fake_app()
        app.state = state
        app._reject_if_busy = types.MethodType(GitDiffApp._reject_if_busy, app)
        return app

    def test_待機中は通す(self, stub_messagebox):
        assert self._app(RunState.IDLE)._reject_if_busy() is False
        assert stub_messagebox == []

    @pytest.mark.parametrize(
        "state",
        [RunState.RUNNING, RunState.PAUSED, RunState.STOPPING, RunState.UPDATING],
    )
    def test_処理中は拒否して知らせる(self, state, stub_messagebox):
        assert self._app(state)._reject_if_busy() is True
        assert any("showinfo" == c[0] for c in stub_messagebox)
