#!/usr/bin/env python3
"""臺北 IT 的設定腳本：Switch、GPU 伺服器、VM、建置用的電腦都用這一支，它會做這台機器的步驟。

用法（把整個設定包資料夾複製到每台機器上，在那個資料夾執行）：
  sudo python3 -I taipei-it.py                Switch、GPU 伺服器、VM。第一次會問這台是哪一台
  sudo python3 -I taipei-it.py switch|gpu|vm  直接指定這台是哪一台
  python3 -I taipei-it.py build               建置用的電腦：建置共用映像 tp-gpu-base（不用 sudo，要能執行 docker）

每一步執行前，會先說明要改什麼並詢問；執行的指令和結果記在 /var/log/tp-gpu-setup.log。
需要別人的資料（東京碼、申請碼）或要重新開機時，腳本會先停下來。進度存在 /var/lib/tp-gpu-setup/，
之後再執行一次，就從停下來的地方繼續。每一步在做什麼、為什麼，見 README-IT.md 的手動步驟。

只用 Python 標準函式庫（Ubuntu 22.04 的 Python 3.10 以上）。
"""
import base64
import binascii
import fcntl
import gzip
import hashlib
import ipaddress
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import time
import unicodedata

# GPU 的 VPN IPv4 在部署時輸入，保存在各管理端自己的進度檔。
PORT_FIRST, PORT_LAST = 2222, 2299   # 每位同事一個埠；Switch 只能轉送到這個範圍


# ==== 代碼：taipei-it.py、tokyo-admin.py、tokyo/install-tp.py 共用這一段（三個檔案的這一段要完全相同）====
# 要交給別人的資料包成一行代碼：TPGPU1-<種類>-<內容>-<核對碼>。
# 內容是 JSON 經 base32 編碼，只有大寫英文、數字和 -，聊天軟體和 Email 不會改動它；
# 核對碼是 SHA-256 的前 8 碼，少複製或改動任何一個字元都會被發現（只防複製錯誤：有心人可以湊出同樣的 8 碼）。
# 電話核對碼是內容的 SHA-256 前 16 碼（64 位元），湊不出來：擔心代碼在傳送途中被換掉時，打電話唸這一組核對。
# 代碼裡只有 IP、埠、名稱和公開金鑰，沒有密碼或私鑰。
CODE_VER = "TPGPU1"
# 新增同事時代碼的順序：同事碼（同事 → 東京管理員）→ 申請碼（東京管理員 → 臺北 IT）
# → 開通碼（臺北 IT 在 VM 產生，在 Switch 登記 → 東京管理員）→ 連線碼（東京管理員 → 同事）。
CODE_NAMES = {"TOKYO": "東京碼", "TAIPEI": "臺北碼", "SITE": "設定碼", "USER": "同事碼", "APPLY": "申請碼",
              "GRANT": "開通碼", "ACCESS": "連線碼"}
CODE_FROM = {
    "TOKYO": "東京管理員在東京跳板上用 tokyo-admin.py 產生",
    "TAIPEI": "臺北 IT 在 Switch 上用 taipei-it.py 產生",
    "SITE": "東京管理員在東京跳板上用 tokyo-admin.py 產生",
    "USER": "同事用 install-tp.py 產生",
    "APPLY": "東京管理員在東京跳板上用 tokyo-admin.py 產生",
    "GRANT": "臺北 IT 在 VM 裡用 taipei-it.py 產生",
    "ACCESS": "東京管理員在東京跳板上用 tokyo-admin.py 產生",
}
HOSTKEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")


class CodeError(Exception):
    def __init__(self, msg, partial=False):
        super().__init__(msg)
        self.partial = partial          # 看起來是代碼的一部分：可能還有下一行


def ssh_key(text, types=("ssh-ed25519",)):
    """「類型 金鑰 [註解]」→「類型 金鑰」。格式不對時丟出 ValueError。"""
    parts = str(text).split()
    if len(parts) < 2:
        raise ValueError("公開金鑰要寫成「類型 金鑰」，例如 ssh-ed25519 AAAA...")
    kind, blob = parts[0], parts[1]
    if kind not in types:
        raise ValueError(f"只接受 {'、'.join(types)} 的金鑰，這把是 {kind}")
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("公開金鑰的內容不是正確的 base64") from None
    n = int.from_bytes(raw[:4], "big")
    if len(raw) < 4 or raw[4:4 + n] != kind.encode():
        raise ValueError("公開金鑰的內容和類型不符")
    if kind == "ssh-ed25519" and (len(raw) != 51 or raw[15:19] != b"\0\0\0\x20"):
        raise ValueError("ssh-ed25519 公開金鑰的長度不對")
    return f"{kind} {blob}"


def fingerprint(key):
    blob = base64.b64decode(key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def valid_ipv4(s):
    try:
        return str(ipaddress.IPv4Address(s)) == s
    except ValueError:
        return False


def valid_host(s):
    """IPv4 位址或主機名稱。ssh 和 sshd 的 PermitOpen 都用字串比對，所以每個地方要寫得一模一樣；
    主機名稱只收小寫，因為 ssh 會把主機名稱轉成小寫再連線，PermitOpen 卻照字面比對。"""
    if not isinstance(s, str) or not 0 < len(s) <= 253:
        return False
    if re.fullmatch(r"[0-9.]+", s):
        return valid_ipv4(s)
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    return re.fullmatch(rf"{label}(?:\.{label})*", s) is not None


def valid_port(p):
    return isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535


def valid_name(s):
    """同事的名稱：東京跳板上也拿來當檔名和 systemd 服務名稱（tp-tunnel@<名稱>），所以不能以 . 或 - 開頭。"""
    return isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,31}", s) is not None


def valid_from(s):
    """IPv4 位址或網段（前綴 8–32，要寫網路位址），多個用逗號分開：和 setup-relay.sh 的 --from 規則相同。"""
    if not isinstance(s, str) or not s:
        return False
    for item in s.split(","):
        if not re.fullmatch(r"[0-9.]+(/[1-9][0-9]?)?", item):
            return False
        try:
            net = ipaddress.IPv4Network(item)
        except ValueError:
            return False
        if str(net.network_address) != item.split("/")[0] or not 8 <= net.prefixlen <= 32:
            return False
    return True


def _key_field(types):
    def check(v):
        try:
            return ssh_key(v, types) == v
        except ValueError:
            return False
    return check


_ED25519 = _key_field(("ssh-ed25519",))
# 臺北碼：Switch 的位址、主機金鑰，GPU 伺服器的 VPN 私網 IP 和容器埠的範圍。只交給東京跳板。
# 設定碼、連線碼裡沒有 Switch 和 GPU 伺服器的位址：東京 Claude Code 伺服器只知道東京跳板和自己的入口埠。
CODE_FIELDS = {
    "TOKYO": {"from": valid_from},
    "TAIPEI": {"switch": valid_host, "port": valid_port, "hostkey": _key_field(HOSTKEY_TYPES),
               "server": valid_host, "first": valid_port, "last": valid_port},
    "SITE": {"hop1": valid_host, "hop1_port": valid_port, "hop1_key": _key_field(HOSTKEY_TYPES), "user": valid_name},
    "USER": {"name": valid_name, "key": _ED25519},
    "APPLY": {"name": valid_name, "key": _ED25519, "tunnel": _ED25519},
    "GRANT": {"name": valid_name, "key": _ED25519, "tunnel": _ED25519, "server": valid_host,
              "port": valid_port, "hostkey": _ED25519, "user": valid_name},
    "ACCESS": {"name": valid_name, "key": _ED25519, "port": valid_port, "hostkey": _ED25519, "user": valid_name},
}


def _code_check(kind, payload):
    return hashlib.sha256(f"{CODE_VER}-{kind}-".encode() + payload).hexdigest()[:8].upper()


def code_encode(kind, data):
    fields = CODE_FIELDS[kind]
    if set(data) != set(fields) or not all(fields[k](data[k]) for k in fields):
        raise ValueError(f"{CODE_NAMES[kind]}的資料不對：{data}")
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    body = base64.b32encode(payload).decode().rstrip("=")
    return f"{CODE_VER}-{kind}-{body}-{_code_check(kind, payload)}"


def code_decode(text, want):
    """從貼上的文字找出代碼並驗證，回傳 (種類, 資料, 核對碼)。want 是要的種類（一個，或幾個組成的 tuple）。
    有問題時丟出 CodeError，訊息可以直接給人看。"""
    wants = (want,) if isinstance(want, str) else tuple(want)
    s = unicodedata.normalize("NFKC", text)
    s = "".join(c for c in s if unicodedata.category(c) != "Cf")    # 看不見的格式字元：零寬空白、方向標記、軟連字號等
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", s)
    s = re.sub(r"\s+", "", s).upper()    # 聊天軟體換行時可能插入空白或換行
    found = set(re.findall(r"TPGPU\d+-[A-Z]+-[A-Z2-7]+-[0-9A-F]{8}", s))
    if len(found) > 1:
        raise CodeError("貼上的內容裡有不只一個代碼，請一次貼一個")
    if not found:
        if "TPGPU" in s:
            raise CodeError("代碼不完整（可能少複製了一段），請重新複製整行", partial=True)
        raise CodeError(f"這不是代碼：代碼以 {CODE_VER}- 開頭")
    ver, kind, body, check = found.pop().split("-")
    if ver != CODE_VER:
        raise CodeError(f"代碼的版本是 {ver}，這支腳本只認得 {CODE_VER}：請雙方使用同一版的設定包")
    if kind not in CODE_NAMES:
        raise CodeError(f"看不懂的代碼種類：{kind}")
    if kind not in wants:
        need = "或".join(f"{CODE_NAMES[w]}（{CODE_FROM[w]}）" for w in wants)
        raise CodeError(f"這是{CODE_NAMES[kind]}（{CODE_FROM[kind]}），這裡要貼的是{need}")
    try:
        payload = base64.b32decode(body + "=" * (-len(body) % 8))
    except (binascii.Error, ValueError):
        raise CodeError("代碼不完整（中間可能少了一段），請重新複製整行") from None
    if _code_check(kind, payload) != check:
        raise CodeError("代碼有誤（核對碼不符）：複製時可能少了或改了字元，請重新複製整行")
    try:
        data = json.loads(payload.decode())
    except ValueError:
        data = None
    fields = CODE_FIELDS[kind]
    if not isinstance(data, dict) or set(data) != set(fields) or not all(fields[k](data[k]) for k in fields):
        raise CodeError(f"{CODE_NAMES[kind]}的內容不對：請對方用同一版的設定包重新產生")
    return kind, data, check


def code_phone(kind, data):
    """電話核對碼：內容的 SHA-256 前 16 碼，兩邊各自從內容算出來。"""
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    h = hashlib.sha256(f"{CODE_VER}-{kind}-phone-".encode() + payload).hexdigest()[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def code_summary(kind, d):
    """代碼的內容，給人核對。"""
    if kind == "TOKYO":
        return [f"東京的出口 IP（Switch 看到的來源）：{d['from']}"]
    if kind == "TAIPEI":
        return [f"Switch：{d['switch']}，SSH 埠 {d['port']}",
                f"Switch 的主機金鑰：{d['hostkey'].split()[0]}，指紋 {fingerprint(d['hostkey'])}",
                f"GPU 伺服器：{d['server']}，容器埠 {d['first']}–{d['last']}"]
    if kind == "SITE":
        return [f"東京跳板：{d['hop1']}，SSH 埠 {d['hop1_port']}，主機金鑰指紋 {fingerprint(d['hop1_key'])}",
                f"轉送帳號：{d['user']}"]
    if kind == "USER":
        return [f"名稱：{d['name']}", f"公開金鑰指紋：{fingerprint(d['key'])}"]
    lines = [f"名稱：{d['name']}（同事的公開金鑰指紋 {fingerprint(d['key'])}）"]
    if kind in ("APPLY", "GRANT"):
        lines.append(f"通道金鑰指紋：{fingerprint(d['tunnel'])}（東京跳板上的通道服務用它登入 Switch）")
    if kind == "GRANT":
        lines.append(f"容器：{d['server']} 的 {d['port']} 埠，帳號 {d['user']}")
    if kind == "ACCESS":
        lines.append(f"入口：東京跳板上的 127.0.0.1:{d['port']}（只通到這位同事的容器），容器帳號 {d['user']}")
    if kind != "APPLY":
        lines.append(f"容器的主機金鑰指紋：{fingerprint(d['hostkey'])}")
    return lines


def code_show(kind, data, to):
    """印出代碼。代碼自成一行，方便整行複製。"""
    code = code_encode(kind, data)
    print(f"\n===== {CODE_NAMES[kind]}（交給{to}）=====", flush=True)
    print(code)
    print("=" * 30)
    for line in code_summary(kind, data):
        print("  " + line)
    print(f"  電話核對碼 {code_phone(kind, data)}：對方貼上後會看到同一組。"
          "擔心代碼在傳送途中被換掉時，打電話唸這一組核對\n", flush=True)
    return code


def code_read(want, prompt):
    """讀使用者貼上的代碼（被拆成好幾行也可以）。want 同 code_decode。直接按 Enter 或沒有輸入時回傳 None。"""
    buf = ""
    while True:
        try:
            line = input(prompt if not buf else "（接著貼上剩下的部分；直接按 Enter 重來）：")
        except EOFError:
            print()
            return None
        if not line.strip():
            if not buf:
                return None
            print("✗ 代碼不完整，請重新複製整行")
            buf = ""
            continue
        buf += line
        try:
            kind, data, _ = code_decode(buf, want)
        except CodeError as e:
            if e.partial and len(buf) < 4000:
                continue
            print(f"✗ {e}")
            buf = ""
            continue
        if sys.stdin.isatty():
            termios.tcflush(sys.stdin, termios.TCIFLUSH)    # 丟掉一起貼上的多餘文字，免得被當成下一個回答
        print(f"{CODE_NAMES[kind]}的內容（電話核對碼 {code_phone(kind, data)}）：")
        for s in code_summary(kind, data):
            print("  " + s)
        return data
# ==== 代碼（結束）====


# ==== 介面、執行指令、狀態檔：taipei-it.py、tokyo-admin.py 共用這一段（兩個檔案的這一段要完全相同）====
TEST = os.environ.get("TP_SETUP_TEST") if os.getuid() != 0 else None   # 測試用：系統路徑都改到這個目錄底下
KIT = os.path.dirname(os.path.realpath(__file__))
LOG_FILE = "/var/log/tp-gpu-setup.log"
STATE_DIR = "/var/lib/tp-gpu-setup"
# 測試時，會改動系統的指令都要有假的（放在 $TP_SETUP_TEST/bin）；只有這些可以用真的
TEST_REAL = {"sh", "python3", "ssh-keyscan", "ssh-keygen", "sshd", "dpkg-query", "ip"}
ROLE = ""
STATE_NAME = ""
_LOCK = None


class Stop(Exception):
    """先停在這裡：等別人的代碼、要重新開機，或選擇先不做。進度已儲存，之後再執行一次就從這裡繼續。"""


class Fail(Exception):
    """這一步失敗：修正後再執行一次，會從這一步重新開始。"""


def P(path):
    """系統路徑（測試時改到 TP_SETUP_TEST 底下）。"""
    return os.path.join(TEST, path.lstrip("/")) if TEST else path


def say(msg=""):
    print(msg, flush=True)


def ok(msg):
    say("✓ " + msg)


def warn(msg):
    say("！" + msg)


def log(msg):
    try:
        fd = os.open(P(LOG_FILE), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"[{ROLE}] {msg}\n")
    except OSError:
        pass


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def ask(prompt, default=None, check=None, empty_ok=False):
    """問一個值。check(值) 回傳錯誤訊息或 None。沒有輸入（EOF）時停下來。"""
    while True:
        shown = f"{prompt} [{default}]：" if default not in (None, "") else f"{prompt}："
        try:
            v = input(shown).strip()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        if not v and default not in (None, ""):
            v = str(default)
        if not v:
            if empty_ok:
                return ""
            say("  不能是空的")
            continue
        err = check(v) if check else None
        if err:
            say("  " + err)
            continue
        return v


def yes(prompt, default=True):
    while True:
        try:
            v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]：").strip().lower()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        if not v:
            return default
        if v in ("y", "yes"):
            return True
        if v in ("n", "no"):
            return False
        say("  請輸入 y 或 n")


