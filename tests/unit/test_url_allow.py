"""URL 出口白名单校验单元测试（v4.1）。

复制 graph.py 的 _url_allowed 纯逻辑做验证——graph.py 依赖 httpx/langgraph，
不能直接 import，所以把判定逻辑独立成可测函数。一旦 graph.py 改造后本测试
与线上逻辑漂移，需同步。
"""
import os
import sys
import unittest

# 期望与 orchestrator/app/graph.py 中 _url_allowed 的语义一致
_ALLOWED_SCHEMES = ("http", "https")
_BLOCKED_HOSTS = ("169.254.169.254", "metadata.google.internal", "100.100.100.200")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")


def _url_allowed(url, allow=()):
    import urllib.parse
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in _ALLOWED_SCHEMES:
            return False, "scheme: %s" % p.scheme
        h = (p.hostname or "").lower()
        if h in _BLOCKED_HOSTS:
            return False, "metadata"
        if h in _LOOPBACK:
            return False, "loopback"
        if allow and not any(h == d or h.endswith("." + d) for d in allow if d):
            return False, "not-in-allowlist"
        return True, ""
    except Exception as e:
        return False, str(e)


class TestUrlAllow(unittest.TestCase):
    def test_metadata_blocked(self):
        self.assertFalse(_url_allowed("http://169.254.169.254/")[0])
        self.assertFalse(_url_allowed("http://metadata.google.internal")[0])

    def test_loopback_blocked(self):
        self.assertFalse(_url_allowed("http://127.0.0.1/x")[0])
        self.assertFalse(_url_allowed("http://localhost:3000")[0])

    def test_bad_scheme(self):
        self.assertFalse(_url_allowed("file:///etc/passwd")[0])
        self.assertFalse(_url_allowed("ftp://foo/")[0])

    def test_open_no_allowlist_passthrough(self):
        # 白名单为空 → 不启用域名限制（open 兼容）
        self.assertTrue(_url_allowed("https://pypi.org")[0])
        self.assertTrue(_url_allowed("https://example.com")[0])

    def test_allowlist_exact_and_subdomain(self):
        allow = ("pypi.org",)
        self.assertTrue(_url_allowed("https://pypi.org", allow)[0])
        self.assertTrue(_url_allowed("https://sub.pypi.org", allow)[0])

    def test_allowlist_reject_other(self):
        allow = ("pypi.org",)
        self.assertFalse(_url_allowed("https://evil.com", allow)[0])

    def test_metadata_still_blocked_with_allowlist(self):
        # 白名单不会放行元数据地址（纵深防御优先）
        allow = ("pypi.org",)
        self.assertFalse(_url_allowed("http://169.254.169.254/", allow)[0])


if __name__ == "__main__":
    unittest.main()
