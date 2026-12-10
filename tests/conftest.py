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
# GitDiffApp は tk.Tk のサブクラスだが、UI側に残っているのは
# 状態遷移とキューの受け取りだけで、ウィジェットを
# 「config(state=...) を持つオブジェクト」としてしか扱っていないため、
# 擬似selfにバインドして呼び出せる。
#
# コピー処理の本体は Phase 3 で core/job.py へ切り出したので、
# そちらは擬似selfを使わず DiffCopyJob を直接テストする（test_job.py）。
# ----------------------------------------------------------------------

#: 擬似selfにバインドする GitDiffApp のメソッド
FAKE_APP_METHODS = (
    "_apply_state",
    "_transition",
    "_watch_worker",
    "_handle_worker_event",
    "_handle_confirm_request",
    "_after_execution",
    "_finish_update",
    "_set_branch_values",
    "_set_commit_values",
    "_show_error_later",
    "_update_branches_worker",
    "_update_commits_worker",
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
        # combo["values"] = [...] の形の代入を受け取る
        self.options = {}

    def __setitem__(self, key, value):
        self.options[key] = value

    def __getitem__(self, key):
        return self.options[key]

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
    # 実物の log() はログ欄のウィジェットに直接書き込む。
    # テストでは log_queue に積んで、どちらの経路のログも同じ場所で検証する。
    app.log = app.log_queue.put
    app._settings_widgets = tuple(
        widget(f"settings{i}") for i in range(settings_count)
    )
    app._execute_widgets = (widget("execute"),)
    app._log_tool_widgets = (widget("log1"), widget("log2"))
    app.pause_button = widget("pause")
    app._pause_widgets = (app.pause_button,)
    app._stop_widgets = (widget("stop"),)
    app.branch1_combo = widget("branch1")
    app.branch2_combo = widget("branch2")
    app.commit1_combo = widget("commit1")
    app.commit2_combo = widget("commit2")

    # 各メソッドは互いを self 経由で呼ぶため、擬似selfにバインドする
    for name in FAKE_APP_METHODS:
        setattr(
            app, name, types.MethodType(getattr(difftool.GitDiffApp, name), app)
        )

    for key, value in attrs.items():
        setattr(app, key, value)
    return app


def make_job(repo, out_dir, diff_file=None, **kwargs):
    """
    テスト用の DiffCopyJob を作る。

    Args:
        repo: リポジトリのパス（pathlib.Path でも可）
        out_dir: 出力先ディレクトリ
        diff_file: 差分一覧ファイル。省略時は out_dir/diff.txt
        **kwargs: DiffCopyJob に渡す追加引数（confirm_limit など）

    Returns:
        DiffCopyJob: out_queue / cancel_event / pause_event を属性で参照できる
    """
    import queue
    import threading

    from core.job import DiffCopyJob

    out_dir = str(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    pause_event = threading.Event()
    pause_event.set()
    params = dict(
        repo_path=str(repo),
        diff_dir=out_dir,
        diff_file=diff_file or os.path.join(out_dir, "diff.txt"),
        out_queue=queue.Queue(),
        cancel_event=threading.Event(),
        pause_event=pause_event,
    )
    params.update(kwargs)
    return DiffCopyJob(**params)


def logs_of(q):
    """キューからログ本文だけを取り出す"""
    from core.job import LogEvent

    return [i.message for i in drain(q) if isinstance(i, LogEvent)]


def drain(q):
    """キューの内容をすべて取り出してリストで返す"""
    items = []
    while not q.empty():
        items.append(q.get())
    return items


class FakeUserSettings:
    """db.db_user_settings.DbUserSettings の差し替え"""

    def __init__(self, stored=None):
        self.stored = stored or {}

    def exists_user_setting_info(self, key):
        return key in self.stored

    def get_user_setting(self, key):
        return self.stored.get(key, "")


class FakeExcludedPath:
    """db.db_excluded_path.DbExcludedPath の差し替え"""

    def __init__(self, paths=None):
        self.paths = paths or []
        self.call_count = 0

    def get_excluded_paths(self, ws_name):
        self.call_count += 1
        return list(self.paths)


@pytest.fixture
def stub_db(monkeypatch):
    """実DB(sqlite)に触らないよう difftool のDBモジュールを差し替える"""
    import types

    import difftool

    created = {}

    def install(settings=None, excluded=None):
        created["settings"] = FakeUserSettings(settings)
        created["excluded"] = FakeExcludedPath(excluded)
        monkeypatch.setattr(
            difftool,
            "dbus",
            types.SimpleNamespace(DbUserSettings=lambda: created["settings"]),
        )
        monkeypatch.setattr(
            difftool,
            "dbexp",
            types.SimpleNamespace(DbExcludedPath=lambda: created["excluded"]),
        )
        return created

    return install


@pytest.fixture
def stub_messagebox(monkeypatch):
    """ダイアログを黙らせる。呼ばれた内容を記録する。"""
    import types

    import difftool

    calls = []

    def askyesno(title, message, *args, **kwargs):
        calls.append((title, message))
        return False  # 「作業フォルダを開きますか？」には「いいえ」

    monkeypatch.setattr(
        difftool,
        "messagebox",
        types.SimpleNamespace(
            askyesno=askyesno,
            showerror=lambda *a, **k: calls.append(("showerror", a)),
            showinfo=lambda *a, **k: calls.append(("showinfo", a)),
        ),
    )
    return calls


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