def choose(title, options):
    """options 是 [(鍵, 說明)]，回傳選到的鍵。直接按 Enter 或沒有輸入時回傳 q。"""
    say()
    say(title)
    for k, text in options:
        say(f"  {k}. {text}")
    keys = [k for k, _ in options]
    while True:
        try:
            v = input("請選擇：").strip().lower()
        except EOFError:
            say()
            return "q"
        if not v:
            return "q"
        if v in keys:
            return v
        say("  請輸入 " + "、".join(keys))


def check_host(v):
    return None if valid_host(v) else "要是 IPv4 位址或主機名稱（主機名稱用小寫），例如 203.0.113.10"


def check_port(v):
    return None if v.isdigit() and valid_port(int(v)) else "要是 1–65535 的數字"


def check_from(v):
    return None if valid_from(v) else "要是 IPv4 位址或網段（例如 203.0.113.5 或 198.51.100.0/28），多個用逗號分開"


def is_private(v):
    try:
        return any(ipaddress.IPv4Network(x.strip(), strict=False).is_private for x in v.split(","))
    except ValueError:
        return False


def run(cmd, check=True, capture=False, input=None, cwd=None, env=None, show=True, timeout=None):
    """執行指令；show 時先印出指令。check 時失敗就丟出 Fail。"""
    cmd = [str(c) for c in cmd]
    if TEST:
        if cmd[0] in ("sh", "python3"):        # 測試時，被呼叫的腳本有假的就用假的
            script = next((a for a in cmd[1:] if a.startswith("/")), None)
            fake = script and os.path.join(TEST, "bin", os.path.basename(script))
            if fake and os.path.exists(fake):
                cmd = [fake] + cmd[cmd.index(script) + 1:]
        name = os.path.basename(cmd[0])
        if not (os.path.exists(os.path.join(TEST, "bin", name)) or name in TEST_REAL or cmd[0].startswith(TEST)):
            raise Fail(f"測試模式：沒有假的 {cmd[0]}，不執行")
    text = " ".join(shlex.quote(c) for c in cmd)
    if show:
        say("  $ " + text)
    try:
        r = subprocess.run(cmd, input=input, text=True, capture_output=capture, cwd=cwd, env=env, timeout=timeout)
    except FileNotFoundError:
        log(f"$ {text} → 找不到指令")
        raise Fail(f"找不到指令 {cmd[0]}") from None
    except subprocess.TimeoutExpired:
        log(f"$ {text} → 逾時")
        raise Fail(f"指令超過 {timeout} 秒沒有結束：{text}") from None
    log(f"$ {text} → {r.returncode}")
    if check and r.returncode != 0:
        tail = ""
        if capture:
            lines = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-8:]
            tail = "".join("\n    " + x for x in lines)
        raise Fail(f"指令失敗（結束碼 {r.returncode}）：{text}{tail}")
    return r


def state_file(name):
    return P(os.path.join(STATE_DIR, name + ".json"))


def load_state():
    try:
        with open(state_file(STATE_NAME), encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        st = {}
    st.setdefault("done", [])
    return st


def save_state(st):
    path = state_file(STATE_NAME)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _put(dst, data, mode, uid=0, gid=0, backup=False):
    p = P(dst)
    try:
        with open(p, "rb") as f:
            old = f.read()
    except FileNotFoundError:
        old = None
    if old == data:
        os.chmod(p, mode)
        if not TEST:
            os.chown(p, uid, gid)
        return False
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if old is not None and backup and not os.path.exists(p + ".tp-bak"):
        shutil.copy2(p, p + ".tp-bak")
    tmp = p + ".tp-new"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    if not TEST:
        os.chown(tmp, uid, gid)
    os.replace(tmp, p)
    say(f"  寫入 {dst}")
    log(f"寫入 {dst}")
    return True


def write_file(dst, text, mode=0o644, backup=False):
    """寫入系統檔案（屬於 root）。內容沒變就不動。backup：第一次改別人的檔案時留一份 .tp-bak。"""
    return _put(dst, text.encode(), mode, backup=backup)


def install_file(src, dst, mode=0o644, replace=()):
    with open(src, "rb") as f:
        data = f.read()
    for a, b in replace:
        data = data.replace(a.encode(), b.encode())
    return _put(dst, data, mode)


def mkdir(path, mode=0o755, uid=0, gid=0):
    p = P(path)
    os.makedirs(p, exist_ok=True)
    os.chmod(p, mode)
    if not TEST:
        os.chown(p, uid, gid)


def os_release():
    out = {}
    for line in (read_text(P("/etc/os-release")) or "").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k] = v.strip().strip('"')
    return out


def pkg_installed(name):
    r = run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}", name], check=False, capture=True, show=False)
    return r.returncode == 0 and r.stdout.startswith("ii")


def apt_install(pkgs):
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    run(["apt-get", "update"], env=env)
    run(["apt-get", "install", "-y", *pkgs], env=env)


def local_ipv4s():
    r = run(["ip", "-4", "-o", "addr", "show", "scope", "global"], check=False, capture=True, show=False)
    return re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)/", r.stdout or "")


def boot_id():
    return (read_text(P("/proc/sys/kernel/random/boot_id")) or "").strip()


def service_active(unit):
    return run(["systemctl", "is-active", "--quiet", unit], check=False, show=False).returncode == 0


def reboot_now(again):
    say("重新開機前請確認兩件事：這台上沒有別人正在用的服務；開不起來時有辦法處理"
        "（實體機要有人能用 BMC 或機房螢幕，VM 可以在 GPU 伺服器上用 sudo virsh console tp-gpu-vm）。")
    if yes("現在重新開機？", False):
        log("重新開機")
        run(["systemctl", "reboot"])
        raise Stop(f"重新開機中。開機後再執行一次 {again}")
    raise Stop(f"請重新開機後再執行一次 {again}")


def keyscan(host, port, kind):
    """用 ssh-keyscan 取得對方的主機金鑰（只取 kind 這一種），回傳 [「類型 金鑰」...]。"""
    t = {"ssh-ed25519": "ed25519", "ssh-rsa": "rsa"}.get(kind, "ecdsa")
    r = run(["ssh-keyscan", "-T", "10", "-p", str(port), "-t", t, host], check=False, capture=True, show=False)
    keys = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            keys.append(f"{parts[1]} {parts[2]}")
    return keys


def verify_hostkey(host, port, key, what, hint):
    """連到對方，核對主機金鑰和代碼裡的相同。連不到時讓使用者決定要不要先繼續；回傳是否核對過。"""
    say(f"從這台連到{what}（{host} 的 {port} 埠），核對主機金鑰…")
    got = keyscan(host, port, key.split()[0])
    if key in got:
        ok(f"{what}{' ' if what[-1:].isascii() else ''}的主機金鑰和代碼裡的相同（指紋 {fingerprint(key)}）")
        return True
    if got:
        raise Fail(f"{what}（{host}:{port}）回傳的主機金鑰和代碼裡的不同（收到的指紋 "
                   f"{'、'.join(fingerprint(k) for k in got)}）。可能位址或埠寫錯，或連到了別台機器。"
                   "請先和對方電話核對指紋，不要繼續")
    warn(f"連不到{what}（{host}:{port}）的 SSH。{hint}")
    if not yes("先繼續設定，之後再核對？", False):
        raise Stop(f"等連得到{what}")
    return False


def begin(name, title):
    global ROLE, STATE_NAME, _LOCK
    ROLE = STATE_NAME = name
    lock = P("/run/tp-gpu-setup.lock")     # /run 只有 root 能寫（/run/lock 誰都能建檔，別人可以先佔住）
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    _LOCK = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Fail("另一個 tp-gpu 設定腳本正在這台執行，請等它結束") from None
    say(f"==== {title} ====")
    log("開始")


def run_steps(st, steps):
    """依序做還沒完成的步驟；每完成一步就存檔。步驟可以丟出 Stop（先停下來）或 Fail（失敗）。"""
    say("進度：")
    for key, text, _ in steps:
        say(f"  {'✓' if key in st['done'] else '·'} {text}")
    for key, text, fn in steps:
        if key in st["done"]:
            continue
        say()
        say(f"── {text}")
        fn(st)
        st["done"].append(key)
        save_state(st)
        log(f"完成：{text}")
    say()
    ok("這台的設定步驟都完成了")


def menu_loop(title, items):
    """設定完成後的選單：items 是 [(鍵, 說明, 函式)]。"""
    while True:
        c = choose(f"{title}：要做什麼？（直接按 Enter 離開）", [(k, t) for k, t, _ in items] + [("q", "離開")])
        if c == "q":
            return
        try:
            next(f for k, _, f in items if k == c)()
        except Fail as e:
            say(f"✗ {e}")
            log(f"失敗：{e}")


def prepare_env():
    os.umask(0o022)
    os.environ["LC_ALL"] = "C.UTF-8"
    if TEST:
        os.environ["PATH"] = os.path.join(TEST, "bin") + os.pathsep + os.environ.get("PATH", "")
    elif os.geteuid() == 0:
        os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"


def wrap(fn):
    try:
        fn()
        return 0
    except Stop as e:
        say()
        say(f"先停在這裡{'：' + str(e) if str(e) else ''}。進度已儲存，之後再執行一次就從這裡繼續。")
        log(f"暫停：{e}")
        return 3
    except Fail as e:
        say()
        say(f"✗ {e}")
        say(f"修正後再執行一次，會從這一步重新開始。執行過的指令記在 {LOG_FILE}。")
        log(f"失敗：{e}")
        return 1
    except KeyboardInterrupt:
        say()
        say("已中斷。進度已儲存，之後再執行一次就從中斷的那一步繼續。")
        return 130
# ==== 介面（結束）====


# ==== 轉送帳號 tp-relay：taipei-it.py、tokyo-admin.py 共用這一段（兩個檔案的這一段要完全相同）====
RELAY = os.path.join(KIT, "relay", "setup-relay.sh")


def relay_paths():
    """(sshd 設定檔, tp-relay 的 sshd 設定, 金鑰清單)。測試時用 setup-relay.sh 的 TP_RELAY_ 環境變數。"""
    env = os.environ if TEST else {}
    return (env.get("TP_RELAY_SSHD_CONFIG", "/etc/ssh/sshd_config"),
            env.get("TP_RELAY_CONF", "/etc/ssh/sshd_config.d/00-tp-relay.conf"),
            os.path.join(env.get("TP_RELAY_KEYDIR", "/etc/ssh/tp-relay"), "authorized_keys"))


def relay_user():
    return os.environ.get("TP_RELAY_USER", "tp-relay") if TEST else "tp-relay"


def relay(*args, check=True):
    if not os.path.exists(RELAY):
        raise Fail(f"找不到 {RELAY}：請把整個設定包資料夾複製過來")
    return run(["sh", RELAY, *args], check=check)


def relay_current():
    """setup 寫好的設定：(來源, [目的地...])；還沒 setup 時是 (None, [])。"""
    text = read_text(relay_paths()[1])
    if text is None:
        return None, []
    frm = re.search(r"^# tp-relay-from: (\S+)$", text, re.M)
    dst = re.search(r"^\s*PermitOpen (.+)$", text, re.M)
    return (frm.group(1) if frm else None), (dst.group(1).split() if dst else [])


def relay_keys():
    """已登記的金鑰：[{name, key, dest, from}]（沒有來源限制時 from 是 any）。"""
    out = []
    for line in (read_text(relay_paths()[2]) or "").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[3].startswith("tp:"):
            m = re.search(r'permitopen="([^"]*)"', parts[0])
            f = re.search(r'from="([^"]*)"', parts[0])
            out.append({"name": parts[3][3:], "key": f"{parts[1]} {parts[2]}", "dest": m.group(1) if m else "",
                        "from": f.group(1) if f else "any"})
    return out


def expand_dest(dest):
    host, _, ports = dest.rpartition(":")
    lo, _, hi = ports.partition("-")
    return [f"{host}:{p}" for p in range(int(lo), int(hi or lo) + 1)]


def relay_setup(frm, dests, retarget=None):
    """建立或更新 tp-relay。已登記的金鑰的來源限制和 frm 不同（來源改了，或上次做到一半中斷）時要重新 add；
    retarget：下一站改了，已登記的金鑰都改成轉送到這個目的地。"""
    relay("setup", "--from", frm, *dests)
    allowed = [d for x in dests for d in expand_dest(x)]
    redo = [k for k in relay_keys() if (retarget and k["dest"] != retarget) or k["from"] != frm]
    if redo:
        say("已登記的同事要重新登記，才會套用新的設定（上面如果有「不一致」的注意事項，指的就是他們）：")
    for k in redo:
        dest = retarget or k["dest"]
        if dest in allowed:
            relay("add", k["name"], dest, k["key"])
        else:
            warn(f"{k['name']} 登記的目的地 {k['dest']} 不在新的設定裡，請重新登記")
    relay("check")


