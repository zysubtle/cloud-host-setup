#!/usr/bin/python3 -I
"""jumper · GPU 调试转发。单文件，适用于 Ubuntu 24.04。"""
import argparse
import base64
import contextlib
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PACKET_FIELDS = {
    "GPU1":   ("hop_login", "relay_login", "entry_host"),
    "JUMP1":  ("id", "relay_login", "entry_host", "jump_host", "address", "port"),
    "MODEL_SERVER1": ("id", "jump_host", "relay_host", "client_login", "address", "port"),
}

SSH_DIR = Path("/etc/ssh")

SSHD = "/usr/sbin/sshd"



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


def managed(text, name, block, prepend=False):
    start, end = "# BEGIN " + name, "# END " + name
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == start]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == end]
    need(len(starts) == len(ends) <= 1 and (not starts or starts[0] < ends[0]), "已有配置标记不完整，请先检查。")
    chunk = start + "\n" + block.rstrip() + "\n" + end + "\n"
    if starts:
        return "".join(lines[:starts[0]]) + chunk + "".join(lines[ends[0]+1:])
    if prepend:
        return chunk + text
    return text + ("\n" if text and not text.endswith("\n") else "") + chunk


def transport_match(user, target):
    hop = user == "dbg-hop"
    return "\n".join([
        f"Match User {user}", "    AuthorizedKeysFile /etc/ssh/dbg-keys/%u",
        "    AuthenticationMethods publickey", "    PubkeyAuthentication yes", "    PasswordAuthentication no",
        "    KbdInteractiveAuthentication no", "    MaxSessions 0",
        f"    AllowTcpForwarding {'local' if hop else 'remote'}",
        f"    PermitOpen {target if hop else 'none'}", f"    PermitListen {'none' if hop else target}",
        "    GatewayPorts no", "    AllowStreamLocalForwarding no", "    AllowAgentForwarding no",
        "    X11Forwarding no", "    PermitTunnel no", "    PermitTTY no", "    PermitUserRC no",
        # Close a session whose peer vanished without a FIN, so a reconnecting tunnel can take over its port.
        "    ClientAliveInterval 30", "    ClientAliveCountMax 3",
    ]) + "\n"


def effective(cmd):
    return {k: v for k, v in (line.split(" ", 1) for line in run(cmd).stdout.splitlines() if " " in line)}


def admission_gate(user, hop, dump):
    """Stop before any change when an AllowUsers or AllowGroups list would refuse the dedicated account."""
    # The account's only group carries its name. Only the name part of a pattern is checked; the source is the admin's call.
    def admits(patterns):
        return any(re.fullmatch(re.escape(p.split("@", 1)[0]).replace(r"\*", ".*").replace(r"\?", "."), user)
                   for p in patterns)
    needed = []
    for keyword, line in (("allowusers", "AllowUsers " + (user if hop else user + "@<jumper 的内网地址>")),
                          ("allowgroups", "AllowGroups " + user)):
        patterns = [entry.split(" ", 1)[1] for entry in dump if entry.startswith(keyword + " ")]
        if patterns and not admits(patterns):
            needed.append(line)
    if not needed:
        return
    hint = ("经 GA 转发进来的来源地址不固定。这个账号只能用配对公钥登录、只能转发到 model_server，可以不限地址。" if hop
            else "地址填 jumper 连接本机时的来源地址，通常是 jumper 的内网地址，可在本机 sshd 日志中查到。")
    raise SetupError(f"本机 sshd 的准入名单没有放行 {user}，隧道登录会被拒绝。请在 "
                     "/etc/ssh/sshd_config.d/10-gpu-debug-allow.conf 中写入：\n    " + "\n    ".join(needed) +
                     f"\n{hint}\n然后执行 sudo sshd -t && sudo systemctl try-reload-or-restart ssh，再重试。")


