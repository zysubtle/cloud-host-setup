#!/usr/bin/python3
"""tp-gpu-vm 的設定檢查：libvirt hook 和每分鐘的 tp-vm-guard 共用。

守的是「GPU 伺服器（主機）和 VM 之間的界線」。它防的是設定錯誤，例如有人在 virt-manager 裡
幫 VM 加了主機的資料夾、把網路改成 NAT、把 VNC 開在 0.0.0.0、多直通了一個裝置；
不是用來防有 root 權限、故意繞過的人。

用法：
  tp-vm-check.py hook <VM 名稱> <操作> <子操作> [額外]
      由 /etc/libvirt/hooks/qemu.d/tp-gpu-vm 呼叫，domain XML 從標準輸入進來。
      結束碼不是 0 時 libvirt 不會啟動 VM（libvirtd 重新連上執行中的 VM 時，則會把 VM 關掉）。
      其他 VM 只檢查一件事：不能接到 tp-vm 網路，接到了結束碼是 3。hook 只在結束碼是 3 時擋下其他 VM，
      這個程式出錯（結束碼 1、2）不影響其他 VM；tp-gpu-vm 則是結束碼不是 0 就不啟動。
      這個模式不在標準輸出印任何東西（libvirt 會把它當成修改後的 XML），也不能呼叫 virsh
      （libvirtd 正在等 hook 結束，會卡住）。
  tp-vm-check.py guard
      由 tp-vm-guard.service 每分鐘呼叫：VM 在執行時，檢查它目前的設定、tp-vm 網路、tpvm0 上接了什麼。
      有問題時結束碼為 1，tp-vm-guard.service 接著把 VM 關掉（virsh destroy）。
  tp-vm-check.py check <XML 檔，或 - 表示標準輸入>
      只檢查一份 domain XML，不做任何事，例如：
      sudo virsh dumpxml --inactive tp-gpu-vm | python3 -I /srv/tp-vm/tp-vm-check.py check -
"""
import os
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

VM = 'tp-gpu-vm'
NET = 'tp-vm'
BRIDGE = 'tpvm0'
HOST_IP = '172.31.251.1'
BASE = '/srv/tp-vm'
HOOK = '/etc/libvirt/hooks/qemu.d/tp-gpu-vm'
DEFAULTS = '/etc/default/tp-vm-firewall'
IMAGES = '/var/lib/libvirt/images'
SYS_PCI = '/sys/bus/pci/devices'
SYS_NET = '/sys/class/net'
VIRSH = '/usr/bin/virsh'
OWNER = 0
EMULATORS = ('/usr/bin/qemu-system-x86_64', '/usr/bin/kvm')
GPU_VENDOR = '0x10de'                      # NVIDIA
CHARDEV_OK = ('pty', 'unix', 'null', 'vc', 'spicevmc', 'qemu-vdagent', 'dbus')
LOOPBACK = ('127.0.0.1', '::1', 'localhost', '')
HARMLESS = ('controller', 'video', 'sound', 'audio', 'memballoon', 'watchdog', 'panic', 'hub',
            'iommu', 'lease', 'nvram', 'redirfilter', 'crypto', 'pstore')
ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C.UTF-8'}

# 測試用：只在不是 root 時才讀這些環境變數；hook 和 systemd 都以 root 執行，不受影響
if os.environ.get('TP_VM_TEST') and os.getuid() != 0:
    BASE = os.environ.get('TP_VM_BASE', BASE)
    HOOK = os.environ.get('TP_VM_HOOK', HOOK)
    DEFAULTS = os.environ.get('TP_VM_DEFAULTS', DEFAULTS)
    IMAGES = os.environ.get('TP_VM_IMAGES', IMAGES)
    SYS_PCI = os.environ.get('TP_VM_SYS_PCI', SYS_PCI)
    SYS_NET = os.environ.get('TP_VM_SYS_NET', SYS_NET)
    VIRSH = os.environ.get('TP_VM_VIRSH', VIRSH)
    OWNER = os.getuid()