def relay_register(name, key, dest):
    """登記一把金鑰。同名的已經有別的金鑰或目的地時，先問再取代。回傳登記是否完成。"""
    keys = relay_keys()
    for k in keys:
        if k["key"] == key and k["name"] != name:
            raise Fail(f"這把公開金鑰已經登記在 {k['name']} 名下：同一把金鑰不能登記兩個名稱，請確認沒有貼錯")
    cur = next((k for k in keys if k["name"] == name), None)
    if cur and cur["key"] == key and cur["dest"] == dest:
        if cur["from"] == relay_current()[0]:
            ok(f"{name} 已經登記過了（只能轉送到 {dest}）")
            return True
        say(f"{name} 登記時的來源限制（{cur['from']}）和目前的設定不同，重新登記：")
    elif cur and cur["key"] != key:
        warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(cur['key'])}）。")
        if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
            say("沒有變更。")
            return False
    elif cur:
        warn(f"{name} 目前登記的目的地是 {cur['dest']}。")
        if not yes(f"改成 {dest}？"):
            say("沒有變更。")
            return False
    relay("add", name, dest, key)
    return True


def relay_remove():
    keys = relay_keys()
    if not keys:
        say("（還沒有登記任何人）")
        return
    names = [k["name"] for k in keys]
    say("已登記：" + "、".join(names))
    name = ask("要移除誰（直接按 Enter 取消）", "", empty_ok=True,
               check=lambda v: None if v in names else "沒有這個名稱")
    if not name or not yes(f"移除 {name}？之後這位同事就不能經過這一站"):
        return
    relay("remove", name)
    say("已經連上的連線不會因此中斷。東京管理員已經在東京跳板移除這位同事的話，他的連線已經斷了，不用再中斷。")
    if yes("立刻中斷已經連上的連線？這會中斷所有經過這一站的連線（東京跳板的通道約 10 秒後自動重連，"
           "其他人下一次執行 tp 時也會自動重連）", False):
        if TEST:
            say(f"  （測試模式：不執行 pkill -u {relay_user()}）")
        else:
            run(["pkill", "-u", relay_user()], check=False)


def sshd_settings():
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    r = run([sshd, "-T", "-f", relay_paths()[0], "-C", "user=root,host=tp-check,addr=192.0.2.1"],
            check=False, capture=True, show=False)
    if r.returncode != 0:
        raise Fail("sshd -T 失敗：" + (r.stderr or "").strip())
    out = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        out.setdefault(k, []).append(v)
    return out


def local_ssh_port():
    return int(sshd_settings().get("port", ["22"])[0])


def local_hostkey():
    """這台 sshd 的主機公開金鑰（有 ed25519 就用 ed25519）。"""
    keys = []
    for f in sshd_settings().get("hostkey", []):
        parts = (read_text(f + ".pub") or "").split()
        if len(parts) >= 2:
            try:
                keys.append(ssh_key(" ".join(parts[:2]), HOSTKEY_TYPES))
            except ValueError:
                pass
    keys.sort(key=lambda k: not k.startswith("ssh-ed25519 "))
    if not keys:
        raise Fail("讀不到這台 sshd 的主機金鑰（sshd -T 列出的 hostkey 沒有對應的 .pub 檔）")
    return keys[0]
# ==== 轉送帳號（結束）====


ROLES_NAME = {"switch": "Switch（雲主機）", "gpu": "GPU 伺服器", "vm": "VM（tp-gpu-vm）", "build": "建置用的電腦"}
AGAIN = "sudo python3 -I taipei-it.py"

PROXY_SOCKET = "tp-vm-proxy@.socket"


def vpn_ip_error(value):
    try:
        ip = ipaddress.IPv4Address(value)
    except (ValueError, TypeError):
        return "請輸入單一 IPv4 位址。"
    if (str(ip) != value or ip in ipaddress.IPv4Network("0.0.0.0/8") or ip.is_multicast
            or ip.is_reserved or ip.is_link_local or (ip.is_loopback and not TEST)):
        return "請輸入 Switch 經 VPN 可到達的單播 IPv4 位址。"
    if ip in ipaddress.IPv4Network("172.31.251.0/30"):
        return "這是 GPU 主機與 VM 之間的隔離網段，請輸入 VPN 介面的位址。"
    return None


def ask_vpn_ip(role, default=None):
    ips = local_ipv4s() if role == "gpu" else None
    if ips is not None:
        say("這台目前的 IPv4 位址：" + "、".join(ips))
        if not any(not vpn_ip_error(ip) for ip in ips):
            raise Stop("請先在 GPU 伺服器啟用 VPN 介面，再執行一次")

    def check(value):
        err = vpn_ip_error(value)
        if not err and ips is not None and value not in ips:
            return "這個位址沒有配置在這台 GPU 伺服器。"
        return err

    return ask("GPU 伺服器的 VPN IPv4（Switch 連往的目的地）", default, check=check)


def init_vpn_ip(st, role):
    """沿用既有安裝的實際目的地；首次安裝或舊 VM 沒有這項資料時詢問。"""
    if "gpu_vpn_ip" not in st:
        old = None
        if role == "switch" and "relay" in st["done"]:
            hosts = {d.rpartition(":")[0] for d in relay_current()[1]}
            if len(hosts) == 1:
                old = hosts.pop()
        elif role == "gpu" and "guard" in st["done"]:
            unit = read_text(P("/etc/systemd/system/" + PROXY_SOCKET)) or ""
            m = re.search(r"^ListenStream=([0-9.]+):%i$", unit, re.M)
            if m:
                old = m.group(1)
        if old and not vpn_ip_error(old):
            ok(f"沿用這台已部署的 GPU VPN 位址 {old}，換址可在選單操作")
        else:
            default = os.environ.get("TP_TEST_SERVER") if TEST else None
            old = ask_vpn_ip(role, default)
        st["gpu_vpn_ip"] = old
        save_state(st)
    elif (role == "gpu" and "guard" not in st["done"] and "pending_gpu_vpn_ip" not in st
          and not os.path.exists(P("/etc/systemd/system/" + PROXY_SOCKET))):
        # 重開機或多網卡選錯介面時，可在產生 socket、防火牆之前更正。
        selected = ask_vpn_ip(role, st["gpu_vpn_ip"])
        if selected != st["gpu_vpn_ip"]:
            st["gpu_vpn_ip"] = selected
            st["done"] = [step for step in st["done"] if step != "switch_ip"]
            save_state(st)
    if vpn_ip_error(st["gpu_vpn_ip"]):
        raise Fail("進度檔裡的 GPU VPN IPv4 格式不正確")
    if "pending_gpu_vpn_ip" in st:
        change_vpn_ip(st, role)


def change_vpn_ip(st, role):
    old = st["gpu_vpn_ip"]
    new = st.get("pending_gpu_vpn_ip")
    if new is None:
        new = ask_vpn_ip(role, old)
        if new == old:
            ok("位址相同")
            return
        if role == "gpu":
            say("套用後會重新啟動轉送埠，既有連線可能中斷。")
        if not yes(f"將這台使用的 GPU VPN 位址由 {old} 改為 {new}？"):
            return
        st["pending_gpu_vpn_ip"] = new
        save_state(st)
    elif vpn_ip_error(new):
        raise Fail("進度檔裡待套用的 GPU VPN IPv4 格式不正確")
    else:
        say(f"繼續上次的換址：{old} → {new}")
    try:
        if role == "switch":
            sw_server(new)
        elif role == "gpu":
            gpu_server(st, new)
    except Fail as e:
        raise Stop(f"位址尚未切換完成，修正後重跑同一支腳本即可繼續：{e}") from e
    st["gpu_vpn_ip"] = new
    del st["pending_gpu_vpn_ip"]
    save_state(st)
    if role == "switch":
        sw_show(st)
        say("請將新的臺北碼交給東京管理員，在東京跳板選「臺北碼換了」。")
    elif role == "vm":
        ok("之後產生的開通碼會使用新的 GPU VPN 位址")


# ======================================================================
# Switch（雲主機）
# ======================================================================

def switch_role():
    begin("taipei-switch", "臺北 IT：Switch")
    st = load_state()
    init_vpn_ip(st, "switch")
    if "relay" not in st["done"]:
        st["tunnel"] = 1        # 這一版從頭設定
        save_state(st)
    elif not st.get("tunnel"):
        # 上一版登記的是同事自己的金鑰（東京 Claude Code 伺服器直接登入這台）。這一版只登記東京跳板的通道金鑰
        keys = relay_keys()
        say("這一版改成：由東京跳板上的通道服務登入這台 Switch（用東京跳板為每位同事產生的通道金鑰），"
            "同事自己的金鑰不再登記在這台；臺北碼也多了 GPU 伺服器和容器埠的範圍，要產生新的臺北碼交給東京管理員。")
        if keys:
            say("這台目前登記的是上一版的金鑰（同事自己的）：" + "、".join(k["name"] for k in keys))
            if not yes("全部移除？（之後東京管理員會為每位同事送來申請碼；VM 產生開通碼後，在這裡選「登記同事」重新登記）"):
                raise Stop("選擇先不移除")
            for k in keys:
                relay("remove", k["name"])
        st["done"] = [k for k in st["done"] if k != "code"]
        st["tunnel"] = 1
        save_state(st)
    run_steps(st, [
        ("relay", f"貼上東京碼，建立轉送帳號 tp-relay：只接受東京跳板，只能轉到 {st['gpu_vpn_ip']} 的 {PORT_FIRST}–{PORT_LAST} 埠",
         sw_relay),
        ("code", "產生臺北碼，交給東京管理員", sw_code),
    ])
    menu_loop("Switch", [
        ("1", "登記同事（貼上 VM 產生的開通碼）", lambda: sw_grant(st)),
        ("2", "移除同事", relay_remove),
        ("3", "列出已登記的同事", lambda: relay("list", check=False)),
        ("4", "檢查設定", lambda: relay("check", check=False)),
        ("5", "送出測試連線給 GPU 伺服器（GPU 伺服器找 SWITCH_IP 時用）", lambda: sw_probe(st["gpu_vpn_ip"])),
        ("6", "再印一次臺北碼", lambda: sw_show(st)),
        ("7", "東京的出口 IP 改了（貼上新的東京碼）", lambda: sw_relay(st, again=True)),
        ("8", "這台 Switch 的位址或 SSH 埠改了（重新產生臺北碼）", lambda: sw_code(st)),
        ("9", "更換 GPU 伺服器的 VPN 位址", lambda: change_vpn_ip(st, "switch")),
    ])


def sw_relay(st, again=False):
    data = code_read("TOKYO", "貼上東京碼（還沒拿到就直接按 Enter，先離開）：")
    if not data:
        if again:
            return
        raise Stop("等東京管理員的東京碼")
    dest = f"{st['gpu_vpn_ip']}:{PORT_FIRST}-{PORT_LAST}"
    say(f"接下來用 setup-relay.sh 建立轉送帳號 tp-relay：只能從 {data['from']} 登入，只能轉送到 {dest}。")
    say("它只改 tp-relay 這個帳號的 sshd 設定；套用前會比對 root 和其他帳號的有效設定，有任何不同就還原。")
    if not yes("執行？"):
        if again:
            return
        raise Stop("選擇先不執行")
    relay_setup(data["from"], [dest])
    st["from"] = data["from"]
    save_state(st)
    if again and st.get("public"):
        say(f"記得把雲端防火牆的 SSH（{st['port']}/tcp）改成只開放給 {data['from']}。")


def sw_code(st):
    st["public"] = ask("東京連到這台 Switch 用的位址（公開 IP 或 DNS 名稱）", st.get("public"), check=check_host)
    if is_private(st["public"]):
        warn(f"{st['public']} 是私有位址。東京跳板要連得到這個位址；一般雲主機要填公開 IP。")
    st["port"] = int(ask("這台 Switch 的 SSH 埠", st.get("port") or local_ssh_port(), check=check_port))
    save_state(st)
    sw_show(st)
    say(f"還要做：雲端防火牆（安全群組）的 SSH（{st['port']}/tcp）只開放給東京的出口 IP（{st['from']}），"
        "以及你們管理 Switch 用的位址。")
    say("GPU 伺服器設定到「找出 SWITCH_IP」時，回到這台執行 taipei-it.py，選「送出測試連線」。")


def sw_show(st):
    key = local_hostkey()       # 每次重讀：重灌、還原快照或重新產生主機金鑰後，臺北碼要帶新的
    if key != st.get("hostkey"):
        if st.get("hostkey"):
            warn("這台 Switch 的主機金鑰和上次產生臺北碼時不同（重灌、還原快照或重新產生過主機金鑰）。"
                 "下面的臺北碼已經換成目前的金鑰：交給東京管理員重新貼上。在那之前，東京跳板的通道會因為"
                 "主機金鑰不符而拒絕連線（不會自動接受新的金鑰）。同事那邊不用做什麼。")
        st["hostkey"] = key
        save_state(st)
    code_show("TAIPEI", {"switch": st["public"], "port": st["port"], "hostkey": st["hostkey"], "server": st["gpu_vpn_ip"],
                         "first": PORT_FIRST, "last": PORT_LAST}, "東京管理員")
    say("東京管理員在東京跳板上執行 tokyo-admin.py，貼上臺北碼。臺北碼裡有這台 Switch 的位址，只交給東京管理員，"
        "請用公司核准的方式傳送。")


def sw_server(server):
    """切換 Switch 轉送目的地，同事仍使用原來的埠與金鑰。可在部分更新後重試。"""
    frm, _ = relay_current()
    if not frm:
        raise Fail("讀不到 tp-relay 既有的來源限制，請檢查 Switch 的轉送設定")
    dest = f"{server}:{PORT_FIRST}-{PORT_LAST}"
    # 即使磁碟上的設定已是新位址，仍要讓 sshd 載入（上次可能在 reload 前中斷）。
    relay("setup", "--from", frm, dest)
    for k in relay_keys():
        host, _, port = k["dest"].rpartition(":")
        if host != server or k["from"] != frm:
            relay("add", k["name"], f"{server}:{port}", k["key"])
    relay("check")


def sw_grant(st):
    """登記開通碼裡的通道金鑰：東京跳板為這位同事產生的金鑰，只能轉送到他的容器（GPU 伺服器 IP:容器埠）。"""
    data = code_read("GRANT", "貼上開通碼（直接按 Enter 回到選單）：")
    if not data:
        return
    dest = f"{data['server']}:{data['port']}"
    if data["server"] != st["gpu_vpn_ip"] or dest not in relay_current()[1]:
        raise Fail(f"開通碼的目的地 {dest} 與本機轉送設定不符。請核對 VM、Switch 的 GPU VPN 位址，並從 VM 重印開通碼")
    say(f"登記 {data['name']} 的通道金鑰（指紋 {fingerprint(data['tunnel'])}）：只能從東京跳板登入，只能轉送到 {dest}。")
    if relay_register(data["name"], data["tunnel"], dest):
        code_show("GRANT", data, "東京管理員")
        say("把上面的開通碼交給東京管理員：東京管理員在東京跳板上選「開通同事」貼上，跳板會核對通道真的連到"
            f"{data['name']} 的容器，再產生連線碼給 {data['name']}。")


