# -*- coding: utf-8 -*-
"""
差分抽出とファイルコピーの本体処理。

tkinter / DB に依存しない（UIスレッドとサービススレッドの役割分離）。
ワーカースレッドで実行され、UIへの通知は out_queue にイベントを積むだけ。

== 設計の前提 ==

- UIのウィジェットには一切触らない。tkinter を import しない
- DBにも触らない。除外パスや閾値は呼び出し側が取得して渡す
- 中断は cancel_event、一時停止は pause_event を「読むだけ」
  （状態の正本はUIスレッドが持つ）
- 確認ダイアログは ConfirmRequest を out_queue に積み、応答を待つ
  （ワーカースレッドから messagebox を呼ぶと画面が固着するため）
- 正常終了・中断・エラーのいずれでも必ず FinishedEvent を積む
  （積み損ねるとUIが実行中のまま戻らなくなる）
"""

import os
import re
import shutil

from core.confirm import ConfirmRequest
from core.git_service import GitService

# 実行結果
OUTCOME_COMPLETED = "completed"  # 正常終了
OUTCOME_ABORTED = "aborted"  # 中断
OUTCOME_ERROR = "error"  # エラー終了

# コピー先ディレクトリ名に使えない文字を置き換えるパターン
_UNSAFE_DIR_CHARS = re.compile(r"[^\w.-]")


class LogEvent:
    """ログ1行の通知"""

    def __init__(self, message):
        self.message = message

    def __repr__(self):
        return f"LogEvent({self.message!r})"


class FinishedEvent:
    """処理終了の通知"""

    def __init__(self, outcome):
        self.outcome = outcome

    def __repr__(self):
        return f"FinishedEvent({self.outcome!r})"


def safe_dir_name(name):
    """
    リビジョン名をディレクトリ名に使える文字列へ変換する

    Args:
        name (str): ブランチ名またはコミットハッシュ

    Returns:
        str: 英数字・アンダースコア・ピリオド・ハイフン以外をハイフンにした文字列
    """
    return _UNSAFE_DIR_CHARS.sub("-", name)


