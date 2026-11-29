# -*- coding: utf-8 -*-
"""
アーキテクチャ不変条件のテスト（T-ARCH）。

「UIスレッドとサービススレッドの役割分離」を、レビューではなく
機械的に守らせるためのテスト。

0.3.2 では _confirm_get_diff_files() がワーカースレッドから
messagebox.askyesno() を呼んでおり、ワーカーが Tk のモーダル内で
ブロックしたまま finally に到達しないため、
画面が全ボタン非活性のまま固着して操作不能になっていた。

同じ事故を再発させないため、core/ 配下が tkinter に
一切依存しないことをここで保証する。
"""

import ast
import os

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CORE_DIR = os.path.join(_PROJECT_ROOT, "core")


def _core_modules():
    return sorted(
        os.path.join(_CORE_DIR, name)
        for name in os.listdir(_CORE_DIR)
        if name.endswith(".py")
    )


def _imported_module_names(source):
    """ソース中の import 対象モジュール名をすべて列挙する"""
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.append(node.module)
    return names


def test_coreディレクトリにモジュールが存在する():
    assert _core_modules(), "core/ 配下に .py が見つからない"


@pytest.mark.parametrize("path", _core_modules(), ids=os.path.basename)
def test_coreはtkinterをimportしない(path):
    with open(path, encoding="utf-8") as f:
        source = f.read()
    imported = _imported_module_names(source)
    offenders = [
        name for name in imported if name == "tkinter" or name.startswith("tkinter.")
    ]
    assert not offenders, (
        f"{os.path.basename(path)} が tkinter を import している: {offenders}。"
        " サービス層からUIを操作すると画面状態が固着する不具合が再発する。"
    )


@pytest.mark.parametrize("path", _core_modules(), ids=os.path.basename)
def test_coreはmessageboxを参照しない(path):
    with open(path, encoding="utf-8") as f:
        source = f.read()
    # docstring 内の説明文は除外して、コードとしての参照のみを見る
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("show"):
            continue
        if isinstance(node, ast.Name) and node.id == "messagebox":
            pytest.fail(
                f"{os.path.basename(path)} が messagebox を参照している。"
                " 確認ダイアログはUIスレッドで表示すること。"
            )


@pytest.mark.parametrize("path", _core_modules(), ids=os.path.basename)
def test_coreはDB層をimportしない(path):
    """サービス層はDBアクセスも持ち込まない（Phase 3 で依存注入する方針）"""
    with open(path, encoding="utf-8") as f:
        source = f.read()
    imported = _imported_module_names(source)
    offenders = [name for name in imported if name == "db" or name.startswith("db.")]
    assert not offenders, f"{os.path.basename(path)} が db を import している: {offenders}"


def _method_source(class_node, name):
    for node in class_node.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} が見つからない")


def _difftool_class():
    path = os.path.join(_PROJECT_ROOT, "difftool.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "GitDiffApp":
            return node
    raise AssertionError("GitDiffApp が見つからない")


def test_状態管理に登録したウィジェットが実在する():
    """
    _register_state_widgets() が参照する self.<name> が
    _create_widgets() で実際に生成されていることを確認する。

    画面を起動せずにウィジェット名のタイプミスを検出するためのテスト。
    （_apply_state は実行状態のたびに全ウィジェットを触るため、
      名前を間違えると実行時に初めて AttributeError になる）
    """
    cls = _difftool_class()

    created = set()
    for node in ast.walk(_method_source(cls, "_create_widgets")):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                ):
                    created.add(target.attr)

    referenced = set()
    register = _method_source(cls, "_register_state_widgets")
    for node in ast.walk(register):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        ):
            referenced.add(node.attr)
    # 登録先そのもの（代入対象）は除外する
    for node in ast.walk(register):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute):
                    referenced.discard(target.attr)

    missing = sorted(referenced - created)
    assert not missing, f"_create_widgets で生成されていないウィジェット: {missing}"
    assert len(referenced) >= 15, "登録ウィジェットが少なすぎる（登録漏れの疑い）"


def test_apply_stateが全ての登録グループを反映する():
    """
    _apply_state() が _register_state_widgets() で定義した
    グループをすべて参照していることを確認する（反映漏れの検出）。
    """
    cls = _difftool_class()
    groups = set()
    for node in ast.walk(_method_source(cls, "_register_state_widgets")):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr.endswith(
                    "_widgets"
                ):
                    groups.add(target.attr)

    applied = {
        node.attr
        for node in ast.walk(_method_source(cls, "_apply_state"))
        if isinstance(node, ast.Attribute) and node.attr.endswith("_widgets")
    }
    assert groups, "ウィジェットグループが定義されていない"
    assert groups == applied, f"_apply_state が反映していないグループ: {groups - applied}"


def test_実行状態の初期化がデータ初期化と分離されている():
    """
    実行状態の初期化を _data_init() に置くと、
    ワークスペース切り替え(load_settings)時に実行状態が
    待機中へ戻され、ワーカーが動いているのに操作可能な画面になる。
    """
    cls = _difftool_class()
    data_init = ast.unparse(_method_source(cls, "_data_init"))
    for name in ["self.state", "cancel_event", "worker_thread", "_apply_state"]:
        assert name not in data_init, (
            f"_data_init に実行状態の初期化({name})が含まれている。"
            " _init_run_state に置くこと。"
        )
    run_init = ast.unparse(_method_source(cls, "_init_run_state"))
    assert "self.state" in run_init
    assert "cancel_event" in run_init


def test_difftoolはgitをsubprocessで直接呼ばない():
    """
    git 呼び出しは core/git_service.py に集約する。

    Phase 1 で移行したのは差分抽出とコピー処理のみ。
    以下の5箇所は Phase 3 / Phase 4 で移行するため、
    現時点の残存数を上限として固定し、新たな直接呼び出しが増えないようにする。

      - update_branches              : git branch          (Phase 3)
      - update_commits               : git log             (Phase 3)
      - checkout_and_copy            : git switch          (Phase 3 で削除予定)
      - _get_current_branch          : git branch --contains (Phase 3)
      - _get_remote_repository_name  : git remote          (Phase 4)
    """
    path = os.path.join(_PROJECT_ROOT, "difftool.py")
    with open(path, encoding="utf-8") as f:
        source = f.read()
    direct_calls = source.count('"git"')
    assert direct_calls <= 5, (
        f"difftool.py 内の git 直接呼び出しが {direct_calls} 箇所ある。"
        " 新規の git 呼び出しは core/git_service.py に追加すること。"
    )