def sw_probe(server):
    say(f"連 {server} 的 {PORT_FIRST} 埠三次。連不上沒關係，只是讓 GPU 伺服器看到從這台送出的封包。")
    for i in range(3):
        try:
            with socket.create_connection((server, PORT_FIRST), timeout=5):
                r = "連上了"
        except ConnectionRefusedError:
            r = "被拒絕（GPU 伺服器收到了，但那個埠還沒有服務）"
        except socket.timeout:
            r = "逾時"
        except OSError as e:
            r = e.strerror or str(e)
        say(f"  第 {i + 1} 次：{r}")
        if i < 2:
            time.sleep(2)


# ======================================================================
# GPU 伺服器
# ======================================================================
VM_NAME = "tp-gpu-vm"
VM_IP = "172.31.251.2"
HOST_VM_IP = "172.31.251.1"
VIRSH = ["virsh", "-c", "qemu:///system"]
IMAGES = "/var/lib/libvirt/images"
DISK = f"{IMAGES}/tp-gpu-vm.qcow2"
SEED = f"{IMAGES}/tp-gpu-vm-seed.iso"
IMAGE_URL = "https://cloud-images.ubuntu.com/noble/current/"
IMAGE_FILE = "noble-server-cloudimg-amd64.img"
GRUB_DROPIN = "/etc/default/grub.d/90-tp-vfio.cfg"
MODPROBE_CONF = "/etc/modprobe.d/tp-vfio.conf"
INITRAMFS_MODULES = "/etc/initramfs-tools/modules"
APT_SITES = "archive.ubuntu.com:80 security.ubuntu.com:80 download.docker.com:443 nvidia.github.io:443"
HOST_PKGS = ["qemu-system-x86", "libvirt-daemon-system", "virtinst", "ovmf", "cloud-image-utils",
             "ubuntu-cloudimage-keyring", "nftables", "tcpdump"]
HOST_FILES = ["vm-firewall.sh", "tp-vm-check.py", "tp-gpu-vm", "tp-vm-network.xml",
              "cloud-init/user-data.yaml", "cloud-init/network-config.yaml", "cloud-init/meta-data.yaml",
              "systemd/tp-vm-guard.service", "systemd/tp-vm-guard.timer",
              "systemd/tp-vm-proxy@.service", "systemd/tp-vm-proxy@.socket"]
ADMIN_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")


def gpu_role():
    begin("taipei-gpu", "臺北 IT：GPU 伺服器")
    st = load_state()
    init_vpn_ip(st, "gpu")
    run_steps(st, [
        ("check", "確認這台是 GPU 伺服器", gpu_check),
        ("packages", "安裝套件：QEMU、libvirt、OVMF、cloud-image-utils、nftables、tcpdump", gpu_packages),
        ("vfio", "GPU 直通：開啟 IOMMU，開機時把 4090 交給 vfio-pci", gpu_vfio),
        ("vfio_ok", "重新開機，確認 4090 已經由 vfio-pci 接管", gpu_vfio_ok),
        ("network", "建立 VM 專用的隔離網路 tp-vm", gpu_network),
        ("switch_ip", "找出 SWITCH_IP（GPU 伺服器看到的 Switch 來源 IP）", gpu_switch_ip),
        ("guard", "防火牆、libvirt hook、每分鐘的檢查、轉送埠", gpu_guard),
        ("image", "下載 Ubuntu 24.04 雲端映像，驗證後做成 VM 的磁碟", gpu_image),
        ("vm", f"建立並啟動 VM {VM_NAME}", gpu_vm),
        ("handoff", "等 VM 開機，印出進 VM 繼續設定的指令", gpu_handoff),
    ])
    menu_loop("GPU 伺服器", [
        ("1", "檢查（防火牆、VM 的設定、轉送埠）", lambda: gpu_status(st["gpu_vpn_ip"])),
        ("2", "再印一次進 VM 的指令", lambda: gpu_vm_hint(st)),
        ("3", "重新找 SWITCH_IP（Switch 的來源 IP 改了）", lambda: gpu_switch_ip(st, again=True)),
        ("4", "更換這台 GPU 伺服器的 VPN 位址", lambda: change_vpn_ip(st, "gpu")),
    ])


def gpu_check(st):
    ips = local_ipv4s()
    server = st["gpu_vpn_ip"]
    if server not in ips:
        raise Fail(f"這台沒有 {server}（目前有 {'、'.join(ips) or '沒有'}），請確認 VPN 介面和部署時選定的位址")
    if not re.search(r"^flags\s*:.*\b(vmx|svm)\b", read_text(P("/proc/cpuinfo")) or "", re.M):
        raise Fail("CPU 的虛擬化功能沒有開：請在 BIOS 開啟 Intel VT-x（AMD 是 SVM），再執行一次")
    missing = [f for f in HOST_FILES if not os.path.exists(os.path.join(KIT, "host", f))]
    if missing:
        raise Fail(f"設定包不完整，少了 host/{'、host/'.join(missing)}：請把整個資料夾複製過來")
    osr = os_release()
    if osr.get("VERSION_ID") != "22.04":
        warn(f"這份設定是照 Ubuntu 22.04 寫的，這台是 {osr.get('PRETTY_NAME', '不明')}")
    ok(f"{osr.get('PRETTY_NAME', 'Linux')}，有 {server}，CPU 支援虛擬化")


def gpu_packages(st):
    missing = [p for p in HOST_PKGS if not pkg_installed(p)]
    if not missing:
        ok("需要的套件都已安裝")
        return
    say("要安裝：" + " ".join(missing))
    if not yes("執行 apt-get install？"):
        raise Stop("選擇先不安裝")
    apt_install(missing)


def pci_devices():
    base = P("/sys/bus/pci/devices")
    out = {}
    for a in sorted(os.listdir(base)):
        vals = [(read_text(os.path.join(base, a, f)) or "").strip() for f in ("vendor", "device", "class")]
        if all(vals):
            out[a] = dict(zip(("vendor", "device", "class"), vals))
    return out


def find_gpus(devs):
    """NVIDIA 的顯示卡：每張卡是同一個插槽上的所有功能（顯示、音效…）。"""
    slots = {}
    for a, d in devs.items():
        if d["vendor"] == "0x10de":
            slots.setdefault(a.rsplit(".", 1)[0], []).append(a)
    return [sorted(fs) for _, fs in sorted(slots.items())
            if any(devs[f]["class"].startswith(("0x0300", "0x0302")) for f in fs)]


def describe(addr):
    r = run(["lspci", "-nn", "-s", addr], check=False, capture=True, show=False)
    return (r.stdout or "").strip() or addr


def driver_of(addr):
    link = P(f"/sys/bus/pci/devices/{addr}/driver")
    return os.path.basename(os.readlink(link)) if os.path.islink(link) else None


def pci_id(d):
    return f"{d['vendor'][2:]}:{d['device'][2:]}"