FIREWALL = os.path.join(BASE, 'vm-firewall.sh')
FILES = (BASE, FIREWALL, os.path.join(BASE, 'tp-vm-check.py'), HOOK, DEFAULTS)


def say(msg):
    print('tp-vm-check: ' + msg, file=sys.stderr)


# ---------- 檔案權限：這些檔案以 root 身分執行，不能讓別人改 ----------

def check_files(errs):
    seen = set()
    for path in FILES:
        if path == DEFAULTS and not os.path.lexists(path):
            continue                                   # 沒有設定檔時 vm-firewall.sh 會自己報錯
        p = path
        first = True
        while p not in seen:
            seen.add(p)
            try:
                st = os.lstat(p)
            except OSError as e:
                errs.append(f'讀不到 {p}：{e.strerror}')
                break
            if first:
                if st.st_uid != OWNER or st.st_mode & 0o022 or stat.S_ISLNK(st.st_mode):
                    errs.append(f'{p} 要屬於 root、不能是連結，而且只有 root 能寫入'
                                f'（目前擁有者 uid {st.st_uid}，權限 {stat.filemode(st.st_mode)}）')
            elif st.st_uid not in (0, OWNER) or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX):
                errs.append(f'上層目錄 {p} 別人可以寫入（權限 {stat.filemode(st.st_mode)}），'
                            f'裡面的檔案可能被換掉')
            first = False
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent


# ---------- domain XML ----------

def image_path_ok(path):
    # 兩邊都解開連結再比：IT 可能把 /var/lib/libvirt/images 連到別顆比較大的磁碟
    return os.path.realpath(path).startswith(os.path.realpath(IMAGES) + '/')


def pci_addr(addr):
    return '%04x:%02x:%02x.%x' % tuple(int(addr.get(k, '0'), 0)
                                        for k in ('domain', 'bus', 'slot', 'function'))


def read_sys(path):
    with open(path) as f:
        return f.read().strip()


def uses_tp_vm(root):
    """其他 VM：有沒有任何網路介面接到 tp-vm 網路或 tpvm0。"""
    devices = root.find('devices')
    for iface in (devices.findall('interface') if devices is not None else []):
        src = iface.find('source')
        if src is not None and (NET in src.attrib.values() or BRIDGE in src.attrib.values()):
            return True
    return False


