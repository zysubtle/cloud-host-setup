#!/usr/bin/python3 -I
"""gpu_server · 安装和管理 GPU 调试入口。单文件，适用于 Ubuntu 24.04。"""
import argparse
import base64
import contextlib
import csv
import errno
import fcntl
import grp
import hashlib
import http.client
import io
import ipaddress
import json
import os
import pwd
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PACKET_FIELDS = {
    "GPU1":   ("hop_login", "relay_login", "entry_host"),
    "JUMP1":  ("id", "relay_login", "entry_host", "jump_host", "address", "port"),
    "MODEL_SERVER1": ("id", "jump_host", "relay_host", "client_login", "address", "port"),
}

SSHD = "/usr/sbin/sshd"

SITE = Path("/etc/dbg-gpu")
UP = Path("/etc/dbg-uplink")
UPHOME = Path("/var/lib/dbg-uplink")
GATE = Path("/usr/local/sbin/dbg-container-exec")
WRAPPER = Path("/usr/local/libexec/dbg-ssh-command")
PIN = SITE / "approved-target"
SAVED = SITE / "settings.json"
SSH_UNIT = "dbg-gpu-sshd.service"
UP_UNIT = "dbg-gpu-uplink.service"
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
LOCK = "/run/lock/dbg-gpu-setup"
DOWNLOAD_LOCK = "/run/lock/dbg-gpu-download"
DOWNLOAD_ALLOW = SITE / "download-domains"
DOWNLOAD_DOMAINS = """# 宿主机按调试端清单下载时允许的域名，每行一个，子域名一并允许。
# 镜像站等其他来源由管理员在这里添加；调试端改不了这个文件。
pypi.org
pythonhosted.org
huggingface.co
hf.co
github.com
githubusercontent.com
"""
# 每个项目的调试目录是 /work/debug 下一级的 <名称>，大文件清单在 <名称>/downloads/list.txt。
# 04_project.py 只接受符合这个规则的名称；不符合的目录名不会显示在管理员的终端上。
DEBUG_NAME = re.compile(r"[\w+-][\w.+-]{0,99}")
# result.txt 中这些状态表示该项已处理完；出现失败或中止时，管理员下次选 7 会再次看到这份清单。
FINAL_STATUSES = ("完成", "已存在", "未下载：管理员未同意", "清单有误")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LABEL = "local.gpu-debug.setup"
MARKER = 'PROJECT_DIRECTORY = "/srv/dbg-gpu/work"'

GATE_TEMPLATE = r'''#!/usr/bin/python3 -I
import json
import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
PROJECT_DIRECTORY = "/srv/dbg-gpu/work"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}


def require(condition, item):
    if not condition:
        print("GPU 调试入口拒绝执行，请管理员核对" + item, file=sys.stderr)
        raise SystemExit(78)


def checked_user(cid, image, gpu):
    require(re.fullmatch(r"[0-9a-f]{64}", cid) is not None, "容器 ID")
    info = subprocess.run(DOCKER + ["container", "inspect", cid], check=True,
                          capture_output=True, env=ENV, timeout=10)
    c = json.loads(info.stdout)[0]
    h = c["HostConfig"]
    user = pwd.getpwnam("dbg-run")
    uid_gid = f"{user.pw_uid}:{user.pw_gid}"
    require(user.pw_uid != 0 and user.pw_gid != 0, "调试账号")
    require(c["Id"] == cid and c["Image"] == image and c["State"]["Running"], "容器身份或状态")
    require(c["Config"].get("Hostname") == "gpu-work" and not c["Config"].get("Domainname"),
            "容器主机名或域名")
    require(c["Config"]["User"] == uid_gid and not h["Privileged"] and h["ReadonlyRootfs"],
            "用户与根文件系统")
    opts = set(h.get("SecurityOpt") or [])
    nnp = {"no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"}
    require(bool(opts & nnp) and opts <= nnp | {"apparmor=docker-default", "apparmor:docker-default"},
            "默认系统调用及安全配置")
    require("ALL" in (h.get("CapDrop") or []) and not h.get("CapAdd")
            and not h.get("Devices") and not h.get("DeviceCgroupRules")
            and not h.get("VolumesFrom") and not h.get("GroupAdd"), "能力或附加设备")
    require(h["NetworkMode"] == "none" and set(c["NetworkSettings"]["Networks"] or {}) <= {"none"}
            and h.get("PidMode", "") in ("", "private") and h.get("IpcMode") == "private"
            and h.get("UTSMode", "") in ("", "private") and h.get("CgroupnsMode") == "private",
            "网络或命名空间")
    require(h.get("Dns") == ["127.0.0.1"] and h.get("DnsSearch") == ["."] and not h.get("ExtraHosts"),
            "名称解析配置")

    mounts = set()
    for m in c["Mounts"]:
        if m["Type"] == "tmpfs" and m["Destination"] == "/tmp":
            continue
        mounts.add((m["Type"], m["Source"], m["Destination"], m["RW"]))
    require(mounts == {("bind", PROJECT_DIRECTORY, "/work", True)}
            and set(h.get("Tmpfs") or {}) == {"/tmp"}, "挂载目录")
    # 只允许一个项目目录，检查它的实际读写属性和子挂载。
    pid = c["State"]["Pid"]
    require(isinstance(pid, int) and pid > 1, "容器进程")
    work_mounts = []
    for row in Path(f"/proc/{pid}/mountinfo").read_text().splitlines():
        fields = row.split()
        target = fields[4]
        require(not target.startswith("/work/"), "工作目录中的嵌套挂载")
        if target == "/work":
            work_mounts.append(fields[5].split(","))
    require(len(work_mounts) == 1 and "rw" in work_mounts[0], "工作目录的实际挂载权限")
    requests = h.get("DeviceRequests") or []
    require(len(requests) == 1 and requests[0].get("DeviceIDs") == [gpu]
            and requests[0].get("Driver") in ("", "nvidia"), "GPU 分配")
    cpu_limited = (h.get("NanoCpus") or 0) > 0 or (h.get("CpuQuota") or 0) > 0
    require(cpu_limited and (h.get("Memory") or 0) > 0 and (h.get("PidsLimit") or 0) > 0,
            "CPU、内存或进程数上限")

    return uid_gid


def main(command):
    pin = Path("/etc/dbg-gpu/approved-target").read_text().splitlines()
    require(len(pin) == 3, "授权记录")
    cid, image, gpu = pin
    uid_gid = checked_user(cid, image, gpu)
    os.execve(DOCKER[0], DOCKER + ["exec", "-i", "--user", uid_gid, "--workdir", "/work",
                                    cid, "/bin/sh", "-c", command], ENV)


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1]:
        sys.exit(64)
    try:
        main(sys.argv[1])
    except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError):
        print("GPU 调试入口未就绪，请管理员核对授权和容器", file=sys.stderr)
        sys.exit(78)
'''

REMOTE_CHECK = r'''"""Runs in the container with the actual SSH login UID and prints no host identifiers."""
import ctypes
import os
import socket
import sys
import tempfile
from pathlib import Path


def verify(ok, label):
    if not ok:
        raise SystemExit("未通过 · " + label)
    print("通过 · " + label, flush=True)


verify(os.geteuid() != 0 and os.getegid() != 0, "调试用户为非 root")
verify(socket.gethostname() == "gpu-work" and Path.cwd() == Path("/work"), "容器名与工作目录")
verify({name for _, name in socket.if_nameindex()} == {"lo"}, "容器网络仅有回环接口")
resolver = [line.partition("#")[0].split() for line in Path("/etc/resolv.conf").read_text().splitlines()]
verify(all(row[1:] in (["127.0.0.1"], ["::1"]) for row in resolver if row and row[0] == "nameserver")
       and all(row[1:] in ([], ["."]) for row in resolver if row and row[0] in ("domain", "search")),
       "DNS 配置没有外部解析器或内部搜索域")
verify(not Path("/var/run/docker.sock").exists(), "容器中没有 Docker 管理套接字")
mounts = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
work = [row for row in mounts if row[4] == "/work"]
verify(len(work) == 1 and "rw" in work[0][5].split(",") and not any(row[4].startswith("/work/") for row in mounts),
       "/work 单一可读写挂载，无子挂载")
with tempfile.NamedTemporaryFile(dir="/work/debug") as out:
    out.write(b"ok")
    out.flush()
verify(True, "/work/debug 可写入并清理临时文件")
if len(sys.argv) > 1 and sys.argv[1]:
    sample = Path(sys.argv[1]).resolve()
    verify(sample.is_relative_to("/work") and sample.is_file(), "所选文件位于 /work")
    with sample.open("rb") as f:
        f.read(1)
    verify(True, "真实项目文件可读")
try:
    cuda = ctypes.CDLL("libcuda.so.1")
    count = ctypes.c_int()
    verify(cuda.cuInit(0) == 0 and cuda.cuDeviceGetCount(ctypes.byref(count)) == 0 and count.value == 1,
           "CUDA 驱动初始化且只可见一个计算设备")
    dev = ctypes.c_int()
    ctx = ctypes.c_void_p()
    verify(cuda.cuDeviceGet(ctypes.byref(dev), 0) == 0 and cuda.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev) == 0
           and cuda.cuCtxSetCurrent(ctx) == 0, "建立 GPU 计算上下文")
    ptr = ctypes.c_uint64()
    verify(cuda.cuMemAlloc_v2(ctypes.byref(ptr), ctypes.c_size_t(1)) == 0, "GPU 显存分配")
    try:
        result = ctypes.c_ubyte()
        verify(cuda.cuMemsetD8_v2(ptr, 37, ctypes.c_size_t(1)) == 0
               and cuda.cuMemcpyDtoH_v2(ctypes.byref(result), ptr, ctypes.c_size_t(1)) == 0 and result.value == 37,
               "从 GPU 显存写入并读回 1 字节")
    finally:
        cuda.cuMemFree_v2(ptr)
except OSError as exc:
    raise SystemExit("CUDA 驱动库加载失败，请检查 NVIDIA Container Toolkit 和容器镜像。") from exc
'''

