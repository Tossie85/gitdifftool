# -*- coding: utf-8 -*-
"""
テスト共通のフィクスチャ。

テンポラリディレクトリに本物のgitリポジトリを作って検証する。
（gitの出力仕様そのものが不具合の原因だったため、モックではなく実コマンドで確認する）
"""

import os
import subprocess
import sys

import pytest

# プロジェクトルートを import パスに追加する（core / difftool を import するため）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# PNGヘッダ + CR/LF を含むバイト列。
# テキストモードで書き出すと 0x0A が 0x0D0A に化けるため、
# バイナリ破損の検出に使う。
BINARY_CONTENT = b"\x89PNG\r\n\x1a\n\x00\x01\x02\r\n\xff\xfe binary"


def git(cwd, *args):
    """テスト用リポジトリ操作。失敗したらその場でテストを落とす。"""
    proc = subprocess.run(
        ["git"] + list(args),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}"
        )
    return proc.stdout


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", ".")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "test")
    # 改行変換でバイナリ比較が狂わないようにする
    git(path, "config", "core.autocrlf", "false")
    return path


def _write(path, rel_path, content):
    full = path / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        full.write_bytes(content)
    else:
        # newline を明示しないと Windows では LF が CRLF に変換され、
        # コミットされる内容がテスト期待値とずれる
        full.write_text(content, encoding="utf-8", newline="\n")
    return full


# ----------------------------------------------------------------------
# 画面なしで GitDiffApp のメソッドを駆動するための擬似self
#
# GitDiffApp は tk.Tk のサブクラスだが、状態管理とコピー処理のメソッドは
# ウィジェットを「config(state=...) を持つオブジェクト」としてしか
# 扱っていないため、擬似selfにバインドして呼び出せる。
# （Phase 3 で DiffCopyJob に切り出したら、素直なテストに置き換える）
# ----------------------------------------------------------------------

#: 擬似selfにバインドする GitDiffApp のメソッド
FAKE_APP_METHODS = (
    "_apply_state",
    "_transition",
    "_should_abort",
    "_watch_worker",
    "_handle_confirm_request",
    "_confirm_get_diff_files",
    "_write_diff_list",
    "_get_file_lines",
    "_finish_execution",
    "_after_execution",
    "_execute_worker",
    "_execute_worker_local",
    "file_copy_from_commit",
    "file_copy_from_local",
    "toggle_pause",
    "pause",
    "resume",
    "stop",
)


class FakeWidget:
    """config(state=..., text=...) だけを受け付ける擬似ウィジェット"""

    def __init__(self, name, raise_on_config=False):
        self.name = name
        self.state = None
        self.text = None
        self.raise_on_config = raise_on_config

    def config(self, **kwargs):
        if self.raise_on_config:
            raise RuntimeError(f"{self.name} の更新に失敗")
        if "state" in kwargs:
            self.state = kwargs["state"]
        if "text" in kwargs:
            self.text = kwargs["text"]


def make_fake_app(settings_count=3, broken=None, **attrs):
    """
    GitDiffApp のメソッドを呼べる擬似アプリを作る。

    Args:
        settings_count (int): 設定系ウィジェットの数
        broken (str | None): config で例外を投げさせるウィジェット名
        **attrs: 追加で設定する属性（repo_path など）
    """
    # import を関数内に置き、tkinter の import をテスト収集時に走らせない
    import queue
    import threading
    import types

    import difftool
    from core.run_state import RunState

    def widget(name):
        return FakeWidget(name, raise_on_config=(name == broken))

    app = types.SimpleNamespace(
        state=RunState.IDLE,
        log_queue=queue.Queue(),
        ui_queue=queue.Queue(),
        paused=threading.Event(),
        cancel_event=threading.Event(),
        worker_thread=None,
        _dead_worker_ticks=0,
        repo_path="",
        output_path="",
        diff_dir="",
        ws_name="test_ws",
    )
    app.paused.set()
    app._settings_widgets = tuple(
        widget(f"settings{i}") for i in range(settings_count)
    )
    app._execute_widgets = (widget("execute"),)
    app._log_tool_widgets = (widget("log1"), widget("log2"))
    app.pause_button = widget("pause")
    app._pause_widgets = (app.pause_button,)
    app._stop_widgets = (widget("stop"),)

    # 各メソッドは互いを self 経由で呼ぶため、擬似selfにバインドする
    for name in FAKE_APP_METHODS:
        setattr(
            app, name, types.MethodType(getattr(difftool.GitDiffApp, name), app)
        )

    for key, value in attrs.items():
        setattr(app, key, value)
    return app


def drain(q):
    """キューの内容をすべて取り出してリストで返す"""
    items = []
    while not q.empty():
        items.append(q.get())
    return items


@pytest.fixture
def ascii_repo(tmp_path):
    """
    ASCIIのみ・空白なしのリポジトリ。

    改修前(0.3.2)でも正常に動作していたケース。
    「デグレが出ていないこと」を確認するためのゴールデン用。
    """
    repo = _init_repo(tmp_path / "ascii_repo")
    _write(repo, "plain.txt", "base\n")
    _write(repo, "dir/nested.txt", "base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "c1")

    _write(repo, "plain.txt", "base\nmodified\n")
    _write(repo, "dir/nested.txt", "base\nmodified\n")
    _write(repo, "added.txt", "added\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "c2")
    return repo


@pytest.fixture
def tricky_repo(tmp_path):
    """
    日本語パス・空白入りパス・バイナリを含むリポジトリ。

    HEAD~1 と HEAD の差分に全ファイルが含まれる。
    """
    repo = _init_repo(tmp_path / "tricky_repo")
    _write(repo, "plain.txt", "base\n")
    _write(repo, "ascii space.txt", "base\n")
    _write(repo, "日本語フォルダ/テスト.txt", "base\n")
    _write(repo, "日本語フォルダ/画像.png", BINARY_CONTENT)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "c1")

    _write(repo, "plain.txt", "base\nmodified\n")
    _write(repo, "ascii space.txt", "base\nmodified\n")
    _write(repo, "日本語フォルダ/テスト.txt", "base\nmodified\n")
    _write(repo, "日本語フォルダ/画像.png", BINARY_CONTENT + b"\r\nmore\x00")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "c2")
    return repo
