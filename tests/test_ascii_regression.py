# -*- coding: utf-8 -*-
"""
デグレ検出用のゴールデンテスト。

0.3.2 の git 呼び出し方法をそのまま再現し、
新しい GitService が「ASCIIのみ・空白なし」のケースで
完全に同じ結果を返すことを検証する。

0.3.2 が正常に動作していた範囲を不変条件として固定するのが目的。
日本語・空白のケースは 0.3.2 が壊れているため、ここでは比較せず
「0.3.2 では壊れていたことの証拠」として別途記録する。
"""

import subprocess

from core.git_service import GitService

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ----------------------------------------------------------------------
# 0.3.2 の実装の再現
# ----------------------------------------------------------------------


def legacy_diff_name_only(repo, rev1, rev2):
    """0.3.2 difftool.py:726 相当（stdout をファイルへリダイレクトしていた）"""
    raw = subprocess.run(
        ["git", "diff", "--name-only", rev1, rev2],
        cwd=str(repo),
        capture_output=True,
        creationflags=_NO_WINDOW,
    ).stdout
    text = raw.decode("utf-8", errors="replace")
    return [line.strip() for line in text.splitlines() if line.strip()]


def legacy_status_paths(repo):
    """0.3.2 difftool.py:760-767 相当（line[3:] で切り出していた）"""
    result = subprocess.run(
        ["git", "status", "--untracked-files=all", "--porcelain"],
        cwd=str(repo),
        text=True,
        capture_output=True,
        creationflags=_NO_WINDOW,
    ).stdout
    return [line[3:] for line in result.splitlines()]


def legacy_path_exists_in(repo, commit, rel_path):
    """0.3.2 difftool.py:859-872 相当（ls-tree の出力と文字列比較していた）"""
    ret = (
        subprocess.run(
            ["git", "ls-tree", "--name-only", commit, "--", rel_path],
            cwd=str(repo),
            capture_output=True,
            text=True,
            creationflags=_NO_WINDOW,
        ).stdout
        or ""
    ).strip()
    return ret == rel_path


# ----------------------------------------------------------------------
# ASCII ケースは 0.3.2 と完全一致すること
# ----------------------------------------------------------------------


class TestAsciiGolden:
    def test_差分一覧が0_3_2と一致する(self, ascii_repo):
        expected = legacy_diff_name_only(ascii_repo, "HEAD~1", "HEAD")
        actual = GitService(str(ascii_repo)).diff_name_only("HEAD~1", "HEAD")
        assert actual == expected
        assert actual, "テスト前提として差分が存在すること"

    def test_未コミット一覧が0_3_2と一致する(self, ascii_repo):
        (ascii_repo / "plain.txt").write_text("dirty\n", encoding="utf-8")
        (ascii_repo / "untracked.txt").write_text("new\n", encoding="utf-8")

        expected = legacy_status_paths(ascii_repo)
        actual = GitService(str(ascii_repo)).status_paths()
        assert actual == expected
        assert actual, "テスト前提として未コミット変更が存在すること"

    def test_存在判定が0_3_2と一致する(self, ascii_repo):
        service = GitService(str(ascii_repo))
        for rel_path in ["plain.txt", "dir/nested.txt", "added.txt", "nope.txt"]:
            for commit in ["HEAD", "HEAD~1"]:
                assert service.path_exists_in(commit, rel_path) == (
                    legacy_path_exists_in(ascii_repo, commit, rel_path)
                ), f"{commit}:{rel_path} の判定が 0.3.2 と異なる"

    def test_ファイル内容が0_3_2と一致する(self, ascii_repo, tmp_path):
        # 0.3.2 は stdout=open(dest,"w") で生バイトを書いていたため、
        # 比較対象は git show の生出力そのもの
        expected = subprocess.run(
            ["git", "show", "HEAD:plain.txt"],
            cwd=str(ascii_repo),
            capture_output=True,
            creationflags=_NO_WINDOW,
        ).stdout
        dest = tmp_path / "out.txt"
        GitService(str(ascii_repo)).show_to_file("HEAD", "plain.txt", str(dest))
        assert dest.read_bytes() == expected


# ----------------------------------------------------------------------
# 日本語・空白ケースは 0.3.2 が壊れていたことの記録
# ----------------------------------------------------------------------


class TestLegacyWasBroken:
    """
    0.3.2 の実装が実際に壊れていたことを固定する。

    これらが失敗し始めたら、修正が不要になった（gitの挙動が変わった）か、
    legacy の再現が誤っていることを意味するため、調査が必要。
    """

    def test_0_3_2は日本語パスを8進エスケープしていた(self, tricky_repo):
        legacy = legacy_diff_name_only(tricky_repo, "HEAD~1", "HEAD")
        assert any(path.startswith('"\\3') for path in legacy)

    def test_0_3_2は日本語パスを存在しないと誤判定していた(self, tricky_repo):
        assert (
            legacy_path_exists_in(tricky_repo, "HEAD", "日本語フォルダ/テスト.txt")
            is False
        )
        # 新実装では正しく存在すると判定される
        assert GitService(str(tricky_repo)).path_exists_in(
            "HEAD", "日本語フォルダ/テスト.txt"
        )

    def test_0_3_2はASCIIの空白パスもクォートしていた(self, tricky_repo):
        (tricky_repo / "untracked ascii.txt").write_text("new\n", encoding="utf-8")
        legacy = legacy_status_paths(tricky_repo)
        assert '"untracked ascii.txt"' in legacy
        # 新実装ではクォートなし
        assert "untracked ascii.txt" in GitService(str(tricky_repo)).status_paths()

    def test_0_3_2はリネームを不正なパスにしていた(self, tricky_repo):
        git_mv = subprocess.run(
            ["git", "mv", "ascii space.txt", "renamed.txt"],
            cwd=str(tricky_repo),
            capture_output=True,
            text=True,
        )
        assert git_mv.returncode == 0
        legacy = legacy_status_paths(tricky_repo)
        assert any("->" in path for path in legacy)
        # 新実装では新しいパスのみ
        actual = GitService(str(tricky_repo)).status_paths()
        assert "renamed.txt" in actual
        assert not any("->" in path for path in actual)
