# -*- coding: utf-8 -*-
import threading
import queue
import os
import shutil
import subprocess
import tkinter as tk
from tkinter import filedialog, messagebox, ttk, scrolledtext
from datetime import datetime
import re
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
from core.run_state import Action, RunState

# 実行結果
OUTCOME_COMPLETED = "completed"  # 正常終了
OUTCOME_ABORTED = "aborted"  # 中断
OUTCOME_ERROR = "error"  # エラー終了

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
        )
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
        workspace_menu.add_command(
            label=f"{const.TITLE_SELECT_WORKSPACE}",
            command=self.show_select_workspace_modal,
        )
        workspace_menu.add_command(
            label=f"{const.TITLE_EXCLUDE_SETTING}",
            command=self.show_copy_ignore_list_setting_modal,
        )
        self.setting_menu.add_command(
            label=f"{const.TITLE_USER_SETTINGS}",
            command=self.show_user_settings_modal,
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

    def show_select_workspace_modal(self):
        """
        ワークスペース選択モーダルを開く
        """
        x_origin = self.winfo_x() if self.winfo_x() > 0 else const.MAIN_GEO['x']
        y_origin = self.winfo_y() if self.winfo_y() > 0 else const.MAIN_GEO['y']
        xpos = x_origin + const.MAIN_GEO['width'] // 2 - const.WS_GEO['width'] // 2
        ypos = y_origin + const.MAIN_GEO['height'] // 2 - const.WS_GEO['height'] // 2
        self.ws_modal = ws_modal.SelectWorkspaceModal(self, self.after_ws_modal, xpos, ypos)

    def show_copy_ignore_list_setting_modal(self):
        """
        コピー対象外パス設定モーダルを開く
        """
        x_origin = self.winfo_x() if self.winfo_x() > 0 else const.MAIN_GEO['x']
        y_origin = self.winfo_y() if self.winfo_y() > 0 else const.MAIN_GEO['y']
        xpos = x_origin + const.MAIN_GEO['width'] // 2 - const.EXC_GEO['width'] // 2
        ypos = y_origin + const.MAIN_GEO['height'] // 2 - const.EXC_GEO['height'] // 2
        self.exclude_modal = copy_ignore_list_modal.SettingCopyIgnoreListModal(self, self.after_copy_ignore_list_setting_modal, xpos, ypos)

    def show_user_settings_modal(self):
        """
        ユーザー設定モーダルを開く
        """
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
        # ワーカースレッドから依頼された画面更新をメインスレッドで実行する
        while not self.ui_queue.empty():
            item = self.ui_queue.get()
            try:
                if isinstance(item, ConfirmRequest):
                    self._handle_confirm_request(item)
                else:
                    item()
            except Exception as e:
                self.log(f"画面更新エラー: {e}")
        # ワーカーが終了イベントを残さず死んでいないかを監視する
        self._watch_worker()
        self.after(100, self.update_log)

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

    def update_branches(self):
        """
        ブランチ情報の更新
        git branchコマンドで取得し、DBに保存する
        """
        if not self.repo_path:
            messagebox.showerror("エラー", "Gitフォルダを選択してください")
            return
        try:
            proc = subprocess.run(
                ["git", "branch"],
                cwd=self.repo_path,
                text=True,
                encoding="utf-8",
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or f"git branch failed (exit {proc.returncode})")
            result = proc.stdout
            branches = [
                line.strip().lstrip("* ").strip() for line in result.splitlines()
            ]
            self.branch1_combo["values"] = branches
            self.branch2_combo["values"] = branches
            db = dbbr.DbBranch()
            db.update_branches(self.ws_name, branches)
            self.log_queue.put("ブランチ一覧を更新しました")
        except Exception as e:
            messagebox.showerror("エラー", str(e))
            self.log_queue.put(f"ブランチ取得エラー: {e}")

    def update_commits(self):
        """
        コミット情報の更新
        git logコマンドで取得し、DBに保存する
        """
        if not self.repo_path:
            messagebox.showerror("エラー", "Gitフォルダを選択してください")
            return
        try:
            command = ["git", "log"]
            # マージコミット除外設定
            if dbus.DbUserSettings().exists_user_setting_info(const.US_KEY_MERGE_OPTION):
                merge_option = dbus.DbUserSettings().get_user_setting(const.US_KEY_MERGE_OPTION)
                if int(merge_option) == const.WITHOUT_MERGE_COMMITS:
                    command.append("--no-merges")
                elif int(merge_option) == const.ONLY_MERGE_COMMITS:
                    command.append("--merges")     
            # 出力フォーマット(%h: ハッシュ, %cd: 日付, %s: サマリ, %an: 作者名)
            foption = f"--pretty=format:%h|||%cd|||%s|||%an"
            command.append(foption)
            # 日付のフォーマット(YYYY-MM-DD HH:MM:SS)
            doption = f"--date=format:%Y-%m-%d %H:%M:%S"
            command.append(doption)
            # 取得件数
            noption = f"-n {dbus.DbUserSettings().get_user_setting(const.US_KEY_COMMIT_NUM)}" if dbus.DbUserSettings().exists_user_setting_info(const.US_KEY_COMMIT_NUM) else f"-n {const.DIFF_FILE_NUM_LIMIT}"
            command.append(noption)
            # 全ブランチ
            boption = f"--all"
            command.append(boption)

            # encodingオプションをつけないとエラーになる（cp932）
            result = subprocess.check_output(
                command,
                cwd=self.repo_path,
                text=True,
                encoding="utf-8",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            commit_lines = [line for line in result.splitlines()]
            commits = []
            for commit in commit_lines:
                commits.append(commit.split("|||"))

            if commits:
                db = dbco.DbCommit()
                db.update_commit_logs(self.ws_name, commits)
                result = db.get_commits(self.ws_name)
                self.commit1_combo["values"] = result
                self.commit2_combo["values"] = result
                self.log_queue.put("コミット一覧を更新しました")
            else:
                self.log_queue.put("条件に合うコミットが存在しませんでした。ユーザ設定を確認してください。")
        except Exception as e:
            messagebox.showerror("エラー", str(e))
            self.log_queue.put(f"コミットログ取得エラー: {e}")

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
                safe_branch1 = re.sub(r"[^\w.-]", "-", branch1)
                safe_branch2 = re.sub(r"[^\w.-]", "-", branch2)
                diff_file = os.path.join(
                    self.diff_dir, f"diff_{safe_branch1}_{safe_branch2}.txt"
                )
                remote = self._get_remote_repository_name()
                diff1 = remote + "/" + branch1 if self.remote_branch_var1.get() else branch1
                diff2 = remote + "/" + branch2 if self.remote_branch_var2.get() else branch2
            elif diff_ways == SELECT_DIFF_COMMIT:
                safe_commit1 = commit1[:7].split()
                safe_commit2 = commit2[:7].split()
                diff1, diff2 = safe_commit1[0], safe_commit2[0]
                diff_file = os.path.join(self.diff_dir, f"diff_{diff1}_{diff2}.txt")
            elif diff_ways == SELECT_DIFF_PRECOMMIT:
                # diff1, diff2 = "HEAD", ""
                diff_file = os.path.join(self.diff_dir, f"diff_local_changed.txt")


            # 重い処理は別スレッドで実行
            if diff_ways != SELECT_DIFF_PRECOMMIT:
                self.worker_thread = threading.Thread(
                    target=self._execute_worker,
                    args=(diff1, diff2, diff_file),
                    daemon=True,
                )
            else:
                self.worker_thread = threading.Thread(
                    target=self._execute_worker_local, args=(diff_file,), daemon=True
                )
            self.worker_thread.start()
        except Exception as e:
            # スレッド開始前のエラーはここで待機状態に戻す
            self.worker_thread = None
            self.paused.set()  # 一時停止解除
            self._transition(Action.FINISH)
            messagebox.showerror("エラー", str(e))
            self.log_queue.put(f"実行エラー: {e}")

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

    def _should_abort(self):
        """
        中断要求を確認し、一時停止中なら解除されるまで待つ（ワーカースレッド用）

        Returns:
            bool: 中断すべきなら True
        """
        if self.cancel_event.is_set():
            return True
        # 中断時はstop()がpausedをセットするため、ここで固まることはない
        self.paused.wait()
        return self.cancel_event.is_set()

    def _finish_execution(self, outcome):
        """
        実行終了時の共通処理
        中断・エラー・正常終了のいずれの場合も必ずここを通す
        ワーカースレッドから呼ばれるため、画面の更新はメインスレッドに依頼する

        Args:
            outcome (str): OUTCOME_COMPLETED / OUTCOME_ABORTED / OUTCOME_ERROR
        """
        self.paused.set()  # 一時停止の状態を残さない
        if outcome == OUTCOME_COMPLETED:
            self.log_queue.put("完了しました")
            self.log_queue.put(self.diff_dir)
        elif outcome == OUTCOME_ERROR:
            self.log_queue.put("エラーが発生したため処理を終了しました")
        else:
            self.log_queue.put("処理が中断されました")
        # tkinterはスレッドセーフではないため、画面の更新はメインスレッドに依頼する
        self.ui_queue.put(lambda: self._after_execution(outcome))

    def _after_execution(self, outcome):
        """
        実行終了後の画面更新（メインスレッドで実行する）

        Args:
            outcome (str): OUTCOME_COMPLETED / OUTCOME_ABORTED / OUTCOME_ERROR
        """
        # ダイアログの前に待機状態へ戻す。
        # 後に置くと、ダイアログで例外が出たときに画面が固着する。
        self._transition(Action.FINISH)
        if outcome != OUTCOME_COMPLETED:
            return
        if messagebox.askyesno(
            "完了", f"作業フォルダを開きますか？\n{self.diff_dir}"
        ):
            self.open_result()

    def _execute_worker(self, diff1, diff2, diff_file):
        outcome = OUTCOME_COMPLETED
        try:
            # 差分一覧ファイルを作成
            paths = GitService(self.repo_path).diff_name_only(diff1, diff2)
            self._write_diff_list(diff_file, paths)
            self.log_queue.put(f"差分ファイル出力: {diff_file}")

            # 差分ファイルの行数確認
            lines = self._get_file_lines(diff_file)
            if not self._confirm_get_diff_files(lines):
                outcome = OUTCOME_ABORTED
                return
            if self._should_abort():
                outcome = OUTCOME_ABORTED
                return
            # コミット1のコピー
            self.file_copy_from_commit(diff1, diff_file)
            # コミット2のコピー
            self.file_copy_from_commit(diff2, diff_file)
            if self.cancel_event.is_set():
                outcome = OUTCOME_ABORTED
        except Exception as e:
            outcome = OUTCOME_ERROR
            self.log_queue.put(f"実行エラー: {e}")
        finally:
            # 中断・エラー・正常終了のいずれの場合も必ず待機状態に戻す
            self._finish_execution(outcome)

    def _execute_worker_local(self, diff_file):
        """
        未コミットのローカル差分生成用
        """
        outcome = OUTCOME_COMPLETED
        try:
            # 差分一覧ファイルを作成
            files = GitService(self.repo_path).status_paths()
            self._write_diff_list(diff_file, files)

            self.log_queue.put(f"差分ファイル出力: {diff_file}")

            # 差分ファイルの行数確認
            lines = self._get_file_lines(diff_file)
            if not self._confirm_get_diff_files(lines):
                outcome = OUTCOME_ABORTED
                return
            if self._should_abort():
                outcome = OUTCOME_ABORTED
                return

            # HEADのコピー
            self.file_copy_from_commit("HEAD", diff_file)
            # ローカルのコピー
            self.file_copy_from_local(diff_file)
            if self.cancel_event.is_set():
                outcome = OUTCOME_ABORTED
        except Exception as e:
            outcome = OUTCOME_ERROR
            self.log_queue.put(f"実行エラー: {e}")
        finally:
            # 中断・エラー・正常終了のいずれの場合も必ず待機状態に戻す
            self._finish_execution(outcome)

    def file_copy_from_local(self, diff_file):
        """
        ローカルのファイルをそのままコピーする
        未コミットの変更をコピーするため
        """
        with open(diff_file, encoding="utf-8") as f:
            rel_paths = [line.strip() for line in f if line.strip()]
        dbex = dbexp.DbExcludedPath()
        exclude_path = dbex.get_excluded_paths(self.ws_name)
        exclude_path += const.EXCEPT_PATH
        for path in rel_paths:
            if self._should_abort():
                return
            # 除外対象はスキップ
            if any(ex in path for ex in exclude_path):
                self.log_queue.put(f"{const.LOCAL_CHANGE}: スキップ - :除外対象文字列含む({path})")
                continue
            from_path = os.path.join(self.repo_path, path)
            target_file = os.path.join(self.diff_dir, const.LOCAL_CHANGE, path)
            os.makedirs(os.path.dirname(target_file), exist_ok=True)
            try:
                if os.path.exists(from_path):
                    shutil.copy2(from_path, target_file)
                    self.log_queue.put(
                        f"{const.LOCAL_CHANGE}: コピー成功 - {from_path}"
                    )
                else:
                    self.log_queue.put(
                        f"{const.LOCAL_CHANGE}: スキップ - {from_path} (存在しません)"
                    )
            except Exception as e:
                self.log_queue.put(f"スキップ - エラー：{e}({from_path})")

    def file_copy_from_commit(self, commit, diff_file):
        """
        コミット済みの内容からファイルをコピー
        """
        git = GitService(self.repo_path)
        safe_branch = re.sub(r"[^\w.-]", "-", commit)
        branch_dir = os.path.join(self.diff_dir, safe_branch)
        os.makedirs(branch_dir, exist_ok=True)

        with open(diff_file, encoding="utf-8") as f:
            for line in f:
                if self._should_abort():
                    return
                rel_path = line.strip()
                if not rel_path:
                    continue
                dest = os.path.join(branch_dir, rel_path)

                dbex = dbexp.DbExcludedPath()
                exclude_path = dbex.get_excluded_paths(self.ws_name)
                exclude_path += const.EXCEPT_PATH
                # 除外対象はスキップ
                if any(ex in rel_path for ex in exclude_path):
                    self.log_queue.put(f"{commit}: スキップ - :除外対象文字列含む({rel_path})")
                    continue

                try:
                    if git.path_exists_in(commit, rel_path):
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        git.show_to_file(commit, rel_path, dest)
                        self.log_queue.put(f"{commit}: コピー成功 - {rel_path}")
                    else:
                        self.log_queue.put(
                            f"{commit}: スキップ - {rel_path} (存在しません)"
                        )
                except Exception as e:
                    self.log_queue.put(f"{commit}: コピー失敗 - {rel_path} ({e})")

    def checkout_and_copy(self, branch, diff_file):
        """
        ブランチを切り替えて差分ファイル記載のファイルをコピー
        deprecated : 現在はfile_copy_from_commitを使用
        しているため使用していない
        """
        safe_branch = re.sub(r"[^\w.-]", "-", branch)
        branch_dir = os.path.join(self.diff_dir, safe_branch)
        os.makedirs(branch_dir, exist_ok=True)

        subprocess.run(
            ["git", "switch", branch],
            cwd=self.repo_path,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        with open(diff_file, encoding="utf-8") as f:
            for line in f:
                rel_path = line.strip()
                src = os.path.join(self.repo_path, rel_path)
                dest = os.path.join(branch_dir, rel_path)
                try:
                    if os.path.exists(src):
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        shutil.copy2(src, dest)
                        self.log_queue.put(f"{branch}: コピー成功 - {rel_path}")
                    else:
                        self.log_queue.put(
                            f"{branch}: スキップ - {rel_path} (存在しません)"
                        )
                except Exception as e:
                    self.log_queue.put(f"{branch}: コピー失敗 - {rel_path} ({e})")

    def open_result(self):
        """
        最後の比較結果フォルダを開く
        """
        if self.diff_dir != "":
            os.startfile(self.diff_dir)
        elif not os.path.isdir(self.diff_dir):
            messagebox.showerror(
                "エラー", f"出力ディレクトリが存在しません\npath:{self.diff_dir}"
            )
            return
        else:
            self.log("まだ比較をしていません")
            messagebox.showerror("エラー", "まだ比較をしていません")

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

    def _get_current_branch(self):
        """
        現在のブランチを取得
        """
        ret = subprocess.run(
            ["git", "branch", "--contains"],
            cwd=self.repo_path,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        tmp = ret.stdout
        return tmp.strip(b"* \n").decode("utf-8")

    def _write_diff_list(self, diff_file, paths):
        """
        差分一覧ファイルを書き出す

        改行は LF で固定する。
        （newline未指定だとWindowsでLFがCRLFに変換され、
          従来 git の出力をそのままリダイレクトしていた
          ブランチ/コミット比較の出力と差異が出てしまう）

        Args:
            diff_file (str): 出力先のフルパス
            paths (list[str]): リポジトリルートからの相対パスのリスト
        """
        with open(diff_file, "w", encoding="utf-8", newline="\n") as df:
            for path in paths:
                df.write(path + "\n")

    def _get_file_lines(self, file_path):
        """
        gitコマンドで取得した差分ファイルの行数を取得

        差分一覧ファイルはUTF-8で書き出しているため、encodingを明示する。
        （未指定だとlocale(cp932)で読まれ、日本語パスを含む場合に
          UnicodeDecodeErrorになる）
        """
        with open(file_path, encoding="utf-8") as f:
            return sum(1 for _ in f)

    def _confirm_get_diff_files(self, lines):
        """
        差分ファイルの件数を確認し、処理を続行するか確認する

        ワーカースレッドから呼ばれる。
        tkinterはスレッドセーフではないため、ダイアログの表示はUIスレッドに依頼し、
        ここでは応答を待つだけにする。
        （0.3.2 はワーカースレッドから直接 messagebox を呼んでいたため、
          Tkのモーダル内でブロックして finally に到達せず、
          画面が全ボタン非活性のまま固着して操作不能になっていた）

        Args:
            lines (int): 差分ファイルの行数

        Returns:
            bool: 処理を続行する場合 True
        """
        db = dbus.DbUserSettings()
        # 既定値は「比較前アラートを表示する差分ファイル数閾値」であるべき。
        # 0.3.2 はコミット取得数の上限(DIFF_FILE_NUM_LIMIT)を誤って使っていた。
        limit = (
            db.get_user_setting(const.US_KEY_DIFF_FILE_NUM)
            if db.exists_user_setting_info(const.US_KEY_DIFF_FILE_NUM)
            else const.DIFF_FILE_CONFIRM_LINES
        )
        if lines < int(limit):
            return True

        request = ConfirmRequest(
            f"{lines}件の差分が見つかりました。処理を続行しますか？"
        )
        self.ui_queue.put(request)
        # 応答待ち中に中断された場合は待機を打ち切る（固着防止）
        answered, answer = request.wait(self.cancel_event)
        if not answered:
            return False
        return answer
    
    def _get_remote_repository_name(self):
        """
        リモートリポジトリ名を取得
        """
        try:
            result = subprocess.check_output(
                ["git", "remote"],
                cwd=self.repo_path,
                text=True,
                encoding="utf-8",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return result.strip()
        except Exception as e:
            messagebox.showerror("エラー", str(e))
            self.log_queue.put(f"リモートリポジトリ名取得エラー: {e}")
            return ""

if __name__ == "__main__":
    app = GitDiffApp()
    app.mainloop()
