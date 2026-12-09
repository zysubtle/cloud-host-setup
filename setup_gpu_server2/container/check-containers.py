#!/usr/bin/env python3
"""tp-gpu 容器設定檢查

檢查 tp-gpu 的 Docker 網路、執行中的容器，以及 systemd 以 root 執行的檔案，是否符合 README-IT.md 的規定；
任何一項不符合，結束碼就是 1。
  sudo python3 -I check-containers.py          只檢查，列出不符合的地方
  sudo python3 -I check-containers.py --stop   不符合時停止所有 tp-gpu 容器
tp-gpu.service 在容器啟動後執行一次，tp-gpu-firewall.timer 每分鐘執行一次，兩者都帶 --stop。
檢查的容器：compose 專案 tp-gpu 的容器、接在 tp-gpu-net 上的容器、用 tp-gpu 映像建立的容器（執行中的）。
網段和介面名稱讀 /etc/default/tp-gpu-firewall 的 SUBNET、BRIDGE（和 firewall.sh 相同）。
只用 Python 標準函式庫。用模擬的 docker 輸出測過，沒有在真實的 Docker 上執行過。
"""
import ipaddress
import json
import os
import pwd
import stat
import subprocess
import sys

DOCKER = "/usr/bin/docker"
CONF = "/etc/default/tp-gpu-firewall"
ROOT = "/srv/tp-gpu"                                    # 容器掛載的主機目錄都要在這底下
BUILD = os.path.dirname(os.path.realpath(__file__))     # 設定包所在目錄：systemd 以 root 執行這裡的腳本
OWNER_UID = 0                                           # 設定包的檔案要屬於 root
PROJECT = "tp-gpu"
NETWORK = "tp-gpu-net"
SSH_PORT = "2222/tcp"
DNS_NET = ipaddress.ip_network("192.0.2.0/24")          # 文件保留位址：容器的 DNS 只能指到這裡（不存在的伺服器）
# 容器裡允許的掛載點 → 是否必須唯讀。/data 底下的子目錄也可以，但必須唯讀。
MOUNTS = {"/workspace": False, "/var/lib/tp-gpu": False, "/etc/tp-gpu/keys": True, "/data": True}
NNP = {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
NS_MODES = ("PidMode", "IpcMode", "UTSMode", "UsernsMode")
# 同一個橋接介面上容器之間的封包，要這個值是 1 才會經過防火牆（Docker 在 enable_icc 為 false 時會設定）
BR_NF = "/proc/sys/net/bridge/bridge-nf-call-iptables"


class DockerError(Exception):
    pass


def docker(*args):
    try:
        return subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise DockerError(f"無法執行 docker {args[0]}：{e}") from None


def read_conf():
    """讀 KEY=VALUE 格式的設定檔（firewall.sh 用 shell 讀同一個檔案，所以請只寫簡單的 KEY=VALUE）。"""
    vals = {}
    try:
        with open(CONF, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return vals
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        if not sep or line.startswith("#"):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        vals[key.strip()] = val
    return vals


def inside(path, root):
    return path != root and os.path.commonpath([path, root]) == root


def overlaps(a, b):
    return os.path.commonpath([a, b]) in (a, b)


def check_files():
    """systemd 以 root 執行設定包裡的腳本：這些檔案和目錄只能由 root 修改。"""
    paths = [os.path.join(BUILD, n) for n in ("firewall.sh", "check-containers.py", "compose.yaml")]
    paths.append(CONF)
    d = BUILD
    root = os.path.realpath(ROOT)
    while True:                       # 設定包目錄，以及它到 /srv/tp-gpu 為止的上層目錄
        paths.append(d)
        if d == root or not inside(d, root):
            break
        d = os.path.dirname(d)
    bad = []
    for p in paths:
        try:
            st = os.stat(p)
        except FileNotFoundError:
            bad.append(f"找不到 {p}")
            continue
        group_w = st.st_mode & 0o020 and st.st_gid != 0
        if st.st_uid != OWNER_UID or group_w or st.st_mode & 0o002:
            bad.append(f"{p} 要屬於 root，而且只有 root 能修改"
                       f"（目前擁有者 UID {st.st_uid}、權限 {stat.filemode(st.st_mode)}）")
    return bad


def check_network(subnet, bridge):
    r = docker("network", "inspect", NETWORK)
    if r.returncode != 0:
        err = (r.stderr or "").lower()
        if "not found" in err or "no such network" in err:
            return None, []           # 網路還沒建立：容器不可能接在上面
        raise DockerError(f"docker network inspect 失敗：{r.stderr.strip()}")
    net = json.loads(r.stdout)[0]
    opts = net.get("Options") or {}
    bad = []
    if net.get("Driver") != "bridge":
        bad.append(f"網路 {NETWORK} 的 driver 要是 bridge（目前 {net.get('Driver')}）")
    if net.get("EnableIPv6"):
        bad.append(f"網路 {NETWORK} 不能開 IPv6（enable_ipv6: false）")
    if opts.get("com.docker.network.bridge.name") != bridge:
        bad.append(f"網路 {NETWORK} 的介面名稱要是 {bridge}，防火牆才管得到"
                   f"（目前 {opts.get('com.docker.network.bridge.name')}）")
    if opts.get("com.docker.network.bridge.enable_icc") != "false":
        bad.append(f"網路 {NETWORK} 要設 com.docker.network.bridge.enable_icc: \"false\"")
    if opts.get("com.docker.network.bridge.enable_ip_masquerade") != "false":
        bad.append(f"網路 {NETWORK} 要設 com.docker.network.bridge.enable_ip_masquerade: \"false\"")
    try:
        want = ipaddress.ip_network(subnet)
        got = [ipaddress.ip_network(c.get("Subnet") or "") for c in (net.get("IPAM") or {}).get("Config") or []]
    except ValueError as e:
        bad.append(f"網段格式不對：{e}")
    else:
        if got != [want]:
            bad.append(f"網路 {NETWORK} 的網段要正好是 SUBNET={subnet}，防火牆才管得到"
                       f"（目前 {', '.join(map(str, got)) or '沒有'}）")
    return net, bad


def check_host():
    try:
        with open(BR_NF) as f:
            value = f.read().strip()
    except OSError:
        value = "（沒有這個設定：br_netfilter 沒有載入）"
    if value == "1":
        return []
    return [f"主機的 net.bridge.bridge-nf-call-iptables 要是 1（目前 {value}）：否則容器之間的封包不經過防火牆。"
            "Docker 在 enable_icc 為 false 時會自動設定，請確認 Docker 的 iptables 功能沒有關閉"]


def running_ids():
    ids = set()
    for flt in (f"label=com.docker.compose.project={PROJECT}", f"network={NETWORK}", "label=tp-gpu.base"):
        r = docker("ps", "-q", "--no-trunc", "--filter", flt)
        if r.returncode != 0:
            raise DockerError(f"docker ps 失敗：{r.stderr.strip()}")
        ids.update(r.stdout.split())
    return sorted(ids)


def inspect(ids):
    if not ids:
        return []
    r = docker("container", "inspect", *ids)
    if r.returncode != 0:
        raise DockerError(f"docker container inspect 失敗：{r.stderr.strip()}")
    return json.loads(r.stdout)


def check_container(c, net_id, allow_rw_root, ipv6_on_host):
    hc = c.get("HostConfig") or {}
    cfg = c.get("Config") or {}
    bad = []

    if hc.get("Privileged"):
        bad.append("不能是 privileged 容器")
    nets = sorted(((c.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    if nets != [NETWORK] or hc.get("NetworkMode") not in (NETWORK, net_id):
        bad.append(f"只能接在網路 {NETWORK} 上（目前 network mode {hc.get('NetworkMode')}，網路 {', '.join(nets) or '沒有'}）")
    for key in NS_MODES:
        mode = hc.get(key) or ""
        if mode == "host" or mode.startswith("container:"):
            bad.append(f"{key} 不能是 {mode}：不能和主機或其他容器共用")
    if hc.get("CgroupnsMode") != "private":
        bad.append(f"cgroup 要設 private（目前 {hc.get('CgroupnsMode')}）")
    if not hc.get("ReadonlyRootfs") and not allow_rw_root:
        bad.append("要設 read_only: true")

    if hc.get("CapAdd"):
        bad.append(f"不能加 capability（cap_add: {', '.join(hc['CapAdd'])}）")
    if not any(x.upper() in ("ALL", "CAP_ALL") for x in hc.get("CapDrop") or []):
        bad.append("要設 cap_drop: [ALL]")
    opts = hc.get("SecurityOpt") or []
    others = [o for o in opts if o not in NNP]
    if others:
        bad.append(f"security_opt 只能有 no-new-privileges:true（多了 {', '.join(others)}）")
    if not any(o in NNP for o in opts):
        bad.append("要設 security_opt: [\"no-new-privileges:true\"]")
    if c.get("AppArmorProfile") == "unconfined":
        bad.append("AppArmor 不能是 unconfined")
    if not hc.get("MaskedPaths") or not hc.get("ReadonlyPaths"):
        bad.append("/proc 等系統路徑的遮蔽被關掉了")

    user = (cfg.get("User") or "").split(":")[0]
    if user in ("", "root", "0"):
        bad.append(f"不能以 root 執行（user: {cfg.get('User') or '沒有設定'}）")
    if hc.get("Devices") or hc.get("DeviceCgroupRules"):
        bad.append("不能用 devices 把主機裝置放進容器（GPU 用 deploy.resources.reservations.devices）")
    for req in hc.get("DeviceRequests") or []:
        if (req.get("Driver") or "") not in ("", "nvidia", "cdi"):
            bad.append(f"不認得的裝置要求：{req.get('Driver')}")

    for m in c.get("Mounts") or []:
        kind, dst = m.get("Type"), m.get("Destination") or ""
        if kind == "tmpfs":
            continue
        base = dst if dst in MOUNTS else "/data" if dst.startswith("/data/") else None
        src = os.path.realpath(m.get("Source") or "/")
        if kind != "bind":
            bad.append(f"{dst}：只能掛載主機目錄（bind），不能用 {kind}")
        elif base is None:
            bad.append(f"不允許的掛載點 {dst}（只能是 {', '.join(MOUNTS)}）")
        elif MOUNTS[base] and m.get("RW"):
            bad.append(f"{dst} 要唯讀（:ro）")
        if kind == "bind" and not inside(src, os.path.realpath(ROOT)):
            bad.append(f"{dst}：主機目錄 {src} 不在 {ROOT} 底下")
        if kind == "bind" and overlaps(src, BUILD):
            bad.append(f"{dst}：不能掛載設定包目錄 {BUILD}")
    if hc.get("VolumesFrom"):
        bad.append("不能用 volumes_from")

    ports = hc.get("PortBindings") or {}
    if set(ports) - {SSH_PORT}:
        bad.append(f"只能對外開 {SSH_PORT}（目前 {', '.join(sorted(ports))}）")
    for b in ports.get(SSH_PORT) or []:
        ip = b.get("HostIp") or ""
        try:
            ok = ipaddress.ip_address(ip).version == 4 and ip != "0.0.0.0"
        except ValueError:
            ok = False
        if not ok:
            bad.append(f"SSH 埠要只開在一個指定的 IPv4 位址上（目前 {ip or '所有位址'}:{b.get('HostPort')}）")
    if hc.get("PublishAllPorts"):
        bad.append("不能用 publish all（-P）")

    sysctls = hc.get("Sysctls") or {}
    if ipv6_on_host and str(sysctls.get("net.ipv6.conf.all.disable_ipv6")) != "1":
        bad.append("要設 sysctls net.ipv6.conf.all.disable_ipv6: 1")
    dns = hc.get("Dns") or []
    try:
        dns_ok = bool(dns) and all(ipaddress.ip_address(d) in DNS_NET for d in dns)
    except ValueError:
        dns_ok = False
    if not dns_ok:
        bad.append(f"dns 要是 192.0.2.1（不存在的伺服器；目前 {', '.join(dns) or '沒有設定，會用主機的 DNS'}）")
    if (hc.get("DnsSearch") or []) != ["."]:
        bad.append("要設 dns_search: [\".\"]")
    if ((hc.get("RestartPolicy") or {}).get("Name") or "no") != "no":
        bad.append("restart 要是 \"no\"：開機時由 tp-gpu.service 先套用防火牆再啟動容器")
    if not hc.get("Memory") or not hc.get("PidsLimit") or hc["PidsLimit"] < 0:
        bad.append("要設 mem_limit 和 pids_limit")
    return bad


def main(argv):
    args = argv[1:]
    if any(a != "--stop" for a in args):
        print("用法：sudo python3 -I check-containers.py [--stop]", file=sys.stderr)
        return 2
    stop = "--stop" in args
    conf = read_conf()
    subnet = conf.get("SUBNET") or "172.31.250.0/24"
    bridge = conf.get("BRIDGE") or "tp-gpu0"
    allow_rw_root = conf.get("ALLOW_WRITABLE_ROOTFS") == "yes"
    ipv6_on_host = os.path.isdir("/proc/sys/net/ipv6")

    problems = check_files()
    ids, containers = [], []
    try:
        net, bad = check_network(subnet, bridge)
        problems += bad
        ids = running_ids()
        containers = inspect(ids)
        if len(containers) != len(ids):
            raise DockerError("docker container inspect 的結果和容器清單對不上")
    except (DockerError, ValueError, LookupError, TypeError) as e:
        problems.append(f"無法完成檢查：{e}")
        net = None
    if containers:
        problems += check_host()

    net_id = (net or {}).get("Id")
    uids = {}
    writable = []                     # (主機目錄, 容器名稱)
    for c in containers:
        name = (c.get("Name") or c.get("Id", "?")[:12]).lstrip("/")
        bad = check_container(c, net_id, allow_rw_root, ipv6_on_host)
        label = ((c.get("Config") or {}).get("Labels") or {}).get("tp-gpu.uid")
        try:
            uid = int(label)
        except (TypeError, ValueError):
            bad.append("不是用 tp-gpu 的每人映像建立的（沒有 tp-gpu.uid 標籤）")
        else:
            if uid < 1000 or uid == 65534:
                bad.append(f"UID {uid} 不能用：要是 61001 這類主機上沒人用的 UID")
            try:
                bad.append(f"主機上已經有 UID {uid} 的帳號 {pwd.getpwuid(uid).pw_name}：請換一個 UID")
            except KeyError:
                pass
            if uid in uids:
                bad.append(f"和 {uids[uid]} 用了同一個 UID {uid}：每位同事要不同")
            uids.setdefault(uid, name)
        for m in c.get("Mounts") or []:
            if m.get("Type") == "bind" and m.get("RW"):
                writable.append((os.path.realpath(m.get("Source") or "/"), name))
        problems += [f"{name}：{b}" for b in bad]
    for i, (a, na) in enumerate(writable):
        for b, nb in writable[i + 1:]:
            if na != nb and overlaps(a, b):
                problems.append(f"{na} 和 {nb} 共用了可寫入的主機目錄（{a}、{b}）：同事之間的資料要分開")

    if not problems:
        if sys.stdout.isatty():
            print(f"tp-gpu-check：{len(containers)} 個執行中的容器和網路 {NETWORK} 都符合規定。")
        return 0
    for p in problems:
        print(f"tp-gpu-check：{p}", file=sys.stderr)
    if stop and ids:
        try:
            r = docker("stop", *ids)
            ok = r.returncode == 0
        except DockerError:
            ok = False
        msg = f"已停止 {len(ids)} 個 tp-gpu 容器" if ok else f"停止 {len(ids)} 個 tp-gpu 容器失敗"
        print(f"tp-gpu-check：{msg}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