def nvidia_users():
    """開著 /dev/nvidia* 的程式：[(PID, 名稱)]。"""
    proc, out = P("/proc"), []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            fds = os.listdir(f"{proc}/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{proc}/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("/dev/nvidia"):
                out.append((int(pid), (read_text(f"{proc}/{pid}/comm") or "?").strip()))
                break
    return sorted(out)


def gpu_vfio(st):
    devs = pci_devices()
    gpus = find_gpus(devs)
    if not gpus:
        raise Fail("找不到 NVIDIA 的顯示卡（/sys/bus/pci/devices 裡沒有 vendor 0x10de 的顯示裝置）")
    funcs = gpus[0]
    if len(gpus) > 1:
        c = choose("有不只一張 NVIDIA 顯示卡，要直通哪一張？", [(str(i + 1), describe(g[0])) for i, g in enumerate(gpus)])
        if c == "q":
            raise Stop("沒有選要直通的顯示卡")
        funcs = gpus[int(c) - 1]
    ids = sorted({pci_id(devs[a]) for a in funcs})
    say("要直通給 VM 的裝置（同一張卡的所有功能）：")
    for a in funcs:
        say("  " + describe(a))
    st["gpu"] = {"addrs": funcs, "ids": ids}
    save_state(st)
    same = [a for a, d in devs.items() if a not in funcs and pci_id(d) in ids]
    if same:
        warn(f"這些裝置的 ID 一樣，開機時也會被 vfio-pci 接管：{'、'.join(same)}")
    if all(driver_of(a) == "vfio-pci" for a in funcs):
        ok("這些裝置已經由 vfio-pci 接管，不用修改")
        return
    if any((read_text(P(f"/sys/bus/pci/devices/{a}/boot_vga")) or "").strip() == "1" for a in funcs):
        warn("這張卡是開機時的顯示卡（boot_vga=1）：主機的開機畫面會佔住它的一段記憶體，交給 VM 之後，"
             "VM 可能用不了它（主機的 dmesg 會出現 vfio-pci … BAR … can't reserve）。"
             "最好在 BIOS 把開機顯示改成主機板內建的顯示或 BMC；做不到時，請看 README-IT.md 的「4090 是開機顯示卡」")
    now = {a: driver_of(a) for a in funcs}
    say("目前的驅動：" + "、".join(f"{a} {d or '沒有'}" for a, d in now.items()))
    if any(d not in (None, "vfio-pci") for d in now.values()):
        say("重新開機之後，這張卡就只給 VM 用：GPU 伺服器自己（包括上面的程式和其他 VM）都不能再用它。")
        users = nvidia_users()
        if users:
            warn("現在有程式開著 NVIDIA 的裝置檔（/dev/nvidia*）：" + "、".join(f"{n}（PID {p}）" for p, n in users)
                 + "。請先確認重新開機後它們不再需要這張卡")
        if not yes("確定要把這張卡只給 VM 用嗎？", False):
            raise Stop("選擇先不直通這張卡")
    intel = "GenuineIntel" in (read_text(P("/proc/cpuinfo")) or "")
    params = (["intel_iommu=on"] if intel else []) + ["iommu=pt", "vfio-pci.ids=" + ",".join(ids)]
    st["vfio_params"] = params
    save_state(st)
    say("BIOS 要先設定好（腳本改不了 BIOS）：")
    say("  - Intel VT-x 和 VT-d（AMD 是 SVM 和 IOMMU）：開啟")
    say("  - Above 4G Decoding：開啟；Resizable BAR：關閉")
    say("  - 開機時的顯示盡量用主機板內建的顯示或 BMC，不要用這張卡")
    if not yes("BIOS 都設定好了嗎？"):
        raise Stop("先設定 BIOS")
    say("接下來會：")
    say(f"  - 寫入 {GRUB_DROPIN}：開機參數加上 {' '.join(params)}")
    say(f"  - 寫入 {MODPROBE_CONF}：讓 vfio-pci 比顯示和音效的驅動先載入")
    say(f"  - 在 {INITRAMFS_MODULES} 加上 vfio、vfio_iommu_type1、vfio_pci")
    say("  - 執行 update-grub、update-initramfs -u -k all")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    write_file(GRUB_DROPIN,
               "# tp-gpu（taipei-it.py 寫入）：開啟 IOMMU，開機時把要直通給 VM 的 GPU 交給 vfio-pci。\n"
               "# 要恢復原狀：刪掉這個檔案，執行 sudo update-grub，再重新開機。\n"
               f'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT {" ".join(params)}"\n')
    write_file(MODPROBE_CONF,
               "# tp-gpu（taipei-it.py 寫入）：vfio-pci 比顯示和音效的驅動先載入\n"
               "softdep nvidia pre: vfio-pci\nsoftdep nouveau pre: vfio-pci\nsoftdep snd_hda_intel pre: vfio-pci\n")
    mods = read_text(P(INITRAMFS_MODULES)) or ""
    add = [m for m in ("vfio", "vfio_iommu_type1", "vfio_pci") if not re.search(rf"^{m}\s*$", mods, re.M)]
    if add:
        sep = "" if not mods or mods.endswith("\n") else "\n"
        write_file(INITRAMFS_MODULES, mods + sep + "".join(m + "\n" for m in add), backup=True)
    run(["update-grub"])
    cfg = read_text(P("/boot/grub/grub.cfg"))
    if cfg is not None and not all(p in cfg for p in params):
        raise Fail(f"update-grub 之後，/boot/grub/grub.cfg 裡沒有 {' '.join(params)}。"
                   f"可能有其他設定蓋掉了 GRUB_CMDLINE_LINUX_DEFAULT，請檢查 /etc/default/grub 和 /etc/default/grub.d/")
    run(["update-initramfs", "-u", "-k", "all"])
    st["vfio_boot"] = boot_id()
    save_state(st)


def gpu_vfio_ok(st):
    addrs = st["gpu"]["addrs"]
    drivers = {a: driver_of(a) for a in addrs}
    if not all(d == "vfio-pci" for d in drivers.values()):
        if st.get("vfio_boot") and st["vfio_boot"] == boot_id():
            say("設定已經寫好，要重新開機才會生效。")
            reboot_now(AGAIN)
        cmdline = (read_text(P("/proc/cmdline")) or "").split()
        missing = [p for p in st.get("vfio_params", []) if p not in cmdline]
        if missing:
            raise Fail(f"開機參數沒有生效（少了 {' '.join(missing)}）：請看 {GRUB_DROPIN} 和 update-grub 的輸出，"
                       "再重新開機")
        groups = P("/sys/kernel/iommu_groups")
        if not os.path.isdir(groups) or not os.listdir(groups):
            raise Fail("IOMMU 沒有啟用：請確認 BIOS 的 VT-d（AMD 是 IOMMU）已經開啟")
        now = "、".join(f"{a} 是 {d or '沒有驅動'}" for a, d in drivers.items())
        raise Fail(f"顯示卡沒有交給 vfio-pci（{now}）。請看 lspci -nnk -d 10de: 和 sudo dmesg | grep -i vfio")
    devs = pci_devices()
    others = set()
    for a in addrs:
        grp = os.path.realpath(P(f"/sys/bus/pci/devices/{a}/iommu_group"))
        for m in os.listdir(os.path.join(grp, "devices")):
            if m not in addrs and not devs.get(m, {}).get("class", "").startswith("0x0604"):
                others.add(m)
    if others:
        raise Fail("顯示卡所在的 IOMMU 群組還有其他裝置，它們會一起被 VM 控制："
                   + "；".join(describe(m) for m in sorted(others))
                   + "。請把顯示卡換到別的插槽（不要用 ACS override 強制拆開群組）")
    ok("顯示卡由 vfio-pci 接管，它的 IOMMU 群組裡沒有其他裝置")


def net_info(name):
    r = run([*VIRSH, "net-info", name], check=False, capture=True, show=False)
    if r.returncode != 0:
        return None
    return {k: v for k, v in re.findall(r"^(\w+):\s+(\S+)", r.stdout, re.M)}


def domains():
    r = run([*VIRSH, "list", "--all", "--name"], check=False, capture=True, show=False)
    return [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]


def domains_using_net(net):
    """接到 libvirt 網路 net 的 VM（看現在的設定，也看下次開機的設定）。"""
    users = []
    for dom in domains():
        xml = "".join(run([*VIRSH, "dumpxml", *opt, dom], check=False, capture=True, show=False).stdout or ""
                      for opt in ([], ["--inactive"]))
        if re.search(r"<source\s[^>]*\bnetwork=(['\"])" + re.escape(net) + r"\1", xml):
            users.append(dom)
    return users


def gpu_network(st):
    d = net_info("default")
    if d and (d.get("Active") == "yes" or d.get("Autostart") == "yes"):
        users = [x for x in domains_using_net("default") if x != VM_NAME]
        if users:
            warn(f"libvirt 預設的 NAT 網路 default 有別的 VM 在用（{'、'.join(users)}），不停用它。"
                 f"{VM_NAME} 不會接到它：VM 每次啟動前的檢查和每分鐘的檢查，都只允許 {VM_NAME} 接 tp-vm 網路")
        else:
            say("停用 libvirt 預設的 NAT 網路 default（沒有 VM 接到它），免得之後有 VM 不小心接上去。"
                "要恢復：sudo virsh net-autostart default && sudo virsh net-start default")
            if d.get("Active") == "yes":
                run([*VIRSH, "net-destroy", "default"])
            if d.get("Autostart") == "yes":
                run([*VIRSH, "net-autostart", "--disable", "default"])
    if net_info("tp-vm") is None:
        run([*VIRSH, "net-define", os.path.join(KIT, "host", "tp-vm-network.xml")])
    t = net_info("tp-vm") or {}
    if t.get("Autostart") != "yes":
        run([*VIRSH, "net-autostart", "tp-vm"])
    if t.get("Active") != "yes":
        run([*VIRSH, "net-start", "tp-vm"])
    xml = run([*VIRSH, "net-dumpxml", "tp-vm"], capture=True, show=False).stdout
    run(["python3", "-I", os.path.join(KIT, "host", "tp-vm-check.py"), "check", "-"], input=xml)
    addr = run(["ip", "-4", "-o", "addr", "show", "dev", "tpvm0"], check=False, capture=True, show=False).stdout
    if f"{HOST_VM_IP}/30" not in (addr or ""):
        raise Fail(f"tpvm0 沒有 {HOST_VM_IP}/30：請看 sudo virsh net-dumpxml tp-vm")
    ok(f"隔離網路 tp-vm：tpvm0 是 {HOST_VM_IP}/30，不轉送、不做 NAT、沒有 DHCP 和 DNS")


def check_switch_ip(v):
    try:
        net = ipaddress.IPv4Network(v)
    except ValueError:
        net = None
    if net is None or str(net.network_address) != v.split("/")[0] or net.prefixlen < 24 or "/0" in v:
        return "要是一個 IPv4 位址，或 /24 到 /32 的網段（寫網路位址）"
    return None


def gpu_switch_ip(st, again=False):
    server = st["gpu_vpn_ip"]
    say("要找出 GPU 伺服器看到的 Switch 來源 IP。VPN 可能會轉換位址，所以實際看一次。")
    c = choose("怎麼找？", [
        ("1", f"現在偵測：這裡等 3 分鐘，請同時在 Switch 上執行 taipei-it.py，選「送出測試連線」"),
        ("2", "已經知道，直接輸入")])
    if c == "q":
        if again:
            return
        raise Stop("還沒找 SWITCH_IP")
    ip = None
    if c == "1":
        say(f"等從 Switch 連到 {server} 的 {PORT_FIRST} 埠的封包…")
        flt = f"tcp[tcpflags] & tcp-syn != 0 and dst host {server} and dst port {PORT_FIRST}"
        try:
            r = run(["tcpdump", "-ni", "any", "-c", "1", "-l", flt], check=False, capture=True, timeout=180)
            m = re.search(r"\bIP (\d+\.\d+\.\d+\.\d+)\.\d+ > ", r.stdout or "")
        except Fail:
            m = None
        if not m:
            raise Fail(f"3 分鐘內沒有收到封包：請確認 Switch 經 VPN 連得到 {server}，中間的防火牆也開了 "
                       f"{PORT_FIRST}–{PORT_LAST}/tcp")
        say(f"收到從 {m.group(1)} 送來的連線。")
        if yes(f"SWITCH_IP 就用 {m.group(1)}？"):
            ip = m.group(1)
    if ip is None:
        ip = ask("SWITCH_IP", st.get("switch_ip"), check=check_switch_ip)
    st["switch_ip"] = ip
    save_state(st)
    say("如果這是 VPN 的共用位址（其他 VPN 使用者連進來也是這個位址），請看 README-IT.md「來源 IP 檢查的限制」。")
    if again and "guard" in st["done"]:
        gpu_firewall(st)
        ufw_allow(st)


def gpu_firewall(st):
    # 設定檔寫入後，每分鐘的 tp-vm-guard 也會套用它，所以這裡直接套用，不再另外詢問
    write_file("/etc/default/tp-vm-firewall", f"SWITCH_IP={st['switch_ip']}\nPORTS={PORT_FIRST}-{PORT_LAST}\n")
    run(["sh", P("/srv/tp-vm/vm-firewall.sh"), "apply"])
    run(["sh", P("/srv/tp-vm/vm-firewall.sh"), "status"])


def ufw_allow(st):
    r = run(["ufw", "status"], capture=True, show=False) if shutil.which("ufw") else None
    if r and re.search(r"^Status: active", r.stdout or "", re.M):
        say("這台有啟用 ufw，放行 Switch 連到轉送埠：")
        run(["ufw", "allow", "proto", "tcp", "from", st["switch_ip"], "to", st["gpu_vpn_ip"], "port",
             f"{PORT_FIRST}:{PORT_LAST}"])
        return True
    return False


def ports_in_use(server):
    """PORT_FIRST–PORT_LAST 裡有別的程式在等連線的位址（tp-vm-proxy 自己的不算）：[說明]。"""
    r = run(["ss", "-Hltnp"], check=False, capture=True, show=False)
    u = run(["systemctl", "list-units", "--type=socket", "--state=listening", "--no-legend", "tp-vm-proxy@*"],
            check=False, capture=True, show=False)
    ours = {f"{server}:{p}" for p in re.findall(r"tp-vm-proxy@(\d+)\.socket", u.stdout or "")}
    busy = []
    for line in (r.stdout or "").splitlines():
        f = line.split()
        if len(f) < 4:
            continue
        port = f[3].rsplit(":", 1)[-1]
        if port.isdigit() and PORT_FIRST <= int(port) <= PORT_LAST and f[3] not in ours:
            busy.append(f[3] + (f"（{' '.join(f[5:])}）" if len(f) > 5 else ""))
    return busy


def set_shell_vars(path, values):
    """在 KEY=VALUE 格式的設定檔裡設定幾個值（有就改，沒有就加在最後）。"""
    lines = (read_text(P(path)) or "").splitlines()
    for k, v in values.items():
        idx = [i for i, line in enumerate(lines) if re.match(rf"\s*{k}=", line)]
        if idx:
            lines[idx[-1]] = f"{k}={v}"
        else:
            lines.append(f"{k}={v}")
    write_file(path, "\n".join(lines) + "\n", backup=True)


def install_proxy_socket(server):
    template = read_text(os.path.join(KIT, "host", "systemd", PROXY_SOCKET))
    marker = "@GPU_VPN_IP@"
    if not template or f"ListenStream={marker}:%i" not in template.splitlines():
        raise Fail(f"{PROXY_SOCKET} 缺少 VPN 位址佔位符，請使用同一份設定包中的範本")
    if vpn_ip_error(server):
        raise Fail("無效的 GPU VPN IPv4")
    write_file("/etc/systemd/system/" + PROXY_SOCKET, template.replace(marker, server))


def gpu_guard(st):
    busy = ports_in_use(st["gpu_vpn_ip"])
    if busy:
        raise Fail(f"{PORT_FIRST}–{PORT_LAST} 埠要留給同事的容器（轉送埠；防火牆也會讓這些埠只接受 Switch 連進來），"
                   "但已經有別的程式在用：\n    " + "\n    ".join(busy) + "\n  請先停掉這些程式或改用別的埠，再執行一次")
    others = [x for x in domains() if x != VM_NAME]
    say("接下來會：")
    say("  - 把 vm-firewall.sh、tp-vm-check.py 放到 /srv/tp-vm（只有 root 能修改）")
    say(f"  - 寫入 /etc/default/tp-vm-firewall（SWITCH_IP={st['switch_ip']}），套用 GPU 伺服器的防火牆")
    say("  - 安裝 libvirt hook：VM 每次啟動前先套用防火牆、檢查設定")
    say("  - 啟用 tp-vm-guard.timer：每分鐘檢查一次，有問題就關掉 VM")
    say(f"  - 啟用轉送埠 tp-vm-proxy@{PORT_FIRST}–{PORT_LAST}.socket（之後新增同事就不用再動這台）")
    say("  - 關機時先正常關閉 VM（/etc/default/libvirt-guests 的 ON_SHUTDOWN=shutdown；直通 GPU 的 VM 不能暫停保存）")
    if others:
        warn(f"libvirt-guests 的設定是整台共用的：這台其他的 VM（{'、'.join(others)}）關機時也會改成正常關閉，"
             "不再是暫停保存")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    mkdir("/srv/tp-vm")
    for f in ("vm-firewall.sh", "tp-vm-check.py"):
        install_file(os.path.join(KIT, "host", f), f"/srv/tp-vm/{f}")
    gpu_firewall(st)
    mkdir("/etc/libvirt/hooks")
    mkdir("/etc/libvirt/hooks/qemu.d")
    if install_file(os.path.join(KIT, "host", "tp-gpu-vm"), "/etc/libvirt/hooks/qemu.d/tp-gpu-vm", 0o755):
        run(["systemctl", "restart", "libvirtd"])       # 第一次放 hook 後要重新啟動，libvirt 才會用它
    for u in ("tp-vm-guard.service", "tp-vm-guard.timer", "tp-vm-proxy@.service"):
        install_file(os.path.join(KIT, "host", "systemd", u), f"/etc/systemd/system/{u}")
    install_proxy_socket(st["gpu_vpn_ip"])
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "tp-vm-guard.timer"])
    run(["systemctl", "enable", "--now", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]],
        show=False)
    say(f"  $ systemctl enable --now tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    ufw_allow(st)
    set_shell_vars("/etc/default/libvirt-guests", {"ON_SHUTDOWN": "shutdown", "SHUTDOWN_TIMEOUT": "120"})


def vm_exists():
    return run([*VIRSH, "domstate", VM_NAME], check=False, capture=True, show=False).returncode == 0


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dst):
    tmp = P(dst) + ".part"
    if shutil.which("wget"):
        run(["wget", "-q", "-O", tmp, url])
    else:
        run(["curl", "-fsSL", "-o", tmp, url])
    os.replace(tmp, P(dst))


def gpu_image(st):
    if vm_exists() or os.path.exists(P(DISK)):
        ok(f"已經有 VM 的磁碟 {DISK}")
        return
    size = int(ask("VM 的磁碟大小（GB；磁碟檔會隨使用量長大，最多到這個大小）", st.get("disk_gb", 500),
                   check=lambda v: None if v.isdigit() and 50 <= int(v) <= 100000 else "要是 50 以上的整數"))
    st["disk_gb"] = size
    save_state(st)
    free = shutil.disk_usage(P(IMAGES)).free // 2 ** 30
    if free < size:
        warn(f"{IMAGES} 所在的分割區目前只剩 {free} GB，VM 用到 {free} GB 以上時會寫不進去")
        if not yes("仍然用這個大小？", False):
            raise Stop("先處理磁碟空間")
    say(f"從 {IMAGE_URL} 下載 {IMAGE_FILE}、SHA256SUMS、SHA256SUMS.gpg 到 {IMAGES}，驗證 Ubuntu 的簽章和雜湊值。")
    if not yes("下載？"):
        raise Stop("選擇先不下載")
    for name in ("SHA256SUMS", "SHA256SUMS.gpg", IMAGE_FILE):
        download(IMAGE_URL + name, f"{IMAGES}/{name}")
    run(["gpgv", "--keyring", P("/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg"),
         P(f"{IMAGES}/SHA256SUMS.gpg"), P(f"{IMAGES}/SHA256SUMS")])
    sums = read_text(P(f"{IMAGES}/SHA256SUMS")) or ""
    m = re.search(rf"^([0-9a-f]{{64}}) \*?{re.escape(IMAGE_FILE)}$", sums, re.M)
    if not m:
        raise Fail(f"SHA256SUMS 裡沒有 {IMAGE_FILE}")
    if sha256_file(P(f"{IMAGES}/{IMAGE_FILE}")) != m.group(1):
        raise Fail(f"{IMAGE_FILE} 的雜湊值不對：下載可能不完整或被改過，請刪掉它再執行一次")
    ok("Ubuntu 的簽章和映像的雜湊值都正確")
    run(["qemu-img", "convert", "-O", "qcow2", P(f"{IMAGES}/{IMAGE_FILE}"), P(DISK) + ".tp-new"])
    run(["qemu-img", "resize", P(DISK) + ".tp-new", f"{size}G"])
    os.replace(P(DISK) + ".tp-new", P(DISK))


def meminfo_gib():
    m = re.search(r"^MemTotal:\s+(\d+) kB", read_text(P("/proc/meminfo")) or "", re.M)
    return int(m.group(1)) // 2 ** 20 if m else 0


def cpu_count():
    return len(re.findall(r"^processor\s*:", read_text(P("/proc/cpuinfo")) or "", re.M)) or os.cpu_count() or 1


def check_admin_key(v):
    try:
        ssh_key(v, ADMIN_KEY_TYPES)
    except ValueError as e:
        return str(e)
    return None


