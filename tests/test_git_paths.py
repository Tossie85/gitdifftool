# -*- coding: utf-8 -*-
"""core/git_paths.py の単体テスト（純粋関数・gitの実行なし）"""

import pytest

from core import git_paths


class TestSplitNul:
    """T-PATH: NUL区切り出力の分解"""

    def test_単一パス(self):
        assert git_paths.split_nul("plain.txt\0") == ["plain.txt"]

    def test_複数パス(self):
        assert git_paths.split_nul("a.txt\0b.txt\0") == ["a.txt", "b.txt"]

    def test_日本語パスがそのまま取れる(self):
        text = "日本語フォルダ/テスト.txt\0plain.txt\0"
        assert git_paths.split_nul(text) == ["日本語フォルダ/テスト.txt", "plain.txt"]

    def test_空白を含むパスを分割しない(self):
        assert git_paths.split_nul("ascii space.txt\0") == ["ascii space.txt"]

    def test_ダブルクォートを含むパスを壊さない(self):
        # -z 出力はクォートされないため、" で始まる名前はそのまま保持する
        assert git_paths.split_nul('"quoted".txt\0') == ['"quoted".txt']

    def test_サロゲートペアを含むパス(self):
        assert git_paths.split_nul("𠀋/𩸽.txt\0") == ["𠀋/𩸽.txt"]

    @pytest.mark.parametrize("text", ["", None, "\0", "\0\0"])
    def test_空入力は空リスト(self, text):
        assert git_paths.split_nul(text) == []

    def test_末尾NULがなくても取れる(self):
        assert git_paths.split_nul("a.txt") == ["a.txt"]


class TestParsePorcelainZ:
    """T-PATH: git status --porcelain -z のパース"""

    def test_変更ファイル(self):
        assert git_paths.parse_porcelain_z(" M plain.txt\0") == ["plain.txt"]

    def test_未追跡ファイル(self):
        assert git_paths.parse_porcelain_z("?? new.txt\0") == ["new.txt"]

    def test_ステージ済み追加(self):
        assert git_paths.parse_porcelain_z("A  added.txt\0") == ["added.txt"]

    def test_空白を含むパス(self):
        # -z ではクォートされないので、[3:] 以降をすべてパスとして扱う
        assert git_paths.parse_porcelain_z("?? ascii space.txt\0") == [
            "ascii space.txt"
        ]

    def test_日本語パス(self):
        text = "?? 日本語フォルダ/新規 ファイル.txt\0"
        assert git_paths.parse_porcelain_z(text) == ["日本語フォルダ/新規 ファイル.txt"]

    def test_リネームは新しいパスを返し変更元を読み飛ばす(self):
        # -z のリネームは `R  <新>\0<旧>\0` の順（-z なしの `旧 -> 新` とは逆）
        text = "R  日本語フォルダ/名前 変更.txt\0日本語フォルダ/テスト.txt\0"
        assert git_paths.parse_porcelain_z(text) == ["日本語フォルダ/名前 変更.txt"]

    def test_コピーも変更元を読み飛ばす(self):
        text = "C  new.txt\0old.txt\0"
        assert git_paths.parse_porcelain_z(text) == ["new.txt"]

    def test_リネームの後続レコードを取り違えない(self):
        text = (
            "R  renamed.txt\0original.txt\0"
            "?? untracked.txt\0"
            " M modified.txt\0"
        )
        assert git_paths.parse_porcelain_z(text) == [
            "renamed.txt",
            "untracked.txt",
            "modified.txt",
        ]

    def test_リネームが2件連続(self):
        text = "R  a2.txt\0a1.txt\0R  b2.txt\0b1.txt\0"
        assert git_paths.parse_porcelain_z(text) == ["a2.txt", "b2.txt"]

    def test_未マージ状態(self):
        assert git_paths.parse_porcelain_z("UU conflict.txt\0") == ["conflict.txt"]

    @pytest.mark.parametrize("text", ["", None, "\0", "?? \0", "??\0", "x\0"])
    def test_不正または空のレコードは無視する(self, text):
        assert git_paths.parse_porcelain_z(text) == []

    def test_出現順を保つ(self):
        text = " M b.txt\0?? a.txt\0A  c.txt\0"
        assert git_paths.parse_porcelain_z(text) == ["b.txt", "a.txt", "c.txt"]