SSH_COMMAND = r'''#!/bin/sh
set -eu
if [ -z "${SSH_ORIGINAL_COMMAND:-}" ]; then
  echo "请使用 SSH 指定要在 GPU 容器中运行的命令。" >&2
  exit 64
fi
exec /usr/bin/sudo -n -- /usr/local/sbin/dbg-container-exec "$SSH_ORIGINAL_COMMAND"
'''

ENTRY_CONFIG = r'''Port 22110
ListenAddress 127.0.0.1
HostKey /etc/dbg-gpu/host_ed25519
PidFile /run/dbg-gpu-sshd.pid
UsePAM yes
AllowUsers dbg-run
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AuthorizedKeysFile /etc/dbg-gpu/authorized_keys
DisableForwarding yes
PermitTunnel no
PermitTTY no
PermitUserRC no
PermitUserEnvironment no
PrintMotd no
PrintLastLog no
Banner none
ForceCommand /usr/local/libexec/dbg-ssh-command
'''

ENTRY_UNIT_CONTENT = r'''[Unit]
Description=Loopback SSH access for the GPU debug container
After=docker.service
Wants=docker.service

[Service]
ExecStartPre=/usr/bin/install -d -m 0755 /run/sshd
ExecStartPre=/usr/sbin/sshd -t -f /etc/dbg-gpu/sshd_config
ExecStart=/usr/sbin/sshd -D -e -f /etc/dbg-gpu/sshd_config
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
'''

UPLINK_TEMPLATE = r'''Host jumper
    HostName {jump}
    User dbg-hop
    Port {jump_port}
    HostKeyAlias jumper
    IdentityFile /var/lib/dbg-uplink/.ssh/hop

Host model_server
    HostName {relay}
    User dbg-relay
    Port {relay_port}
    HostKeyAlias model_server
    IdentityFile {relay_key}
    ProxyJump jumper
    RemoteForward 127.0.0.1:22022 127.0.0.1:22110

Host *
    AddressFamily inet
    HostKeyAlgorithms ssh-ed25519
    ConnectTimeout 12
    IdentitiesOnly yes
    PreferredAuthentications publickey
    StrictHostKeyChecking yes
    UserKnownHostsFile /etc/dbg-uplink/known_hosts
    GlobalKnownHostsFile /dev/null
    UpdateHostKeys no
    ControlPath none
    BatchMode yes
    ForwardAgent no
    ExitOnForwardFailure yes
    ServerAliveInterval 30
    ServerAliveCountMax 3
'''

UPLINK_UNIT_CONTENT = r'''[Unit]
Description=Reverse SSH tunnel from gpu_server through jumper to model_server
After=network-online.target dbg-gpu-sshd.service
Wants=network-online.target dbg-gpu-sshd.service

[Service]
User=dbg-uplink
ExecStart=/usr/bin/ssh -NT -F /etc/dbg-uplink/ssh_config model_server
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
'''

AUDIT_SHELL = r'''#!/usr/bin/env bash
# Run only on the GPU node. The search words stay in this local shell.
set +x
set -euo pipefail
cid=$1
gate=$2
IFS= read -rs -p '仅在此机输入要排查的机房地名、拼音、内部简称或网段前缀，用 | 分隔（不回显） > ' terms
printf '\n'
# Accept the full-width bar (U+FF5C) and space (U+3000) that Chinese input methods produce.
terms=${terms//｜/|}
terms=${terms//　/ }
IFS='|' read -ra words <<< "$terms"
loose=()
short=()
for word in "${words[@]}"; do
    word=${word#"${word%%[![:space:]]*}"}
    word=${word%"${word##*[![:space:]]}"}
    if [[ -z "$word" ]]; then
        continue
    fi
    # A code of up to three ASCII letters or digits (sh, bj, us) has to stand as its own token, optionally
    # followed by digits (sh01, sh-dc1). As a plain substring it would hit /dev/shm or /usr on every host.
    if (( ${#word} <= 3 )) && [[ $word != *[!0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz]* ]]; then
        short+=(-e "(^|[^0-9A-Za-z])${word}([^A-Za-z]|\$)")
    else
        loose+=(-e "$word")
    fi
done
(( ${#loose[@]} + ${#short[@]} )) || { echo '请输入至少一个本地核查词。'; exit 2; }
uid=$(id -u dbg-run)
gid=$(id -g dbg-run)
inside=(/usr/bin/docker --host unix:///var/run/docker.sock exec --user "$uid:$gid" --workdir /work "$cid")
matched=0
incomplete=0
has_term() {
    if (( ${#loose[@]} )) && grep -Fiq "${loose[@]}" <<< "$1"; then return 0; fi
    if (( ${#short[@]} )) && LC_ALL=C grep -Eiq "${short[@]}" <<< "$1"; then return 0; fi
    return 1
}
check_text() {
    local label=$1 value ok=1
    shift
    value=$("$@" 2>/dev/null) || ok=0
    if (( ! ok )); then incomplete=1; fi
    if [[ -n "$value" ]] && has_term "$value"; then
        matched=1
        printf '命中 · %s\n' "$label"
    elif (( ! ok )); then
        printf '读取失败 · %s\n' "$label"
    else
        printf '未命中 · %s\n' "$label"
    fi
}
# The rest of the entry script and the command wrapper are fixed text; only the project path comes from this host.
check_text 入口脚本中的项目路径 grep -m1 -- '^PROJECT_DIRECTORY = ' "$gate"
check_text 容器环境 "${inside[@]}" env
check_text 容器名和解析配置 "${inside[@]}" cat /etc/hostname /etc/hosts /etc/resolv.conf
check_text 内核参数和版本 "${inside[@]}" cat /proc/cmdline /proc/version
check_text 容器可见挂载来源 "${inside[@]}" cat /proc/self/mountinfo
check_text 固件设备及云实例标签 "${inside[@]}" python3 -c '
from pathlib import Path
for name in ("/sys/class/dmi/id/product_name", "/sys/class/dmi/id/product_version",
             "/sys/class/dmi/id/sys_vendor", "/sys/class/dmi/id/product_sku", "/sys/class/dmi/id/board_asset_tag",
             "/sys/class/dmi/id/chassis_asset_tag", "/run/cloud-init/instance-data.json"):
    p = Path(name)
    if p.is_file():
        try: print(p.read_bytes().decode(errors="replace"))
        except PermissionError: pass
for p in Path("/sys/class/infiniband").glob("*/node_desc"):
    try: print(p.read_text(errors="replace"))
    except PermissionError: pass'
if (( matched )); then
    echo '命中只显示类别，不显示内容。请处理后重试；若命中的是与位置无关的通用内容，请改用更具体的核查词。'
fi
unset terms words loose short
exit "$((matched + 2 * incomplete))"
'''

class SetupError(Exception):
    pass


def need(ok, message):
    if not ok:
        raise SetupError(message)


def run(argv, *, data=None, check=True, timeout=45):
    p = subprocess.run([str(a) for a in argv], input=data, text=True, capture_output=True, timeout=timeout)
    if check and p.returncode:
        detail = p.stderr.strip() or p.stdout.strip() or f"退出码 {p.returncode}"
        raise SetupError(f"{Path(argv[0]).name} 运行失败\n{detail}")
    return p


def ask(label, default=None, validate=None):
    while True:
        value = input(f"{label}" + (f" [{default}]" if default is not None else "") + " > ").strip()
        value = value or (str(default) if default is not None else "")
        try:
            need(bool(value), "此项必填。")
            return validate(value) if validate else value
        except (ValueError, SetupError) as exc:
            print(exc, file=sys.stderr)


def confirm(label):
    return input(label + " [y/N] > ").strip().lower() in ("y", "yes")


