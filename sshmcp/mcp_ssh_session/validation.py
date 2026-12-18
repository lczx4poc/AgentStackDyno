"""Command validation and output limiting for SSH sessions."""
import re
import shlex
from typing import Optional, Tuple

from . import policy as _policy


_AUDIT_SINK = None


def set_audit_sink(fn):
    """由 server.py 在启动时注入（v4.1）；未注入时 policy 会按需导入 auditlib。"""
    global _AUDIT_SINK
    _AUDIT_SINK = fn
    _policy.set_audit_sink(fn)


class CommandValidator:
    """Validates commands for safety before execution."""

    # Maximum output size in bytes (10MB)
    MAX_OUTPUT_SIZE = 10 * 1024 * 1024

    # Patterns that indicate streaming/indefinite commands
    STREAMING_PATTERNS = []

    # Patterns for background processes
    BACKGROUND_PATTERNS = [
        r'&\s*$',  # Command ending with &
        r'\bnohup\b',
        r'\bdisown\b',
    ]

    # 历史规则：只在显式 check_dangerous=True 时启用（保持旧语义）。
    # v4.1 起真正的拦截交给 policy 规则包；这 5 条正则留着是为了兼容老调用方。
    DANGEROUS_PATTERNS = [
        r'\brm\s+.*-rf\s+/(?!home|tmp)',  # rm -rf on root paths
        r'\bdd\s+.*of=/dev/',  # dd to device files
        r'\b:\(\)\{.*:\|:.*\};:',  # fork bomb
        r'\bmkfs\b',
        r'\bformat\b',
    ]

    @classmethod
    def validate_command(
        cls,
        command: str,
        check_dangerous: Optional[bool] = None,
        pty_aware: bool = False,
        policy: Optional[str] = None,
        context: Optional[dict] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Validate a command for safety.

        Args:
            command: The command to validate
            check_dangerous: 显式 True 追加跑历史 5 条正则；None（默认）交给 policy；
                             False 只跳过历史正则——**不能**用来绕过 policy。
            pty_aware: 交互式 PTY 场景放宽 tmux/screen 判定
            policy: 覆盖策略模式（enforce/audit/off），主要给测试用
            context: {host, target_user, auth_type, actor, trace_id}，只用于审计

        Returns:
            Tuple of (is_valid: bool, error_message: Optional[str])
        """
        ctx = dict(context or {})
        ctx["pty_aware"] = pty_aware
        hit = None
        reason = None
        decision = "allow"

        # ---- 1) 结构性拒绝（与策略模式无关：本工具就不支持后台/交互式长驻）----
        for pattern in cls.STREAMING_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                hit = _policy.Hit("legacy.streaming", "base", "streaming/interactive command")
                reason = (f"Streaming/interactive command blocked: Matches pattern '{pattern}'. "
                          "Use finite operations (e.g., 'tail -n 100' instead of 'tail -f').")
                decision = "block"
                break

        if decision == "allow":
            for pattern in cls.BACKGROUND_PATTERNS:
                if re.search(pattern, command, re.IGNORECASE):
                    hit = _policy.Hit("legacy.background", "base", "background process")
                    reason = (f"Background process blocked: Matches pattern '{pattern}'. "
                              "Background processes are not allowed.")
                    decision = "block"
                    break

        if decision == "allow" and cls._contains_blocked_tmux_invocation(command, pty_aware=pty_aware):
            hit = _policy.Hit("legacy.tmux", "base", "interactive tmux")
            reason = ("Background/interactive tmux invocation blocked. "
                      "Use non-interactive file/inspection commands instead.")
            decision = "block"

        if decision == "allow" and cls._contains_blocked_screen_invocation(command, pty_aware=pty_aware):
            hit = _policy.Hit("legacy.screen", "base", "interactive screen")
            reason = ("Background/interactive screen invocation blocked. "
                      "Use non-interactive file/inspection commands instead.")
            decision = "block"

        # ---- 2) 历史危险正则（仅显式开启）----
        if decision == "allow" and check_dangerous is True:
            for pattern in cls.DANGEROUS_PATTERNS:
                if re.search(pattern, command, re.IGNORECASE):
                    hit = _policy.Hit("legacy.dangerous", "base", "dangerous pattern")
                    reason = (f"Dangerous command blocked: Matches pattern '{pattern}'. "
                              "This operation is not allowed for safety.")
                    decision = "block"
                    break

        # ---- 3) 策略规则包 ----
        if decision == "allow":
            pol = _policy.load_policy() if policy is None else _policy.Policy(
                mode=policy, packs=_policy.DEFAULT_PACKS, allow_hosts=(),
                configured=True, conf_path="(override)")
            if pol.mode != "off":
                found = _policy.match_command(command, pol.packs)
                if found is not None:
                    hit = found
                    reason = found.message
                    # audit 模式：只标记不拦截——升级首版用来观察误杀
                    decision = "block" if pol.mode == "enforce" else "allow"

        _policy.emit(decision, "exec", command=command, hit=hit, context=ctx, reason=reason)

        if decision == "block":
            rid = hit.rule_id if hit else "unknown"
            return False, f"Dangerous command blocked: {reason}（规则 {rid}）"
        return True, None

    @classmethod
    def _contains_blocked_tmux_invocation(
        cls, command: str, pty_aware: bool = False
    ) -> bool:
        """Block only actual tmux invocations that start/attach interactive sessions.

        This intentionally avoids false positives for file paths such as ~/.tmux.conf.
        """
        for segment in re.split(r"(?:&&|\|\||;|\|)", command):
            tokens = cls._safe_split(segment)
            if not tokens:
                continue

            cmd_idx = cls._find_invoked_command_index(tokens)
            if cmd_idx is None:
                continue

            executable = tokens[cmd_idx].rsplit("/", 1)[-1].lower()
            if executable != "tmux":
                continue

            args = [t.lower() for t in tokens[cmd_idx + 1 :]]
            if cls._is_blocked_tmux_usage(args, strict=not pty_aware):
                return True

        return False

    @classmethod
    def _contains_blocked_screen_invocation(
        cls, command: str, pty_aware: bool = False
    ) -> bool:
        for segment in re.split(r"(?:&&|\|\||;|\|)", command):
            tokens = cls._safe_split(segment)
            if not tokens:
                continue

            cmd_idx = cls._find_invoked_command_index(tokens)
            if cmd_idx is None:
                continue

            executable = tokens[cmd_idx].rsplit("/", 1)[-1].lower()
            if executable != "screen":
                continue

            args = [t.lower() for t in tokens[cmd_idx + 1 :]]
            if cls._is_blocked_screen_usage(args, strict=not pty_aware):
                return True

        return False

    @staticmethod
    def _safe_split(command: str) -> list[str]:
        try:
            return shlex.split(command.strip())
        except ValueError:
            return command.strip().split()

    @staticmethod
    def _find_invoked_command_index(tokens: list[str]) -> Optional[int]:
        wrappers = {"sudo", "command", "env", "builtin", "exec", "nohup"}
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
                i += 1
                continue
            if token in wrappers:
                i += 1
                while i < len(tokens) and tokens[i].startswith("-"):
                    i += 1
                continue
            return i
        return None

    @staticmethod
    def _is_blocked_tmux_usage(args: list[str], strict: bool) -> bool:
        if strict:
            return True

        # Bare tmux starts an interactive session.
        if not args:
            return True

        subcommand = None
        for arg in args:
            if not arg.startswith("-"):
                subcommand = arg
                break

        if subcommand in {"attach", "attach-session", "a"}:
            return True

        if subcommand in {"new", "new-session", "n"}:
            return True

        return False

    @staticmethod
    def _is_blocked_screen_usage(args: list[str], strict: bool) -> bool:
        if strict:
            return True

        # Bare screen opens an interactive terminal multiplexer.
        if not args:
            return True

        safe_flags = {"-ls", "-list", "-wipe", "-v", "--version", "-version"}

        # PTY-aware mode allows read-only discovery commands only.
        if all(arg in safe_flags for arg in args):
            return False

        return True


class OutputLimiter:
    """Limits output size to prevent memory issues."""

    def __init__(self, max_size: int = CommandValidator.MAX_OUTPUT_SIZE):
        self.max_size = max_size
        self.current_size = 0
        self.truncated = False

    def add_chunk(self, chunk: str) -> Tuple[str, bool]:
        """
        Add a chunk of output, enforcing size limits.

        Args:
            chunk: The chunk of output to add

        Returns:
            Tuple of (chunk_to_add: str, should_continue: bool)
        """
        chunk_size = len(chunk.encode('utf-8'))

        if self.current_size + chunk_size > self.max_size:
            # Calculate how much we can still add
            remaining = self.max_size - self.current_size
            if remaining > 0:
                # Truncate the chunk
                truncated_chunk = chunk.encode('utf-8')[:remaining].decode('utf-8', errors='ignore')
                self.current_size = self.max_size
                self.truncated = True
                truncation_msg = f"\n\n[OUTPUT TRUNCATED: Maximum output size of {self.max_size} bytes exceeded]"
                return truncated_chunk + truncation_msg, False
            else:
                return "", False

        self.current_size += chunk_size
        return chunk, True
