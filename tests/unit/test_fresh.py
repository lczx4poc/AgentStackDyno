# -*- coding: utf-8 -*-
"""单测：_fresh 树级强校验与引擎自刷新（本地 subprocess 实测）。"""
import base64
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.components import _fresh  # noqa: E402


def _make_pkg(release, prefix, files, name="pkg.tar.gz"):
    """在 release/code/<name> 生成子包，成员顶层为 <prefix>/。返回子包路径。"""
    codedir = os.path.join(release, "code")
    os.makedirs(codedir, exist_ok=True)
    srcdir = tempfile.mkdtemp(prefix="pkgs_")
    for rel, content in files.items():
        p = os.path.join(srcdir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(content)
    out = os.path.join(codedir, name)
    with tarfile.open(out, "w:gz") as t:
        t.add(srcdir, arcname=prefix)
    shutil.rmtree(srcdir, ignore_errors=True)
    return out


def _run(b64):
    src = base64.b64decode(b64).decode()
    return subprocess.run([sys.executable, "-W", "ignore", "-"],
                          input=src.encode(), capture_output=True)


class TestTreeProbe(unittest.TestCase):
    def test_fresh_match(self):
        tmp = tempfile.mkdtemp()
        _make_pkg(tmp, "mock", {"mock_server.py": "A", "m/m2.py": "B"})
        live = os.path.join(tmp, "live", "mock")
        os.makedirs(live)
        open(os.path.join(live, "mock_server.py"), "w").write("A")
        os.makedirs(os.path.join(live, "m"))
        open(os.path.join(live, "m", "m2.py"), "w").write("B")
        out = _run(_fresh.tree_b64(tmp, "pkg.tar.gz",
                                   os.path.dirname(live), "mock"))
        self.assertTrue(out.stdout.decode().strip().startswith("FRESH"),
                        out.stdout + out.stderr)

    def test_stale_diff(self):
        tmp = tempfile.mkdtemp()
        _make_pkg(tmp, "x", {"a.py": "NEW"})
        live = os.path.join(tmp, "live", "x")
        os.makedirs(live)
        open(os.path.join(live, "a.py"), "w").write("OLD")
        out = _run(_fresh.tree_b64(tmp, "pkg.tar.gz",
                                   os.path.dirname(live), "x"))
        self.assertTrue(out.stdout.decode().strip().startswith("STALE diff:a.py"))

    def test_stale_missing(self):
        tmp = tempfile.mkdtemp()
        _make_pkg(tmp, "x", {"a.py": "N", "sub/b.py": "M"})
        live = os.path.join(tmp, "live", "x")
        os.makedirs(live)
        open(os.path.join(live, "a.py"), "w").write("N")  # sub/b.py 缺失
        out = _run(_fresh.tree_b64(tmp, "pkg.tar.gz",
                                   os.path.dirname(live), "x"))
        self.assertIn("missing:sub/b.py", out.stdout.decode())

    def test_extra_live_files_ignored(self):
        tmp = tempfile.mkdtemp()
        _make_pkg(tmp, "x", {"a.py": "N"})
        live = os.path.join(tmp, "live", "x")
        os.makedirs(live)
        open(os.path.join(live, "a.py"), "w").write("N")
        open(os.path.join(live, "runtime.gen"), "w").write("extra")  # 运行时物
        out = _run(_fresh.tree_b64(tmp, "pkg.tar.gz",
                                   os.path.dirname(live), "x"))
        self.assertTrue(out.stdout.decode().strip().startswith("FRESH"))


    def test_ignore_whitelisted(self):
        tmp = tempfile.mkdtemp()
        _make_pkg(tmp, "x", {"a.py": "N", "gen.yml": "TMPL"})
        live = os.path.join(tmp, "live", "x")
        os.makedirs(live)
        open(os.path.join(live, "a.py"), "w").write("N")
        open(os.path.join(live, "gen.yml"), "w").write("RUNTIME")  # 运行时再生成
        out = _run(_fresh.tree_b64(tmp, "pkg.tar.gz",
                                   os.path.dirname(live), "x",
                                   ignore=("gen.yml",)))
        self.assertTrue(out.stdout.decode().strip().startswith("FRESH"),
                        out.stdout + out.stderr)

    def test_ignore_not_blanket(self):
        tmp = tempfile.mkdtemp()
        _make_pkg(tmp, "x", {"a.py": "N", "gen.yml": "TMPL"})
        live = os.path.join(tmp, "live", "x")
        os.makedirs(live)
        open(os.path.join(live, "a.py"), "w").write("OLD")  # 非豁免漂移仍检出
        open(os.path.join(live, "gen.yml"), "w").write("RUNTIME")
        out = _run(_fresh.tree_b64(tmp, "pkg.tar.gz",
                                   os.path.dirname(live), "x",
                                   ignore=("gen.yml",)))
        self.assertIn("diff:a.py", out.stdout.decode())


class TestEngineRefresh(unittest.TestCase):
    def test_refresh_updates_live(self):
        tmp = tempfile.mkdtemp()
        rel = os.path.join(tmp, "release")
        _make_pkg(rel, "engine", {"core.py": "V2", "new.py": "N"},
                  name="engine.tar.gz")
        live = os.path.join(tmp, "agentstack")
        os.makedirs(os.path.join(live, "engine"), exist_ok=True)
        open(os.path.join(live, "engine", "core.py"), "w").write("V1")  # stale
        open(os.path.join(live, "engine", "keep.gen"), "w").write("rt")  # 运行时物
        out = _run(_fresh.engine_refresh_b64(rel, live))
        body = out.stdout.decode().strip()
        self.assertTrue(body.startswith("REFRESHED"), out.stdout + out.stderr)
        self.assertEqual(open(os.path.join(live, "engine", "core.py")).read(), "V2")
        self.assertTrue(os.path.exists(os.path.join(live, "engine", "new.py")))
        self.assertTrue(os.path.exists(os.path.join(live, "engine", "keep.gen")))

    def test_noop_when_fresh(self):
        tmp = tempfile.mkdtemp()
        rel = os.path.join(tmp, "release")
        _make_pkg(rel, "engine", {"core.py": "V1"}, name="engine.tar.gz")
        live = os.path.join(tmp, "agentstack")
        os.makedirs(os.path.join(live, "engine"), exist_ok=True)
        open(os.path.join(live, "engine", "core.py"), "w").write("V1")
        out = _run(_fresh.engine_refresh_b64(rel, live))
        self.assertTrue(out.stdout.decode().strip().startswith("FRESH"),
                        out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