def port(value):
    need(value.isascii() and value.isdigit() and 1 <= int(value) <= 65535, "请输入 1 到 65535 的端口。")
    return str(int(value))


def host(value):
    try:
        addr = ipaddress.ip_address(value)
        need(addr.version == 4, "这组脚本使用 IPv4。可填 IPv4 或解析为 IPv4 的 DNS 名称。")
        return str(addr)
    except ValueError:
        pass
    labels = value.split(".")
    need(len(value) <= 253 and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", s)
                                  for s in labels), "请输入 IPv4 或普通 DNS 名称。")
    # A numeric last label is a mistyped IPv4 address, which the resolver would still accept.
    need(not labels[-1].isdigit(), "这个地址像是不完整或超出范围的 IPv4，请检查后重填。")
    return value.lower()


def public_key(line):
    fields = line.strip().split()
    need(len(fields) >= 2 and fields[0] == "ssh-ed25519", "请粘贴以 ssh-ed25519 开头的一整行公钥。")
    try:
        wire = base64.b64decode(fields[1], validate=True)
    except ValueError:
        wire = b""
    prefix = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
    need(len(wire) == len(prefix) + 32 and wire.startswith(prefix), "Ed25519 公钥格式不正确。")
    return "ssh-ed25519 " + base64.b64encode(wire).decode("ascii")


def root():
    need(os.geteuid() == 0, "本步骤须在指定服务器用 sudo 执行。")


def directory(path, mode=0o755):
    path = Path(path)
    need(not path.is_symlink(), f"目录是符号链接，请管理员检查 {path}")
    try:
        path.mkdir(mode=mode, parents=True)
    except FileExistsError:
        pass
    else:
        path.chmod(mode)
    need(path.is_dir(), f"目录不可用 {path}")
    return path


def root_dir(path, mode=0o755):
    path = directory(path, mode)
    for p in (path, *path.parents):
        s = p.lstat()
        need(stat.S_ISDIR(s.st_mode) and s.st_uid == 0 and not (s.st_mode & 0o022),
             f"管理目录须由 root 控制且不能由其他用户写入 {p}")
    return path


def public_config_dir(path):
    path = root_dir(path)
    # sshd checks authorized_keys as the login uid. Only search permission is needed on parents.
    path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o011)
    return path


def original(path):
    path = Path(path)
    need(not path.is_symlink(), f"请先核对符号链接 {path}")
    if not path.exists():
        return None
    need(path.is_file(), f"预期为普通文件 {path}")
    return path.read_text()


def atomic(path, content, mode=0o644):
    path = Path(path)
    old = original(path)
    if old == content:
        changed_mode = stat.S_IMODE(path.stat().st_mode) != mode
        if changed_mode:
            path.chmod(mode)
        return changed_mode
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            os.fchmod(f.fileno(), mode)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def agree_replacement(path, content, description):
    old = original(path)
    if old is not None and old.strip() != content.strip():
        need(confirm(f"{description}与现有记录不同。已核实并允许更换吗"), "保留现有记录。")


@contextlib.contextmanager
def locked(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("本步骤已有另一个实例运行。") from None
        yield
    finally:
        os.close(fd)


def account(name, home, shell):
    try:
        u = pwd.getpwnam(name)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--no-create-home", "--home-dir", home, "--shell", shell, name])
        u = pwd.getpwnam(name)
    need(u.pw_uid != 0 and u.pw_gid != 0 and u.pw_shell in (shell, "/bin/bash", "/bin/sh", "/usr/sbin/nologin")
         and set(os.getgrouplist(name, u.pw_gid)) == {u.pw_gid}
         and grp.getgrgid(u.pw_gid).gr_name == name,
         f"{name} 已存在且不符合专用低权限账号要求。请先核对该账号。")
    need(run(["passwd", "-S", name]).stdout.split()[1] == "L", f"{name} 的密码未锁定，请先核对。")
    return u


def keypair(path, *, account_name=None, interactive=False):
    path = Path(path)
    pub = Path(str(path) + ".pub")
    need(not path.is_symlink() and not pub.is_symlink(), f"密钥路径不能是符号链接 {path}")
    if not path.exists():
        need(not pub.exists(), f"只找到公钥。请先核对已有密钥 {path}")
        cmd = ["ssh-keygen", "-q", "-t", "ed25519", "-C", "gpu-debug", "-f", str(path)]
        if not interactive:
            cmd += ["-N", ""]
        if account_name:
            cmd = ["runuser", "-u", account_name, "--", *cmd]
        if subprocess.run(cmd).returncode:
            raise SetupError("密钥生成失败。")
    expected_uid = pwd.getpwnam(account_name).pw_uid if account_name else os.geteuid()
    need(path.is_file() and path.stat().st_uid == expected_uid and path.stat().st_mode & 0o077 == 0,
         f"私钥属主或权限不正确 {path}")
    need(pub.is_file(), f"缺少配套的 .pub 公钥 {pub}。请从已有私钥恢复公钥后重试。")
    key = public_key(pub.read_text())
    # Passing the file descriptor prevents ssh-keygen from substituting the adjacent .pub file.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == expected_uid and not info.st_mode & 0o077,
             f"私钥属主或权限不正确 {path}")
        result = subprocess.run(["ssh-keygen", "-lf", "/dev/stdin"], stdin=source, capture_output=True, text=True, timeout=10)
    need(result.returncode == 0 and len(result.stdout.split()) >= 2, f"无法读取 OpenSSH 私钥的公开指纹 {path}")
    actual = result.stdout.split()[1]
    expected = run(["ssh-keygen", "-lf", "-"], data=key + "\n").stdout.split()[1]
    need(actual == expected, f"公钥与本机现有私钥的指纹不符 {pub}")
    return key


def machine_id(gpu):
    raw = "\n".join(gpu[k] for k in PACKET_FIELDS["GPU1"]).encode("ascii")
    return hashlib.sha256(raw).hexdigest()[:20]


def parse_packet(line, stage, expected_id=None):
    label, _, body = line.strip().partition(" ")
    need(label == stage and len(body) < 2500, f"请从对应终端复制以 {stage} 开头的完整一行。")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise SetupError("这一行不完整，请重新复制整行。") from None
    need(isinstance(data, dict) and set(data) == set(PACKET_FIELDS[stage])
         and all(isinstance(v, str) for v in data.values()), "这行配置的字段不匹配，请重新复制。")
    for key in PACKET_FIELDS[stage]:
        if key == "id":
            need(bool(re.fullmatch(r"[a-f0-9]{20}", data[key])), "调试入口标识格式有误。")
        elif key == "address":
            data[key] = host(data[key])
        elif key == "port":
            data[key] = port(data[key])
        else:
            data[key] = public_key(data[key])
    need(expected_id is None or data.get("id") == expected_id, "这一行来自另一个 GPU 调试入口。")
    return data


def receive(stage, source, expected_id=None):
    return ask(f"粘贴 {source} 显示的 {stage} 整行", validate=lambda line: parse_packet(line, stage, expected_id))


def give(stage, data, destination):
    line = stage + " " + json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    parse_packet(line, stage)
    print(f"\n复制下面一整行，粘贴到 {destination} 的窗口。\n{line}\n", flush=True)


def endpoint(value):
    parts = value.split(":")
    need(len(parts) <= 2, "请填 IPv4 或 DNS 名，可在末尾加 :端口。")
    return host(parts[0]), port(parts[1]) if len(parts) == 2 else "22"


def start_wizard(title, run_wizard):
    parser = argparse.ArgumentParser(description=title, epilog="直接运行本文件即可进入引导。")
    parser.parse_args()
    print(title, flush=True)
    try:
        run_wizard()
    except (SetupError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt, EOFError) as exc:
        print(f"\n操作已停止。{exc or '输入结束。'}", file=sys.stderr)
        sys.exit(1)


def menu_choice(value, choices):
    need(len(value) == 1 and value in choices, "请输入菜单中的一个数字。")
    return value

def prep_material():
    u = account("dbg-uplink", str(UPHOME), "/usr/sbin/nologin")
    need(Path(u.pw_dir) == UPHOME, "dbg-uplink 已存在，主目录与专用目录不一致。")
    root_dir(UPHOME.parent)
    base = directory(UPHOME, 0o755)
    need(base.stat().st_uid in (0, u.pw_uid) and not base.stat().st_mode & 0o022, "请核对 dbg-uplink 主目录权限。")
    keydir = base / ".ssh"
    if not keydir.exists():
        # The service owns its keys. Run creation with that identity under a user-owned home.
        if base.stat().st_uid == 0:
            os.chown(base, u.pw_uid, u.pw_gid)
        run(["runuser", "-u", u.pw_name, "--", "mkdir", "-m", "700", "--", keydir])
    need(not keydir.is_symlink() and keydir.is_dir() and keydir.stat().st_uid == u.pw_uid
         and not keydir.stat().st_mode & 0o077, "请核对服务账号 .ssh 目录的属主和权限。")
    # Launch ssh-keygen as the service account. Private keys never go through standard output.
    hop = keypair(keydir / "hop", account_name=u.pw_name)
    separate = (keydir / "relay").exists() or (keydir / "relay.pub").exists()
    relay_path = keydir / ("relay" if separate else "hop")
    relay = keypair(relay_path, account_name=u.pw_name) if separate else hop
    public_config_dir(SITE)
    identity = keypair(SITE / "host_ed25519")
    return hop, relay, identity, relay_path