def gpu_vm(st):
    if vm_exists():
        ok(f"{VM_NAME} 已經建立")
        run([*VIRSH, "autostart", VM_NAME])
        return
    st["admin_key"] = ssh_key(ask("IT 登入 VM 用的 SSH 公開金鑰（整行貼上，例如 ssh-ed25519 AAAA... it@pc）",
                                  st.get("admin_key"), check=check_admin_key), ADMIN_KEY_TYPES)
    total, cpus = meminfo_gib(), cpu_count()
    mem = int(ask(f"VM 的記憶體（GB；這台共有 {total} GB。直通 GPU 時，VM 的記憶體在開機時就整個鎖住，"
                  "GPU 伺服器自己不能再用，建議至少留 16 GB 給它）",
                  st.get("mem_gb") or max(4, min(64, total - 16)),
                  check=lambda v: None if v.isdigit() and 4 <= int(v) <= max(4, total - 2)
                  else f"要是 4 到 {max(4, total - 2)} 之間的整數"))
    if total - mem < 16:
        warn(f"只留 {total - mem} GB 給 GPU 伺服器自己用：記憶體不夠時，系統會強制結束程式，可能就是 VM 本身")
    vcpus = int(ask(f"VM 的 CPU 數（這台共有 {cpus} 個）", st.get("vcpus") or max(1, min(16, cpus - 2)),
                    check=lambda v: None if v.isdigit() and 1 <= int(v) <= cpus else f"要是 1 到 {cpus} 之間的整數"))
    st.update(mem_gb=mem, vcpus=vcpus)
    save_state(st)
    ci = os.path.join(KIT, "host", "cloud-init")
    placeholder = '"ssh-ed25519 AAAA_REPLACE_WITH_IT_ADMIN_PUBLIC_KEY it-admin"'
    user_data = read_text(os.path.join(ci, "user-data.yaml")) or ""
    if placeholder not in user_data:
        raise Fail(f"{ci}/user-data.yaml 裡找不到要換成 IT 金鑰的那一行：請用設定包原本的檔案")
    cmd = ["virt-install", "--name", VM_NAME, "--memory", mem * 1024, "--vcpus", vcpus, "--cpu", "host-passthrough",
           "--machine", "q35", "--boot", "uefi", "--os-variant", "ubuntu20.04", "--import",
           "--disk", f"path={P(DISK)},format=qcow2,bus=virtio,discard=unmap", "--disk", f"path={P(SEED)},device=cdrom",
           "--network", "network=tp-vm,model=virtio"]
    for a in st["gpu"]["addrs"]:
        cmd += ["--hostdev", "pci_" + re.sub(r"[:.]", "_", a)]
    cmd += ["--memballoon", "none", "--graphics", "none", "--console", "pty,target_type=serial", "--noautoconsole"]
    say("接下來做 cloud-init 的 seed ISO（只建立 IT 的帳號 tpadmin，只能用上面的金鑰登入），再建立並啟動 VM：")
    say("  " + " ".join(shlex.quote(str(c)) for c in cmd))
    if not yes("執行？"):
        raise Stop("選擇先不建立 VM")
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "user-data.yaml"), "w", encoding="utf-8") as f:
            f.write(user_data.replace(placeholder, json.dumps(st["admin_key"] + " it-admin")))
        run(["cloud-localds", f"--network-config={os.path.join(ci, 'network-config.yaml')}", P(SEED),
             os.path.join(tmp, "user-data.yaml"), os.path.join(ci, "meta-data.yaml")])
    run(cmd)
    run([*VIRSH, "autostart", VM_NAME])
    xml = run([*VIRSH, "dumpxml", "--inactive", VM_NAME], capture=True, show=False).stdout
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "check", "-"], input=xml)
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "guard"])


def vm_ssh_cmd():
    return (f"ssh -t -R 1080 -o ExitOnForwardFailure=yes -o PermitRemoteOpen='{APT_SITES}' tpadmin@{VM_IP}")


def gpu_handoff(st):
    say(f"等 {VM_NAME} 開機（第一次開機 cloud-init 大約要一兩分鐘，最多等 5 分鐘）…")
    deadline = time.time() + (5 if TEST else 300)
    keys = []
    while not keys and time.time() < deadline:
        keys = keyscan(VM_IP, 22, "ssh-ed25519")
        if not keys:
            time.sleep(1 if TEST else 10)
    if not keys:
        raise Fail(f"5 分鐘內連不到 VM 的 SSH：請看 sudo virsh console {VM_NAME}，"
                   f"或 /var/log/libvirt/qemu/{VM_NAME}.log")
    st["vm_hostkey"] = keys[0]
    save_state(st)
    ok(f"VM 開機了。它的 SSH 主機金鑰指紋是 {fingerprint(keys[0])}，第一次登入時請核對")
    gpu_vm_hint(st)


def gpu_vm_hint(st):
    say("接下來在 VM 裡執行 taipei-it.py。請用你自己的帳號（不要加 sudo），在這台 GPU 伺服器上執行：")
    say(f"  ssh tpadmin@{VM_IP} rm -rf taipei-gpu && scp -r {shlex.quote(KIT)} tpadmin@{VM_IP}:taipei-gpu")
    say(f"  scp <建置用的電腦產生的 tp-gpu-base.tar.gz> tpadmin@{VM_IP}:")
    say(f"  {vm_ssh_cmd()} sudo python3 -I taipei-gpu/taipei-it.py vm")
    say("說明：")
    say("  - -R 1080 是 VM 的維護連線：VM 只能經由這條連線連到安裝套件的四個網站，連線一關就又連不出去了。")
    say(f"  - 你的私鑰不在這台時，可以在自己的電腦執行同樣的指令，加上 -J <你在這台的帳號>@{st['gpu_vpn_ip']}。")
    say("    這時 VM 是經由你的電腦連到那四個網站。")
    if st.get("vm_hostkey"):
        say(f"  - VM 的主機金鑰指紋：{fingerprint(st['vm_hostkey'])}")


def gpu_status(server):
    run(["sh", P("/srv/tp-vm/vm-firewall.sh"), "status"], check=False)
    run(["python3", "-I", P("/srv/tp-vm/tp-vm-check.py"), "guard"], check=False)
    run([*VIRSH, "list", "--all"], check=False)
    r = run(["systemctl", "list-units", "--type=socket", "--state=listening", "--no-legend", "tp-vm-proxy@*"],
            check=False, capture=True, show=False)
    n = len([x for x in (r.stdout or "").splitlines() if x.strip()])
    want = PORT_LAST - PORT_FIRST + 1
    (ok if n == want else warn)(f"轉送埠：{n} 個在等連線（應該是 {want} 個）")
    busy = ports_in_use(server)
    if busy:
        warn(f"{PORT_FIRST}–{PORT_LAST} 埠有別的程式在等連線（防火牆只讓 Switch 連進這些埠）：" + "、".join(busy))


def gpu_server(st, server):
    """可重試：即使上次只更新了 unit 檔，也要套用 systemd 與 ufw 設定。"""
    target = dict(st, gpu_vpn_ip=server)
    gpu_check(target)
    install_proxy_socket(server)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "restart", *[f"tp-vm-proxy@{p}.socket" for p in range(PORT_FIRST, PORT_LAST + 1)]], show=False)
    say(f"  $ systemctl restart tp-vm-proxy@{{{PORT_FIRST}..{PORT_LAST}}}.socket")
    if ufw_allow(target):
        # 重試時舊規則可能已刪除；其他錯誤仍要留下待完成的進度。
        removed = run(["ufw", "delete", "allow", "proto", "tcp", "from", st["switch_ip"], "to", st["gpu_vpn_ip"],
                       "port", f"{PORT_FIRST}:{PORT_LAST}"], check=False, capture=True, env=dict(os.environ, LC_ALL="C"))
        detail = ((removed.stderr or "") + (removed.stdout or "")).strip()
        if removed.returncode and not re.fullmatch(r"(?:ERROR: )?Could not delete non-existent rule", detail):
            raise Fail(f"ufw 未能刪除舊的 GPU VPN 位址規則：{detail}")
    gpu_status(server)


# ======================================================================
# VM（tp-gpu-vm）
# ======================================================================
BUILD = "/srv/tp-gpu/build"
REGISTRY = "/srv/tp-gpu/users.json"
UID_BASE = 61000
SOCKS_PORT = int(os.environ.get("TP_TEST_SOCKS", "1080")) if TEST else 1080
APT_PROXY = "/etc/apt/apt.conf.d/99tp-proxy"
CONTAINER_FILES = ["Dockerfile.base", "Dockerfile", "compose.yaml", "sshd_config", "entrypoint.sh", "requirements.txt",
                   "firewall.sh", "check-containers.py", "systemd/tp-gpu.service", "systemd/tp-gpu-firewall.service",
                   "systemd/tp-gpu-firewall.timer"]
VM_AGAIN = "sudo python3 -I taipei-gpu/taipei-it.py vm"
CONTAINER_USER = os.environ.get("TP_TEST_USER", "dev") if TEST else "dev"    # 容器裡的帳號（Dockerfile 建立的）


def vm_role():
    begin("taipei-vm", "臺北 IT：VM（tp-gpu-vm）")
    st = load_state()
    if os.path.exists(P(APT_PROXY)):
        os.remove(P(APT_PROXY))
        warn(f"移除上次留下的 {APT_PROXY}")
    init_vpn_ip(st, "vm")
    run_steps(st, [
        ("check", "確認這台是 VM", vm_check),
        ("driver", "安裝 NVIDIA 驅動（經維護連線）", vm_driver),
        ("docker", "安裝 Docker、NVIDIA Container Toolkit（經維護連線）", vm_docker),
        ("versions", "重新開機，確認驅動和各軟體的版本", vm_versions),
        ("image", "載入共用映像 tp-gpu-base（建置用的電腦產生的檔案）", vm_image),
        ("build", "安裝設定包、防火牆和 systemd 服務", vm_build),
    ])
    say("新增同事：選 1，貼上東京管理員給你的申請碼。")
    menu_loop("VM", [
        ("1", "新增同事（貼上申請碼）", lambda: vm_add(st["gpu_vpn_ip"])),
        ("2", "移除同事", vm_remove),
        ("3", "列出同事和容器", vm_list),
        ("4", "再印一次某位同事的開通碼", lambda: vm_grant_again(st["gpu_vpn_ip"])),
        ("5", "檢查（防火牆、容器設定）", vm_status),
        ("6", "換新的共用映像（例如加了 Python 套件）", vm_update_image),
        ("7", "更新 VM 的套件（經維護連線）", vm_upgrade),
        ("8", "設定核准給容器的資料目錄（/data，唯讀）", vm_data),
        ("9", "改每個容器的資源上限（記憶體、CPU）", vm_limits),
        ("10", "更換開通碼使用的 GPU 伺服器 VPN 位址", lambda: change_vpn_ip(st, "vm")),
    ])


def vm_check(st):
    if VM_IP not in local_ipv4s():
        raise Fail(f"這台沒有 {VM_IP}：這一步要在 VM（{VM_NAME}）裡執行")
    osr = os_release()
    if osr.get("VERSION_ID") != "24.04":
        warn(f"這份設定是照 Ubuntu 24.04 寫的，這台是 {osr.get('PRETTY_NAME', '不明')}")
    missing = [f for f in CONTAINER_FILES if not os.path.exists(os.path.join(KIT, "container", f))]
    if missing:
        raise Fail(f"設定包不完整，少了 container/{'、container/'.join(missing)}")
    run(["cloud-init", "status", "--wait"], check=False)
    ok(f"{osr.get('PRETTY_NAME', 'Linux')}，{VM_IP}")


def tunnel_open():
    try:
        with socket.create_connection(("127.0.0.1", SOCKS_PORT), timeout=3):
            return True
    except OSError:
        return False


def need_tunnel():
    if tunnel_open():
        return
    say("這一步要連到套件庫，需要維護連線。請離開這個連線，在 GPU 伺服器上用這個指令重新登入，腳本會從這裡繼續：")
    say(f"  {vm_ssh_cmd()} {VM_AGAIN}")
    raise Stop("要先開維護連線")


class AptProxy:
    """維護連線開著時，讓 apt 經 127.0.0.1:1080 的 SOCKS（GPU 伺服器那端只放行四個網站）。結束時一定移除。"""

    def __enter__(self):
        need_tunnel()
        write_file(APT_PROXY, f'Acquire::http::Proxy "socks5h://127.0.0.1:{SOCKS_PORT}";\n'
                              f'Acquire::https::Proxy "socks5h://127.0.0.1:{SOCKS_PORT}";\n')
        return self

    def __exit__(self, *exc):
        if os.path.exists(P(APT_PROXY)):
            os.remove(P(APT_PROXY))
            say(f"  移除 {APT_PROXY}")
            log(f"移除 {APT_PROXY}")


def fetch(url):
    return run(["curl", "-fsSL", "--proxy", f"socks5h://127.0.0.1:{SOCKS_PORT}", url], capture=True).stdout


def driver_version():
    r = run(["dpkg-query", "-W", "-f=${Package} ${db:Status-Abbrev}\n"], check=False, capture=True, show=False)
    vers = [int(m) for m in re.findall(
        r"^(?:nvidia-driver|nvidia-headless-no-dkms|nvidia-headless|linux-modules-nvidia)-(\d+)-server\S* ii",
        r.stdout or "", re.M)]
    return max(vers) if vers else None


