# -*- coding: utf-8 -*-
"""回归：console._LOCK 必须可重入（嵌套持锁调 bench_running 不死锁）。"""
import threading
import unittest

from tb2 import console


class TestConsoleLockReentrant(unittest.TestCase):
    def test_lock_is_rlock(self):
        self.assertEqual(type(console._LOCK), type(threading.RLock()))

    def test_nested_bench_running_no_deadlock(self):
        box = {}

        def work():
            with console._LOCK:          # 模拟 start_run/start_bench 持锁
                box["r"] = console.bench_running()   # 内部再抢同一把锁

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(timeout=20)
        self.assertFalse(t.is_alive(), "嵌套持锁调 bench_running 超时未返回——死锁回归")
        self.assertIn("r", box)


if __name__ == "__main__":
    unittest.main()