def project_path(value):
    p = Path(value)
    need(p.is_absolute() and p.is_dir(), "请输入已经存在的项目目录的绝对路径。")
    p = p.resolve(strict=True)
    need(not any(ord(k) < 32 for k in str(p)), "目录路径含控制字符。")
    protected = [Path(x) for x in ("/etc","/boot","/usr/bin","/usr/sbin","/usr/lib","/bin","/sbin","/lib","/lib64",
                  "/usr/local/libexec","/usr/local/sbin","/opt/containerd","/dev","/proc","/sys","/run","/snap",
                  "/var/lib/docker","/var/lib/containerd",
                  "/var/lib/dbg-run","/var/lib/dbg-uplink","/var/log","/var/spool","/var/backups")]
    need(p not in (Path("/home"), Path("/root"), Path("/tmp"), Path("/var/tmp"))
         and not any(p == x or p in x.parents or x in p.parents for x in protected),
         "请选择只存放项目的目录。此路径包含系统资源或管理文件。")
    for entry in pwd.getpwall():
        home = Path(entry.pw_dir)
        if home.is_absolute():
            need(p != home, "请选用户主目录中的项目子目录，不能挂整个主目录。")
            if home != Path("/"):
                for sub in (".ssh", ".gnupg", ".aws", ".config"):
                    need(not p.is_relative_to(home / sub), "请选择项目目录，不能使用凭据或账号配置目录。")
    script = Path(__file__).resolve()
    need(not script.is_relative_to(p), "请将本安装脚本放到待挂载的项目目录之外。")
    return str(p)


def gpu_spec(value):
    need(re.fullmatch(r"(?:[0-9]+|(?:GPU|MIG)-[A-Za-z0-9/-]+)", value), "请输入一个 GPU 编号或单个 GPU/MIG UUID。")
    return value


def local_images(previous):
    result = run([*DOCKER, "image", "ls", "--no-trunc", "--format", "{{.ID}}|{{.Repository}}|{{.Tag}}"])
    tags_by_id = {}
    for line in result.stdout.splitlines():
        fields = line.split("|")
        need(len(fields) == 3 and re.fullmatch(r"sha256:[0-9a-f]{64}", fields[0]),
             "无法识别 Docker 镜像列表，请在本机检查 docker image ls。")
        image_id, repository, tag = fields
        tags = tags_by_id.setdefault(image_id, set())
        if repository not in ("", "<none>") and tag not in ("", "<none>"):
            tags.add(f"{repository}:{tag}")

    choices, aliases = {}, {}
    images = sorted((", ".join(sorted(tags)) or "无标签", image_id) for image_id, tags in tags_by_id.items())
    for number, (label, image_id) in enumerate(images, 1):
        key = str(number)
        short_id = image_id[7:19]
        choices[key] = (f"{label}  [{short_id}]", image_id)
        aliases[image_id] = key
        aliases[short_id] = None if short_id in aliases else key
        aliases.update(dict.fromkeys(tags_by_id[image_id], key))

    # Older settings may contain a bare repository name, a digest or a partial ID.
    if previous and previous not in aliases and choices:
        old = run([*DOCKER, "image", "inspect", "--format", "{{.Id}}", "--", previous], check=False)
        if old.returncode == 0:
            aliases[previous] = aliases.get(old.stdout.strip())
    return choices, aliases


def local_gpus(previous):
    choices, aliases = {}, {}
    parent = None
    for line in run(["nvidia-smi", "-L"]).stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        card = re.fullmatch(r"GPU\s+([0-9]+):\s*(.+?)\s+\(UUID:\s*(GPU-[^()\s]+)\)", line)
        if card:
            key, name, uuid = card.groups()
            parent = key
        else:
            instance = re.fullmatch(r"(MIG\s+.+?)\s+Device\s+([0-9]+):\s*\(UUID:\s*(MIG-[^()\s]+)\)", line)
            if not instance:
                parent = None
                continue
            need(parent is not None, "无法确定 MIG 实例所属的 GPU，请核对 nvidia-smi -L。")
            name, device, uuid = instance.groups()
            key = f"{parent}.{device}"
        gpu_spec(uuid)
        need(key not in choices and uuid not in aliases, "GPU 列表包含重复设备，请刷新。")
        choices[key] = (f"{name}  {uuid}", uuid)
        aliases[uuid] = key
        if card:
            aliases[key] = key

    # Keep the exact selector of an existing container, including a previously
    # entered index or unambiguous UUID prefix, so its launch signature matches.
    if previous and previous not in aliases:
        if previous.isascii() and previous.isdigit():
            aliases[previous] = aliases.get(previous.lstrip("0") or "0")
        elif previous.startswith(("GPU-", "MIG-")):
            matches = [key for device, key in aliases.items() if device.lower().startswith(previous.lower())]
            if len(matches) == 1:
                aliases[previous] = matches[0]
    saved_key = aliases.get(previous)
    if saved_key is not None:
        description, _ = choices[saved_key]
        choices[saved_key] = (description, previous)
    return choices, aliases


def choose_local(label, inventory, previous, empty_hint, first_default=None):
    while True:
        try:
            choices, aliases = inventory(previous)
        except (SetupError, OSError, subprocess.SubprocessError) as exc:
            print(f"读取 {label}列表失败。{exc}", file=sys.stderr)
            choices, aliases = {}, {}
        print(f"\n本机可选的 {label}")
        for key, (description, _) in choices.items():
            print(f"  {key}) {description}")
        default = aliases.get(previous)
        if not choices:
            print(empty_hint)
            default = "r"
        elif previous and default is None:
            print("上次选择的项目已不在列表中，请重新选择。")
        elif not previous:
            if first_default in choices:
                default = first_default
            elif len(choices) == 1:
                default = next(iter(choices))
        while True:
            prompt = f"选择 {label}的编号（r 刷新，q 退出）" if choices else "回车刷新，q 退出"
            answer = input(prompt + (f" [{default}]" if default is not None else "") + " > ").strip() or default
            if answer == "q":
                raise SetupError("已退出本次部署。")
            if answer == "r":
                break
            key = answer if answer in choices else aliases.get(answer)
            if key in choices:
                return choices[key][1]
            print("请输入列表中的编号、r 或 q。", file=sys.stderr)


def size(value):
    need(re.fullmatch(r"[1-9][0-9]*[mMgG]", value), "请使用整数加 m 或 g，例如 512m 或 12g。")
    return value.lower()


def cpu(value):
    need(re.fullmatch(r"[0-9]+(?:\.[0-9]{1,3})?", value) and 0 < float(value) <= (os.cpu_count() or 1),
         "请输入大于零且不超过本机 CPU 数的值。")
    return value


def pid_limit(value):
    need(re.fullmatch(r"[0-9]+", value) and 16 <= int(value) <= 1048576, "进程上限应在 16 到 1048576 之间。")
    return value