def vm_driver(st):
    if shutil.which("nvidia-smi") and run(["nvidia-smi", "-L"], check=False, capture=True, show=False).returncode == 0:
        ok("NVIDIA 驅動已經可以用")
        return
    if driver_version() is None:
        with AptProxy():
            env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
            run(["apt-get", "update"], env=env)
            run(["apt-get", "install", "-y", "ubuntu-drivers-common", "nftables"], env=env)
            run(["ubuntu-drivers", "list", "--gpgpu"])
            if not yes("安裝 Ubuntu 套件庫的伺服器版驅動（ubuntu-drivers install --gpgpu）？"):
                raise Stop("選擇先不安裝驅動")
            run(["ubuntu-drivers", "install", "--gpgpu"], env=env)
    ver = driver_version()
    if ver is None:
        raise Fail("找不到裝好的 NVIDIA 伺服器版驅動套件（nvidia-*-<版本>-server）")
    if not pkg_installed(f"nvidia-utils-{ver}-server"):
        with AptProxy():
            run(["apt-get", "install", "-y", f"nvidia-utils-{ver}-server"],
                env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
    st["driver"] = ver
    st["reboot_after"] = boot_id()
    ok(f"NVIDIA 驅動 {ver}（server 版）")


def vm_docker(st):
    if all(shutil.which(x) for x in ("docker", "nvidia-ctk")) and pkg_installed("docker-compose-plugin"):
        ok("Docker 和 NVIDIA Container Toolkit 已經安裝")
    else:
        with AptProxy():
            codename = os_release().get("VERSION_CODENAME", "noble")
            mkdir("/etc/apt/keyrings")
            write_file("/etc/apt/keyrings/docker.asc", fetch("https://download.docker.com/linux/ubuntu/gpg"))
            write_file("/etc/apt/sources.list.d/docker.list",
                       "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] "
                       f"https://download.docker.com/linux/ubuntu {codename} stable\n")
            keyring = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
            run(["gpg", "--batch", "--yes", "--dearmor", "-o", P(keyring)],
                input=fetch("https://nvidia.github.io/libnvidia-container/gpgkey"))
            lst = fetch("https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list")
            lst = lst.replace("deb https://", f"deb [signed-by={keyring}] https://")
            if not any(line.startswith("deb [signed-by=") for line in lst.splitlines()):
                raise Fail("NVIDIA Container Toolkit 的套件庫清單格式和預期不同，請照 README-IT.md 手動設定")
            write_file("/etc/apt/sources.list.d/nvidia-container-toolkit.list", lst)
            env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
            run(["apt-get", "update"], env=env)
            run(["apt-get", "install", "-y", "docker-ce", "docker-ce-cli", "containerd.io", "docker-compose-plugin",
                 "nvidia-container-toolkit"], env=env)
            run(["nvidia-ctk", "runtime", "configure", "--runtime=docker"])
        st["reboot_after"] = boot_id()
    daemon = read_text(P("/etc/docker/daemon.json")) or ""
    if re.search(r'"iptables"\s*:\s*false', daemon):
        raise Fail("/etc/docker/daemon.json 設了 \"iptables\": false：請拿掉。轉進來的連線要靠 Docker 的位址轉換送進容器")


def vtuple(s):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", s or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def vm_versions(st):
    if st.get("reboot_after") and st["reboot_after"] == boot_id():
        say("驅動和 Docker 裝好了，要重新開機才會載入驅動。")
        say(f"開機後從 GPU 伺服器登入 VM 再執行一次（之後的步驟不需要維護連線）：ssh -t tpadmin@{VM_IP} {VM_AGAIN}")
        reboot_now(VM_AGAIN)

    def out(cmd):
        r = run(cmd, check=False, capture=True, show=False)
        return (r.stdout or "").strip() if r.returncode == 0 else ""

    smi = out(["nvidia-smi"])
    if not smi:
        raise Fail("nvidia-smi 失敗：請看 sudo dmesg | grep -i nvidia。VM 開了安全開機時，沒有簽章的驅動模組會被擋下"
                   "（mokutil --sb-state 查看）")
    gpu = out(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"])
    checks = [
        ("GPU 和驅動", gpu, True),
        ("驅動支援的 CUDA（不低於 12.6）", (re.search(r"CUDA Version:\s*([\d.]+)", smi) or [None, ""])[1],
         (vtuple((re.search(r"CUDA Version:\s*([\d.]+)", smi) or [None, ""])[1]) or (0,)) >= (12, 6)),
    ]
    dv = out(["docker", "version", "--format", "{{.Server.Version}}"])
    checks.append(("Docker（26.0.2 以上）", dv, (vtuple(dv) or (0,)) >= (26, 0, 2)))
    cv = out(["docker", "compose", "version", "--short"])
    checks.append(("docker compose", cv, bool(cv)))
    rv = out(["runc", "--version"]).splitlines()[:1]
    rt = vtuple(rv[0] if rv else "") or (0,)
    checks.append(("runc（1.2.8、1.3.3、1.4.0 以上）", rv[0] if rv else "",
                   (1, 2, 8) <= rt < (1, 3) or (1, 3, 3) <= rt < (1, 4) or rt >= (1, 4)))
    nv = out(["nvidia-ctk", "--version"]).splitlines()[:1]
    checks.append(("NVIDIA Container Toolkit（1.17.8 以上）", nv[0] if nv else "",
                   (vtuple(nv[0] if nv else "") or (0,)) >= (1, 17, 8)))
    bad = []
    for what, val, good in checks:
        (ok if good else warn)(f"{what}：{val or '讀不到'}")
        if not good:
            bad.append(what)
    if bad and not yes("有版本不符合 README-IT.md「版本要求」，仍要繼續？", False):
        raise Stop("先更新：" + "、".join(bad))


def check_sha256(v):
    return None if re.fullmatch(r"[0-9a-fA-F]{64}", v) else "要是 64 個十六進位字元（建置用的電腦印出的 SHA-256）"


def load_base_image(test_run):
    home = pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir if os.environ.get("SUDO_USER") else os.path.expanduser("~")
    guess = os.path.join(home, "tp-gpu-base.tar.gz")
    path = ask("共用映像檔的位置", guess if os.path.exists(guess) else None,
               check=lambda v: None if os.path.isfile(v) else "找不到這個檔案")
    want = ask("建置用的電腦印出的 SHA-256", check=check_sha256).lower()
    say("計算 SHA-256…")
    if sha256_file(path) != want:
        raise Fail(f"{path} 的 SHA-256 和建置用的電腦印出的不同：檔案可能不完整或被改過，請重新搬一次")
    ok("SHA-256 相同")
    run(["docker", "load", "-i", path])
    if test_run:      # 和同事的容器一樣的限制：唯讀、沒有特權、不是 root
        run(["docker", "run", "--rm", "--gpus", "all", "--network", "none", "--read-only", "--cap-drop", "ALL",
             "--security-opt", "no-new-privileges", "--user", "65534:65534", "tp-gpu-base:latest", "nvidia-smi"])
    say(f"映像已經載入 Docker，{path} 可以刪掉了（rm {shlex.quote(path)}），省下 VM 的磁碟空間。")


def vm_image(st):
    if run(["docker", "image", "inspect", "tp-gpu-base:latest"], check=False, capture=True, show=False).returncode == 0:
        ok("已經有 tp-gpu-base:latest")
        return
    say("在建置用的電腦執行 python3 -I taipei-it.py build，會產生 tp-gpu-base.tar.gz 並印出它的 SHA-256；"
        "把檔案搬進這台 VM（例如從 GPU 伺服器 scp 到 tpadmin 的家目錄）。")
    load_base_image(test_run=True)      # 這時還沒啟用 check-containers，可以直接用映像跑一次 nvidia-smi


def reg_load():
    text = read_text(P(REGISTRY))
    reg = json.loads(text) if text else {}
    reg.setdefault("users", [])
    reg.setdefault("mem_gb", 64)
    reg.setdefault("cpus", 0)            # 每個容器最多用幾個 CPU；0 表示不限制
    reg.setdefault("data", "")
    return reg


def reg_save(reg):
    write_file(REGISTRY, json.dumps(reg, ensure_ascii=False, indent=1, sort_keys=True) + "\n", 0o600)


def service_block(u, data_dir):
    n = u["n"]
    lines = [
        f"  tp-gpu-user{n}:            # {u['name']}",
        "    <<: *tp-gpu",
        "    build:",
        "      context: .",
        "      network: none             # 建置時不能上網",
        "      args:",
        f'        USER_UID: "{u["uid"]}"',
        f"    image: tp-gpu-user{n}:latest",
        f"    container_name: tp-gpu-user{n}",
        f"    hostname: tp-gpu-user{n}",
        "    ports:",
        f'      - "{VM_IP}:{u["port"]}:2222"',
        "    volumes:",
        f"      - /srv/tp-gpu/user{n}/workspace:/workspace",
        f"      - /srv/tp-gpu/user{n}/state:/var/lib/tp-gpu",
        f"      - /srv/tp-gpu/user{n}/keys:/etc/tp-gpu/keys:ro",
    ]
    if data_dir:
        lines.append(f"      - {data_dir}:/data:ro")
    return "\n".join(lines) + "\n"


def compose_text(reg):
    """設定包的 compose.yaml，把 services 換成登記的同事，記憶體上限換成設定的值。"""
    tpl = read_text(os.path.join(KIT, "container", "compose.yaml")) or ""
    head, sep, rest = tpl.partition("\nservices:\n")
    _, sep2, tail = rest.partition("\nnetworks:\n")
    if not sep or not sep2:
        raise Fail("container/compose.yaml 的格式和預期不同（找不到 services: 或 networks:）")
    head = re.sub(r"^(  (?:mem_limit|memswap_limit): )\S+", rf"\g<1>{reg['mem_gb']}g", head, flags=re.M)
    if reg.get("cpus"):
        line = f"  cpus: {reg['cpus']}".ljust(32) + "# 每個容器最多用幾個 CPU（taipei-it.py 設定）\n"
        head = re.sub(r"^(?=  mem_limit: )", lambda m: line, head, count=1, flags=re.M)
    users = sorted((u for u in reg["users"] if u.get("active")), key=lambda u: u["n"])
    if users:
        body = ("services:\n  # 這一段由 taipei-it.py 依 /srv/tp-gpu/users.json 產生："
                "請用 taipei-it.py 新增或移除同事，不要手動修改。\n"
                + "\n".join(service_block(u, reg.get("data")) for u in users))
    else:
        body = "services: {}                    # 還沒有同事：由 taipei-it.py 新增\n"
    return head + "\n" + body + "\nnetworks:\n" + tail


def ask_mem(default):
    total = meminfo_gib()
    return int(ask(f"每個容器的記憶體上限（GB；這台 VM 有 {total} GB，容器的 /tmp、/home 也算在裡面）", default,
                   check=lambda v: None if v.isdigit() and 1 <= int(v) <= max(1, total) else
                   f"要是 1 到 {max(1, total)} 之間的整數"))


def vm_build(st):
    reg = reg_load()
    say("接下來會：")
    say(f"  - 把 container/ 的檔案放到 {BUILD}（只有 root 能修改）")
    say(f"  - 寫入 /etc/default/tp-gpu-firewall（JUMP_IP={HOST_VM_IP}），套用 VM 的防火牆")
    say("  - 安裝 tp-gpu.service、tp-gpu-firewall.timer（每分鐘檢查防火牆和容器）")
    if not yes("執行？"):
        raise Stop("選擇先不執行")
    mkdir("/srv/tp-gpu")
    mkdir(BUILD)
    mkdir(BUILD + "/systemd")
    for rel in CONTAINER_FILES:
        src = os.path.join(KIT, "container", rel)
        if rel != "compose.yaml":
            install_file(src, f"{BUILD}/{rel}", 0o755 if os.access(src, os.X_OK) else 0o644)
    reg["mem_gb"] = ask_mem(reg["mem_gb"] if reg["users"] else max(8, min(64, meminfo_gib() - 4)))
    reg_save(reg)
    write_file(f"{BUILD}/compose.yaml", compose_text(reg))
    write_file("/etc/default/tp-gpu-firewall", f"JUMP_IP={HOST_VM_IP}\n")
    run(["sh", P(f"{BUILD}/firewall.sh"), "apply"])
    run(["sh", P(f"{BUILD}/firewall.sh"), "status"])
    for u in ("tp-gpu.service", "tp-gpu-firewall.service", "tp-gpu-firewall.timer"):
        install_file(os.path.join(KIT, "container", "systemd", u), f"/etc/systemd/system/{u}")
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "tp-gpu-firewall.timer"])
    if any(u.get("active") for u in reg["users"]):
        run(["systemctl", "enable", "tp-gpu.service"])
        run(["systemctl", "restart", "tp-gpu.service"])


def uid_used(uid):
    try:
        pwd.getpwuid(uid)
        return True
    except KeyError:
        return False


def compose(*args):
    return run(["docker", "compose", *args], cwd=P(BUILD))


def start_container(n):
    svc = f"tp-gpu-user{n}"
    compose("build", svc)
    if service_active("tp-gpu.service"):
        compose("up", "-d", svc)
        run(["python3", "-I", P(f"{BUILD}/check-containers.py"), "--stop"], cwd=P(BUILD))
    else:
        run(["systemctl", "enable", "tp-gpu.service"])
        run(["systemctl", "start", "tp-gpu.service"])     # 先套用防火牆，再啟動容器，再檢查


def write_keys(u):
    """容器的 authorized_keys（容器以唯讀掛載，改了立即生效）。回傳是否有改。"""
    return write_file(f"/srv/tp-gpu/user{u['n']}/keys/authorized_keys",
                      f"{u['key']} tp:{u['name']}\n" if u.get("active") else "", 0o644)


def read_hostkey(u, wait=0):
    """容器的 SSH 主機金鑰：容器第一次啟動時產生在 state 目錄（重建容器也不會變）。"""
    pub = P(f"/srv/tp-gpu/user{u['n']}/state/ssh_host_ed25519_key.pub")
    for _ in range(wait):
        if os.path.exists(pub):
            break
        time.sleep(1)
    try:
        return ssh_key(read_text(pub) or "")
    except ValueError:
        raise Fail(f"{u['name']} 的容器沒有產生 SSH 主機金鑰（{pub}）：請看 cd {BUILD} && "
                   f"sudo docker compose logs tp-gpu-user{u['n']}") from None


def show_grant(u, reg, server):
    if not u.get("tunnel"):
        raise Fail(f"{u['name']} 還沒有通道金鑰（舊版登記的）：請東京管理員在東京跳板上選「登記同事」，"
                   "把產生的申請碼給你，選 1 貼上")
    hk = read_hostkey(u)
    if u.get("hostkey") != hk:
        if u.get("hostkey"):
            warn(f"{u['name']} 的容器主機金鑰和上次不同（state 目錄被清過？）：東京管理員要貼上這個新的開通碼，"
                 "產生新的連線碼給對方，才連得上")
        u["hostkey"] = hk
        reg_save(reg)
    code_show("GRANT", {"name": u["name"], "key": u["key"], "tunnel": u["tunnel"], "server": server,
                        "port": u["port"], "hostkey": hk, "user": CONTAINER_USER}, "Switch，再交給東京管理員")
    say("接下來：")
    say("  1. 在 Switch 上執行 taipei-it.py，選「登記同事」，貼上這個開通碼（登記東京跳板的通道金鑰）。")
    say("  2. 把開通碼交給東京管理員：東京管理員在東京跳板上選「開通同事」貼上，會產生連線碼給"
        f" {u['name']}。你不用直接和 {u['name']} 交換代碼。")


