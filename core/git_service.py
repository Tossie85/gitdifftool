# -*- coding: utf-8 -*-
"""
gitコマンド実行を集約する薄いサービス層。

tkinter に依存しない（UIスレッドからもサービススレッドからも呼べる）。

このモジュールを通さずに subprocess で git を直接呼ぶと、
以下の不具合が再発するため、git呼び出しは必ずここに集約する。

1. 非ASCIIパスの8進エスケープ（core.quotepath / -z 未指定）
2. UTF-8出力をlocale(cp932)で解釈することによる文字化け（encoding未指定）
3. windowed exe でのコンソールウィンドウのちらつき（creationflags未指定）
"""

import subprocess

from core import git_paths

# Windows以外（テスト環境など）では定義されないため getattr で退避する
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# すべてのgit呼び出しに付与する共通オプション
#   --literal-pathspecs : パス内の [ ] * などをグロブとして解釈させない
#                         （gitから受け取ったパスは常にリテラルとして扱う）
#   -c core.quotepath=false : 人間向け出力（エラーメッセージ等）の非ASCIIを素のまま出す
_COMMON_OPTIONS = ["--literal-pathspecs", "-c", "core.quotepath=false"]


class GitCommandError(Exception):
    """gitコマンドが異常終了したことを表す例外"""

    def __init__(self, args, returncode, stderr):
        self.args_list = args
        self.returncode = returncode
        self.stderr = (stderr or "").strip()
        message = f"git {' '.join(args)} が失敗しました (exit {returncode})"
        if self.stderr:
            message += f": {self.stderr}"
        super().__init__(message)


class GitService:
    """
    特定のリポジトリに対するgit操作を提供する。

    Args:
        repo_path (str): gitリポジトリのワーキングツリーのパス
    """

    def __init__(self, repo_path):
        self.repo_path = repo_path

    # ------------------------------------------------------------------
    # 低レベル実行
    # ------------------------------------------------------------------

    def build_command(self, args):
        """
        共通オプションを付与した実行コマンド列を組み立てる。

        テストから「必ず共通オプションが付いているか」を検証するために公開している。
        """
        return ["git"] + _COMMON_OPTIONS + list(args)

    def run_text(self, args, check=True):
        """
        gitコマンドを実行し標準出力を文字列で返す。

        gitはパスを常にUTF-8で出力するため、encodingを明示する。
        locale依存（cp932）のデコードを行うと日本語パスが文字化けする。

        Args:
            args (list[str]): gitのサブコマンド以降の引数
            check (bool): Trueなら異常終了時に GitCommandError を送出する

        Returns:
            str: 標準出力
        """
        proc = subprocess.run(
            self.build_command(args),
            cwd=self.repo_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
        if check and proc.returncode != 0:
            raise GitCommandError(list(args), proc.returncode, proc.stderr)
        return proc.stdout or ""

    # ------------------------------------------------------------------
    # 差分一覧の取得
    # ------------------------------------------------------------------

    def diff_name_only(self, rev1, rev2):
        """
        2つのリビジョン間で変更されたファイルのパス一覧を取得する。

        `-z` を付けることで、非ASCIIパスのエスケープとクォートを回避する。

        Args:
            rev1 (str): 比較元（ブランチ名 or コミットハッシュ）
            rev2 (str): 比較先

        Returns:
            list[str]: リポジトリルートからの相対パスのリスト
        """
        stdout = self.run_text(["diff", "--name-only", "-z", rev1, rev2])
        return git_paths.split_nul(stdout)

    def status_paths(self):
        """
        未コミットの変更（未追跡ファイルを含む）のパス一覧を取得する。

        リネームは変更後のパスを返す（git_paths.parse_porcelain_z を参照）。

        Returns:
            list[str]: リポジトリルートからの相対パスのリスト
        """
        stdout = self.run_text(
            ["status", "--untracked-files=all", "--porcelain", "-z"]
        )
        return git_paths.parse_porcelain_z(stdout)

    # ------------------------------------------------------------------
    # ブランチ・コミット一覧
    # ------------------------------------------------------------------

    def list_branches(self):
        """
        ローカルで追跡しているブランチ名の一覧を取得する

        先頭の "* "（カレントブランチの印）を落として返す。

        Returns:
            list[str]: ブランチ名のリスト
        """
        stdout = self.run_text(["branch"])
        return [line.strip().lstrip("* ").strip() for line in stdout.splitlines()]

    def commit_log(self, options):
        """
        `git log` を実行し、出力を行のリストで返す

        書式や件数のオプションは呼び出し側（ユーザー設定を持つ側）が組み立てる。

        Args:
            options (list[str]): `git log` に渡す引数

        Returns:
            list[str]: 出力の各行
        """
        stdout = self.run_text(["log"] + list(options))
        return stdout.splitlines()

    def remote_names(self):
        """
        登録されているリモート名の一覧を取得する

        Returns:
            list[str]: リモート名のリスト（登録がなければ空）
        """
        stdout = self.run_text(["remote"])
        return [line.strip() for line in stdout.splitlines() if line.strip()]

    # ------------------------------------------------------------------
    # ファイル内容の取り出し
    # ------------------------------------------------------------------

    def path_exists_in(self, commit, rel_path):
        """
        指定コミット（ブランチ）のツリーに、そのパスが存在するかを判定する。

        `-z` がないと非ASCIIパスはエスケープされて返るため、
        rel_path との文字列比較が永久に一致せず、
        日本語パスのファイルが常に「存在しない」と誤判定される。

        Args:
            commit (str): コミットハッシュまたはブランチ名
            rel_path (str): リポジトリルートからの相対パス

        Returns:
            bool: ツリー上に存在すれば True
        """
        stdout = self.run_text(
            ["ls-tree", "--name-only", "-z", commit, "--", rel_path],
            check=False,
        )
        return rel_path in git_paths.split_nul(stdout)

    def show_to_file(self, commit, rel_path, dest_path):
        """
        指定コミットのファイル内容を dest_path に書き出す。

        テキスト変換を一切介さずバイナリとして書き出す。
        （テキストモードで開くと改行変換が走り、バイナリファイルが破損する）

        Args:
            commit (str): コミットハッシュまたはブランチ名
            rel_path (str): リポジトリルートからの相対パス
            dest_path (str): 出力先のフルパス

        Raises:
            GitCommandError: git show が異常終了した場合
        """
        command = self.build_command(["show", f"{commit}:{rel_path}"])
        with open(dest_path, "wb") as fp:
            proc = subprocess.run(
                command,
                cwd=self.repo_path,
                stdout=fp,
                stderr=subprocess.PIPE,
                creationflags=_CREATE_NO_WINDOW,
            )
        if proc.returncode != 0:
            stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
            raise GitCommandError(
                ["show", f"{commit}:{rel_path}"], proc.returncode, stderr
            )
