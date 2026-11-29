# -*- coding: utf-8 -*-
"""
core/git_service.py の結合テスト。

実際のgitコマンドを実行して、日本語パスが正しく扱えることを検証する。
"""

import os
import subprocess

import pytest

from conftest import BINARY_CONTENT, git
from core import git_service
from core.git_service import GitCommandError, GitService


class TestBuildCommand:
    """T-GIT-04 / T-GIT-05: git呼び出しの共通オプション"""

    def test_共通オプションが必ず付与される(self):
        command = GitService("/dummy").build_command(["status"])
        assert command[0] == "git"
        assert "--literal-pathspecs" in command
        assert "core.quotepath=false" in command
        assert command[-1] == "status"

    def test_呼び出し時にencodingがutf8で指定される(self, ascii_repo, monkeypatch):
        captured = {}
        real_run = subprocess.run

        def spy(args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return real_run(args, **kwargs)

        monkeypatch.setattr(git_service.subprocess, "run", spy)
        GitService(str(ascii_repo)).run_text(["status", "--porcelain", "-z"])

        assert captured["kwargs"]["encoding"] == "utf-8"
        assert captured["kwargs"]["text"] is True
        assert "--literal-pathspecs" in captured["args"]

    def test_異常終了時はGitCommandErrorになる(self, ascii_repo):
        with pytest.raises(GitCommandError) as excinfo:
            GitService(str(ascii_repo)).diff_name_only("no-such-rev-a", "no-such-rev-b")
        assert excinfo.value.returncode != 0


class TestDiffNameOnly:
    """T-GIT-01: 差分一覧の取得"""

    def test_ascii(self, ascii_repo):
        paths = GitService(str(ascii_repo)).diff_name_only("HEAD~1", "HEAD")
        assert sorted(paths) == ["added.txt", "dir/nested.txt", "plain.txt"]

    def test_日本語パスがエスケープされない(self, tricky_repo):
        paths = GitService(str(tricky_repo)).diff_name_only("HEAD~1", "HEAD")
        assert "日本語フォルダ/テスト.txt" in paths
        assert "日本語フォルダ/画像.png" in paths
        # 8進エスケープやクォートが残っていないこと
        assert not any("\\3" in p for p in paths)
        assert not any(p.startswith('"') for p in paths)

    def test_空白を含むパスが分割されない(self, tricky_repo):
        paths = GitService(str(tricky_repo)).diff_name_only("HEAD~1", "HEAD")
        assert "ascii space.txt" in paths

    def test_差分なしなら空リスト(self, ascii_repo):
        assert GitService(str(ascii_repo)).diff_name_only("HEAD", "HEAD") == []


class TestStatusPaths:
    """T-GIT-03: 未コミット変更の取得"""

    def test_未追跡と変更を取得する(self, tricky_repo):
        (tricky_repo / "plain.txt").write_text("dirty\n", encoding="utf-8")
        (tricky_repo / "新規 ファイル.txt").write_text("new\n", encoding="utf-8")
        (tricky_repo / "untracked ascii.txt").write_text("new\n", encoding="utf-8")

        paths = GitService(str(tricky_repo)).status_paths()

        assert "plain.txt" in paths
        assert "新規 ファイル.txt" in paths
        assert "untracked ascii.txt" in paths
        # クォートが残っていないこと（0.3.2 では "..." 付きで返っていた）
        assert not any(p.startswith('"') for p in paths)

    def test_リネームは新しいパスを返す(self, tricky_repo):
        git(tricky_repo, "mv", "日本語フォルダ/テスト.txt", "日本語フォルダ/名前 変更.txt")

        paths = GitService(str(tricky_repo)).status_paths()

        assert "日本語フォルダ/名前 変更.txt" in paths
        # `旧 -> 新` という不正なパスが混ざらないこと
        assert not any("->" in p for p in paths)

    def test_変更なしなら空リスト(self, ascii_repo):
        assert GitService(str(ascii_repo)).status_paths() == []


class TestPathExistsIn:
    """T-GIT-02: ツリー上の存在判定（0.3.2 最大の実害の回帰防止）"""

    def test_ascii(self, ascii_repo):
        service = GitService(str(ascii_repo))
        assert service.path_exists_in("HEAD", "plain.txt") is True
        assert service.path_exists_in("HEAD", "dir/nested.txt") is True

    def test_日本語パスが存在すると判定される(self, tricky_repo):
        # 0.3.2 では ls-tree の出力が8進エスケープされるため
        # 必ず False になり、日本語ファイルが無言でスキップされていた
        service = GitService(str(tricky_repo))
        assert service.path_exists_in("HEAD", "日本語フォルダ/テスト.txt") is True
        assert service.path_exists_in("HEAD", "日本語フォルダ/画像.png") is True

    def test_空白を含むパスが存在すると判定される(self, tricky_repo):
        assert GitService(str(tricky_repo)).path_exists_in("HEAD", "ascii space.txt")

    def test_存在しないパス(self, tricky_repo):
        service = GitService(str(tricky_repo))
        assert service.path_exists_in("HEAD", "日本語フォルダ/無い.txt") is False
        assert service.path_exists_in("HEAD", "nope.txt") is False

    def test_前方一致で誤判定しない(self, tricky_repo):
        # ls-tree は指定パスのみを返すが、部分一致で誤検出しないことを確認
        assert GitService(str(tricky_repo)).path_exists_in("HEAD", "plain") is False

    def test_以前のコミットに存在しないファイル(self, ascii_repo):
        service = GitService(str(ascii_repo))
        assert service.path_exists_in("HEAD", "added.txt") is True
        assert service.path_exists_in("HEAD~1", "added.txt") is False


class TestShowToFile:
    """T-JOB-04: ファイル内容の取り出し"""

    def test_テキストファイル(self, ascii_repo, tmp_path):
        dest = tmp_path / "out.txt"
        GitService(str(ascii_repo)).show_to_file("HEAD", "plain.txt", str(dest))
        assert dest.read_bytes() == b"base\nmodified\n"

    def test_日本語パスのファイル(self, tricky_repo, tmp_path):
        dest = tmp_path / "out.txt"
        GitService(str(tricky_repo)).show_to_file(
            "HEAD", "日本語フォルダ/テスト.txt", str(dest)
        )
        assert dest.read_bytes() == b"base\nmodified\n"

    def test_バイナリが破損しない(self, tricky_repo, tmp_path):
        # テキストモードで書くと LF が CRLF に変換され破損する
        dest = tmp_path / "out.png"
        GitService(str(tricky_repo)).show_to_file(
            "HEAD", "日本語フォルダ/画像.png", str(dest)
        )
        assert dest.read_bytes() == BINARY_CONTENT + b"\r\nmore\x00"

    def test_出力先が日本語パスでも書ける(self, tricky_repo, tmp_path):
        dest = tmp_path / "出力 先" / "テスト.txt"
        dest.parent.mkdir(parents=True)
        GitService(str(tricky_repo)).show_to_file(
            "HEAD", "日本語フォルダ/テスト.txt", str(dest)
        )
        assert dest.read_bytes() == b"base\nmodified\n"

    def test_存在しないパスはGitCommandError(self, ascii_repo, tmp_path):
        dest = tmp_path / "out.txt"
        with pytest.raises(GitCommandError):
            GitService(str(ascii_repo)).show_to_file("HEAD", "nope.txt", str(dest))

    def test_ファイルハンドルがリークしない(self, ascii_repo, tmp_path):
        # 0.3.2 は stdout=open(dest,"w") でクローズしていなかった。
        # クローズされていれば同じパスを上書き削除できる。
        dest = tmp_path / "out.txt"
        service = GitService(str(ascii_repo))
        for _ in range(3):
            service.show_to_file("HEAD", "plain.txt", str(dest))
            os.remove(str(dest))
        assert not dest.exists()
