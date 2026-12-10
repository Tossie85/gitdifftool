# -*- coding: utf-8 -*-
"""
T-JOB: DiffCopyJob のテスト

0.4.0 では、コピー処理が tk.Tk のサブクラスのメソッドだったため、
擬似selfを組み立てないとテストできなかった。
Phase 3 で core/job.py に切り出したので、ここでは素直に生成して呼べる。

重点:
  - どの経路でも必ず FinishedEvent が積まれる（積み損ねるとUIが戻らない）
  - 中断・一時停止が効く
  - git呼び出しの前にも中断を確認する（#17）
  - 除外パスの判定が1回の取得で済んでいる
"""

import os
import threading

import pytest

from conftest import drain, logs_of, make_job
from core.job import (
    OUTCOME_ABORTED,
    OUTCOME_COMPLETED,
    OUTCOME_ERROR,
    ConfirmRequest,
    FinishedEvent,
    LogEvent,
    safe_dir_name,
)


def outcome_of(q):
    """キューから FinishedEvent の結果を取り出す（1件だけ積まれていること）"""
    finished = [i for i in drain(q) if isinstance(i, FinishedEvent)]
    assert len(finished) == 1, f"FinishedEvent が {len(finished)} 件"
    return finished[0].outcome


class RecordingGit:
    """git呼び出しの有無を記録する差し替え用"""

    def __init__(self, paths=()):
        self.calls = []
        self.paths = list(paths)

    def diff_name_only(self, rev1, rev2):
        self.calls.append(("diff_name_only", rev1, rev2))
        return self.paths

    def status_paths(self):
        self.calls.append(("status_paths",))
        return self.paths

    def path_exists_in(self, commit, rel_path):
        self.calls.append(("path_exists_in", commit, rel_path))
        return False

    def show_to_file(self, commit, rel_path, dest_path):
        self.calls.append(("show_to_file", commit, rel_path))


class TestSafeDirName:
    """T-JOB-01: ディレクトリ名の無害化"""

    @pytest.mark.parametrize(
        "src,expected",
        [
            ("main", "main"),
            ("feature/#15_fix", "feature--15_fix"),
            ("origin/develop", "origin-develop"),
            ("v1.2.3-rc", "v1.2.3-rc"),
        ],
    )
    def test_使えない文字がハイフンになる(self, src, expected):
        assert safe_dir_name(src) == expected

    def test_日本語は維持される(self):
        # \w は Unicode 文字にマッチするため日本語はそのまま残る
        assert safe_dir_name("機能/追加") == "機能-追加"


