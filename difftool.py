# -*- coding: utf-8 -*-
import threading
import queue
import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk, scrolledtext
from datetime import datetime
import db.db_workspaces as dbws
import db.db_branches as dbbr
import db.db_commits as dbco
import db.db_user_settings as dbus
import db.db_excluded_path as dbexp
from modal import user_settings_modal
import modal.ws_modal as ws_modal
import modal.copy_ignore_list_modal as copy_ignore_list_modal
import const
from core import run_state
from core.confirm import ConfirmRequest
from core.git_service import GitService
from core.job import (
    OUTCOME_COMPLETED,
    OUTCOME_ERROR,
    DiffCopyJob,
    FinishedEvent,
    LogEvent,
    safe_dir_name,
)
from core.run_state import Action, RunState

#: リモートが複数ある場合に優先するリモート名
DEFAULT_REMOTE = "origin"

# ワーカーの死亡を検知してから待機状態に戻すまでの猶予（update_logの呼び出し回数）
# 終了イベントがui_queueに積まれている途中を誤検知しないための猶予。
DEAD_WORKER_GRACE_TICKS = 5

# コールバック定数
CALLBACK_SELECTED_WS = "selected_ws"
CALLBACK_UNSELECTED_WS = "unselected_ws"
CALLBACK_SET_WS = "set_ws"
CALLBACK_UNSET_WS = "unset_ws"
CALLBACK_SET_US = "set_us"
CALLBACK_UNSET_US = "unset_us"

# 比較方法定数
SELECT_DIFF_BRANCH = 0
SELECT_DIFF_COMMIT = 1
SELECT_DIFF_PRECOMMIT = 2

class MenuEntry:
    """
    メニュー項目を「config(state=...) を持つウィジェット」として扱う薄いラッパ

    tk.Menu の項目は widget.config ではなく menu.entryconfig で切り替えるため、
    そのままでは _apply_state の一括処理に載せられない。
    ここで形を揃えて、活性状態の書き換えを1箇所に保つ。
    """

    def __init__(self, menu, index, name=""):
        self.menu = menu
        self.index = index
        self.name = name

    def config(self, **kwargs):
        if "state" in kwargs:
            self.menu.entryconfig(self.index, state=kwargs["state"])