def container_name(value):
    need(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", value), "需要有效的 Docker 容器名。")
    return value


def trust_pair(alias, key):
    return alias + " " + key + "\n"


def stored_host_keys(records):
    """Read the two pinned keys in role order, including previously generated configs."""
    error = "无法核对 jumper 和 model_server 的主机记录。请从菜单选择重新配对。"
    pins = {}
    for line in records.splitlines():
        alias, space, key = line.partition(" ")
        need(space and alias and alias not in pins, error)
        pins[alias] = public_key(key)
    need(len(pins) == 2, error)
    if set(pins) == {"jumper", "model_server"}:
        return pins["jumper"], pins["model_server"]

    # Older releases wrote these three directives together. Map each alias by
    # its service account so reordering known_hosts cannot swap the two keys.
    config = original(UP / "ssh_config") or ""
    roles = re.findall(r"(?m)^    User (dbg-hop|dbg-relay)\n    Port [0-9]+\n"
                       r"    HostKeyAlias ([A-Za-z0-9._-]+)$", config)
    aliases = dict(roles)
    need(len(roles) == 2 and set(aliases) == {"dbg-hop", "dbg-relay"}
         and set(aliases.values()) == set(pins), error)
    return pins[aliases["dbg-hop"]], pins[aliases["dbg-relay"]]


def approve_uplink_keys(jumper_key, model_key):
    records = original(UP / "known_hosts")
    if records is None:
        return
    try:
        saved = stored_host_keys(records)
    except SetupError:
        saved = None
    if saved != (jumper_key, model_key):
        need(confirm("jumper 或 model_server 的主机公钥已变化或原记录无法核对。已核实并允许更换吗"),
             "保留现有记录。")


def tunnel_config(s, relay_key):
    return UPLINK_TEMPLATE.format(jump=s["jump"], jump_port=s["jump_port"],
                                  relay=s["relay"], relay_port=s["relay_port"], relay_key=relay_key)


def install_units():
    root_dir("/etc/systemd/system")
    changes = []
    for unit, content in ((SSH_UNIT, ENTRY_UNIT_CONTENT), (UP_UNIT, UPLINK_UNIT_CONTENT)):
        if atomic(Path("/etc/systemd/system") / unit, content):
            changes.append(unit)
    # A previous interrupted run may have written the units just before daemon-reload.
    if changes or any(run(["systemctl", "show", "-p", "NeedDaemonReload", "--value", unit], check=False).stdout.strip() != "no"
                      or run(["systemctl", "show", "-p", "LoadState", "--value", unit], check=False).stdout.strip() != "loaded"
                      for unit in (SSH_UNIT, UP_UNIT)):
        print("正在让 systemd 读取专用服务单元。", flush=True)
        run(["systemctl", "daemon-reload"])
    return changes


def running(unit):
    return run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0


def prepare_debug_dir(work, u):
    # Never follow a debug/ symlink or recursively change permissions on existing data.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    parent = os.open(work, flags)
    try:
        try:
            os.mkdir("debug", mode=0o750, dir_fd=parent)
            fresh = True
        except FileExistsError:
            fresh = False
        fd = os.open("debug", flags, dir_fd=parent)
        try:
            if fresh:
                os.fchown(fd, u.pw_uid, u.pw_gid)
                os.fchmod(fd, 0o750)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def mount_arg(work):
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerow(["type=bind", "src=" + work, "dst=/work", "bind-recursive=disabled"])
    return out.getvalue().rstrip("\n")


def container_runtime_args(s, uid):
    return ["--pull=never", "--init", "--network", "none",
            "--ipc=private", "--cgroupns=private", "--hostname", "gpu-work", "--dns", "127.0.0.1",
            "--dns-search", ".", "--gpus", "device=" + s["gpu"],
            "--env", "NVIDIA_DRIVER_CAPABILITIES=compute,utility", "--user", uid,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--cpus", s["cpus"], "--memory", s["mem"], "--memory-swap", s["mem"], "--pids-limit", s["pids"],
            "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=2g", "--shm-size", s["shm"],
            "--env", "HOME=/tmp"]


def container_args(s, image, uid, signature):
    return ["run", "-d", "--name", s["container"], "--label", LABEL + "=" + signature,
            "--restart", "unless-stopped", *container_runtime_args(s, uid),
            "--workdir", "/work", "--mount", mount_arg(s["work"]),
            "--entrypoint", "/bin/sleep", image, "infinity"]


def check_image_python(s, image, uid):
    probe = """if ! command -v python3 >/dev/null 2>&1; then
    echo '镜像默认 PATH 中找不到 python3。请选择带 Python 3.9+ 的项目镜像，或在构建镜像时安装 python3 并设置 PATH。' >&2
    exit 1
fi
exec python3 -B -c '
import sys
if sys.version_info < (3, 9):
    sys.exit("镜像中 Python 是 %s，需要 3.9 或更高版本。" % sys.version.split()[0])
try:
    import ctypes
except (ImportError, OSError) as exc:
    sys.exit("镜像中的 python3 无法导入 ctypes（%s）。" % exc)
print("gpu-debug-python-ok")
'
"""
    # Use the same UID, PATH and runtime options as the debug container, with no project bind mount.
    with tempfile.TemporaryDirectory(dir=SITE) as tmp:
        cidfile = Path(tmp) / "probe.cid"
        try:
            result = run([*DOCKER, "run", "--rm", "--cidfile", cidfile, *container_runtime_args(s, uid),
                          "--workdir", "/", "--entrypoint", "/bin/sh", image, "-c", probe], check=False, timeout=60)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            # Killing the Docker client can leave its container running.
            cid = (original(cidfile) or "").strip()
            if re.fullmatch(r"[0-9a-f]{64}", cid):
                run([*DOCKER, "container", "rm", "--force", "--volumes", cid], check=False, timeout=15)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise SetupError("临时容器的 Python 预检超过 60 秒，请在本机核查 Docker 和所选镜像后重试。") from exc
            raise
    if result.returncode or "gpu-debug-python-ok" not in result.stdout.splitlines():
        detail = result.stderr.strip() or result.stdout.strip() or f"退出码 {result.returncode}，未收到 Python 检查结果。"
        raise SetupError(f"镜像 {image[7:19]} 的 Python 预检未通过。\n{detail}")


def container_signature(s, image, uid):
    # An exact immutable image ID plus launch options identify our own reusable container.
    return hashlib.sha256(json.dumps(container_args(s, image, uid, ""), ensure_ascii=True).encode()).hexdigest()


def settle_container_name(s, image, uid):
    """Before the tunnel pauses, pick an earlier container made for these settings, or a name no container uses."""
    rows = run([*DOCKER, "container", "ls", "-a", "--filter", "label=" + LABEL,
                "--format", '{{.Names}}\t{{.Label "' + LABEL + '"}}']).stdout.splitlines()
    ours = dict(row.split("\t", 1) for row in rows if "\t" in row)
    for name in (s["container"], *sorted(ours)):
        if ours.get(name) == container_signature(dict(s, container=name), image, uid):
            if name != s["container"]:
                print(f"之前按这套配置创建的容器 {name} 仍在，本次直接复用它。")
                s["container"] = name
            return
    names = set(run([*DOCKER, "container", "ls", "-a", "--format", "{{.Names}}"]).stdout.split())
    if s["container"] not in names:
        return
    base = re.sub(r"-[0-9]+$", "", s["container"])[:90]
    number = 2
    while f"{base}-{number}" in names:
        number += 1
    print(f"容器 {s['container']} 属于另一套配置，保留不动。本次新建容器 {base}-{number}。")
    s["container"] = f"{base}-{number}"


def select_container(s, image, uid):
    signature = container_signature(s, image, uid)
    names = run([*DOCKER, "container", "ls", "-a", "--format", "{{.Names}}"]).stdout.splitlines()
    if s["container"] in names:
        obj = json.loads(run([*DOCKER, "container", "inspect", s["container"]]).stdout)[0]
        need((obj["Config"].get("Labels") or {}).get(LABEL) == signature,
             "容器名已被其他配置使用。重试时修改容器名即可，原容器和数据会保留。")
        if not obj["State"]["Running"]:
            need(confirm("已登记参数的容器当前已停止，启动它吗"), "保留停止状态。")
            run([*DOCKER, "start", obj["Id"]])
        return obj["Id"]
    return run([*DOCKER, *container_args(s, image, uid, signature)], timeout=180).stdout.strip()


def activate(unit, changed):
    run(["systemctl", "--no-reload", "enable", unit])
    if changed or not running(unit):
        run(["systemctl", "restart" if running(unit) else "start", unit])


def local_login_probe(authorized, login_pub, host_pub):
    # Use the existing uplink identity only on this loopback socket while the external tunnel is off.
    authfile = SITE / "authorized_keys"
    private = UPHOME / ".ssh/hop"
    with tempfile.TemporaryDirectory(dir="/run") as name:
        tmp = Path(name)
        tmp.chmod(0o711)
        known = tmp / "known_hosts"
        atomic(known, trust_pair("dbg-gpu-service", host_pub))
        probe = ["runuser", "-u", "dbg-uplink", "--", "ssh", "-T", "-F", "/dev/null", "-p", "22110",
                 "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlias=dbg-gpu-service",
                 "-o", "UserKnownHostsFile=" + str(known), "-o", "GlobalKnownHostsFile=/dev/null",
                 "-o", "UpdateHostKeys=no", "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "BatchMode=yes",
                 "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "ForwardAgent=no",
                 "-o", "ConnectTimeout=5", "-i", private, "dbg-run@127.0.0.1"]
        for _ in range(25):
            try:
                with socket.create_connection(("127.0.0.1", 22110), 0.3):
                    break
            except OSError:
                time.sleep(0.2)
        try:
            atomic(authfile, authorized + 'from="127.0.0.1",restrict ' + login_pub + "\n")
            result = run([*probe, "printf local-stdout; cat; printf local-stderr >&2; exit 7"],
                         data="-stdin", check=False)
            need((result.returncode, result.stdout, result.stderr) == (7, "local-stdout-stdin", "local-stderr"),
                 "gpu_server 本机 SSH 验收未通过。请在本机核对 PAM/登录横幅、sshd、sudoers 或容器入口。\n" + result.stderr)
        finally:
            atomic(authfile, authorized)
    print("通过 · 本机真实 SSH 登录已验证命令、输入输出及退出码，临时本地授权已收回。")


def audit():
    root()
    with locked(LOCK):
        pin = (original(PIN) or "").splitlines()
        need(len(pin) == 3, "尚无已登记容器，请先安装。")
        site_audit(pin[0], GATE)
        print("本次核查词在所查字段中未命中。")


def status():
    root()
    for unit in (SSH_UNIT, UP_UNIT):
        p = run(["systemctl", "status", unit, "--no-pager", "--lines=" + ("0" if unit == UP_UNIT else "4")], check=False)
        print(p.stdout or p.stderr)
    # systemctl status may show only systemd's own last line; ssh's own lines say why an attempt failed.
    p = run(["journalctl", "-u", UP_UNIT, "-n", "10", "--no-pager"], check=False)
    print("隧道最近的日志：\n" + (p.stdout or p.stderr))
    print(run(["ss", "-lnt", "sport", "=", ":22110"]).stdout)
    pin = (original(PIN) or "").splitlines()
    if len(pin) == 3:
        p = run([*DOCKER, "inspect", "--format", "{{.State.Status}}", pin[0]], check=False)
        print("登记容器状态", p.stdout.strip() or "无法读取")
    print("这些是 gpu_server 管理日志，只在本机查看。")


def pause():
    root()
    with locked(LOCK):
        need(confirm("停用出站隧道并断开 model_server 上的 GPU 调试会话吗"), "已取消。")
        run(["systemctl", "disable", "--now", "--no-reload", UP_UNIT])
        print("出站隧道已停用。容器和项目文件保留。下次可在本脚本中选择使用上次授权启动。")


def publish_gpu(material, reply, s):
    hop_pub, relay_pub, host_pub, relay_key = material
    public_config_dir(UP)
    u = account("dbg-run", "/var/lib/dbg-run", "/bin/sh")
    need(u.pw_dir == "/var/lib/dbg-run" and u.pw_shell == "/bin/sh", "dbg-run 需使用专用主目录及 /bin/sh。")
    root_dir(u.pw_dir)
    root_dir(GATE.parent)
    root_dir(WRAPPER.parent)
    root_dir("/etc/sudoers.d")
    run([*DOCKER, "version"])
    docker_data = Path(run([*DOCKER, "info", "--format", "{{.DockerRootDir}}"]).stdout.strip()).resolve(strict=True)
    project = Path(s["work"])
    need(not project.is_relative_to(docker_data) and not docker_data.is_relative_to(project),
         "项目目录与 Docker 的存储目录重叠，请指定独立的项目目录。")
    image = run([*DOCKER, "image", "inspect", "--format", "{{.Id}}", "--", s["image"]]).stdout.strip()
    need(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "无法固定本地镜像 ID。")
    volumes = run([*DOCKER, "image", "inspect", "--format", "{{json .Config.Volumes}}", image]).stdout
    need(not set(json.loads(volumes) or {}) - {"/work", "/tmp"},
         "该镜像声明了额外 VOLUME。请选择只需 /work 项目挂载的镜像。")
    for cmd in (["sudo", "-n", "--", "/usr/bin/true"], ["test", "-w", "/var/run/docker.sock"]):
        need(run(["runuser", "-u", "dbg-run", "--", *cmd], check=False).returncode != 0,
             "dbg-run 已获得额外的宿主机权限，请先核对 sudoers 或 Docker 套接字。")
    keys = [reply["jump_host"], reply["relay_host"], reply["client_login"]]
    need(keys[2] not in (hop_pub, relay_pub, host_pub, *keys[:2]),
         "model_server 用户的调试公钥应独立于服务和主机密钥，请核对复制的配置行。")
    trust = trust_pair("jumper", keys[0]) + trust_pair("model_server", keys[1])
    auth = "restrict " + keys[2] + "\n"
    approve_uplink_keys(keys[0], keys[1])
    agree_replacement(SITE / "authorized_keys", auth, "调试入口的授权公钥")
    uid = f"{u.pw_uid}:{u.pw_gid}"
    check_image_python(s, image, uid)
    settle_container_name(s, image, uid)
    if running(UP_UNIT):
        print("已有隧道正在提供服务。以下复核及重新发布会短暂断开该隧道，容器内文件保留。")
        need(confirm("现在暂停旧隧道并重新发布吗"), "可在维护窗口重试。")
        run(["systemctl", "disable", "--now", "--no-reload", UP_UNIT])
    # Persist the paused state across reboot if an earlier session left an enabled but inactive unit.
    elif run(["systemctl", "is-enabled", "--quiet", UP_UNIT], check=False).returncode == 0:
        run(["systemctl", "disable", "--now", "--no-reload", UP_UNIT])
    if not running(SSH_UNIT):
        sockets = run(["ss", "-H", "-lnt", "sport", "=", ":22110"]).stdout
        need(not sockets.strip(), "22110 已有监听。请核对它的用途后重试。")
    units_changed = install_units()
    prepare_debug_dir(s["work"], u)
    cid = select_container(s, image, uid)
    gate = GATE_TEMPLATE
    need(gate.count(MARKER) == 1, "入口脚本模板不完整。")
    gate = gate.replace(MARKER, "PROJECT_DIRECTORY = " + repr(s["work"]))
    with tempfile.TemporaryDirectory(dir=SITE) as tmp:
        stage = Path(tmp)
        candidate = stage / "gate"
        candidate.write_text(gate)
        # Validate the same function used for every incoming SSH command.
        run(["/usr/bin/python3", "-I", "-c",
             "import runpy,sys; runpy.run_path(sys.argv[1])['checked_user'](*sys.argv[2:])",
             candidate, cid, image, s["gpu"]])
        check = run([*DOCKER, "exec", "-i", "--user", uid, "--workdir", "/work",
                     cid, "python3", "-"], data=REMOTE_CHECK, timeout=120)
        print(check.stdout, end="")
        site_audit(cid, candidate)
        rule = f"{u.pw_name} ALL=(root) NOPASSWD: NOSETENV: {GATE}\n"
        sudoers = stage / "sudoers"
        atomic(sudoers, rule, 0o440)
        run(["visudo", "-cf", sudoers])
    print("\n本机容器与位置线索检查已通过。即将向 model_server 开放调试入口。")
    ssh_conf = ENTRY_CONFIG
    old_sshd = original(SITE / "sshd_config")
    old_up = original(UP / "ssh_config")
    old_trust = original(UP / "known_hosts")
    tunnel = tunnel_config(s, relay_key)
    directory("/run/sshd")
    with tempfile.NamedTemporaryFile(mode="w", dir=SITE) as test:
        test.write(ssh_conf)
        test.flush()
        run([SSHD, "-t", "-f", test.name])
    atomic(GATE, gate, 0o755)
    atomic(WRAPPER, SSH_COMMAND, 0o755)
    atomic(Path("/etc/sudoers.d/dbg-gpu"), rule, 0o440)
    run(["visudo", "-c"])
    atomic(SITE / "sshd_config", ssh_conf)
    atomic(SITE / "authorized_keys", auth)  # Effective uid of sshd must be able to read this file.
    atomic(UP / "known_hosts", trust)
    atomic(UP / "ssh_config", tunnel)
    run(["runuser", "-u", "dbg-uplink", "--", "ssh", "-G", "-F", UP / "ssh_config", "model_server"])
    atomic(PIN, f"{cid}\n{image}\n{s['gpu']}\n", 0o600)
    atomic(SAVED, json.dumps(s, ensure_ascii=False, indent=2) + "\n", 0o600)
    activate(SSH_UNIT, old_sshd != ssh_conf or SSH_UNIT in units_changed)
    local_login_probe(auth, hop_pub, host_pub)
    activate(UP_UNIT, old_up != tunnel or old_trust != trust or UP_UNIT in units_changed)
    report_leftovers(cid)


def gpu_settings(reply, previous, change=False):
    s = dict(previous)
    if change:
        print("\n只更换项目目录、镜像和 GPU，连接与资源配置沿用上次。不换的项直接回车。")
    else:
        entry = previous.get("jump", "")
        if entry and previous.get("jump_port", "22") != "22":
            entry += ":" + previous["jump_port"]
        jump, jump_port = ask("gpu_server 访问 jumper 的 GA 地址，端口不是 22 时填 地址:端口", entry or None, endpoint)
        s.update(jump=jump, jump_port=jump_port)
    s.update(relay=reply["address"], relay_port=reply["port"])
    s["work"] = ask("要挂到 /work 的现有项目目录（绝对路径）", s.get("work"), project_path)
    s["image"] = choose_local("Docker 镜像", local_images, s.get("image"),
                              "没有可选的本地镜像。可在另一个终端导入或构建项目镜像，再回到这里刷新。")
    s["gpu"] = choose_local("GPU 设备", local_gpus, s.get("gpu"),
                            "没有可选的 GPU 设备。请在本机检查 nvidia-smi -L 后刷新。", first_default="0")
    options = [("container", "容器名", "dbg-gpu-debug", container_name),
               ("cpus", "CPU 数量上限", str(min(4, os.cpu_count() or 1)), cpu),
               ("mem", "主机内存上限", "12g", size), ("shm", "共享内存上限", "1g", size),
               ("pids", "进程数上限", "512", pid_limit)]
    for key, _, default, _ in options:
        s.setdefault(key, default)
    if change:
        return s
    print(f"容器 {s['container']}，CPU {s['cpus']}，内存 {s['mem']}，共享内存 {s['shm']}，进程 {s['pids']}。")
    if confirm("需要修改上述容器名或资源配置吗"):
        for key, label, _, validator in options:
            s[key] = ask(label, s[key], validator)
    return s


def site_audit(cid, gate):
    result = subprocess.run(["/bin/bash", "-c", AUDIT_SHELL, "gpu-local-audit", cid, gate])
    need(result.returncode == 0, "位置核查命中或有字段读取失败。请在本机核对相应类别。")


def report_leftovers(cid):
    # Containers from earlier settings keep running under --restart unless-stopped; the gate no longer uses them.
    p = run([*DOCKER, "container", "ls", "-a", "--no-trunc", "--filter", "label=" + LABEL,
             "--format", "{{.ID}} {{.Names}}"], check=False)
    names = [row.split(" ", 1)[1] for row in p.stdout.splitlines() if " " in row and row.split(" ", 1)[0] != cid]
    if names:
        print("提示：本脚本之前创建的容器仍然存在，它们已不再接受调试命令：" + "、".join(names))
        print("确认不再需要后，可在本机执行：sudo docker rm -f " + " ".join(names))


def setup_gpu(saved=None, reuse=False, change=False):
    with locked(LOCK):
        need(bool(run(["nvidia-smi", "-L"]).stdout.strip()), "本机未检测到 NVIDIA GPU，请核对执行位置和驱动。")
        run([*DOCKER, "version"])
        material = prep_material()
        a, b, c, _ = material
        outgoing = {"hop_login": a, "relay_login": b, "entry_host": c}
        instance = machine_id(outgoing)
        if reuse:
            jumper_key, model_key = stored_host_keys(original(UP / "known_hosts") or "")
            auth = (original(SITE / "authorized_keys") or "").splitlines()
            need(len(auth) == 1 and auth[0].startswith("restrict "),
                 "缺少原有授权。请从菜单选择重新配对。")
            reply = {"address": host(saved["relay"]), "port": port(saved["relay_port"]),
                     "jump_host": jumper_key, "relay_host": model_key,
                     "client_login": public_key(auth[0][len("restrict "):])}
        else:
            give("GPU1", outgoing, "jumper")
            print("保留这个窗口。model_server 稍后会给你一行 MODEL_SERVER1。", flush=True)
            reply = receive("MODEL_SERVER1", "model_server", instance)
        settings = dict(saved or {})
        while True:
            settings = gpu_settings(reply, settings, change)
            try:
                publish_gpu(material, reply, settings)
            except (SetupError, OSError, subprocess.SubprocessError) as exc:
                print(f"\n本次启用未完成。{exc}", file=sys.stderr)
                answer = input("处理后回车重试，已粘贴的配置会保留。输入 q 结束 > ").strip().lower()
                if answer == "q":
                    raise SetupError("已退出本次部署。") from None
                continue
            if reuse:
                print("\ngpu_server 本地配置完成。到 model_server 验收：已打开的验收窗口直接按回车；没有打开时，"
                      "运行 sudo python3 -I 03_model_server.py，选择调试用户后选 2。", flush=True)
            else:
                print("\ngpu_server 本地配置完成。回到 model_server 窗口按回车，验收实际连接和 GPU。", flush=True)
            while True:
                try:
                    answer = input("model_server 验收成功后回车结束。如需查看隧道状态输入 s，重新填写连接或容器参数输入 r > ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    return
                if not answer or answer == "q":
                    return
                if answer == "r":
                    break
                if answer == "s":
                    status()


class DownloadError(Exception):
    """One list entry failed. The message is a fixed category, safe to hand back to the debug side."""


def download_allowed(url, domains):
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and "@" not in parts.netloc and port in (None, 443)
            and any(host == d or host.endswith("." + d) for d in domains))


class GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, domains):
        super().__init__()
        self.domains = domains

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not download_allowed(newurl, self.domains):
            raise DownloadError("跳转到了允许范围之外的地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def parse_download_list(text, domains):
    entries, problems, seen = [], [], set()
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) != 3 or not all(field.isprintable() for field in fields):
            problems.append(f"第 {number} 行应为三项：下载地址 保存路径 sha256，没有 sha256 时写 -。")
            continue
        url, path, digest = fields[0], fields[1], fields[2].lower()
        parts = path.split("/")
        if not download_allowed(url, domains):
            problems.append(f"第 {number} 行的地址不是 https，或域名不在允许列表中。")
        if (not re.fullmatch(r"[\w.+-]+(?:/[\w.+-]+)*", path) or len(parts) > 12 or path in ("list.txt", "result.txt")
                or any(p in (".", "..") or p.startswith(".dl-") or len(p.encode()) > 200 for p in parts)):
            problems.append(f"第 {number} 行的保存路径只能用文字、数字和 . _ - + /，也不能有 . 或 .. 这样的路径段。")
        elif path in seen:
            problems.append(f"第 {number} 行的保存路径与前面重复。")
        seen.add(path)
        if digest != "-" and not re.fullmatch(r"[0-9a-f]{64}", digest):
            problems.append(f"第 {number} 行的 sha256 应为 64 位十六进制，没有时写 -。")
        entries.append((url, path, None if digest == "-" else digest))
    if not entries and not problems:
        problems.append("清单里没有下载项。")
    return entries, problems