class TestNormalRun:
    """T-JOB-02: 正常終了"""

    def test_リビジョン比較で両方のコミットがコピーされる(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_COMPLETED
        assert outcome_of(job.out_queue) == OUTCOME_COMPLETED

        out = tmp_path / "out"
        assert (out / "HEAD-1" / "plain.txt").read_text(encoding="utf-8") == "base\n"
        assert (out / "HEAD" / "plain.txt").read_text(
            encoding="utf-8"
        ) == "base\nmodified\n"
        # HEAD~1 に存在しない added.txt はコピーされない
        assert not (out / "HEAD-1" / "added.txt").exists()
        assert (out / "HEAD" / "added.txt").exists()

    def test_未コミット比較でHEADとローカルがコピーされる(self, ascii_repo, tmp_path):
        (ascii_repo / "plain.txt").write_text("work\n", encoding="utf-8", newline="\n")
        job = make_job(ascii_repo, tmp_path / "out", local_dir_name="local_change")
        assert job.run_local() == OUTCOME_COMPLETED

        out = tmp_path / "out"
        assert (out / "HEAD" / "plain.txt").read_text(
            encoding="utf-8"
        ) == "base\nmodified\n"
        assert (out / "local_change" / "plain.txt").read_text(
            encoding="utf-8"
        ) == "work\n"

    def test_日本語パスと空白パスがコピーされる(self, tricky_repo, tmp_path):
        job = make_job(tricky_repo, tmp_path / "out")
        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_COMPLETED

        out = tmp_path / "out" / "HEAD"
        assert (out / "日本語フォルダ" / "テスト.txt").exists()
        assert (out / "日本語フォルダ" / "画像.png").exists()
        assert (out / "ascii space.txt").exists()

    def test_差分一覧はLFで書かれる(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        job.run_revisions("HEAD~1", "HEAD")
        raw = open(job.diff_file, "rb").read()
        assert b"\r\n" not in raw


class TestExclude:
    """T-JOB-03: 除外パス"""

    def test_除外対象はコピーされない(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out", exclude_paths=["added"])
        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_COMPLETED

        assert not (tmp_path / "out" / "HEAD" / "added.txt").exists()
        assert (tmp_path / "out" / "HEAD" / "plain.txt").exists()
        assert any("除外対象文字列含む" in m for m in logs_of(job.out_queue))

    def test_除外パスが空なら全件コピーされる(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out", exclude_paths=[])
        job.run_revisions("HEAD~1", "HEAD")
        assert (tmp_path / "out" / "HEAD" / "added.txt").exists()

    def test_未コミット比較でも除外が効く(self, ascii_repo, tmp_path):
        (ascii_repo / "plain.txt").write_text("work\n", encoding="utf-8", newline="\n")
        job = make_job(ascii_repo, tmp_path / "out", exclude_paths=["plain"])
        job.run_local()
        assert not (tmp_path / "out" / "local_change" / "plain.txt").exists()


class TestAbort:
    """T-JOB-04: 中断"""

    def test_開始前に中断されていたらgitを呼ばない(self, tmp_path):
        """#17: git呼び出しの前に中断を確認する"""
        git = RecordingGit(["a.txt"])
        job = make_job(tmp_path / "repo", tmp_path / "out", git=git)
        job.cancel_event.set()

        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_ABORTED
        assert git.calls == [], f"中断後にgitを呼んでいる: {git.calls}"
        assert outcome_of(job.out_queue) == OUTCOME_ABORTED

    def test_未コミット比較でも開始前の中断でgitを呼ばない(self, tmp_path):
        git = RecordingGit(["a.txt"])
        job = make_job(tmp_path / "repo", tmp_path / "out", git=git)
        job.cancel_event.set()

        assert job.run_local() == OUTCOME_ABORTED
        assert git.calls == []

    def test_コピー途中の中断で残りを処理しない(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        # 差分一覧を作った直後に中断されるよう、確認処理に割り込む
        original = job._confirm

        def confirm_then_cancel(lines):
            result = original(lines)
            job.cancel_event.set()
            return result

        job._confirm = confirm_then_cancel
        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_ABORTED
        # 差分一覧までは作られるが、コピーは行われない
        assert os.path.exists(job.diff_file)
        assert not (tmp_path / "out" / "HEAD" / "plain.txt").exists()

    def test_中断でもFinishedEventが積まれる(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        job.cancel_event.set()
        job.run_revisions("HEAD~1", "HEAD")
        assert outcome_of(job.out_queue) == OUTCOME_ABORTED


class TestPause:
    """T-JOB-05: 一時停止"""

    def test_一時停止中は進まず解除で再開する(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        job.pause_event.clear()

        done = threading.Event()
        result = {}

        def run():
            result["outcome"] = job.run_revisions("HEAD~1", "HEAD")
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # 一時停止中なので完了しない
        assert not done.wait(0.5)

        job.pause_event.set()
        assert done.wait(20), "解除後も完了しない"
        thread.join(timeout=5)
        assert result["outcome"] == OUTCOME_COMPLETED

    def test_一時停止中に中断しても固まらない(self, ascii_repo, tmp_path):
        """stop() は pause_event をセットして待機中のワーカーを解放する"""
        job = make_job(ascii_repo, tmp_path / "out")
        job.pause_event.clear()

        done = threading.Event()
        result = {}

        def run():
            result["outcome"] = job.run_revisions("HEAD~1", "HEAD")
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        assert not done.wait(0.3)

        # UI側の stop() と同じ順序で解放する
        job.cancel_event.set()
        job.pause_event.set()
        assert done.wait(20), "中断しても解放されない"
        thread.join(timeout=5)
        assert result["outcome"] == OUTCOME_ABORTED


class TestConfirm:
    """T-JOB-06: 続行確認"""

    def test_閾値未満なら確認しない(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out", confirm_limit=999)
        job.run_revisions("HEAD~1", "HEAD")
        assert not [i for i in drain(job.out_queue) if isinstance(i, ConfirmRequest)]

    def test_閾値がNoneなら確認しない(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out", confirm_limit=None)
        job.run_revisions("HEAD~1", "HEAD")
        assert not [i for i in drain(job.out_queue) if isinstance(i, ConfirmRequest)]

    def test_閾値以上なら確認しYesで続行する(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out", confirm_limit=1)
        answered = threading.Event()

        def answer_yes():
            # UIスレッド役。ConfirmRequest を見つけたら Yes を返す
            while not answered.is_set():
                for item in drain(job.out_queue):
                    if isinstance(item, ConfirmRequest):
                        item.answer(True)
                        answered.set()
                        return

        ui = threading.Thread(target=answer_yes, daemon=True)
        ui.start()
        outcome = job.run_revisions("HEAD~1", "HEAD")
        ui.join(timeout=5)
        assert outcome == OUTCOME_COMPLETED
        assert (tmp_path / "out" / "HEAD" / "plain.txt").exists()

    def test_閾値以上でNoなら中断する(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out", confirm_limit=1)

        def answer_no():
            while True:
                for item in drain(job.out_queue):
                    if isinstance(item, ConfirmRequest):
                        item.answer(False)
                        return

        ui = threading.Thread(target=answer_no, daemon=True)
        ui.start()
        outcome = job.run_revisions("HEAD~1", "HEAD")
        ui.join(timeout=5)
        assert outcome == OUTCOME_ABORTED
        assert not (tmp_path / "out" / "HEAD" / "plain.txt").exists()

    def test_未応答のまま中断されたら待機を打ち切る(self, ascii_repo, tmp_path):
        """応答を待ち続けて固着しないこと"""
        job = make_job(ascii_repo, tmp_path / "out", confirm_limit=1)

        done = threading.Event()
        result = {}

        def run():
            result["outcome"] = job.run_revisions("HEAD~1", "HEAD")
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # 誰も応答しないので待機し続ける
        assert not done.wait(0.5)

        job.cancel_event.set()
        assert done.wait(20), "中断しても応答待ちから戻らない"
        thread.join(timeout=5)
        assert result["outcome"] == OUTCOME_ABORTED


class TestError:
    """T-JOB-07: エラー"""

    def test_存在しないリビジョンでエラー終了する(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        assert job.run_revisions("no-such-a", "no-such-b") == OUTCOME_ERROR
        assert outcome_of(job.out_queue) == OUTCOME_ERROR

    def test_エラーでもFinishedEventが積まれる(self, tmp_path):
        """出力先が作れない場合でも必ず終了を通知する"""
        job = make_job(
            tmp_path / "repo",
            tmp_path / "out",
            diff_file=str(tmp_path / "no_such_dir" / "diff.txt"),
            git=RecordingGit(["a.txt"]),
        )
        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_ERROR
        assert outcome_of(job.out_queue) == OUTCOME_ERROR

    def test_エラー内容がログに残る(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        job.run_revisions("no-such-a", "no-such-b")
        assert any("実行エラー" in m for m in logs_of(job.out_queue))

    def test_個別ファイルのコピー失敗では止まらない(self, ascii_repo, tmp_path):
        """1件の失敗で全体を落とさない（従来の挙動を維持）"""

        class FailingGit(RecordingGit):
            def path_exists_in(self, commit, rel_path):
                return True

            def show_to_file(self, commit, rel_path, dest_path):
                raise RuntimeError("取り出し失敗")

        job = make_job(
            ascii_repo, tmp_path / "out", git=FailingGit(["a.txt", "b.txt"])
        )
        assert job.run_revisions("HEAD~1", "HEAD") == OUTCOME_COMPLETED
        # 一時パスにテスト名が入るため、コミット名で始まる行だけを数える
        messages = logs_of(job.out_queue)
        failures = [
            m
            for m in messages
            if m.startswith(("HEAD~1:", "HEAD:")) and "コピー失敗" in m
        ]
        assert len(failures) == 4, messages


class TestEventContract:
    """T-JOB-08: UIへの通知の約束"""

    def test_UIに積まれるのは既知のイベントだけ(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        job.run_revisions("HEAD~1", "HEAD")
        for item in drain(job.out_queue):
            assert isinstance(
                item, (LogEvent, ConfirmRequest, FinishedEvent)
            ), f"未知のイベント: {item!r}"

    def test_FinishedEventは必ず最後に積まれる(self, ascii_repo, tmp_path):
        job = make_job(ascii_repo, tmp_path / "out")
        job.run_revisions("HEAD~1", "HEAD")
        items = drain(job.out_queue)
        assert isinstance(items[-1], FinishedEvent)
