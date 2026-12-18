"""执行通道：单机=本地 shell；多机=控制节点 ssh 免密（stdlib subprocess，零第三方依赖）"""
import subprocess

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=no", "-o", "LogLevel=ERROR"]


def run(node, cmd, timeout=600, dry=False):
    """node=None 走本地；否则 ssh user@ip。返回 (rc, stdout, stderr)。dry 只回显不执行。"""
    if node is None:
        if dry:
            return 0, "", f"[dry] local# {cmd}"
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    remote = f"ssh {' '.join(SSH_OPTS)} {node['user']}@{node['ip']}"
    if dry:
        return 0, "", f"[dry] {node['name']}# {cmd}"
    r = subprocess.run(f"{remote} {shell_quote(cmd)}", shell=True,
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def put_file(node, local_path, remote_path, dry=False):
    if node is None:
        import shutil
        if not dry:
            shutil.copyfile(local_path, remote_path)
        return 0, "", f"[dry] copy {local_path} -> {remote_path}" if dry else "copied"
    remote = f"scp {' '.join(SSH_OPTS)} {local_path} {node['user']}@{node['ip']}:{shell_quote(remote_path)}"
    if dry:
        return 0, "", f"[dry] scp {local_path} -> {node['name']}:{remote_path}"
    r = subprocess.run(remote, shell=True, capture_output=True, text=True, timeout=600)
    return r.returncode, r.stdout, r.stderr


def shell_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"