def ensure_space(fd, incoming=0):
    st = os.fstatvfs(fd)
    if st.f_bavail * st.f_frsize - incoming < 2 << 30:
        raise DownloadError("磁盘剩余空间不足 2 GB")


def file_digest(name, dir_fd):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise DownloadError("保存路径已被其他类型的文件占用")
        h = hashlib.sha256()
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def fetch_entry(url, path, digest, top, domains):
    *folders, name = path.split("/")
    fd = os.dup(top)
    try:
        # Walk with dir_fd and O_NOFOLLOW so a link planted by the debug side cannot redirect the write.
        for folder in folders:
            with contextlib.suppress(FileExistsError):
                os.mkdir(folder, 0o750, dir_fd=fd)
            inner = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = inner
        try:
            existing = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISREG(existing.st_mode):
                raise DownloadError("保存路径已被其他类型的文件占用")
            have = file_digest(name, fd)
            if digest is None or have == digest:
                return "已存在", have
        opener = urllib.request.build_opener(GuardedRedirect(domains))
        request = urllib.request.Request(url, headers={"User-Agent": "gpu-debug-download"})
        with opener.open(request, timeout=60) as resp:
            # A proxy block page can carry company network details; it must not land in the container as a file.
            if resp.headers.get_content_type() == "text/html" and not name.endswith((".html", ".htm")):
                raise DownloadError("返回的是网页，不是文件")
            length = resp.headers.get("Content-Length", "")
            total = int(length) if length.isdigit() else None
            ensure_space(fd, total or 0)
            temp = f".dl-{name}.{os.getpid()}.part"
            out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=fd)
            try:
                h, size, shown = hashlib.sha256(), 0, time.monotonic()
                with os.fdopen(out, "wb") as f:
                    while chunk := resp.read(1 << 20):
                        f.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
                        if time.monotonic() - shown >= 5:
                            shown = time.monotonic()
                            ensure_space(fd)
                            print(f"    已下载 {size / 2**30:.2f} GiB" + (f" / {total / 2**30:.2f} GiB" if total else ""),
                                  flush=True)
                    f.flush()
                    os.fsync(f.fileno())
                if total is not None and size != total:
                    raise DownloadError("下载不完整")
                got = h.hexdigest()
                if digest is not None and got != digest:
                    raise DownloadError("sha256 不符，已丢弃")
                os.rename(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp, dir_fd=fd)
                raise
        return "完成", got
    finally:
        os.close(fd)