def transport_setup(user, key, target):
    cfg = SSH_DIR / "sshd_config"
    directory("/run/sshd")
    hop = user == "dbg-hop"
    authdir = public_config_dir(SSH_DIR / "dbg-keys")
    other = "dbg-relay" if hop else "dbg-hop"
    need(not (authdir / other).exists(), "本机已有 model_server 配置，请在 jumper 上运行本脚本。")
    auth = authdir / user
    line = 'restrict,port-forwarding,command="/usr/sbin/nologin",' + ('permitopen' if hop else 'permitlisten') + '="' + target + '" ' + key + "\n"
    agree_replacement(auth, line, "该专用账号的授权")
    account(user, "/nonexistent", "/usr/sbin/nologin")
    old = original(cfg)
    need(old is not None, "找不到 Ubuntu 默认 sshd_config。")
    proposed = managed(old, "gpu-debug " + user, transport_match(user, target))
    with tempfile.NamedTemporaryFile(mode="w", dir=SSH_DIR) as test:
        test.write(proposed)
        test.flush()
        run([SSHD, "-t", "-f", test.name])
        query = [SSHD, "-T", "-f", test.name, "-C", f"user={user},host=localhost,addr=127.0.0.1"]
        eff = effective(query)
        # effective() keeps one value per keyword, but an admission list prints one line per entry.
        dump = run(query).stdout.splitlines()
    expected = {"maxsessions":"0", "allowtcpforwarding":"local" if hop else "remote", "disableforwarding":"no",
                "permitopen":target if hop else "none", "permitlisten":"none" if hop else target, "gatewayports":"no",
                "authorizedkeysfile":"/etc/ssh/dbg-keys/%u", "authenticationmethods":"publickey",
                "allowstreamlocalforwarding":"no", "allowagentforwarding":"no", "permittunnel":"no", "permittty":"no"}
    for field, value in expected.items():
        need(eff.get(field) == value, f"现有 sshd 规则覆盖 {field}，请先检查。原 sshd 配置仍保留。")
    need(eff.get("usepam") == "yes",
         "本安装使用密码已锁定的服务账号，需要 Ubuntu 默认的 UsePAM yes。请管理员核对现有认证策略。")
    admission_gate(user, hop, dump)
    if any(k in eff for k in ("allowusers", "allowgroups", "denyusers", "denygroups")):
        print(f"本机 sshd 配置了账号准入名单。请在既有规则中核对 {user} 及实际上一跳来源的登录资格。")
    if eff.get("clientaliveinterval") != "30":
        print("提示：现有 sshd 规则覆盖了 ClientAliveInterval。网络中断后，隧道可能要等较久才能自动恢复。")
    mode = stat.S_IMODE(cfg.stat().st_mode)
    if old != proposed:
        # Never overwrite the first pre-install backup; retain the immediate original for rollback in memory.
        backup = cfg.with_name("sshd_config.before-gpu-debug")
        if not backup.exists():
            atomic(backup, old, 0o600)
        atomic(cfg, proposed, mode)
        # With socket activation the service may not be running yet; it then reads the new file when it starts.
        try:
            run(["systemctl", "try-reload-or-restart", "ssh.service"])
        except BaseException:
            atomic(cfg, old, mode)
            run(["systemctl", "try-reload-or-restart", "ssh.service"], check=False)
            raise
    atomic(auth, line)
    run(["runuser", "-u", user, "--", "test", "-r", auth])
    opts = run([SSHD, "-T"]).stdout.splitlines()
    for item in opts:
        if item.startswith("hostkey "):
            pub = Path(item.split(" ", 1)[1] + ".pub")
            if pub.is_file() and pub.read_text().startswith("ssh-ed25519 "):
                return public_key(pub.read_text())
    raise SetupError("该 sshd 没有找到启用的 Ed25519 主机公钥。请管理员检查 HostKey，再运行本步骤。")


def existing_grant(user, option):
    """Return the target and key of an earlier install, or None when there is nothing to reuse."""
    path = SSH_DIR / "dbg-keys" / user
    if not path.parent.is_dir() or not path.is_file():
        return None
    text = original(path).strip()
    target = re.search(option + r'="([^"]+)"', text)
    key = re.search(r"ssh-ed25519 [A-Za-z0-9+/]+=*", text)
    if "\n" in text or target is None or key is None:
        return None
    try:
        return target[1], public_key(key[0])
    except SetupError:
        return None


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


def jump_wizard():
    root()
    with locked("/run/lock/dbg-hop-setup"):
        grant = existing_grant("dbg-hop", "permitopen")
        if grant:
            print("检测到已有配置。1 重新配对（粘贴 GPU1）　2 沿用已有授权，只按当前版本更新本机 sshd 规则")
            if ask("选择操作", "1", lambda v: menu_choice(v, "12")) == "2":
                address, number = endpoint(grant[0])
                transport_setup("dbg-hop", grant[1], f"{address}:{number}")
                print("jumper 的 sshd 规则已更新，授权公钥和转发目标保持不变。可以关闭这个窗口。")
                return
        data = receive("GPU1", "gpu_server")
        default = None
        old = original(SSH_DIR / "dbg-keys/dbg-hop") if (SSH_DIR / "dbg-keys").exists() else None
        if old:
            match = re.search(r'permitopen="([^"]+)"', old)
            if match:
                default = match[1]
        while True:
            address, number = ask("从 jumper 访问 model_server 的内网 IP 或 DNS，可带 :端口", default, endpoint)
            default = f"{address}:{number}"
            try:
                key = transport_setup("dbg-hop", data["hop_login"], default)
                break
            except (SetupError, OSError, subprocess.SubprocessError) as exc:
                print(f"jumper 配置未完成。{exc}", file=sys.stderr)
                if input("核对后回车重试，输入 q 结束 > ").strip().lower() == "q":
                    raise SetupError("已结束本次操作。") from None
        outgoing = {"id": machine_id(data), "relay_login": data["relay_login"], "entry_host": data["entry_host"],
                    "jump_host": key, "address": address, "port": number}
        give("JUMP1", outgoing, "model_server")
        print("jumper 已配置完成，可以关闭这个窗口。")


if __name__ == "__main__":
    start_wizard("jumper · 从这里转发到 model_server", jump_wizard)