def check_domain(root, live, errs, warns):
    if root.tag != 'domain':
        errs.append('這不是 libvirt 的 domain XML')
        return

    def no_extensions(el):
        for ch in el:
            if el is root and ch.tag == 'metadata':
                continue                               # virt-install 在這裡放 libosinfo 的資料，無害
            if ch.tag.startswith('{'):
                errs.append(f'不允許 libvirt 以外的擴充設定 {ch.tag}'
                            '（例如 qemu:commandline 可以讓 QEMU 加上任意參數）')
                continue
            no_extensions(ch)
    no_extensions(root)

    for sl in root.findall('seclabel'):
        if sl.get('type') == 'none':
            errs.append('VM 沒有 AppArmor／DAC 的隔離（seclabel type="none"）；'
                        '請確認 /etc/libvirt/qemu.conf 沒有把 security_driver 設成 none')

    devices = root.find('devices')
    if devices is None:
        return
    for dev in devices:
        tag = dev.tag
        kind = dev.get('type')
        if tag == 'emulator':
            if (dev.text or '').strip() not in EMULATORS:
                errs.append(f'模擬器只能是 {" 或 ".join(EMULATORS)}，目前是 {(dev.text or "").strip()}')
        elif tag == 'disk':
            if kind != 'file':
                errs.append(f'磁碟只能用 {IMAGES} 裡的映像檔（type="file"），不能是 type="{kind}"'
                            '（block 會把主機的磁碟給 VM，network／volume 會接到別的儲存空間）')
            if dev.get('device', 'disk') not in ('disk', 'cdrom'):
                errs.append(f'磁碟的 device 只能是 disk 或 cdrom，不能是 {dev.get("device")}')
            for bs in dev.iter('backingStore'):
                if bs.get('type') not in (None, 'file'):
                    errs.append(f'磁碟的 backingStore 只能是映像檔，不能是 type="{bs.get("type")}"')
            for src in dev.iter('source'):
                f = src.get('file')
                if f is not None:
                    if not image_path_ok(f):
                        errs.append(f'磁碟映像檔要放在 {IMAGES} 裡：{f}')
                elif src.attrib:
                    errs.append(f'磁碟只能用映像檔：<source {" ".join(src.attrib)}>')
        elif tag == 'filesystem':
            errs.append('不能把主機的資料夾分享給 VM（<filesystem>，virtiofs／9p）')
        elif tag == 'shmem':
            errs.append('VM 和主機之間不能有共用記憶體（<shmem>）')
        elif tag == 'vsock':
            errs.append('VM 和主機之間不能有 vsock（<vsock>）')
        elif tag == 'smartcard':
            errs.append('不能把主機的智慧卡給 VM（<smartcard>）')
        elif tag == 'hostdev':
            if dev.get('mode', 'subsystem') != 'subsystem' or kind != 'pci':
                errs.append(f'只能直通 PCI 的 GPU，不能直通 mode="{dev.get("mode")}" type="{kind}" 的裝置')
                continue
            a = dev.find('source/address')
            if a is None:
                errs.append('直通的 PCI 裝置沒有位址')
                continue
            try:
                addr = pci_addr(a)
            except ValueError:
                errs.append(f'看不懂直通裝置的位址：{a.attrib}')
                continue
            try:
                vendor = read_sys(os.path.join(SYS_PCI, addr, 'vendor'))
                cls = read_sys(os.path.join(SYS_PCI, addr, 'class'))
            except OSError:
                errs.append(f'主機上找不到直通的 PCI 裝置 {addr}')
                continue
            if vendor != GPU_VENDOR or not (cls.startswith('0x03') or cls.startswith('0x0403')):
                errs.append(f'只能直通 NVIDIA GPU 和它的音效功能；{addr} 是 vendor {vendor}、class {cls}'
                            '（例如網卡、磁碟控制器、USB 控制器都不行）')
        elif tag == 'interface':
            src = dev.find('source')
            if kind != 'network' or src is None or src.get('network') != NET:
                where = '' if src is None else ' ' + ' '.join(f'{k}="{v}"' for k, v in src.attrib.items())
                errs.append(f'網路介面只能接 {NET} 網路；目前是 type="{kind}"{where}'
                            '（NAT、橋接、直通網卡都會讓 VM 連得到外面）')
            elif src.get('bridge') not in (None, BRIDGE):
                errs.append(f'{NET} 網路的橋接介面應該是 {BRIDGE}，目前是 {src.get("bridge")}')
        elif tag in ('serial', 'parallel', 'console', 'channel', 'redirdev'):
            if kind not in CHARDEV_OK:
                errs.append(f'<{tag} type="{kind}"> 會把 VM 接到主機的網路埠、檔案或裝置；'
                            f'只允許 {", ".join(CHARDEV_OK)}')
            elif kind == 'unix':
                src = dev.find('source')
                if src is not None and src.get('mode', 'bind') != 'bind':
                    errs.append(f'<{tag} type="unix"> 不能連到主機上已經存在的 socket（mode="connect"）：'
                                f'{src.get("path")}')
        elif tag == 'graphics':
            if kind in ('vnc', 'spice'):
                addrs = [dev.get('listen')] if dev.get('listen') is not None else []
                for lst in dev.findall('listen'):
                    lt = lst.get('type')
                    if lt == 'address':
                        addrs.append(lst.get('address', ''))
                    elif lt not in ('socket', 'none'):
                        errs.append(f'畫面（{kind}）只能聽本機位址或 socket，不能用 listen type="{lt}"')
                for a in addrs:
                    if a not in LOOPBACK:
                        errs.append(f'畫面（{kind}）只能聽 127.0.0.1，不能聽 {a}（別人可以連進 VM 的畫面）')
            elif kind not in ('egl-headless', 'dbus'):
                errs.append(f'不支援 <graphics type="{kind}">')
        elif tag == 'input':
            if kind in ('passthrough', 'evdev'):
                errs.append(f'不能把主機的輸入裝置給 VM（<input type="{kind}">）')
        elif tag == 'tpm':
            b = dev.find('backend')
            if b is not None and b.get('type') == 'passthrough':
                errs.append('不能把主機的 TPM 給 VM（backend type="passthrough"）')
        elif tag == 'rng':
            b = dev.find('backend')
            if b is not None and b.get('model') not in ('random', 'builtin'):
                errs.append(f'亂數來源只能是 random 或 builtin，不能是 {b.get("model")}')
        elif tag == 'memory':
            if dev.get('model') in ('nvdimm', 'virtio-pmem') or dev.find('source/path') is not None:
                errs.append(f'不能把主機的檔案當成 VM 的記憶體（<memory model="{dev.get("model")}">）')
        elif tag not in HARMLESS:
            warns.append(f'不認得的裝置 <{tag}>，請確認它不會把主機的資源給 VM')


