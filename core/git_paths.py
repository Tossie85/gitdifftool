# -*- coding: utf-8 -*-
"""
gitが出力するパス文字列を解釈する純粋関数モジュール。

tkinter / DB / ファイルシステムに一切依存しない（UI層から完全に独立）。

== なぜ -z 形式を使うのか ==

gitは既定（core.quotepath=true）で非ASCIIパスを8進エスケープして出力する。

    $ git diff --name-only HEAD~1 HEAD
    "\\346\\227\\245\\346\\234\\254\\350\\252\\236/\\343\\203\\206.txt"

さらに --porcelain 形式は core.quotepath とは無関係に、
空白を含むパスを「ASCIIであっても」クォートする。

    $ git -c core.quotepath=false status --porcelain
    ?? "untracked ascii.txt"

加えて --porcelain のリネーム行は `R  旧 -> 新` となり、
パス自体が " -> " を含む場合に解釈が一意に定まらない。

これらはすべて -z オプション（NUL区切り出力）で解消する。
-z ではクォートが一切行われず、リネームも独立したフィールドになるため、
パスは「NULで区切って切り出すだけ」で厳密に復元できる。

したがって本モジュールはアンクォート処理を持たない。
-z 出力に対してアンクォートを行うと、逆に `"foo"` という名前の
ファイルを `foo` に壊してしまうため、意図的に実装していない。
"""

# porcelain形式のステータス部の長さ（"XY" の2文字 + 区切りの半角空白1文字）
_PORCELAIN_STATUS_WIDTH = 3

# 追加のパスフィールド（リネーム元/コピー元）を伴うステータス文字
_PORCELAIN_WITH_ORIG = ("R", "C")


def split_nul(text):
    """
    git の -z オプション出力（NUL区切り）をパスのリストに分解する。

    末尾にもNULが付くため、分解後の末尾には空文字が現れる。
    空の要素は意味を持たないので除去する。

    Args:
        text (str): git の標準出力（UTF-8でデコード済みの文字列）

    Returns:
        list[str]: パス文字列のリスト
    """
    if not text:
        return []
    return [field for field in text.split("\0") if field]


def parse_porcelain_z(text):
    """
    `git status --porcelain -z` の出力から対象パスの一覧を取り出す。

    -z 形式の1レコードは `XY <path>` であり、クォートは行われない。
    リネーム(R)とコピー(C)の場合のみ、直後に「変更元パス」の
    フィールドが続く形式になっている。

        R  日本語フォルダ/名前 変更.txt \\0 日本語フォルダ/テスト.txt \\0
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^    ^^^^^^^^^^^^^^^^^^^^^^^^^
           新しいパス（コピー対象）        古いパス（読み飛ばす）

    -z では新しいパスが先に来る点に注意（`-z` なしの `旧 -> 新` とは逆順）。

    Args:
        text (str): `git status --porcelain -z` の標準出力

    Returns:
        list[str]: 変更後のパスのリスト（重複は除かず、出現順を保つ）
    """
    fields = split_nul(text)
    paths = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        # "XY " + パス の形になっていないレコードは無視する
        if len(record) <= _PORCELAIN_STATUS_WIDTH:
            continue
        status = record[:2]
        path = record[_PORCELAIN_STATUS_WIDTH:]
        # リネーム/コピーは次フィールドが変更元パスなので読み飛ばす
        if status[0] in _PORCELAIN_WITH_ORIG or status[1] in _PORCELAIN_WITH_ORIG:
            index += 1
        if path:
            paths.append(path)
    return paths