def vm_add(server):
    if not os.path.isdir(P(BUILD)):
        raise Fail("還沒完成這台的設定步驟")
    data = code_read("APPLY", "貼上申請碼（直接按 Enter 回到選單）：")
    if not data:
        return
    reg = reg_load()
    name, key, tunnel = data["name"], data["key"], data["tunnel"]
    if tunnel == key:
        raise Fail("申請碼裡的通道金鑰和同事的金鑰相同：請東京管理員用這一版的 tokyo-admin.py 重新產生申請碼")
    for u in reg["users"]:
        if key in (u["key"], u.get("tunnel")) and u["name"] != name:
            raise Fail(f"這把公開金鑰已經登記在 {u['name']} 名下：同一把金鑰不能登記兩個名稱，請確認沒有貼錯")
        if tunnel in (u["key"], u.get("tunnel")) and u["name"] != name:
            raise Fail(f"這把通道金鑰已經登記在 {u['name']} 名下：每位同事的通道金鑰都不同，請確認沒有貼錯")
    u = next((x for x in reg["users"] if x["name"] == name), None)
    if u and u.get("active"):
        if u["key"] == key:
            if write_keys(u):
                warn(f"{name} 容器的 authorized_keys 和登記的不同，已經重新寫入")
            if u.get("tunnel") != tunnel:
                why = "東京跳板換了通道金鑰" if u.get("tunnel") else "記下東京跳板的通道金鑰（上一版登記的同事沒有）"
                u["tunnel"] = tunnel
                reg_save(reg)
                ok(f"{name} 已經有容器了（{u['port']} 埠），不用重建；{why}。Switch 要用下面的開通碼登記：")
            else:
                ok(f"{name} 已經有容器了（{u['port']} 埠）。再印一次開通碼：")
            show_grant(u, reg, server)
            return
        warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(u['key'])}）。")
        if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
            say("沒有變更。")
            return
        u.update(key=key, tunnel=tunnel)
        reg_save(reg)
        write_keys(u)
        ok("已經換成新的金鑰，新的連線立即生效（舊的金鑰不能再登入容器）。開通碼也跟著變了：")
        show_grant(u, reg, server)
        return
    if u:
        say(f"以前有 {name} 的容器，檔案還在 /srv/tp-gpu/user{u['n']}。")
        if not yes(f"恢復這個容器（{u['port']} 埠），沿用原本的檔案？"):
            return
        u.update(key=key, tunnel=tunnel, active=True)
    else:
        n = next((i for i in range(1, PORT_LAST - PORT_FIRST + 2)
                  if i not in {x["n"] for x in reg["users"]} and not uid_used(UID_BASE + i)
                  and not os.path.exists(P(f"/srv/tp-gpu/user{i}"))), None)
        if n is None:
            raise Fail(f"{PORT_FIRST}–{PORT_LAST} 的埠都用完了")
        u = {"n": n, "name": name, "key": key, "tunnel": tunnel, "port": PORT_FIRST + n - 1, "uid": UID_BASE + n,
             "active": True}
        say(f"{name}：容器 tp-gpu-user{n}，{u['port']} 埠，UID {u['uid']}，檔案在 /srv/tp-gpu/user{n}")
        if not yes("建立？"):
            return
        reg["users"].append(u)
    base, uid = f"/srv/tp-gpu/user{u['n']}", u["uid"]
    mkdir(base)
    mkdir(f"{base}/workspace", 0o750, uid, uid)
    mkdir(f"{base}/state", 0o700, uid, uid)
    mkdir(f"{base}/keys")
    write_keys(u)
    reg_save(reg)
    write_file(f"{BUILD}/compose.yaml", compose_text(reg))
    start_container(u["n"])
    read_hostkey(u, wait=60)
    ok(f"{name} 的容器 tp-gpu-user{u['n']} 已經啟動")
    show_grant(u, reg, server)


def pick_user(reg, prompt):
    users = [u for u in reg["users"] if u.get("active")]
    if not users:
        say("（還沒有同事）")
        return None
    names = [u["name"] for u in users]
    say("同事：" + "、".join(names))
    name = ask(prompt + "（直接按 Enter 取消）", "", empty_ok=True, check=lambda v: None if v in names else "沒有這個名稱")
    return next((u for u in users if u["name"] == name), None)


def vm_remove():
    reg = reg_load()
    u = pick_user(reg, "要移除誰")
    if not u or not yes(f"停止並移除 {u['name']} 的容器？檔案會留在 /srv/tp-gpu/user{u['n']}"):
        return
    u["active"] = False
    write_keys(u)
    svc = f"tp-gpu-user{u['n']}"
    compose("stop", svc)
    compose("rm", "-f", svc)
    reg_save(reg)
    write_file(f"{BUILD}/compose.yaml", compose_text(reg))
    if not any(x.get("active") for x in reg["users"]):
        run(["systemctl", "disable", "tp-gpu.service"])
    if yes(f"也刪除 {u['name']} 的檔案（/srv/tp-gpu/user{u['n']}，包括 workspace）？", False):
        shutil.rmtree(P(f"/srv/tp-gpu/user{u['n']}"))
        reg["users"].remove(u)
        reg_save(reg)
        run(["docker", "image", "rm", f"{svc}:latest"], check=False)
        ok("已刪除")
    say(f"也請在 Switch 上移除 {u['name']}（taipei-it.py →「移除同事」：刪掉他的通道金鑰），"
        "並請東京管理員在東京跳板上移除（停掉他的通道）。")


def vm_list():
    reg = reg_load()
    if not reg["users"]:
        say("（還沒有同事）")
        return
    r = run(["docker", "ps", "-a", "--filter", "name=tp-gpu-user", "--format", "{{.Names}}\t{{.Status}}"],
            check=False, capture=True, show=False)
    status = dict(line.split("\t", 1) for line in (r.stdout or "").splitlines() if "\t" in line)
    for u in sorted(reg["users"], key=lambda x: x["n"]):
        svc = f"tp-gpu-user{u['n']}"
        state = status.get(svc, "沒有容器") if u.get("active") else "已移除（檔案保留）"
        say(f"  {u['name']:<16} {svc:<14} {u['port']} 埠  UID {u['uid']}  {state}")


def vm_grant_again(server):
    reg = reg_load()
    u = pick_user(reg, "誰的開通碼")
    if u:
        show_grant(u, reg, server)


def vm_status():
    run(["sh", P(f"{BUILD}/firewall.sh"), "status"], check=False)
    run(["python3", "-I", P(f"{BUILD}/check-containers.py")], check=False, cwd=P(BUILD))
    for unit in ("tp-gpu.service", "tp-gpu-firewall.timer"):
        (ok if service_active(unit) else warn)(f"{unit}：{'執行中' if service_active(unit) else '沒有在執行'}")


def vm_update_image():
    say("換新的共用映像後，會重建每位同事的映像，再重新啟動所有容器：容器裡正在跑的任務會中斷，workspace 會保留。")
    if not yes("繼續？", False):
        return
    load_base_image(test_run=False)     # check-containers 會停掉 compose 以外用 tp-gpu 映像的容器，所以不另外試跑
    if any(u.get("active") for u in reg_load()["users"]):
        compose("build")
        run(["systemctl", "restart", "tp-gpu.service"])
    run(["docker", "image", "prune", "-f"])     # 換下來的舊映像沒有名稱了，不刪會一直佔著磁碟
    ok("已換成新的共用映像")


def vm_upgrade():
    need_tunnel()
    say("更新期間 VM 連得到四個安裝套件的網站，所以先停止所有容器（正在跑的任務會中斷）。")
    if not yes("繼續？", False):
        return
    run(["systemctl", "stop", "tp-gpu.service"])
    with AptProxy():
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        run(["apt-get", "update"], env=env)
        run(["apt-get", "full-upgrade", "-y"], env=env)
    if os.path.exists(P("/run/reboot-required")):
        say("有核心或驅動的更新，要重新開機。容器先停著，重新開機後會自動啟動。")
        reboot_now(VM_AGAIN)
    loaded = (read_text(P("/sys/module/nvidia/version")) or "").strip()
    if loaded:
        installed = (run(["modinfo", "-F", "version", "nvidia"], check=False, capture=True, show=False).stdout
                     or "").strip()
        if installed and installed != loaded:
            say(f"NVIDIA 驅動更新了（載入的是 {loaded}，裝好的是 {installed}）：不重新開機，容器會用不了 GPU。容器先停著，重新開機後會自動啟動。")
            reboot_now(VM_AGAIN)
    if any(u.get("active") for u in reg_load()["users"]):
        run(["systemctl", "start", "tp-gpu.service"])
    ok("更新完成")


def check_data_dir(x):
    """/data 的來源：/srv/tp-gpu 底下的子目錄，不能是設定包、某位同事的目錄或它們的上層。"""
    if x == "-":
        return None
    m = re.fullmatch(r"/srv/tp-gpu/([A-Za-z0-9._-]+)(/[A-Za-z0-9._-]+)*/?", x)
    real = os.path.realpath(P(x))
    root = os.path.realpath(P("/srv/tp-gpu"))
    if (not m or m.group(1) in (".", "..") or re.fullmatch(r"build|user\d+|users\.json", m.group(1))
            or ".." in x.split("/") or not os.path.isdir(P(x))
            or os.path.commonpath([real, root]) != root or real == root
            or os.path.relpath(real, root).split(os.sep)[0] != m.group(1)):
        return "要是 /srv/tp-gpu/ 底下已經存在的子目錄（例如 /srv/tp-gpu/datasets），不能是 build 或某位同事的目錄"
    return None


def vm_data():
    reg = reg_load()
    say("核准給容器用的資料會以唯讀掛在每個容器的 /data。放在這裡的資料會被 Claude 讀到、送到 Anthropic 處理，請先核准。")
    v = ask("資料目錄（要在 /srv/tp-gpu/ 底下；輸入 - 表示不掛）", reg.get("data") or "-", check=check_data_dir)
    reg["data"] = "" if v == "-" else v.rstrip("/")
    reg_save(reg)
    if write_file(f"{BUILD}/compose.yaml", compose_text(reg)):
        restart_all()


def vm_limits():
    reg = reg_load()
    reg["mem_gb"] = ask_mem(reg["mem_gb"])
    n = cpu_count()
    reg["cpus"] = int(ask(f"每個容器最多用幾個 CPU（這台 VM 有 {n} 個；0 表示不限制）", reg["cpus"],
                          check=lambda v: None if v.isdigit() and int(v) <= n else f"要是 0 到 {n} 之間的整數"))
    reg_save(reg)
    if write_file(f"{BUILD}/compose.yaml", compose_text(reg)):
        restart_all()


def restart_all():
    if not service_active("tp-gpu.service"):
        return
    if yes("重新啟動所有容器，讓新的設定生效？（正在跑的任務會中斷）", False):
        run(["systemctl", "restart", "tp-gpu.service"])
    else:
        say("下次執行 sudo systemctl restart tp-gpu.service（或 VM 重新開機）時才會生效。")


# ======================================================================
# 建置用的電腦
# ======================================================================
CUDA_CHOICES = [
    ("1", "CUDA 12.6（預設；VM 的驅動支援 12.6 以上）", None, None),
    ("2", "CUDA 12.8（VM 的驅動支援 12.8 以上）", "nvidia/cuda:12.8.1-runtime-ubuntu24.04",
     "https://download.pytorch.org/whl/cu128"),
]


def build_role():
    global ROLE
    ROLE = "taipei-build"
    say("==== 臺北 IT：建置用的電腦（建置共用映像 tp-gpu-base）====")
    say("建置時要從 Docker Hub、PyPI、download.pytorch.org 下載並執行套件的安裝步驟，")
    say("所以請在可以上網、沒有內部資料的電腦上做。GPU 伺服器和 VM 都不用連到這些網站。")
    if run(["docker", "version", "--format", "{{.Server.Version}}"], check=False, capture=True,
           show=False).returncode != 0:
        raise Fail("無法執行 docker：請先安裝 Docker，並確認這個帳號可以使用它（docker 群組或 sudo）")
    c = choose("VM 裡的驅動支援到哪個 CUDA 版本？（在 VM 執行 nvidia-smi，看右上角的 CUDA Version；"
               "還不知道就選 1）", [(k, t) for k, t, _, _ in CUDA_CHOICES])
    if c == "q":
        raise Stop("沒有選 CUDA 版本")
    _, _, base, index = next(x for x in CUDA_CHOICES if x[0] == c)
    args = []
    if base:
        args = ["--build-arg", f"BASE_IMAGE={base}", "--build-arg", f"TORCH_INDEX_URL={index}"]
    out = os.path.abspath("tp-gpu-base.tar.gz")
    run(["docker", "build", "-f", "Dockerfile.base", "-t", "tp-gpu-base:latest", *args, "."],
        cwd=os.path.join(KIT, "container"))
    say(f"  $ docker save tp-gpu-base:latest | gzip > {out}")
    proc = subprocess.Popen(["docker", "save", "tp-gpu-base:latest"], stdout=subprocess.PIPE)
    with gzip.open(out + ".part", "wb", compresslevel=6) as g:
        shutil.copyfileobj(proc.stdout, g)
    if proc.wait() != 0:
        raise Fail("docker save 失敗")
    os.replace(out + ".part", out)
    digest = sha256_file(out)
    log(f"建置 {out}，SHA-256 {digest}")
    ok(f"共用映像存成 {out}")
    say(f"SHA-256：{digest}")
    say("把這個檔案搬到 GPU 伺服器，再 scp 進 VM（tpadmin 的家目錄）。VM 裡的 taipei-it.py 會要你貼上這個 SHA-256。")


# ======================================================================

def detect_role():
    for r in ("switch", "gpu", "vm"):
        if os.path.exists(state_file("taipei-" + r)):
            return r
    ips = local_ipv4s()
    if VM_IP in ips and yes(f"這台看起來是{ROLES_NAME['vm']}，對嗎？"):
        return "vm"
    c = choose("這台是哪一台？", [("1", ROLES_NAME["switch"]), ("2", ROLES_NAME["gpu"]), ("3", ROLES_NAME["vm"]),
                               ("4", ROLES_NAME["build"] + "（不用 sudo）")])
    return {"1": "switch", "2": "gpu", "3": "vm", "4": "build"}.get(c)


def main(argv):
    roles = {"switch": switch_role, "gpu": gpu_role, "vm": vm_role, "build": build_role}
    if len(argv) > 2 or (len(argv) == 2 and argv[1] not in roles):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    prepare_env()
    role = argv[1] if len(argv) == 2 else None
    if role != "build" and not TEST and os.geteuid() != 0:
        if role is None:
            print("沒有用 sudo：建置用的電腦請執行 python3 -I taipei-it.py build；其他機器請用 sudo 執行。",
                  file=sys.stderr)
        else:
            print(f"請用 sudo 執行：sudo python3 -I taipei-it.py {role}", file=sys.stderr)
        return 2
    if role is None:
        try:
            role = detect_role()
        except Stop:
            return 3
        if role is None:
            return 0
    return wrap(roles[role])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