def bridge_ports(root, errs):
    """guard：tpvm0 上只能接這台 VM 的網路介面（不能有實體網卡或其他 VM）。"""
    brif = os.path.join(SYS_NET, BRIDGE, 'brif')
    mine = set()
    devices = root.find('devices')
    for iface in (devices.findall('interface') if devices is not None else []):
        t = iface.find('target')
        if t is not None and t.get('dev'):
            mine.add(t.get('dev'))
    if not os.path.isdir(brif):
        if mine:
            errs.append(f'VM 正在執行，但主機上沒有 {BRIDGE} 這個橋接介面')
        return
    for port in sorted(os.listdir(brif)):
        if port not in mine and port != BRIDGE + '-nic':
            errs.append(f'{BRIDGE} 上接了 {port}：這個橋接介面只能接 {VM}（實體網卡或其他 VM 接上來，'
                        '就能繞過主機的防火牆直接連到 VM）')


def check_network(root, errs):
    if root.tag != 'network':
        errs.append(f'讀不到 {NET} 網路的設定')
        return
    if root.find('forward') is not None:
        errs.append(f'{NET} 網路不能有 <forward>（NAT、路由、橋接都會讓 VM 連得出去）')
    br = root.find('bridge')
    if br is None or br.get('name') != BRIDGE:
        errs.append(f'{NET} 網路的橋接介面要叫 {BRIDGE}')
    ips = root.findall('ip')
    if len(ips) != 1:
        errs.append(f'{NET} 網路只能有一個 IPv4 位址 {HOST_IP}/30（不能有 IPv6）')
    else:
        ip = ips[0]
        if (ip.get('family', 'ipv4') != 'ipv4' or ip.get('address') != HOST_IP
                or not (ip.get('netmask') == '255.255.255.252' or ip.get('prefix') == '30')):
            errs.append(f'{NET} 網路的位址要是 {HOST_IP}/30')
        if ip.find('dhcp') is not None or ip.find('tftp') is not None:
            errs.append(f'{NET} 網路不能有 DHCP／TFTP')
    for tag in ('portgroup', 'route', 'virtualport'):
        if root.find(tag) is not None:
            errs.append(f'{NET} 網路不能有 <{tag}>')


def parse(text, what, errs):
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        errs.append(f'{what} 不是正確的 XML：{e}')
        return None


def report(errs, warns, who):
    for w in warns:
        say('注意：' + w)
    for e in errs:
        say('✗ ' + e)
    if errs:
        say(f'{who}：{len(errs)} 個問題')
    return 1 if errs else 0


# ---------- 三種模式 ----------

