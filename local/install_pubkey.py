#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用密码连一次远端，把本地公钥装进 authorized_keys，之后全程走密钥认证。

为什么需要这个:
    Windows 自带的 OpenSSH 不支持非交互传密码（没有 sshpass/plink），
    所以第一次只能用 paramiko 连。装好公钥之后就再也不碰密码了 ——
    **密码只在这一次使用，不会再出现在命令行里**。

用法:
    python local/install_pubkey.py <host> <port> <user> [--key ~/.ssh/compshare_ed25519.pub]

密码从环境变量 REMOTE_PASSWORD 读，不走命令行参数（避免进进程列表和日志）。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace") if hasattr(sys.stdout, "reconfigure") else None

import paramiko


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("host")
    ap.add_argument("port", type=int)
    ap.add_argument("user", default="root", nargs="?")
    ap.add_argument("--key", default=str(pathlib.Path.home() / ".ssh" / "compshare_ed25519.pub"))
    a = ap.parse_args()

    pw = os.environ.get("REMOTE_PASSWORD")
    if not pw:
        print("缺少环境变量 REMOTE_PASSWORD", file=sys.stderr)
        return 2

    pub_path = pathlib.Path(os.path.expanduser(a.key))
    if not pub_path.is_file():
        print(f"找不到公钥: {pub_path}", file=sys.stderr)
        return 2
    pub = pub_path.read_text(encoding="utf-8").strip()
    print(f"公钥: {pub_path.name}")
    print(f"      {pub[:40]}...")

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    print(f"\n连接 {a.user}@{a.host}:{a.port} ...")
    cli.connect(a.host, port=a.port, username=a.user, password=pw,
                timeout=20, banner_timeout=20, auth_timeout=20,
                look_for_keys=False, allow_agent=False)
    print("  已连接")

    def run(cmd: str):
        _in, out, err = cli.exec_command(cmd, timeout=60)
        o = out.read().decode("utf-8", "replace").strip()
        e = err.read().decode("utf-8", "replace").strip()
        return out.channel.recv_exit_status(), o, e

    # 1. 先把环境看一眼
    print("\n--- 远端概况 ---")
    for label, cmd in [
        ("主机名", "hostname"),
        ("系统", "uname -sr"),
        ("GPU", "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || echo '无 GPU'"),
        ("磁盘", "df -h / | tail -1"),
        ("Python", "python3 --version 2>&1"),
    ]:
        rc, o, e = run(cmd)
        print(f"  {label:6}: {o.splitlines()[0] if o else e or '(空)'}")

    # 2. 装公钥（幂等：已存在就不重复追加）
    print("\n--- 安装公钥 ---")
    run("mkdir -p ~/.ssh && chmod 700 ~/.ssh")
    rc, o, e = run("grep -qxF '%s' ~/.ssh/authorized_keys 2>/dev/null && echo EXISTS || echo NEW" % pub)
    state = o.strip()
    if state == "EXISTS":
        print("  已存在，跳过")
    else:
        rc, o, e = run("echo '%s' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && echo WROTE" % pub)
        print(f"  {o or e}")
        if "WROTE" not in o:
            print(f"  写入失败: {e}", file=sys.stderr)
            cli.close()
            return 1

    rc, o, _ = run("wc -l < ~/.ssh/authorized_keys")
    print(f"  authorized_keys 现在 {o.strip()} 行")

    cli.close()
    print("\n完成。之后用密钥认证即可（不再需要密码）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
