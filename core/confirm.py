# -*- coding: utf-8 -*-
"""
ワーカースレッドからUIスレッドへ確認ダイアログの表示を依頼する仕組み。

tkinter に依存しない（ダイアログの表示自体はUI層が行う）。

== なぜこれが必要か ==

0.3.2 の _confirm_get_diff_files() はワーカースレッドから
messagebox.askyesno() を直接呼んでいた。tkinter はスレッドセーフではなく、
実測すると以下の2つが起きる。

  1. ワーカースレッドが Tk のモーダルループ内でブロックし続ける
     → finally の _finish_execution() に到達せず、
       画面が全ボタン非活性のまま固着してアプリが操作不能になる
  2. ユーザーが何も操作していないのに False が返る経路がある
     → 勝手に「中断」扱いになる

そこで「要求はキューに積む / 応答を待つ」方式に分離し、
ダイアログの表示と応答は必ずUIスレッドで行う。

また中断要求 (cancel_event) で待機を打ち切れるようにしているため、
確認ダイアログの応答待ち中に「中断」を押しても固着しない。
"""

import threading
import time

#: 応答待ちのポーリング間隔（秒）。中断要求の検知粒度になる。
_POLL_INTERVAL = 0.1


class ConfirmRequest:
    """
    ワーカースレッドからUIスレッドへの確認要求。

    ワーカースレッド側:
        request = ConfirmRequest("続行しますか？")
        ui_queue.put(request)
        answered, answer = request.wait(cancel_event)

    UIスレッド側:
        request.answer(messagebox.askyesno("確認", request.message))

    Args:
        message (str): ダイアログに表示する本文
        default (bool): 応答を得られずに待機を打ち切ったときの既定値
    """

    def __init__(self, message, default=False):
        self.message = message
        self.default = default
        self._event = threading.Event()
        self._answer = default

    def answer(self, value):
        """
        応答を設定して待機中のワーカーを解放する（UIスレッドから呼ぶ）。

        2回以上呼ばれた場合は最初の応答を採用する。
        """
        if self._event.is_set():
            return
        self._answer = bool(value)
        self._event.set()

    def is_answered(self):
        """応答済みか"""
        return self._event.is_set()

    def wait(self, cancel_event=None, timeout=None):
        """
        応答を待つ（ワーカースレッドから呼ぶ）。

        cancel_event がセットされたら応答を待たずに打ち切る。
        これにより、確認ダイアログの応答待ち中に「中断」を押しても
        ワーカーがデッドロックしない。

        Args:
            cancel_event (threading.Event | None): 中断要求
            timeout (float | None): 全体の待機上限（秒）。None なら無制限

        Returns:
            tuple[bool, bool]: (応答を得られたか, 応答内容)
                応答を得られなかった場合、応答内容は default になる。
        """
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while not self._event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                return False, self.default
            interval = _POLL_INTERVAL
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False, self.default
                interval = min(_POLL_INTERVAL, remaining)
            self._event.wait(interval)
        return True, self._answer