def hook(args):
    sys.stdout = sys.stderr                     # hook 的標準輸出會被 libvirt 當成 XML，一律不用
    name, op, sub = (list(args) + ['-', '-', '-'])[:3]
    data = sys.stdin.read()
    if name != VM:
        if sub == 'begin' and data.strip():
            try:
                root = ET.fromstring(data)
            except ET.ParseError:
                return 0
            if uses_tp_vm(root):
                say(f'✗ {name} 不能接到 {NET} 網路或 {BRIDGE}：那是 {VM} 專用的隔離網路')
                return 3                        # hook 只在 3 時擋下其他 VM
        return 0
    if op in ('migrate', 'attach'):
        say(f'✗ {VM} 不能遷移或附加到外部的 QEMU（操作：{op}）')
        return 1
    if sub != 'begin' or op not in ('prepare', 'start', 'started', 'restore', 'reconnect'):
        return 0
    errs, warns = [], []
    check_files(errs)
    if op in ('prepare', 'restore', 'reconnect'):
        r = subprocess.run(['/bin/sh', FIREWALL, 'apply'], stdin=subprocess.DEVNULL,
                           stdout=2, stderr=2, env=ENV)
        if r.returncode != 0:
            errs.append(f'主機的防火牆（{FIREWALL}）沒有套用成功')
    root = parse(data, 'libvirt 傳來的 domain XML', errs)
    if root is not None:
        check_domain(root, op in ('started', 'reconnect'), errs, warns)
    rc = report(errs, warns, f'{VM}（{op}）')
    if rc:
        say(f'{VM} 不會啟動。修正後再執行 sudo virsh start {VM}')
    return rc


def virsh(*args):
    return subprocess.run([VIRSH, '-c', 'qemu:///system', *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, env=ENV, timeout=60)


def guard():
    errs, warns = [], []
    check_files(errs)
    st = virsh('domstate', VM)
    if st.returncode != 0:
        if 'failed to get domain' in st.stderr:
            return report(errs, warns, 'guard')        # 還沒有這台 VM
        errs.append('virsh domstate 失敗：' + st.stderr.strip())
        return report(errs, warns, 'guard')
    state = st.stdout.strip()
    if state in ('shut off', 'crashed'):
        return report(errs, warns, 'guard')
    x = virsh('dumpxml', VM)
    root = parse(x.stdout, f'{VM} 的 XML', errs) if x.returncode == 0 else None
    if x.returncode != 0:
        errs.append('virsh dumpxml 失敗：' + x.stderr.strip())
    if root is not None:
        check_domain(root, True, errs, warns)
        bridge_ports(root, errs)
    n = virsh('net-dumpxml', NET)
    if n.returncode != 0:
        errs.append(f'virsh net-dumpxml {NET} 失敗：' + n.stderr.strip())
    else:
        net = parse(n.stdout, f'{NET} 網路的 XML', errs)
        if net is not None:
            check_network(net, errs)
    rc = report(errs, warns, f'{VM}（{state}）')
    if rc:
        say(f'tp-vm-guard 會把 {VM} 關掉（virsh destroy）。修正後再執行 sudo virsh start {VM}')
    elif sys.stdout.isatty():
        print(f'{VM}（{state}）：設定、{NET} 網路、{BRIDGE} 都符合。')
    return rc


def check(path):
    errs, warns = [], []
    text = sys.stdin.read() if path == '-' else open(path).read()
    root = parse(text, path, errs)
    if root is not None:
        if root.tag == 'network':
            check_network(root, errs)
        else:
            check_domain(root, False, errs, warns)
    rc = report(errs, warns, path)
    if not rc:
        print('沒有發現問題。')
    return rc


def main(argv):
    try:
        if len(argv) >= 2 and argv[1] == 'hook':
            return hook(argv[2:])
        if argv[1:] == ['guard']:
            return guard()
        if len(argv) == 3 and argv[1] == 'check':
            return check(argv[2])
    except Exception as e:                      # 檢查不了就當成不通過：寧可不啟動或關掉 VM
        say(f'✗ 檢查時發生錯誤（當成不通過）：{type(e).__name__}: {e}')
        return 1
    print(__doc__.split('用法：', 1)[1], file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