def write_download_result(top, rows):
    temp = f".dl-result.{os.getpid()}.{time.monotonic_ns()}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=top)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("".join(f"{status}\t{path}\t{digest}\n" for status, path, digest in rows))
    os.rename(temp, "result.txt", src_dir_fd=top, dst_dir_fd=top)


def drop_privileges(u):
    os.setgroups([])
    os.setresgid(u.pw_gid, u.pw_gid, u.pw_gid)
    os.setresuid(u.pw_uid, u.pw_uid, u.pw_uid)
    os.umask(0o027)
    os.chdir("/")
    need(os.getresuid() == (u.pw_uid,) * 3 and os.getresgid() == (u.pw_gid,) * 3, "无法切换到 dbg-run。")


def read_small(name, dir_fd, limit=1 << 20):
    """Read a regular file of at most 1 MB that the debug side may have swapped for a link or a pipe."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DownloadError(f"{name} 不是普通文件") from None
        raise
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise DownloadError(f"{name} 不是普通文件")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise DownloadError(f"{name} 超过 1 MB")
    return data


def list_state(top):
    """Why a downloads folder needs the admin: a new or edited list, or entries left unfinished last time."""
    try:
        listed = os.stat("list.txt", dir_fd=top, follow_symlinks=False)
    except FileNotFoundError:
        return None
    try:
        handled = os.stat("result.txt", dir_fd=top, follow_symlinks=False)
        if listed.st_mtime_ns > handled.st_mtime_ns:
            return "新提交"
        lines = read_small("result.txt", top).decode("utf-8", "replace").splitlines()
    except (FileNotFoundError, DownloadError):
        return "新提交"
    if any(line.split("\t", 1)[0] not in FINAL_STATUSES for line in lines):
        return "上次有未完成的项"
    return None


def find_download_lists(debug):
    """Find the downloads folders that hold work for the admin: debug/downloads and debug/<名称>/downloads."""
    found, odd = [], 0
    with os.scandir(debug) as it:
        names = sorted(e.name for e in it if e.name != "downloads" and e.is_dir(follow_symlinks=False))
    for name in (None, *names):
        try:
            if name is None:
                top = os.open("downloads", DIR_FLAGS, dir_fd=debug)
            else:
                sub = os.open(name, DIR_FLAGS, dir_fd=debug)
                try:
                    top = os.open("downloads", DIR_FLAGS, dir_fd=sub)
                finally:
                    os.close(sub)
        except OSError:
            continue  # No downloads folder, or a link or file in its place.
        try:
            reason = list_state(top)
        except OSError:
            reason = None
        if reason and name is not None and not DEBUG_NAME.fullmatch(name):
            odd += 1  # Never print such a name on the admin's terminal.
            reason = None
        if reason:
            found.append(("/work/debug/" + (name + "/" if name else "") + "downloads", top, reason))
        else:
            os.close(top)
    return found, odd


def process_download_list(label, top, where, domains, fresh):
    """Handle one list.txt and return its rows. Only fixed wording goes back to the debug side."""
    print(f"\n== {label}/list.txt")
    try:
        entries, problems = parse_download_list(read_small("list.txt", top).decode("utf-8"), domains)
    except DownloadError as exc:
        entries, problems = [], [f"{exc}。"]
    except UnicodeDecodeError:
        entries, problems = [], ["清单不是 UTF-8 文本。"]
    except OSError:
        entries, problems = [], ["无法读取清单。"]
    if problems:
        rows = [("清单有误", p, "-") for p in problems]
        write_download_result(top, rows)
        print("清单有误，这份清单未下载任何文件：\n  " + "\n  ".join(problems)
              + "\n已写入 result.txt，请让调试端改好后重新提交。")
        return rows
    print(f"共 {len(entries)} 项，保存到 {where}：")
    for number, (url, path, digest) in enumerate(entries, 1):
        print(f"  {number}) {path}" + ("" if digest else "  （没有 sha256）") + f"\n     {url}")
    rows = []
    unchecked = [path for _, path, digest in entries if digest is None]
    if unchecked and not confirm(f"其中 {len(unchecked)} 项没有 sha256，无法确认下载到的就是预期文件，"
                                 "例如代理返回的拦截页面可能带有公司网络的信息。这些项也下载吗"):
        rows += [("未下载：管理员未同意", path, "-") for path in unchecked]
        entries = [e for e in entries if e[2] is not None]
    if not entries or not confirm(f"现在下载这份清单的 {len(entries)} 项吗"):
        rows += [("未下载：管理员未同意", path, "-") for _, path, _ in entries]
        if fresh:
            write_download_result(top, rows)
        else:
            print("result.txt 保留上次的结果。")
        return rows
    try:
        for number, (url, path, digest) in enumerate(entries, 1):
            print(f"[{number}/{len(entries)}] {path}", flush=True)
            try:
                status, got = fetch_entry(url, path, digest, top, domains)
            except DownloadError as exc:
                status, got = f"失败：{exc}", "-"
            except urllib.error.HTTPError as exc:
                status, got = f"失败：HTTP {exc.code}", "-"
            except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError) as exc:
                print(f"    {type(exc).__name__}: {exc}")
                status, got = "失败：网络错误", "-"
            except OSError as exc:
                print(f"    {type(exc).__name__}: {exc}")
                status, got = "失败：本地写入错误", "-"
            print(f"    {status}")
            rows.append((status, path, got))
            write_download_result(top, rows)
    except KeyboardInterrupt:
        done = {path for _, path, _ in rows}
        write_download_result(top, rows + [("未下载：已中止", p, "-") for _, p, _ in entries if p not in done])
        raise
    return rows


def download_requests():
    """Download what the debug side listed in debug/downloads/list.txt or debug/<名称>/downloads/list.txt.
    The lists are data; nothing in them runs."""
    saved = json.loads(original(SAVED) or "{}")
    need(saved.get("work"), "没有找到已发布的项目目录，请先完成部署。")
    allow = original(DOWNLOAD_ALLOW)
    if allow is None:
        atomic(DOWNLOAD_ALLOW, DOWNLOAD_DOMAINS, 0o644)
        allow = DOWNLOAD_DOMAINS
        print(f"已创建允许下载的域名列表 {DOWNLOAD_ALLOW}。需要镜像站时，由管理员在其中添加。")
    domains = [d.strip().lower().strip(".") for d in allow.splitlines() if d.strip() and not d.lstrip().startswith("#")]
    try:
        u = pwd.getpwnam("dbg-run")
    except KeyError:
        raise SetupError("找不到 dbg-run 账号，请先完成部署。") from None
    with locked(DOWNLOAD_LOCK):
        base = os.open(saved["work"], os.O_RDONLY | os.O_DIRECTORY)
        try:
            # The debug side controls everything under debug/: from here on, read and write only as dbg-run.
            drop_privileges(u)
            debug = os.open("debug", DIR_FLAGS, dir_fd=base)
        except FileNotFoundError:
            raise SetupError("项目目录中还没有 debug 目录，调试端还没有提交下载清单。") from None
        finally:
            os.close(base)
        try:
            lists, odd = find_download_lists(debug)
        finally:
            os.close(debug)
        if odd:
            print(f"有 {odd} 份清单所在的目录名含有不支持的字符，已跳过。调试目录名只能用文字、数字和 . _ - +，且不以 . 开头。")
        if not lists:
            raise SetupError("没有待处理的下载清单。调试端的清单写在 /work/debug/downloads/list.txt，"
                             "或 /work/debug/<名称>/downloads/list.txt。")
        print(f"\n找到 {len(lists)} 份待处理的下载清单：")
        for label, _, reason in lists:
            print(f"  {label}/list.txt（{reason}）")
        results = []
        try:
            for label, top, reason in lists:
                where = saved["work"].rstrip("/") + label[len("/work"):]
                results.append(process_download_list(label, top, where, domains, reason == "新提交"))
        finally:
            for _, top, _ in lists:
                os.close(top)
    rows = [row for result in results for row in result]
    ready = sum(status in ("完成", "已存在") for status, _, _ in rows)
    failed = sum(status.startswith("失败") for status, _, _ in rows)
    skipped = sum(status.startswith("未下载") for status, _, _ in rows)
    wrong = sum(result[0][0] == "清单有误" for result in results if result)
    print(f"\n处理完毕：{ready} 项可用，{failed} 项失败" + (f"，{skipped} 项未下载" if skipped else "")
          + (f"，{wrong} 份清单有误" if wrong else "") + "。结果写在各清单旁边的 result.txt，调试端在容器中即可查看。")

def gpu_wizard():
    root()
    print("请使用本机已有的 NVIDIA 驱动和 CUDA 项目镜像。稍后选择的真实项目目录会挂到 /work，调试结果可写入 /work/debug。")
    saved = json.loads(original(SAVED) or "{}")
    if not saved:
        setup_gpu()
        return
    print("检测到已有配置。1 重新配对安装　2 使用上次授权启动　3 查看状态　4 复查位置线索　5 暂停隧道\n"
          "　　　　　　　　6 更换镜像、GPU 或项目目录（不需要重新配对）　7 按调试端的清单下载文件")
    action = ask("选择操作", "1", validate=lambda v: menu_choice(v, "1234567"))
    if action == "1":
        setup_gpu(saved)
    elif action in ("2", "6"):
        setup_gpu(saved, reuse=True, change=action == "6")
    else:
        {"3": status, "4": audit, "5": pause, "7": download_requests}[action]()


if __name__ == "__main__":
    start_wizard("gpu_server · 请保留窗口至部署完成", gpu_wizard)
