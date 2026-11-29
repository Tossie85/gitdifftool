# -*- coding: utf-8 -*-
"""
core/confirm.py の単体テスト。

0.3.2 最大の固着バグ（ワーカースレッドからの messagebox 呼び出し）の
修正が機能していることを、デッドロックしないことで検証する。
"""

import threading
import time

import pytest

from core.confirm import ConfirmRequest


class TestConfirmRequest:
    def test_応答前は未応答(self):
        request = ConfirmRequest("続行しますか？")
        assert request.is_answered() is False

    def test_応答後は応答済み(self):
        request = ConfirmRequest("続行しますか？")
        request.answer(True)
        assert request.is_answered() is True

    @pytest.mark.parametrize("value", [True, False])
    def test_応答内容が待機側に伝わる(self, value):
        request = ConfirmRequest("続行しますか？")

        def responder():
            time.sleep(0.05)
            request.answer(value)

        threading.Thread(target=responder, daemon=True).start()
        answered, answer = request.wait(timeout=5)
        assert answered is True
        assert answer is value

    def test_真偽値以外の応答は真偽値に正規化される(self):
        request = ConfirmRequest("続行しますか？")
        request.answer("yes")
        answered, answer = request.wait(timeout=1)
        assert answered is True
        assert answer is True

    def test_2回目の応答は無視される(self):
        request = ConfirmRequest("続行しますか？")
        request.answer(True)
        request.answer(False)
        answered, answer = request.wait(timeout=1)
        assert answered is True
        assert answer is True

    def test_応答済みなら即座に返る(self):
        request = ConfirmRequest("続行しますか？")
        request.answer(True)
        started = time.monotonic()
        request.wait(timeout=5)
        assert time.monotonic() - started < 0.5


class TestCancelReleasesWaiter:
    """
    T-JOB-09 相当: 応答せずに中断された場合にデッドロックしないこと。

    0.3.2 ではワーカーが Tk のモーダル内でブロックし続け、
    finally に到達しないため画面が固着して操作不能になっていた。
    """

    def test_中断要求で待機が打ち切られる(self):
        request = ConfirmRequest("続行しますか？")
        cancel = threading.Event()
        result = {}

        def worker():
            result["value"] = request.wait(cancel)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        # 応答しないまま中断する
        time.sleep(0.05)
        cancel.set()

        thread.join(timeout=5)
        assert not thread.is_alive(), "中断要求後もワーカーが解放されていない"
        assert result["value"] == (False, False)

    def test_中断時は既定値が返る(self):
        request = ConfirmRequest("続行しますか？", default=True)
        cancel = threading.Event()
        cancel.set()
        answered, answer = request.wait(cancel)
        assert answered is False
        assert answer is True

    def test_既に中断済みなら即座に返る(self):
        request = ConfirmRequest("続行しますか？")
        cancel = threading.Event()
        cancel.set()
        started = time.monotonic()
        request.wait(cancel)
        assert time.monotonic() - started < 0.5

    def test_応答と中断が競合しても応答が優先される(self):
        request = ConfirmRequest("続行しますか？")
        cancel = threading.Event()
        request.answer(True)
        cancel.set()
        answered, answer = request.wait(cancel)
        assert answered is True
        assert answer is True


class TestTimeout:
    def test_タイムアウトで打ち切られる(self):
        request = ConfirmRequest("続行しますか？", default=False)
        started = time.monotonic()
        answered, answer = request.wait(timeout=0.3)
        elapsed = time.monotonic() - started
        assert answered is False
        assert answer is False
        assert 0.2 < elapsed < 3.0

    def test_タイムアウトなしでも中断で抜けられる(self):
        request = ConfirmRequest("続行しますか？")
        cancel = threading.Event()

        def canceller():
            time.sleep(0.05)
            cancel.set()

        threading.Thread(target=canceller, daemon=True).start()
        answered, _ = request.wait(cancel, timeout=None)
        assert answered is False