class GitDiffApp(tk.Tk):
    def __init__(self):
        self.root = super()
        super().__init__()
        # self.root = root
        self.title(f"{const.APP_NAME}")
        # キュー（ログや進行状況をスレッドから受け取る）
        self.log_queue = queue.Queue()
        # キュー（ワーカースレッドからの画面更新依頼を受け取る）
        self.ui_queue = queue.Queue()
        # ウィジットの生成
        self._create_widgets()
        # 実行状態の初期化（データ初期化より先に行う）
        self._init_run_state()
        # データ初期化
        self._data_init()
        # ワークスペース選択モーダルの表示
        self.default_ws = ""
        db = dbus.DbUserSettings()
        if db.exists_user_setting_info(const.US_KEY_DEFAULT_WS):
            self.default_ws = db.get_user_setting(const.US_KEY_DEFAULT_WS)
        if self.default_ws == "":
            self.show_select_workspace_modal()
        else:
            self.ws_name = self.default_ws
            self.load_settings()

        self.progress_queue = queue.Queue()
        # 定期的にログをチェック
        self.after(100, self.update_log)

    def _data_init(self):
        """
        各種変数の初期化
        """
        self.repo_path = ""
        self.output_path = ""
        self.diff_dir = ""
        self.ws_name = ""
        self.branch1_combo.set("")
        self.branch2_combo.set("")

    def _init_run_state(self):
        """
        実行状態の初期化

        _data_init() とは分けている。
        _data_init() はワークスペース切り替え時(load_settings)にも呼ばれるため、
        ここに実行状態を置くと、実行中にワークスペースを切り替えたときに
        状態が待機中に戻され、ワーカーが動いているのに
        操作可能な画面になってしまう。
        """
        # 実行状態の正本。書き換えるのはUIスレッドの_transition()だけ。
        self.state = RunState.IDLE
        # 一時停止処理のためのイベント（セットされている間は処理が進む）
        self.paused = threading.Event()
        self.paused.set()
        # 中断要求。ワーカースレッドは読み取り専用で参照する。
        self.cancel_event = threading.Event()
        # 実行中のワーカースレッド（ウォッチドッグで生存を監視する）
        self.worker_thread = None
        # ワーカーが死んでいると判定した連続回数
        self._dead_worker_ticks = 0
        self._apply_state(self.state)

    def load_settings(self):
        """
        設定の読み込み
        """
        # 読み込む前にいったん初期化
        self._data_init()

        # データベースの各インスタンスを生成する
        dbb = dbbr.DbBranch()
        dbc = dbco.DbCommit()
        dbw = dbws.DbWorkspace()
        dbu = dbus.DbUserSettings()

        self.ws_name = dbu.get_user_setting(dbws.KEY_WORKSPACE)
        if self.ws_name != "":
            # ワークスペース名をキーにブランチ情報を取得する
            branches = dbb.get_branches(self.ws_name)
            # ブランチ情報をコンボボックスにセットする
            self.branch1_combo["values"] = branches
            self.branch2_combo["values"] = branches
            # ワークスペース名をキーにコミット情報を取得する
            commits = dbc.get_commits(self.ws_name)
            # コミット情報をコンボボックスにセットする
            self.commit1_combo["values"] = commits
            self.commit2_combo["values"] = commits

            ws_info = dbw.get_workspace_settings(self.ws_name)
            # gitフォルダ情報
            self.repo_path = ws_info[dbws.KEY_REPO_PATH]
            self.git_folder_entry.delete(0, tk.END)
            if self.repo_path:
                self.git_folder_entry.insert(0, self.repo_path)
            # 出力フォルダ情報
            self.output_path = ws_info[dbws.KEY_OUTPUT_PATH]
            self.output_folder_entry.delete(0, tk.END)
            if self.output_path:
                self.output_folder_entry.insert(0, self.output_path)

            self.title(f"{const.APP_NAME}(Ver.{const.VERSION}):[{self.ws_name}]")

    def save_settings(self):
        """
        ワークスペース設定を保存する
        """
        dbw = dbws.DbWorkspace()
        dbw.update_or_insert_workspace_settings(
            self.ws_name, self.repo_path, self.output_path
        )

    def _create_widgets(self):
        """
        ウィジットを生成する
        """
        # Gitフォルダフレーム
        frmSelectGitFolder = tk.Frame(self)
        frmSelectGitFolder.pack(fill=tk.X, expand=False)
        labelSelectGitFolder = tk.Label(frmSelectGitFolder, text="Gitフォルダ:", width=12)
        labelSelectGitFolder.pack(side=tk.LEFT, anchor=tk.W, padx=5, pady=2)
        self.git_folder_entry = tk.Entry(frmSelectGitFolder, width=76)
        self.git_folder_entry.pack(side=tk.LEFT, padx=5, pady=2)
        self.select_git_folder_button = tk.Button(
            frmSelectGitFolder, text="選択", command=self.select_git_folder, width=10
        )
        self.select_git_folder_button.pack(side=tk.RIGHT, padx=5, pady=2)
        
        # 出力フォルダフレーム
        frmSelectOutputFolder = tk.Frame(self)
        frmSelectOutputFolder.pack(fill=tk.X, expand=False)
        labelOutputFolder = tk.Label(frmSelectOutputFolder, text="出力フォルダ:", width=12)
        labelOutputFolder.pack(side=tk.LEFT, anchor=tk.W, padx=5, pady=2)
        self.output_folder_entry = tk.Entry(frmSelectOutputFolder, width=76)
        self.output_folder_entry.pack(side=tk.LEFT, padx=5, pady=2)
        self.select_output_folder_button = tk.Button(
            frmSelectOutputFolder, text="選択", command=self.select_output_folder, width=10
        )
        self.select_output_folder_button.pack(side=tk.RIGHT, padx=5, pady=2)
        
        # ブランチ情報フレーム
        frmBranchInfo = tk.Frame(self)
        frmBranchInfo.pack(fill=tk.X, expand=False)

        tk.Label(frmBranchInfo, text="ブランチ情報:", width=12).pack(side=tk.LEFT, anchor=tk.NW, padx=5, pady=3)
        
        frmBranchInfoInner = tk.Frame(frmBranchInfo)
        frmBranchInfoInner.pack(side=tk.LEFT, padx=0, pady=0)
        
        frmBranchInfo1Inner = tk.Frame(frmBranchInfoInner)
        frmBranchInfo1Inner.pack(side=tk.TOP, padx=0, pady=0)
        self.branch1_combo = ttk.Combobox(frmBranchInfo1Inner, width=62)
        self.branch1_combo.pack(side=tk.LEFT, padx=5, pady=2)
        self.remote_branch_var1 = tk.BooleanVar()
        self.remote_branch_var1.set(False)
        self.remote_branch1_check = tk.Checkbutton(
            frmBranchInfoInner, text="リモート", variable=self.remote_branch_var1
        )
        self.remote_branch1_check.pack(side=tk.LEFT, after=self.branch1_combo, padx=5, pady=2)

        frmBranchInfo2Inner = tk.Frame(frmBranchInfoInner)
        frmBranchInfo2Inner.pack(side=tk.TOP, padx=0, pady=0)
        self.branch2_combo = ttk.Combobox(frmBranchInfo2Inner, width=62)
        self.branch2_combo.pack(side=tk.LEFT, padx=5, pady=2)
        self.remote_branch_var2 = tk.BooleanVar()
        self.remote_branch_var2.set(False)
        self.remote_branch2_check = tk.Checkbutton(
            frmBranchInfoInner, text="リモート", variable=self.remote_branch_var2
        )
        self.remote_branch2_check.pack(side=tk.LEFT, after=self.branch2_combo, padx=5, pady=2)
        self.update_branch_button = tk.Button(
            frmBranchInfo, text="ブランチ更新", command=self.update_branches, height=2, width=10
        )
        self.update_branch_button.pack(side=tk.RIGHT, padx=5, pady=2)

        # コミット情報フレーム
        frmCommitInfo = tk.Frame(self)
        frmCommitInfo.pack(fill=tk.X, expand=False)
        tk.Label(frmCommitInfo, text="コミット情報:", width=12).pack(side=tk.LEFT, anchor=tk.NW, padx=5, pady=3)
        frmCommitInfoInner = tk.Frame(frmCommitInfo)
        frmCommitInfoInner.pack(side=tk.LEFT, padx=0, pady=0)
        self.commit1_combo = ttk.Combobox(frmCommitInfoInner, width=74)
        self.commit1_combo.pack(side=tk.TOP, padx=5, pady=2)
        self.commit2_combo = ttk.Combobox(frmCommitInfoInner, width=74)
        self.commit2_combo.pack(side=tk.TOP, padx=5, pady=2)
        self.update_commit_button = tk.Button(
            frmCommitInfo, text="コミット更新", command=self.update_commits, height=2, width=10
        )
        self.update_commit_button.pack(side=tk.RIGHT, padx=5, pady=2)

        # 比較方法選択フレーム
        frmSelectCompareWay = tk.Frame(self)
        frmSelectCompareWay.pack(fill=tk.X, expand=False)
        tk.Label(frmSelectCompareWay, text="比較方法:", width=12).pack(side=tk.LEFT, anchor=tk.W, padx=5, pady=2)
        self.diff_radio_value = tk.IntVar(value=SELECT_DIFF_BRANCH)
        self.branch_radio = ttk.Radiobutton(
            frmSelectCompareWay,
            text="ブランチ間比較",
            value=SELECT_DIFF_BRANCH,
            variable=self.diff_radio_value,
        )
        self.branch_radio.pack(side=tk.LEFT, padx=5, pady=2)
        self.commit_radio = ttk.Radiobutton(
            frmSelectCompareWay,
            text="コミット間比較",
            value=SELECT_DIFF_COMMIT,
            variable=self.diff_radio_value,
        )
        self.commit_radio.pack(side=tk.LEFT, padx=5, pady=2)
        self.uncommitted_radio = ttk.Radiobutton(
            frmSelectCompareWay,
            text="未コミット比較",
            value=SELECT_DIFF_PRECOMMIT,
            variable=self.diff_radio_value,
        )
        self.uncommitted_radio.pack(side=tk.LEFT, padx=5, pady=2)

        # 実行ボタンフレーム
        frmExecuteButtons = tk.Frame(self)
        frmExecuteButtons.pack(fill=tk.X, expand=False)
        self.execute_button = tk.Button(
            frmExecuteButtons, text="実行", command=self.execute, width=10
        )
        self.execute_button.pack(side=tk.RIGHT, padx=5, pady=2)
        self.stop_button = tk.Button(
            frmExecuteButtons, text="中断", command=self.stop, width=10
        )
        self.stop_button.pack(side=tk.RIGHT, padx=(5,20), pady=2)
        # 一時停止と再開は1つのボタンでトグルする
        self.pause_button = tk.Button(
            frmExecuteButtons, text=const.BUTTON_PAUSE, command=self.toggle_pause, width=10
        )
        self.pause_button.pack(side=tk.RIGHT, padx=5, pady=2)

        frmLogArea = tk.Frame(self)
        frmLogArea.pack(fill=tk.BOTH, expand=True)
        # ログ表示（リアルタイム追記用）
        self.log_text = scrolledtext.ScrolledText(frmLogArea, height=20, state="disabled")
        self.log_text.pack(fill=tk.BOTH, expand=True, padx=5, pady=2)

        # ログ操作ボタンフレーム
        frmLogButtons = tk.Frame(self)
        frmLogButtons.pack(fill=tk.X, expand=False, pady=5)
        self.show_result_button = tk.Button(
            frmLogButtons, text="結果を開く", command=self.open_result, width=10
        )
        self.show_result_button.pack(side=tk.LEFT, padx=5, pady=2)
        self.clear_log_button = tk.Button(
            frmLogButtons, text="ログクリア", command=self.clear_log, width=10
        )
        self.clear_log_button.pack(side=tk.RIGHT, padx=5, pady=2)
        self.save_log_button = tk.Button(
            frmLogButtons, text="ログ保存", command=self.save_log, width=10
        )
        self.save_log_button.pack(side=tk.RIGHT, padx=5, pady=2)

        # メニューの設定
        self.create_menus()

        # ウィンドウサイズ変更抑止
        self.resizable(0, 0)
        # ウィンドウサイズと位置の設定
        self.geometry(f"+{const.MAIN_GEO['x']}+{const.MAIN_GEO['y']}")

        self._register_state_widgets()

    def _register_state_widgets(self):
        """
        実行状態に応じて活性/非活性を切り替えるウィジェットを登録する

        core.run_state.StateView の項目名と対応させている。
        """
        # Gitフォルダ・出力フォルダ・ブランチ・コミット・比較方法
        self._settings_widgets = (
            self.git_folder_entry,
            self.select_git_folder_button,
            self.output_folder_entry,
            self.select_output_folder_button,
            self.branch1_combo,
            self.branch2_combo,
            self.update_branch_button,
            self.commit1_combo,
            self.commit2_combo,
            self.update_commit_button,
            self.branch_radio,
            self.commit_radio,
            self.uncommitted_radio,
        ) + tuple(self._menu_state_widgets)
        self._execute_widgets = (self.execute_button,)
        self._log_tool_widgets = (
            self.show_result_button,
            self.clear_log_button,
            self.save_log_button,
        )
        self._pause_widgets = (self.pause_button,)
        self._stop_widgets = (self.stop_button,)


    def create_menus(self):
        """
        メニューの設定
        """
        self.menubar = tk.Menu(self)
        self.config(menu=self.menubar)
        self.setting_menu = tk.Menu(self.menubar, tearoff=False)
        self.menubar.add_cascade(label="設定", menu=self.setting_menu)
        # ワークスペースメニュ
        workspace_menu = tk.Menu(self.setting_menu, tearoff=False)
        self.setting_menu.add_cascade(label=const.TITLE_WORKSPACE, menu=workspace_menu)
        # メニュにアクションを追加
        # 追加直後に位置を控える（ラベル指定だとパターン解釈される恐れがある）
        workspace_menu.add_command(
            label=f"{const.TITLE_SELECT_WORKSPACE}",
            command=self.show_select_workspace_modal,
        )
        select_ws_entry = MenuEntry(
            workspace_menu, workspace_menu.index("end"), const.TITLE_SELECT_WORKSPACE
        )
        workspace_menu.add_command(
            label=f"{const.TITLE_EXCLUDE_SETTING}",
            command=self.show_copy_ignore_list_setting_modal,
        )
        exclude_entry = MenuEntry(
            workspace_menu, workspace_menu.index("end"), const.TITLE_EXCLUDE_SETTING
        )
        self.setting_menu.add_command(
            label=f"{const.TITLE_USER_SETTINGS}",
            command=self.show_user_settings_modal,
        )
        user_settings_entry = MenuEntry(
            self.setting_menu, self.setting_menu.index("end"), const.TITLE_USER_SETTINGS
        )
        # 実行中は設定を変更させない（#21）
        self._menu_state_widgets = (
            select_ws_entry,
            exclude_entry,
            user_settings_entry,
        )

    def _apply_state(self, state):
        """
        実行状態を画面に一括反映する（UIスレッド専用）

        ウィジェットの活性状態を書き換えるのはこのメソッドだけ。
        0.3.2 では _set_execute_status / _set_waiting_status が
        20個以上のウィジェットを順番にconfigしていたため、
        途中で1つでも例外が出ると残りが非活性のまま取り残されていた。
        ここでは1つの失敗が他に波及しないよう個別に捕捉する。

        Args:
            state (RunState): 反映する状態
        """
        view = run_state.view_for(state)
        groups = (
            (self._settings_widgets, view.settings),
            (self._execute_widgets, view.execute),
            (self._log_tool_widgets, view.log_tools),
            (self._pause_widgets, view.pause),
            (self._stop_widgets, view.stop),
        )
        for widgets, enabled in groups:
            target = tk.NORMAL if enabled else tk.DISABLED
            for widget in widgets:
                try:
                    widget.config(state=target)
                except Exception as e:
                    self.log_queue.put(f"画面更新エラー: {e}")
        label = const.BUTTON_RESUME if view.show_resume_label else const.BUTTON_PAUSE
        try:
            self.pause_button.config(text=label)
        except Exception as e:
            self.log_queue.put(f"画面更新エラー: {e}")

    def _transition(self, action, log_message=None):
        """
        実行状態を遷移させ、画面に反映する（UIスレッド専用）

        許可されていない操作は何もせずFalseを返す（例外にしない）。

        Args:
            action (Action): 操作
            log_message (str | None): 遷移できた場合に出力するログ

        Returns:
            bool: 遷移したかどうか
        """
        next_state = run_state.next_state(self.state, action)
        if next_state is None:
            return False
        self.state = next_state
        self._apply_state(next_state)
        if log_message:
            self.log_queue.put(log_message)
        return True

    def _reject_if_busy(self):
        """
        処理中なら知らせて拒否する（UIスレッド専用）

        メニュー項目は _apply_state で非活性になるが、
        呼び出し経路が増えたときの保険としてここでも確認する。

        Returns:
            bool: 処理中で拒否した場合 True
        """
        if run_state.is_busy(self.state):
            messagebox.showinfo("情報", "現在処理中です。しばらくお待ちください。")
            return True
        return False

    def show_select_workspace_modal(self):
        """
        ワークスペース選択モーダルを開く
        """
        if self._reject_if_busy():
            return
        x_origin = self.winfo_x() if self.winfo_x() > 0 else const.MAIN_GEO['x']
        y_origin = self.winfo_y() if self.winfo_y() > 0 else const.MAIN_GEO['y']
        xpos = x_origin + const.MAIN_GEO['width'] // 2 - const.WS_GEO['width'] // 2
        ypos = y_origin + const.MAIN_GEO['height'] // 2 - const.WS_GEO['height'] // 2
        self.ws_modal = ws_modal.SelectWorkspaceModal(self, self.after_ws_modal, xpos, ypos)

    def show_copy_ignore_list_setting_modal(self):
        """
        コピー対象外パス設定モーダルを開く
        """
        if self._reject_if_busy():
            return
        x_origin = self.winfo_x() if self.winfo_x() > 0 else const.MAIN_GEO['x']
        y_origin = self.winfo_y() if self.winfo_y() > 0 else const.MAIN_GEO['y']
        xpos = x_origin + const.MAIN_GEO['width'] // 2 - const.EXC_GEO['width'] // 2
        ypos = y_origin + const.MAIN_GEO['height'] // 2 - const.EXC_GEO['height'] // 2
        self.exclude_modal = copy_ignore_list_modal.SettingCopyIgnoreListModal(self, self.after_copy_ignore_list_setting_modal, xpos, ypos)

    def show_user_settings_modal(self):
        """
        ユーザー設定モーダルを開く
        """
        if self._reject_if_busy():
            return
        x_origin = self.winfo_x() if self.winfo_x() > 0 else const.MAIN_GEO['x']
        y_origin = self.winfo_y() if self.winfo_y() > 0 else const.MAIN_GEO['y']
        xpos = x_origin + const.MAIN_GEO['width'] // 2 - const.US_GEO['width'] // 2
        ypos = y_origin + const.MAIN_GEO['height'] // 2 - const.US_GEO['height'] // 2
        self.user_modal = user_settings_modal.UserSettingsModal(self, self.after_user_modal,xpos, ypos)
        
    def after_ws_modal(self, value):
        """
        ワークスペース選択モーダルコールバック
        """
        if value == CALLBACK_SELECTED_WS:
            self.load_settings()
        if value == CALLBACK_UNSELECTED_WS:
            if self.ws_name == "":
                self.destroy()

    def after_copy_ignore_list_setting_modal(self, value):
        """
        コピー対象外パス設定モーダルコールバック
        """
        if value == CALLBACK_SET_WS:
            self.log_queue.put(f"インフォ - :除外パス設定完了")
        if value == CALLBACK_UNSET_WS:
            self.log_queue.put(f"インフォ - :除外パス設定キャンセル")

    def after_user_modal(self, value):
        """
        ユーザー設定モーダルコールバック
        """
        if value == CALLBACK_SET_US:
            self.log_queue.put(f"インフォ - :ユーザー設定完了")
        if value == CALLBACK_UNSET_US:
            self.log_queue.put(f"インフォ - :ユーザー設定キャンセル")

    def log(self, message):
        """
        UIスレッドからログ書き込み
        """
        self.log_text.config(state="normal")
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.yview(tk.END)
        self.log_text.config(state="disabled")
        self.log_text.update_idletasks()

    def update_log(self):
        """
        スレッドからのメッセージを処理
        """
        while not self.log_queue.empty():
            message = self.log_queue.get()
            self.log(message)
        # ワーカースレッドからの通知をメインスレッドで処理する
        while not self.ui_queue.empty():
            item = self.ui_queue.get()
            try:
                self._handle_worker_event(item)
            except Exception as e:
                self.log(f"画面更新エラー: {e}")
        # ワーカーが終了イベントを残さず死んでいないかを監視する
        self._watch_worker()
        self.after(100, self.update_log)

    def _handle_worker_event(self, item):
        """
        ワーカースレッドからの通知を1件処理する（UIスレッド専用）

        Args:
            item: LogEvent / ConfirmRequest / FinishedEvent / 呼び出し可能オブジェクト
        """
        if isinstance(item, LogEvent):
            self.log(item.message)
        elif isinstance(item, ConfirmRequest):
            self._handle_confirm_request(item)
        elif isinstance(item, FinishedEvent):
            self._after_execution(item.outcome)
        elif callable(item):
            item()
        else:
            self.log(f"不明な通知を受け取りました: {item!r}")

    def _handle_confirm_request(self, request):
        """
        ワーカースレッドからの確認要求に応答する（UIスレッド専用）

        ダイアログの表示で例外が出てもワーカーを必ず解放する。
        （解放し忘れるとワーカーが応答待ちのまま残り、
          画面が実行中の状態で固着する）

        Args:
            request (ConfirmRequest): 確認要求
        """
        answer = request.default
        try:
            answer = messagebox.askyesno("確認", request.message)
        finally:
            request.answer(answer)

    def _watch_worker(self):
        """
        ワーカースレッドの生存を監視し、異常終了していれば待機状態に戻す

        0.3.2 ではワーカーが _finish_execution() に到達せずに終了すると
        全ボタンが非活性のまま固着し、アプリが操作不能になっていた。
        終了イベントの取りこぼしに対する保険としてここで強制的に復帰させる。
        """
        if self.state is RunState.IDLE:
            self._dead_worker_ticks = 0
            return
        thread = self.worker_thread
        if thread is not None and thread.is_alive():
            self._dead_worker_ticks = 0
            return
        # 終了イベントがui_queueに積まれている最中を誤検知しないよう猶予を置く
        self._dead_worker_ticks += 1
        if self._dead_worker_ticks < DEAD_WORKER_GRACE_TICKS:
            return
        self._dead_worker_ticks = 0
        self.log_queue.put("ワーカースレッドが終了処理を残さず終了したため、待機状態に戻します")
        self._transition(Action.FINISH)

    def select_git_folder(self):
        """
        gitディレクトリを選択する
        """
        path = filedialog.askdirectory(initialdir=self.repo_path or os.getcwd())
        if path and os.path.isdir(os.path.join(path, ".git")):
            self.repo_path = path
            self.git_folder_entry.delete(0, tk.END)
            self.git_folder_entry.insert(0, path)
        else:
            messagebox.showerror("エラー", ".gitが見つかりません")

    def select_output_folder(self):
        """
        出力先ディレクトリを選択する
        """
        path = filedialog.askdirectory(initialdir=self.output_path or os.getcwd())
        if path:
            self.output_path = path
            self.output_folder_entry.delete(0, tk.END)
            self.output_folder_entry.insert(0, path)

    def _start_update(self, target, *args):
        """
        一覧更新をワーカースレッドで開始する（UIスレッド専用）

        大きなリポジトリではgitの実行に時間がかかり、
        UIスレッドで同期実行するとウィンドウが固まるため別スレッドにする。
        実行中は UPDATING 状態になり、実行ボタンとの二重起動を防ぐ。

        Args:
            target (callable): ワーカー関数
            *args: ワーカー関数の引数

        Returns:
            bool: 開始できたかどうか
        """
        if run_state.is_busy(self.state):
            messagebox.showinfo("情報", "現在処理中です。しばらくお待ちください。")
            return False
        if not self.repo_path:
            messagebox.showerror("エラー", "Gitフォルダを選択してください")
            return False
        self.cancel_event.clear()
        self.paused.set()
        self._dead_worker_ticks = 0
        # 遷移が拒否されたらワーカーを起こさない（画面の状態と実体をずらさない）
        if not self._transition(Action.UPDATE):
            return False
        self.worker_thread = threading.Thread(target=target, args=args, daemon=True)
        self.worker_thread.start()
        return True

    def _finish_update(self):
        """一覧更新の終了処理（UIスレッド専用）"""
        self.paused.set()
        self._transition(Action.FINISH)

    def update_branches(self):
        """
        ブランチ情報の更新
        git branchコマンドで取得し、DBに保存する
        """
        self._start_update(self._update_branches_worker, self.repo_path, self.ws_name)

    def _update_branches_worker(self, repo_path, ws_name):
        """ブランチ一覧の取得とDB保存（ワーカースレッド）"""
        try:
            branches = GitService(repo_path).list_branches()
            if self.cancel_event.is_set():
                self.ui_queue.put(LogEvent("ブランチ一覧の更新を中断しました"))
                return
            dbbr.DbBranch().update_branches(ws_name, branches)
            self.ui_queue.put(lambda: self._set_branch_values(branches))
            self.ui_queue.put(LogEvent("ブランチ一覧を更新しました"))
        except Exception as e:
            self.ui_queue.put(LogEvent(f"ブランチ取得エラー: {e}"))
            self.ui_queue.put(self._show_error_later(e))
        finally:
            # 成功・中断・エラーのいずれでも必ず待機状態に戻す
            self.ui_queue.put(self._finish_update)

    def _set_branch_values(self, branches):
        """ブランチコンボボックスの候補を差し替える（UIスレッド専用）"""
        self.branch1_combo["values"] = branches
        self.branch2_combo["values"] = branches

    def update_commits(self):
        """
        コミット情報の更新
        git logコマンドで取得し、DBに保存する
        """
        self._start_update(
            self._update_commits_worker,
            self.repo_path,
            self.ws_name,
            self._build_commit_log_options(),
        )

    def _build_commit_log_options(self):
        """
        `git log` に渡すオプションを組み立てる

        ユーザー設定を参照するためUIスレッドで実行する。
        """
        db = dbus.DbUserSettings()
        options = []
        # マージコミット除外設定
        if db.exists_user_setting_info(const.US_KEY_MERGE_OPTION):
            merge_option = db.get_user_setting(const.US_KEY_MERGE_OPTION)
            if int(merge_option) == const.WITHOUT_MERGE_COMMITS:
                options.append("--no-merges")
            elif int(merge_option) == const.ONLY_MERGE_COMMITS:
                options.append("--merges")
        # 出力フォーマット(%h: ハッシュ, %cd: 日付, %s: サマリ, %an: 作者名)
        options.append("--pretty=format:%h|||%cd|||%s|||%an")
        # 日付のフォーマット(YYYY-MM-DD HH:MM:SS)
        options.append("--date=format:%Y-%m-%d %H:%M:%S")
        # 取得件数
        if db.exists_user_setting_info(const.US_KEY_COMMIT_NUM):
            options.append(f"-n {db.get_user_setting(const.US_KEY_COMMIT_NUM)}")
        else:
            options.append(f"-n {const.DIFF_FILE_NUM_LIMIT}")
        # 全ブランチ
        options.append("--all")
        return options

    def _update_commits_worker(self, repo_path, ws_name, options):
        """コミット一覧の取得とDB保存（ワーカースレッド）"""
        try:
            commit_lines = GitService(repo_path).commit_log(options)
            if self.cancel_event.is_set():
                self.ui_queue.put(LogEvent("コミット一覧の更新を中断しました"))
                return
            commits = [line.split("|||") for line in commit_lines]
            if not commits:
                self.ui_queue.put(
                    LogEvent(
                        "条件に合うコミットが存在しませんでした。ユーザ設定を確認してください。"
                    )
                )
                return
            db = dbco.DbCommit()
            db.update_commit_logs(ws_name, commits)
            stored = db.get_commits(ws_name)
            self.ui_queue.put(lambda: self._set_commit_values(stored))
            self.ui_queue.put(LogEvent("コミット一覧を更新しました"))
        except Exception as e:
            self.ui_queue.put(LogEvent(f"コミットログ取得エラー: {e}"))
            self.ui_queue.put(self._show_error_later(e))
        finally:
            # 成功・中断・エラーのいずれでも必ず待機状態に戻す
            self.ui_queue.put(self._finish_update)

    def _set_commit_values(self, commits):
        """コミットコンボボックスの候補を差し替える（UIスレッド専用）"""
        self.commit1_combo["values"] = commits
        self.commit2_combo["values"] = commits

    def _show_error_later(self, error):
        """
        エラーダイアログをUIスレッドで表示するための呼び出し可能オブジェクトを返す

        ワーカースレッドから messagebox を直接呼ぶと画面が固着するため、
        ui_queue 経由でUIスレッドに表示を依頼する。
        """
        message = str(error)
        return lambda: messagebox.showerror("エラー", message)

    def get_commits(self):
        db = dbco.DbCommit()
        commits = db.get_commits(self.ws_name)
        print(commits)

    def execute(self):
        """
        差分一覧と差分ファイル一式のコピー
        TODO: gitコマンドの実行ログを出力する
        TODO: gitコマンドの実行でエラーが発生したときのエラー処理を追加する
        """
        if run_state.is_busy(self.state):
            messagebox.showinfo("情報", "現在処理中です。しばらくお待ちください。")
            return

        # 前回の実行の名残を消してから実行中状態へ遷移する
        self.cancel_event.clear()
        self.paused.set()  # 一時停止解除
        self.worker_thread = None
        self._dead_worker_ticks = 0
        self._transition(Action.EXECUTE)

        try:
            self.repo_path = self.git_folder_entry.get()
            self.output_path = self.output_folder_entry.get()
            self.save_settings()
            branch1, branch2 = self.branch1_combo.get(), self.branch2_combo.get()
            commit1, commit2 = self.commit1_combo.get(), self.commit2_combo.get()

            if not os.path.isdir(self.repo_path):
                raise ValueError("Gitフォルダが無効です")
            if not os.path.isdir(os.path.join(self.repo_path, ".git")):
                raise ValueError(".gitが存在しません")
            if not os.path.isdir(self.output_path):
                raise ValueError("出力フォルダが無効です")
            diff_ways = self.diff_radio_value.get()
            if diff_ways == SELECT_DIFF_BRANCH:
                if branch1 == branch2 and self.remote_branch_var2.get() == self.remote_branch_var1.get():
                    raise ValueError("異なるブランチを選択してください")
            elif diff_ways == SELECT_DIFF_COMMIT:
                if commit1 == commit2:
                    raise ValueError("異なるコミットを選択してください")

            now = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.diff_dir = os.path.join(self.output_path, now)
            os.makedirs(self.diff_dir, exist_ok=True)

            if diff_ways == SELECT_DIFF_BRANCH:
                safe_branch1 = safe_dir_name(branch1)
                safe_branch2 = safe_dir_name(branch2)
                diff_file = os.path.join(
                    self.diff_dir, f"diff_{safe_branch1}_{safe_branch2}.txt"
                )
                use_remote1 = self.remote_branch_var1.get()
                use_remote2 = self.remote_branch_var2.get()
                remote = ""
                if use_remote1 or use_remote2:
                    remote = self._get_remote_repository_name()
                    if not remote:
                        raise ValueError("リモートリポジトリが登録されていません")
                diff1 = remote + "/" + branch1 if use_remote1 else branch1
                diff2 = remote + "/" + branch2 if use_remote2 else branch2
            elif diff_ways == SELECT_DIFF_COMMIT:
                safe_commit1 = commit1[:7].split()
                safe_commit2 = commit2[:7].split()
                diff1, diff2 = safe_commit1[0], safe_commit2[0]
                diff_file = os.path.join(self.diff_dir, f"diff_{diff1}_{diff2}.txt")
            elif diff_ways == SELECT_DIFF_PRECOMMIT:
                # diff1, diff2 = "HEAD", ""
                diff_file = os.path.join(self.diff_dir, f"diff_local_changed.txt")


            # 重い処理は別スレッドで実行する。
            # ジョブ側はUIに触らず、通知をui_queueに積むだけ。
            job = self._build_job(diff_file)
            if diff_ways != SELECT_DIFF_PRECOMMIT:
                self.worker_thread = threading.Thread(
                    target=job.run_revisions, args=(diff1, diff2), daemon=True
                )
            else:
                self.worker_thread = threading.Thread(
                    target=job.run_local, daemon=True
                )
            self.worker_thread.start()
        except Exception as e:
            # スレッド開始前のエラーはここで待機状態に戻す
            self.worker_thread = None
            self.paused.set()  # 一時停止解除
            self._transition(Action.FINISH)
            self.log(f"実行エラー: {e}")
            messagebox.showerror("エラー", str(e))

    def toggle_pause(self):
        """
        一時停止と再開の切り替え

        状態そのものを判定の根拠にする。
        （0.3.2 は paused イベントの状態から判定していたため、
          終了処理でイベントが解除されるとボタン表示と実体がずれた）
        """
        if self.state is RunState.RUNNING:
            self.pause()
        elif self.state is RunState.PAUSED:
            self.resume()

    def pause(self):
        """
        処理の一時停止
        """
        if self._transition(Action.PAUSE, "処理を一時停止しました"):
            self.paused.clear()

    def resume(self):
        """
        処理の再開
        """
        if self._transition(Action.RESUME, "処理を再開しました"):
            self.paused.set()

    def stop(self):
        """
        処理の中断

        中断要求を立てて、一時停止で待機中のワーカーを解放する。
        画面は中断受付状態(STOPPING)になり、
        ワーカーの終了後に待機状態(IDLE)へ戻る。
        """
        if self._transition(Action.STOP, "処理を中断しました"):
            self.cancel_event.set()
            self.paused.set()  # 一時停止解除（待機中のワーカーを解放する）

    def _after_execution(self, outcome):
        """
        実行終了後の処理（UIスレッドで実行する）

        中断・エラー・正常終了のいずれの場合も必ずここを通す。

        Args:
            outcome (str): OUTCOME_COMPLETED / OUTCOME_ABORTED / OUTCOME_ERROR
        """
        if outcome == OUTCOME_COMPLETED:
            self.log("完了しました")
            self.log(self.diff_dir)
        elif outcome == OUTCOME_ERROR:
            self.log("エラーが発生したため処理を終了しました")
        else:
            self.log("処理が中断されました")

        # ダイアログの前に待機状態へ戻す。
        # 後に置くと、ダイアログで例外が出たときに画面が固着する。
        self.paused.set()  # 一時停止の状態を残さない
        self._transition(Action.FINISH)
        if outcome != OUTCOME_COMPLETED:
            return
        if messagebox.askyesno(
            "完了", f"作業フォルダを開きますか？\n{self.diff_dir}"
        ):
            self.open_result()

    def _build_job(self, diff_file):
        """
        差分コピー処理（DiffCopyJob）を組み立てる

        除外パスと確認閾値はDBから読むため、UIスレッドでここで解決して渡す。
        （0.4.0 まではコピー処理がファイル1件ごとにDBへ問い合わせていた）

        Args:
            diff_file (str): 差分一覧ファイルのフルパス

        Returns:
            DiffCopyJob: ワーカースレッドで実行するジョブ
        """
        exclude_paths = list(dbexp.DbExcludedPath().get_excluded_paths(self.ws_name))
        exclude_paths += list(const.EXCEPT_PATH)

        db = dbus.DbUserSettings()
        # 既定値は「比較前アラートを表示する差分ファイル数閾値」。
        # 0.3.2 はコミット取得数の上限(DIFF_FILE_NUM_LIMIT)を誤って使っていた。
        limit = (
            db.get_user_setting(const.US_KEY_DIFF_FILE_NUM)
            if db.exists_user_setting_info(const.US_KEY_DIFF_FILE_NUM)
            else const.DIFF_FILE_CONFIRM_LINES
        )

        return DiffCopyJob(
            repo_path=self.repo_path,
            diff_dir=self.diff_dir,
            diff_file=diff_file,
            out_queue=self.ui_queue,
            cancel_event=self.cancel_event,
            pause_event=self.paused,
            exclude_paths=exclude_paths,
            confirm_limit=int(limit),
            local_dir_name=const.LOCAL_CHANGE,
        )

    def open_result(self):
        """
        最後の比較結果フォルダを開く

        0.4.1 までは条件の順序が誤っていて、
        パスが入っていれば存在確認をせずに os.startfile を呼んでいたため、
        フォルダを消したあとに押すと例外になっていた（#20）。
        また「まだ比較をしていません」の分岐には到達できなかった。
        """
        if not self.diff_dir:
            self.log("まだ比較をしていません")
            messagebox.showerror("エラー", "まだ比較をしていません")
            return
        if not os.path.isdir(self.diff_dir):
            self.log(f"出力ディレクトリが存在しません: {self.diff_dir}")
            messagebox.showerror(
                "エラー", f"出力ディレクトリが存在しません\npath:{self.diff_dir}"
            )
            return
        try:
            os.startfile(self.diff_dir)
        except Exception as e:
            self.log(f"フォルダを開けませんでした: {e}")
            messagebox.showerror("エラー", str(e))

    def clear_log(self):
        """
        実行ログのクリア
        """
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state="disabled")

    def save_log(self):
        """
        実行ログの保存
        """
        if not self.diff_dir:
            messagebox.showerror("エラー", "出力ディレクトリが未作成です")
            return
        if not os.path.isdir(self.diff_dir):
            messagebox.showerror(
                "エラー", f"出力ディレクトリが存在しません\npath:{self.diff_dir}"
            )
            return
        log_file = os.path.join(
            self.diff_dir, datetime.now().strftime("%Y%m%d%H%M%S") + ".log"
        )
        with open(log_file, "w", encoding="utf-8") as f:
            f.write(self.log_text.get("1.0", tk.END))
        self.log_queue.put(f"ログ出力: {log_file}")

    def _get_remote_repository_name(self):
        """
        リモートブランチ比較で使うリモート名を1つ返す

        0.4.1 までは `git remote` の出力を strip しただけだったため、
        リモートが複数あると "origin\nupstream" という文字列になり、
        "origin\nupstream/main" という解決できないリビジョン名を組み立てて
        比較が失敗していた（#19）。
        複数ある場合は origin を優先し、なければ先頭のリモートを使う。
        どれを使ったかはログに残す。

        Returns:
            str: リモート名。登録がなければ空文字

        Raises:
            Exception: git の実行に失敗した場合（呼び出し側で処理する）
        """
        names = GitService(self.repo_path).remote_names()
        if not names:
            return ""
        if len(names) == 1:
            return names[0]
        chosen = DEFAULT_REMOTE if DEFAULT_REMOTE in names else names[0]
        self.log_queue.put(
            f"リモートが複数あります（{', '.join(names)}）。{chosen} を使用します"
        )
        return chosen

if __name__ == "__main__":
    app = GitDiffApp()
    app.mainloop()