class DiffCopyJob:
    """
    差分一覧の作成と差分ファイルのコピーを行う。

    Args:
        repo_path (str): gitリポジトリのパス
        diff_dir (str): 出力先ディレクトリ（実行時刻のフォルダ）
        diff_file (str): 差分一覧ファイルのフルパス
        out_queue (queue.Queue): UIへの通知を積むキュー
        cancel_event (threading.Event): 中断要求（セットされたら中断する）
        pause_event (threading.Event): 一時停止制御（クリアされている間は待機する）
        exclude_paths (iterable[str]): コピー対象外とする部分一致文字列
        confirm_limit (int | None): この件数以上なら続行確認する。None なら確認しない
        local_dir_name (str): 未コミット分のコピー先サブディレクトリ名
        git (GitService | None): 差し替え用。None なら repo_path から生成する
    """

    def __init__(
        self,
        repo_path,
        diff_dir,
        diff_file,
        out_queue,
        cancel_event,
        pause_event,
        exclude_paths=(),
        confirm_limit=None,
        local_dir_name="local_change",
        git=None,
    ):
        self.repo_path = repo_path
        self.diff_dir = diff_dir
        self.diff_file = diff_file
        self.out_queue = out_queue
        self.cancel_event = cancel_event
        self.pause_event = pause_event
        self.exclude_paths = list(exclude_paths)
        self.confirm_limit = confirm_limit
        self.local_dir_name = local_dir_name
        self.git = git if git is not None else GitService(repo_path)

    # ------------------------------------------------------------------
    # 実行エントリポイント
    # ------------------------------------------------------------------

    def run_revisions(self, rev1, rev2):
        """
        2つのリビジョン間の差分を抽出し、両方のファイルをコピーする

        Args:
            rev1 (str): 比較元（ブランチ名 or コミットハッシュ）
            rev2 (str): 比較先

        Returns:
            str: OUTCOME_COMPLETED / OUTCOME_ABORTED / OUTCOME_ERROR
        """
        return self._run(lambda: self._body_revisions(rev1, rev2))

    def run_local(self):
        """
        未コミットの変更を抽出し、HEADとローカルの両方をコピーする

        Returns:
            str: OUTCOME_COMPLETED / OUTCOME_ABORTED / OUTCOME_ERROR
        """
        return self._run(self._body_local)

    def _run(self, body):
        """
        共通の実行枠。

        どの経路でも必ず FinishedEvent を積む。
        積み損ねるとUIが実行中の状態から戻らなくなるため、finally に置いている。
        """
        outcome = OUTCOME_COMPLETED
        try:
            if not body():
                outcome = OUTCOME_ABORTED
            elif self.cancel_event.is_set():
                outcome = OUTCOME_ABORTED
        except Exception as e:
            outcome = OUTCOME_ERROR
            self.log(f"実行エラー: {e}")
        finally:
            self.out_queue.put(FinishedEvent(outcome))
        return outcome

    def _body_revisions(self, rev1, rev2):
        # git実行の前に中断・一時停止を確認する
        if self._should_abort():
            return False
        paths = self.git.diff_name_only(rev1, rev2)
        self._write_diff_list(paths)
        self.log(f"差分ファイル出力: {self.diff_file}")

        if not self._confirm(self._count_lines()):
            return False
        if self._should_abort():
            return False

        if not self.copy_from_commit(rev1):
            return False
        return self.copy_from_commit(rev2)

    def _body_local(self):
        if self._should_abort():
            return False
        paths = self.git.status_paths()
        self._write_diff_list(paths)
        self.log(f"差分ファイル出力: {self.diff_file}")

        if not self._confirm(self._count_lines()):
            return False
        if self._should_abort():
            return False

        if not self.copy_from_commit("HEAD"):
            return False
        return self.copy_from_local()

    # ------------------------------------------------------------------
    # コピー処理
    # ------------------------------------------------------------------

    def copy_from_commit(self, commit):
        """
        指定コミット（ブランチ）の内容からファイルをコピーする

        Args:
            commit (str): コミットハッシュまたはブランチ名

        Returns:
            bool: 完走したら True、中断されたら False
        """
        branch_dir = os.path.join(self.diff_dir, safe_dir_name(commit))
        os.makedirs(branch_dir, exist_ok=True)

        for rel_path in self._read_diff_list():
            if self._should_abort():
                return False
            if self._is_excluded(rel_path):
                self.log(f"{commit}: スキップ - :除外対象文字列含む({rel_path})")
                continue
            dest = os.path.join(branch_dir, rel_path)
            try:
                if self.git.path_exists_in(commit, rel_path):
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    self.git.show_to_file(commit, rel_path, dest)
                    self.log(f"{commit}: コピー成功 - {rel_path}")
                else:
                    self.log(f"{commit}: スキップ - {rel_path} (存在しません)")
            except Exception as e:
                self.log(f"{commit}: コピー失敗 - {rel_path} ({e})")
        return True

    def copy_from_local(self):
        """
        ワーキングツリーのファイルをそのままコピーする（未コミットの変更用）

        Returns:
            bool: 完走したら True、中断されたら False
        """
        for rel_path in self._read_diff_list():
            if self._should_abort():
                return False
            if self._is_excluded(rel_path):
                self.log(
                    f"{self.local_dir_name}: スキップ - :除外対象文字列含む({rel_path})"
                )
                continue
            from_path = os.path.join(self.repo_path, rel_path)
            target_file = os.path.join(self.diff_dir, self.local_dir_name, rel_path)
            os.makedirs(os.path.dirname(target_file), exist_ok=True)
            try:
                if os.path.exists(from_path):
                    shutil.copy2(from_path, target_file)
                    self.log(f"{self.local_dir_name}: コピー成功 - {from_path}")
                else:
                    self.log(
                        f"{self.local_dir_name}: スキップ - {from_path} (存在しません)"
                    )
            except Exception as e:
                self.log(f"スキップ - エラー：{e}({from_path})")
        return True

    # ------------------------------------------------------------------
    # 差分一覧ファイル
    # ------------------------------------------------------------------

    def _write_diff_list(self, paths):
        """
        差分一覧ファイルを書き出す

        改行は LF で固定する。
        （newline未指定だとWindowsでLFがCRLFに変換され、
          従来 git の出力をそのままリダイレクトしていた出力と差異が出る）
        """
        with open(self.diff_file, "w", encoding="utf-8", newline="\n") as df:
            for path in paths:
                df.write(path + "\n")

    def _read_diff_list(self):
        """
        差分一覧ファイルからパスを1件ずつ読み出す

        差分一覧はUTF-8で書き出しているため encoding を明示する。
        （未指定だとlocale(cp932)で読まれ、日本語パスでUnicodeDecodeErrorになる）
        """
        with open(self.diff_file, encoding="utf-8") as f:
            for line in f:
                rel_path = line.strip()
                if rel_path:
                    yield rel_path

    def _count_lines(self):
        """差分一覧ファイルの行数を返す"""
        with open(self.diff_file, encoding="utf-8") as f:
            return sum(1 for _ in f)

    # ------------------------------------------------------------------
    # 中断・一時停止・確認
    # ------------------------------------------------------------------

    def _should_abort(self):
        """
        中断要求を確認し、一時停止中なら解除されるまで待つ

        Returns:
            bool: 中断すべきなら True
        """
        if self.cancel_event.is_set():
            return True
        # 中断時は呼び出し側が pause_event をセットするため、ここで固まることはない
        self.pause_event.wait()
        return self.cancel_event.is_set()

    def _confirm(self, lines):
        """
        差分件数が閾値以上なら、UIスレッドに続行確認を依頼する

        Args:
            lines (int): 差分ファイルの件数

        Returns:
            bool: 続行する場合 True
        """
        if self.confirm_limit is None or lines < self.confirm_limit:
            return True
        request = ConfirmRequest(
            f"{lines}件の差分が見つかりました。処理を続行しますか？"
        )
        self.out_queue.put(request)
        # 応答待ち中に中断された場合は待機を打ち切る（固着防止）
        answered, answer = request.wait(self.cancel_event)
        return bool(answered and answer)

    def _is_excluded(self, rel_path):
        """コピー対象外の文字列を含むか"""
        return any(exclude in rel_path for exclude in self.exclude_paths)

    def log(self, message):
        """UIへログ1行を通知する"""
        self.out_queue.put(LogEvent(message))
