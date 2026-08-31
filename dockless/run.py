#!/usr/bin/env python3
"""dockless.run — `docker run` 拦截：语义护栏后透传 udocker。

复盘来源（gpu8 全部署复盘，结构问题见 ego-anno@WTs/docs/native-deploy-proposal.md）：
- S1 容器语义缺失：udocker `run --rm` 遇到**已存在容器**会在退出时删除该容器
  元数据（gpu8 曾误删 pg17 容器，数据因 bind-mount 无损）；`--name` 仅 create
  支持，run 传 --name 报 invalid container name。本模块在透传前 fail-fast，
  把 docker 心智与 udocker 语义的差异变成响亮报错而非静默误操作。

用法（由 bin/docker 调用；bash 侧负责解析 udocker 路径与 root 判定）：
    DOCKLESS_UDOCKER=<udocker> DOCKLESS_ALLOW_ROOT=0|1 \
        PYTHONPATH=<repo> python3 -m dockless.run <docker run 的全部参数>

除护栏涉及的参数外，其余参数原样透传 udocker（保持骨架透传语义）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

# docker run 中带值的 flag（用于定位 IMAGE 与 --rm 目标）。
# 不全量覆盖也安全：解析失败的兜底是 warn（见 guard_run），不会静默放行。
_VALUE_FLAGS = {
    "--add-host", "--cap-add", "--cap-drop", "--cgroupns", "--cidfile",
    "--cpu-shares", "--cpus", "--cpuset-cpus", "--cpuset-mems",
    "--device", "--dns", "--dns-option", "--dns-search", "--domainname",
    "--entrypoint", "--env", "--env-file", "--expose", "--group-add",
    "--health-cmd", "--health-interval", "--health-retries",
    "--health-start-interval", "--health-start-period", "--health-timeout",
    "--hostname", "--ip", "--ip6", "--ipc", "--label", "--log-driver",
    "--log-opt", "--mac-address", "--memory", "--mount", "--name",
    "--network", "--network-alias", "--pid", "--platform", "--pids-limit",
    "--publish", "--pull", "--restart", "--runtime", "--security-opt",
    "--shm-size", "--stop-signal", "--stop-timeout", "--storage-opt",
    "--sysctl", "--tmpfs", "--ulimit", "--user", "--userns", "--uts",
    "--volume", "--volume-driver", "--volumes-from", "--workdir",
    "-e", "-l", "-m", "-p", "-u", "-v", "-w",
}

# 短 flag 附着值形式：-eFOO=1 / -p8080:80 / -v/a:/b（docker 允许）
_SHORT_VALUE_PREFIXES = {"e", "l", "m", "p", "u", "v", "w"}


def split_run_args(args: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """把 docker run 参数拆成 {flag: [values]} 与 positionals（IMAGE/CMD）。

    只关心：--rm 是否出现、IMAGE（第一个 positional）。
    带值 flag 消费下一个 token；--flag=value 形式不消费。
    """
    flags: dict[str, list[str]] = {}
    positionals: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positionals.extend(args[i + 1:])
            break
        if a.startswith("--") and "=" in a:
            name, _, value = a.partition("=")
            flags.setdefault(name, []).append(value)
            i += 1
            continue
        if a.startswith("--"):
            if a in _VALUE_FLAGS:
                if i + 1 < len(args) and not args[i + 1].startswith("-"):
                    flags.setdefault(a, []).append(args[i + 1])
                    i += 2
                else:
                    flags.setdefault(a, []).append("")
                    i += 1
            else:
                flags.setdefault(a, [])
                i += 1
            continue
        if a.startswith("-") and a != "-":
            if len(a) > 2 and a[1] in _SHORT_VALUE_PREFIXES:
                flags.setdefault(a[:2], []).append(a[2:])
                i += 1
                continue
            if a in _VALUE_FLAGS:
                if i + 1 < len(args) and not args[i + 1].startswith("-"):
                    flags.setdefault(a, []).append(args[i + 1])
                    i += 2
                else:
                    flags.setdefault(a, []).append("")
                    i += 1
            else:
                flags.setdefault(a, [])
                i += 1
            continue
        positionals.append(a)
        i += 1
    return flags, positionals


def _existing_container_names() -> set[str] | None:
    """udocker ps 的 NAMES 列（['pg17'] 形式）→ 容器名集合。

    查询失败（udocker 未装/超时）返回 None：护栏降级为 warn 而非阻塞——
    run 本身也会因 udocker 缺失而失败，阻塞无意义。
    """
    udocker = os.environ.get("DOCKLESS_UDOCKER", "udocker")
    allow_root = ["--allow-root"] if os.environ.get("DOCKLESS_ALLOW_ROOT") == "1" else []
    try:
        out = subprocess.run(
            [udocker, *allow_root, "ps"],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    names: set[str] = set()
    for m in re.finditer(r"\[([^\]]*)\]", out.stdout):
        for part in m.group(1).split(","):
            part = part.strip().strip("'\"").strip()
            if part:
                names.add(part)
    return names


def guard_run(flags: dict[str, list[str]], image: str | None) -> None:
    """S1 护栏：--rm 命中已存在容器 / --name 传 run → fail-fast。"""
    if "--name" in flags:
        sys.stderr.write(
            "dockless: docker run --name 在 udocker 下无效（udocker 报 invalid "
            "container name，仅 create 支持）。\n"
            "dockless: run 请直接给镜像/容器名；需要命名请先 udocker create --name。"
            "fail-fast。\n"
        )
        sys.exit(2)
    if "--rm" not in flags:
        return
    if image is None:
        sys.stderr.write(
            "dockless warn: run --rm 无法确定目标名（参数无法解析）。udocker 对"
            "已存在容器加 --rm 会在退出时删除其元数据（gpu8 曾误删 pg17 容器），"
            "服务容器严禁 --rm。\n"
        )
        return
    existing = _existing_container_names()
    if existing is None:
        sys.stderr.write(
            "dockless warn: 无法查询 udocker 容器列表（护栏降级）。--rm 用于已存在"
            "容器会在退出时删除其元数据，服务容器严禁 --rm。\n"
        )
        return
    if image in existing:
        sys.stderr.write(
            f"dockless: run --rm 目标 '{image}' 是已存在容器 —— udocker 会在退出时"
            "删除该容器元数据（gpu8 曾误删 pg17 容器）。\n"
            "dockless: 服务容器严禁 --rm；一次性命令请用镜像名"
            "（udocker run --rm <image> <cmd>）。fail-fast。\n"
        )
        sys.exit(2)


def main() -> int:
    args = sys.argv[1:]
    flags, positionals = split_run_args(args)
    guard_run(flags, positionals[0] if positionals else None)  # S1
    udocker = os.environ.get("DOCKLESS_UDOCKER", "udocker")
    allow_root = ["--allow-root"] if os.environ.get("DOCKLESS_ALLOW_ROOT") == "1" else []
    cmd = [udocker, *allow_root, "run", *args]
    os.execvp(cmd[0], cmd)  # 替换进程，保持 drop-in 语义
    return 127  # execvp 失败时到达（理论上不会）


if __name__ == "__main__":
    raise SystemExit(main())
