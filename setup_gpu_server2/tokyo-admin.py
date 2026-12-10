#!/usr/bin/env python3
"""東京管理員的設定腳本：東京跳板、東京 Claude Code 伺服器都用這一支，它會做這台機器的步驟。

用法（依東京管理員手冊按角色複製檔案，保留 tokyo/ 等相對路徑）：
  sudo python3 -I tokyo-admin.py          第一次會問這台是哪一台
  sudo python3 -I tokyo-admin.py jump     東京跳板
  sudo python3 -I tokyo-admin.py claude   東京 Claude Code 伺服器

每一步執行前，會先說明要改什麼並詢問；執行的指令和結果記在 /var/log/tp-gpu-setup.log。
需要別人的資料（臺北碼、設定碼）時，腳本會先停下來。進度存在 /var/lib/tp-gpu-setup/，
之後再執行一次，就從停下來的地方繼續。設定都完成後再執行，會出現選單（登記同事等）。

只用 Python 標準函式庫（Ubuntu 22.04 的 Python 3.10 以上）。
"""
import base64
import binascii
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import termios
import time
import unicodedata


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


ROLES_NAME = {"jump": "東京跳板", "claude": "東京 Claude Code 伺服器"}
OPT = "/opt/tp-gpu"            # Claude Code 伺服器上放同事用的 install-tp.py、tp 和設定碼
INSTALL = f"python3 {OPT}/install-tp.py"
# 東京跳板的通道：每位同事一個 tp-tunnel@<名稱>.service，以帳號 tp-tunnel 執行 ssh，主動連到臺北 Switch
# （嚴格核對 Switch 的主機金鑰），在這台的 127.0.0.1:<入口埠> 等連線，經 Switch 轉到這位同事的容器。
# 入口埠 = ENTRY_OFFSET + 容器埠（例如容器埠 2222 → 入口 127.0.0.1:24222）。
# Switch 的位址、主機金鑰和每位同事的通道私鑰只在這台的 TUNNEL_DIR；設定碼、連線碼和同事的 SSH 設定裡
# 只有這台跳板和同事自己的入口埠。
ENTRY_HOST = "127.0.0.1"
ENTRY_OFFSET = 22000
TUNNEL_DIR = "/etc/tp-tunnel"
TUNNEL_UNIT = "tp-tunnel@.service"
TUNNEL_USER = os.environ.get("TP_TUNNEL_USER", "tp-tunnel") if TEST else "tp-tunnel"
TUNNEL_WAIT = int(os.environ.get("TP_TEST_TUNNEL_WAIT", "30")) if TEST else 30   # 啟動通道後最多等幾秒
NOLOGIN = ("/usr/sbin/nologin", "/sbin/nologin", "/bin/false", "/usr/bin/false")
# 上一版在這台開的本機轉送埠（直接轉到臺北 Switch 的 SSH 埠）：這一版不用，有的話移除
OLD_PROXY_FILES = ("/etc/systemd/system/tp-switch-proxy@.socket", "/etc/systemd/system/tp-switch-proxy@.service",
                   "/etc/default/tp-switch-proxy")


# ======================================================================
# 東京跳板
# ======================================================================

def jump_role():
    begin("tokyo-jump", "東京管理員：東京跳板")
    if os.path.exists(state_file("tokyo-claude")) or os.path.exists(P(f"{OPT}/site.code")):
        raise Fail("這台已有 Claude Code 端設定；請在獨立的東京跳板設定通道")
    st = load_state()
    if "relay" in st["done"] and not st.get("tunnel"):
        # 舊版由東京 Claude Code 伺服器直接和臺北 Switch 做 SSH 握手：改成這台的通道服務，重新做這兩步
        say("這一版改成：這台跳板上的通道服務主動連到臺北 Switch（由這台核對 Switch 的主機金鑰），")
        say("每位同事一個本機入口埠，只通到他的容器；設定碼和同事的 SSH 設定裡不再有臺北 Switch。")
        say("要再貼一次臺北碼、產生新的設定碼；每位同事要重新開通（同事碼 → 申請碼 → 臺北 IT 的開通碼 → 連線碼）。")
        st["done"] = [k for k in st["done"] if k not in ("relay", "site")]
        save_state(st)
    run_steps(st, [
        ("claude", "東京 Claude Code 伺服器的 IP：轉送帳號只接受從那台登入", jp_claude),
        ("tokyo", "東京的出口 IP：產生東京碼，交給臺北 IT", jp_tokyo),
        ("relay", "貼上臺北碼：準備通道服務（由這台連到臺北 Switch）、建立轉送帳號 tp-relay（只能轉到同事的入口埠）",
         jp_relay),
        ("site", "產生設定碼，交給東京 Claude Code 伺服器", jp_site),
    ])
    say("新增同事：選 1 貼上同事碼，把申請碼交給臺北 IT；拿到臺北 IT 的開通碼後選 2 貼上，把連線碼交給同事。")
    menu_loop("東京跳板", [
        ("1", "登記同事（貼上同事碼 → 申請碼交給臺北 IT）", lambda: jp_register(st)),
        ("2", "開通同事（貼上臺北 IT 的開通碼 → 連線碼交給同事）", lambda: jp_grant(st)),
        ("3", "移除同事", lambda: jp_remove(st)),
        ("4", "列出同事和通道", lambda: jp_list(st)),
        ("5", "檢查設定（臺北 Switch、每位同事的通道）", lambda: jp_check(st)),
        ("6", "再印一次某位同事的申請碼或連線碼", lambda: jp_show_user(st)),
        ("7", "再印一次東京碼", lambda: jp_show_tokyo(st)),
        ("8", "再印一次設定碼", lambda: jp_show_site(st)),
        ("9", "臺北碼換了（貼上新的臺北碼）", lambda: jp_relay(st, again=True)),
        ("10", "東京 Claude Code 伺服器的 IP 改了", lambda: jp_claude_changed(st)),
        ("11", "東京的出口 IP 改了（產生新的東京碼）", lambda: jp_tokyo(st, again=True)),
        ("12", "這台跳板的位址或 SSH 埠改了（產生新的設定碼）", lambda: jp_site(st)),
    ])


def jp_claude(st):
    say("同事在東京 Claude Code 伺服器上執行 tp 時，連線先到這台跳板。轉送帳號 tp-relay 只接受從那台伺服器來的連線，")
    say("所以要填這台跳板看到的來源 IP：在 Claude Code 伺服器上執行 hostname -I 可以看到它的 IP；兩台之間有 NAT 時，")
    say("從 Claude Code 伺服器 ssh 到這台跳板，再執行 echo $SSH_CLIENT，第一欄就是。")
    st["claude"] = ask("東京 Claude Code 伺服器的 IP（多個用逗號分開，也可以寫網段）", st.get("claude"), check=check_from)


def jp_tokyo(st, again=False):
    say("臺北 Switch 只接受從東京來的連線。要填的是這台跳板連到網際網路時的出口 IP（Switch 看到的來源）：")
    say("不知道的話問網路管理員；也可以在這台執行 curl -4 https://ifconfig.me 查（會連到外部網站，請依公司規定）。")
    while True:
        v = ask("東京的出口 IP（多個用逗號分開，也可以寫網段）", st.get("from"), check=check_from)
        if not is_private(v):
            break
        warn(f"{v} 是私有位址。Switch 在雲端時，看到的是公開的出口 IP；除非東京和 Switch 之間有專線或 VPN，否則要填公開 IP。")
        if yes("仍用這個位址？", False):
            break
    st["from"] = v
    save_state(st)
    jp_show_tokyo(st)
    if again:
        say("請臺北 IT 在 Switch 上執行 taipei-it.py，選「東京的出口 IP 改了」，貼上這個東京碼。"
            "在那之前，這台的通道都連不上臺北 Switch。")
    else:
        say("請臺北 IT 在 Switch 上執行 taipei-it.py，貼上這個東京碼；他們會回傳一個臺北碼。")
        say("可以在下面等著貼上臺北碼，也可以先按 Enter 離開，拿到後再執行一次這個腳本。")


def jp_show_tokyo(st):
    code_show("TOKYO", {"from": st["from"]}, "臺北 IT")


# ---- 通道（tp-tunnel@<同事>.service）----

def unit_of(name):
    return f"tp-tunnel@{name}.service"


def entry_range(t):
    """轉送帳號 tp-relay 能轉送到的入口埠範圍（每位同事的金鑰再限制到自己的入口埠）。"""
    return f"{ENTRY_HOST}:{ENTRY_OFFSET + t['first']}-{ENTRY_OFFSET + t['last']}"


def check_taipei(t):
    if not t["first"] <= t["last"] or t["last"] - t["first"] >= 100 or ENTRY_OFFSET + t["last"] > 65535:
        raise Fail(f"臺北碼的容器埠範圍 {t['first']}–{t['last']} 不能用（這台的入口埠是 {ENTRY_OFFSET} + 容器埠，"
                   "範圍最多 100 個埠）：請臺北 IT 確認 taipei-it.py 開頭的 PORT_FIRST、PORT_LAST")


def tunnel_account():
    """通道服務用的帳號 tp-tunnel：系統帳號，不能登入、沒有家目錄、沒有可用的密碼。回傳 (uid, gid)。"""
    try:
        pw = pwd.getpwnam(TUNNEL_USER)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--home-dir", "/nonexistent", "--no-create-home",
             "--shell", "/usr/sbin/nologin", "--comment", "tp GPU tunnel (ssh client only)", TUNNEL_USER])
        run(["usermod", "-p", "*", TUNNEL_USER])
        pw = pwd.getpwnam(TUNNEL_USER)
        ok(f"建立帳號 {TUNNEL_USER}（shell 是 /usr/sbin/nologin，沒有可用的密碼）")
    else:
        if not TEST and pw.pw_shell not in NOLOGIN:
            raise Fail(f"已經有帳號 {TUNNEL_USER}，它的 shell 是 {pw.pw_shell}，不是這個腳本建立的。請先確認這個帳號的用途")
    return pw.pw_uid, pw.pw_gid


def tunnel_conf_text(t):
    d = P(TUNNEL_DIR)       # 測試時在 TP_SETUP_TEST 底下
    return "\n".join([
        "# 由 tokyo-admin.py 產生，不要手動修改（貼上新的臺北碼時會覆寫）。",
        "# 這台跳板的通道服務 tp-tunnel@<同事>.service 用這個設定連到臺北 Switch：",
        f"#   ssh -F {d}/ssh_config -i {d}/keys/<同事> -N -L 127.0.0.1:<入口埠>:<GPU 伺服器>:<容器埠> tp-switch",
        "# Switch 的主機金鑰來自臺北碼，寫在 known_hosts：不符合就不連線，也不會自動接受新的金鑰。",
        "# 用 -F 指定這個檔案時，ssh 不讀 /etc/ssh/ssh_config 和 ~/.ssh/config。",
        "Host tp-switch",
        f"  HostName {t['switch']}",
        f"  Port {t['port']}",
        f"  User {relay_user()}",
        "  HostKeyAlias tp-switch",
        f"  UserKnownHostsFile {d}/known_hosts",
        "  GlobalKnownHostsFile /dev/null",
        "  StrictHostKeyChecking yes",
        "  UpdateHostKeys no",
        "  CheckHostIP no",
        "  IdentitiesOnly yes",
        "  IdentityAgent none",
        "  AddKeysToAgent no",
        "  PubkeyAuthentication yes",
        "  PasswordAuthentication no",
        "  KbdInteractiveAuthentication no",
        "  HostbasedAuthentication no",
        "  PreferredAuthentications publickey",
        "  BatchMode yes",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  PermitLocalCommand no",
        "  RequestTTY no",
        "  ControlMaster no",
        "  ControlPath none",
        "  GatewayPorts no",
        "  ExitOnForwardFailure yes",
        "  ServerAliveInterval 15",
        "  ServerAliveCountMax 3",
        "  ConnectTimeout 15",
        "  LogLevel INFO",
        "",
    ])


def tunnel_setup(t):
    """帳號 tp-tunnel、/etc/tp-tunnel（Switch 的位址和主機金鑰）、通道服務的 unit 檔。回傳設定是否改了。"""
    src = os.path.join(KIT, "tokyo", "systemd", TUNNEL_UNIT)
    if not os.path.isfile(src):
        raise Fail(f"找不到 {src}：請把整個設定包資料夾複製過來")
    if not shutil.which("ssh"):
        raise Fail("這台沒有 ssh 指令：請先安裝 openssh-client（sudo apt-get install openssh-client）")
    _, gid = tunnel_account()
    mkdir(TUNNEL_DIR, 0o750, 0, gid)
    mkdir(f"{TUNNEL_DIR}/keys", 0o750, 0, gid)
    mkdir(f"{TUNNEL_DIR}/users", 0o750, 0, gid)
    changed = _put(f"{TUNNEL_DIR}/ssh_config", tunnel_conf_text(t).encode(), 0o640, 0, gid)
    changed = _put(f"{TUNNEL_DIR}/known_hosts", f"tp-switch {t['hostkey']}\n".encode(), 0o640, 0, gid) or changed
    changed = install_file(src, f"/etc/systemd/system/{TUNNEL_UNIT}") or changed
    run(["systemctl", "daemon-reload"])
    return changed


def tunnel_pub(name):
    """這位同事的通道金鑰的公開金鑰（從私鑰算出來）；還沒產生時回傳 None。"""
    path = P(f"{TUNNEL_DIR}/keys/{name}")
    if not os.path.exists(path):
        return None
    r = run(["ssh-keygen", "-y", "-f", path], check=False, capture=True, show=False)
    try:
        return ssh_key((r.stdout or "").strip())
    except ValueError:
        raise Fail(f"讀不出 {TUNNEL_DIR}/keys/{name} 的公開金鑰：{(r.stderr or '').strip()}。"
                   f"可以選「移除同事」移除 {name} 後重新登記") from None


def tunnel_key(name):
    """這位同事的通道金鑰（回傳公開金鑰）；沒有就在這台產生。私鑰只在這台，不會印出或交給任何人。"""
    pub = tunnel_pub(name)
    if pub:
        return pub
    uid, gid = tunnel_account()
    path = P(f"{TUNNEL_DIR}/keys/{name}")
    tmp = path + ".tp-new"
    for f in (tmp, tmp + ".pub"):
        if os.path.exists(f):
            os.remove(f)
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"tp-tunnel:{name}", "-f", tmp], capture=True, show=False)
    os.remove(tmp + ".pub")
    os.chmod(tmp, 0o600)
    if not TEST:
        os.chown(tmp, uid, gid)
    os.replace(tmp, path)
    say(f"  產生 {name} 的通道金鑰 {TUNNEL_DIR}/keys/{name}（私鑰只在這台）")
    log(f"產生通道金鑰 {TUNNEL_DIR}/keys/{name}")
    return tunnel_pub(name)


def entry_free(port):
    """127.0.0.1 的這個埠現在沒有程式在等連線。"""
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((ENTRY_HOST, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def tunnel_start(name, entry, t, port):
    """寫入這位同事的通道設定（入口埠和目的地），啟用並重新啟動他的通道服務。"""
    write_file(f"{TUNNEL_DIR}/users/{name}.env",
               f"# tokyo-admin.py 寫入，不要手動修改：{name} 的通道。入口 {ENTRY_HOST}:{entry} → 臺北 Switch → "
               f"{t['server']}:{port}（{name} 的容器）\nTP_FORWARD={ENTRY_HOST}:{entry}:{t['server']}:{port}\n", 0o640)
    run(["systemctl", "enable", unit_of(name)])
    run(["systemctl", "restart", unit_of(name)])


def tunnel_stop(name):
    run(["systemctl", "disable", "--now", unit_of(name)], check=False)


def tunnel_probe(entry, hostkey):
    """經入口埠連到容器，核對主機金鑰。回傳 ok、down（入口沒有在等連線：通道沒有連上 Switch）、
    silent（入口收下了連線，但沒有收到 SSH：Switch 不肯轉送，或連不到容器）、wrong（收到的主機金鑰不是這個容器的）。"""
    try:
        socket.create_connection((ENTRY_HOST, entry), timeout=5).close()
    except OSError:
        return "down"
    got = keyscan(ENTRY_HOST, entry, "ssh-ed25519")
    if hostkey in got:
        return "ok"
    return "wrong" if got else "silent"


def tunnel_wait(entry, hostkey):
    """通道剛啟動：等它連上 Switch，最多 TUNNEL_WAIT 秒。"""
    deadline = time.monotonic() + TUNNEL_WAIT
    while True:
        r = tunnel_probe(entry, hostkey)
        if r in ("ok", "wrong") or time.monotonic() > deadline:
            return r
        time.sleep(2)


# 通道的 ssh 在 journal 裡的訊息 → 原因（由新到舊找第一個對得上的）
TUNNEL_HINTS = [
    (("Permission denied", "Too many authentication failures"),
     "臺北 Switch 不接受這位同事的通道金鑰：臺北 IT 還沒在 Switch 上登記他的開通碼（Switch 的 taipei-it.py 選「登記同事」），"
     "或 Switch 設定的東京出口 IP 不對"),
    (("Host key verification failed", "REMOTE HOST IDENTIFICATION", "HOST KEY"),
     "臺北 Switch 的主機金鑰和臺北碼裡的不同，通道拒絕連線：請和臺北 IT 核對。Switch 換過主機金鑰的話，請臺北 IT 給新的臺北碼，"
     "選「臺北碼換了」貼上。不要自己改 known_hosts"),
    (("administratively prohibited",),
     "臺北 Switch 不肯轉送到這位同事的容器：Switch 登記的目的地和開通碼不同。請臺北 IT 在 Switch 上重新貼上他的開通碼"),
    (("connect failed",),
     "臺北 Switch 連不到這位同事的容器：VPN、GPU 伺服器的防火牆或轉送服務、VM 或容器沒有開。"
     "請臺北 IT 檢查（VM 裡的 taipei-it.py 選「檢查」）"),
    (("Address already in use", "cannot listen to port", "Could not request local forwarding"),
     "入口埠被別的程式佔用了"),
    (("timed out", "No route to host", "Network is unreachable", "Could not resolve"),
     "連不到臺北 Switch：臺北 IT 的雲端防火牆沒有開放東京的出口 IP、Switch 的位址不對，或這台不能連到外面"),
    (("Connection refused",), "臺北 Switch 拒絕連線：SSH 埠不對，或 Switch 的 SSH 沒開"),
    (("Connection closed", "Connection reset"), "臺北 Switch 中斷了連線：可能是 Switch 設定的東京出口 IP 不對，或 Switch 的 SSH 有問題"),
]


def tunnel_report(name, result, entry):
    """說明通道哪裡不通，附上 journal 最後幾行。"""
    unit = unit_of(name)
    r = run(["journalctl", "-u", unit, "-n", "8", "--no-pager", "-o", "cat"], check=False, capture=True, show=False)
    lines = [x for x in (r.stdout or "").splitlines() if x.strip()]
    hint = next((h for line in reversed(lines) for pats, h in TUNNEL_HINTS if any(p in line for p in pats)), None)
    if result == "wrong":
        warn(f"{name}：經入口 {ENTRY_HOST}:{entry} 收到的主機金鑰不是他的容器的（開通碼裡的）。可能容器重建過"
             "（請臺北 IT 再給一次開通碼，選「開通同事」貼上），或入口埠被別的程式佔用。"
             "同事連線時會因為主機金鑰不符被拒絕，不會連到別的地方。")
        return
    if result == "down":
        warn(f"{name}：通道沒有連上臺北 Switch（入口 {ENTRY_HOST}:{entry} 沒有在等連線）。")
    else:
        warn(f"{name}：通道連上了臺北 Switch，但沒有轉到他的容器（入口 {ENTRY_HOST}:{entry} 收下連線後沒有收到 SSH）。")
    if hint:
        say(f"  → {hint}")
    elif result == "silent":
        say("  → Switch 不肯轉送（登記的目的地不對），或連不到容器（VPN、GPU 伺服器、VM、容器）：請臺北 IT 檢查")
    if lines:
        say(f"  {unit} 最後的訊息：")
        for x in lines[-5:]:
            say("    " + x)
    say(f"  看更多：sudo journalctl -u {unit} -n 50")


def remove_old_proxy(st):
    """上一版在這台開的本機轉送埠 tp-switch-proxy（直接轉到臺北 Switch 的 SSH 埠）：停掉並移除，不留舊的路線。"""
    port = st.get("proxy_port")
    files = [f for f in OLD_PROXY_FILES if os.path.exists(P(f))]
    if port is None and not files:
        return
    say("移除上一版的本機轉送埠 tp-switch-proxy（直接轉到臺北 Switch 的 SSH 埠，這一版不使用）：")
    if port is not None:
        run(["systemctl", "disable", "--now", f"tp-switch-proxy@{port}.socket", f"tp-switch-proxy@{port}.service"],
            check=False)
    for f in files:
        os.remove(P(f))
        say(f"  刪除 {f}")
        log(f"刪除 {f}")
    run(["systemctl", "daemon-reload"])
    st.pop("proxy_port", None)
    save_state(st)


def relay_prune(allowed):
    """轉送帳號裡目的地不在 allowed 的登記（上一版留下的）：移除。"""
    for k in relay_keys():
        if k["dest"] not in allowed:
            say(f"移除 {k['name']} 在轉送帳號的舊登記（目的地 {k['dest']}，這一版不使用）")
            relay("remove", k["name"])


def granted(st):
    """已開通的同事：[(名稱, 資料)]。"""
    return sorted((n, u) for n, u in st.get("users", {}).items() if u.get("entry"))


def tunnels_restart(st):
    """臺北碼換了：每位已開通同事的通道用新的設定重新啟動，並確認通到他的容器。"""
    t = st["taipei"]
    users = granted(st)
    if not users:
        return
    say("重新啟動每位同事的通道（正在用的 tp 連線會中斷一次，同事下一次執行 tp 時會自動重連）：")
    started = []
    for name, u in users:
        if not t["first"] <= u["port"] <= t["last"]:
            tunnel_stop(name)
            warn(f"{name} 的容器埠 {u['port']} 不在臺北碼的範圍 {t['first']}–{t['last']}：已停掉他的通道。"
                 "請臺北 IT 重新開通他（新的開通碼在這裡選「開通同事」貼上）")
            continue
        tunnel_start(name, u["entry"], t, u["port"])
        started.append((name, u))
    for name, u in started:
        r = tunnel_wait(u["entry"], u["hostkey"])
        if r == "ok":
            ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器")
        else:
            tunnel_report(name, r, u["entry"])


def jp_relay(st, again=False):
    data = code_read("TAIPEI", "貼上臺北碼（還沒拿到就直接按 Enter，先離開）：")
    if not data:
        if again:
            return
        raise Stop("等臺北 IT 的臺北碼")
    check_taipei(data)
    if again and data == st.get("taipei"):
        say("這個臺北碼和目前用的相同，不用更新。（要檢查通道，選「檢查設定」）")
        return
    verify_hostkey(data["switch"], data["port"], data["hostkey"], "臺北 Switch",
                   "可能臺北 IT 還沒在雲端防火牆開放東京的出口 IP，或這台不能連到外面。"
                   "（之後通道連線時一樣會嚴格核對主機金鑰，不符合就不連線）")
    rng = entry_range(data)
    say("接下來在這台設定：")
    say(f"  1. 帳號 {TUNNEL_USER}（系統帳號，不能登入）和 {TUNNEL_DIR}：臺北 Switch 的位址、主機金鑰（臺北碼裡的），")
    say(f"     以及之後每位同事的通道私鑰，都只放在這台，只有 root 和 {TUNNEL_USER} 能讀。")
    say(f"  2. 通道服務 {TUNNEL_UNIT}：開通同事時才為那位同事啟動，由這台主動連到臺北 Switch，嚴格核對它的主機金鑰。")
    say(f"  3. 用 setup-relay.sh 建立轉送帳號 tp-relay：只能從 {st['claude']} 登入，只能轉送到這台的入口埠 {rng}"
        "（每位同事的金鑰只能到自己的入口埠），不能轉送到臺北 Switch 或其他地方。")
    say("     它只改 tp-relay 這個帳號的 sshd 設定；套用前會比對 root 和其他帳號的有效設定，有任何不同就還原。")
    if not yes("執行？"):
        if again:
            return
        raise Stop("選擇先不執行")
    remove_old_proxy(st)
    tunnel_setup(data)
    relay_prune(expand_dest(rng))
    relay_setup(st["claude"], [rng])
    st["taipei"] = data
    st["tunnel"] = 1
    save_state(st)
    if again:
        tunnels_restart(st)
        say("同事那邊不用做什麼：設定碼和連線碼裡沒有臺北 Switch 的位址和主機金鑰。")


def site_data(st):
    """設定碼的內容：只有這台跳板（位址、埠、主機金鑰）和轉送帳號。"""
    return {"hop1": st["hop1"], "hop1_port": st["hop1_port"], "hop1_key": st["hop1_key"], "user": relay_user()}


def jp_site(st):
    ips = local_ipv4s()
    say("同事的 SSH 設定會寫這台跳板的位址：要填東京 Claude Code 伺服器連到這台用的 IP 或主機名稱。")
    st["hop1"] = ask("這台跳板的位址", st.get("hop1") or (ips[0] if len(ips) == 1 else None), check=check_host)
    st["hop1_port"] = int(ask("這台跳板的 SSH 埠", st.get("hop1_port") or local_ssh_port(), check=check_port))
    save_state(st)
    jp_show_site(st)


def jp_show_site(st):
    st["hop1_key"] = local_hostkey()
    save_state(st)
    code_show("SITE", site_data(st), "東京 Claude Code 伺服器")
    say("在東京 Claude Code 伺服器上執行 sudo python3 -I tokyo-admin.py claude，貼上這個設定碼"
        "（那台已經設定過的話，選「貼上新的設定碼」）。")


# ---- 同事 ----

def show_apply(name, u):
    code_show("APPLY", {"name": name, "key": u["key"], "tunnel": tunnel_key(name)}, "臺北 IT")
    say("請臺北 IT 在 VM 裡執行 taipei-it.py 選「新增同事」貼上這個申請碼，再到 Switch 上選「登記同事」貼上 VM 產生的"
        "開通碼，然後把開通碼交給你。")
    say(f"拿到開通碼後，在這裡選「開通同事」貼上，會產生連線碼給 {name}。")
    say(f"申請碼裡的通道金鑰是這台為 {name} 產生的：私鑰只在這台的 {TUNNEL_DIR}/keys/{name}，不會離開這台。")


def show_access(name, u):
    code_show("ACCESS", {"name": name, "key": u["key"], "port": u["entry"], "hostkey": u["hostkey"],
                         "user": u["user"]}, name)
    say(f"把上面的連線碼交給 {name}：請對方在東京 Claude Code 伺服器上執行 {INSTALL}，貼上連線碼。")


def pick_name(names, prompt):
    if not names:
        say("（還沒有登記任何人）")
        return None
    say("已登記：" + "、".join(names))
    return ask(prompt + "（直接按 Enter 取消）", "", empty_ok=True,
               check=lambda v: None if v in names else "沒有這個名稱") or None


def jp_register(st):
    data = code_read("USER", "貼上同事碼（直接按 Enter 回到選單）：")
    if not data:
        return
    name, key = data["name"], data["key"]
    users = st.setdefault("users", {})
    for n, u in users.items():
        if u["key"] == key and n != name:
            raise Fail(f"這把公開金鑰已經登記在 {n} 名下：同一把金鑰不能登記兩個名稱，請確認沒有貼錯")
    u = users.get(name)
    if u and u["key"] != key:
        warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(u['key'])}）。")
        if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
            say("沒有變更。")
            return
        tunnel_stop(name)
        if name in {k["name"] for k in relay_keys()}:
            relay("remove", name)
        say(f"舊的金鑰立刻不能經過這台了，{name} 的通道也停掉了：要等臺北 IT 的新開通碼，再給 {name} 新的連線碼。")
        u = None
    if u is None:
        u = users[name] = {"key": key}
        save_state(st)
    elif u.get("entry"):
        ok(f"{name} 已經開通了（入口 {ENTRY_HOST}:{u['entry']}）。下面是同一個申請碼，臺北 IT 那邊不用再做什麼；"
           "要再給連線碼，選「再印一次某位同事的申請碼或連線碼」。")
    show_apply(name, u)


def jp_grant(st):
    data = code_read("GRANT", "貼上臺北 IT 給的開通碼（直接按 Enter 回到選單）：")
    if not data:
        return
    name, t = data["name"], st["taipei"]
    users = st.setdefault("users", {})
    u = users.get(name)
    if not u:
        raise Fail(f"這台還沒登記 {name}：先選「登記同事」貼上 {name} 的同事碼，把申請碼交給臺北 IT")
    mine = tunnel_pub(name)
    if data["tunnel"] != mine:
        raise Fail(f"開通碼裡的通道金鑰（指紋 {fingerprint(data['tunnel'])}）不是這台為 {name} 產生的"
                   f"（{'指紋 ' + fingerprint(mine) if mine else '這台沒有他的通道金鑰'}）：請把這台的申請碼"
                   "（選「再印一次」）交給臺北 IT，重新產生開通碼")
    if data["key"] != u["key"]:
        raise Fail(f"開通碼裡 {name} 的金鑰（指紋 {fingerprint(data['key'])}）和這台登記的（指紋 {fingerprint(u['key'])}）"
                   "不同：請把這台的申請碼（選「再印一次」）交給臺北 IT，重新產生開通碼")
    if data["server"] != t["server"]:
        raise Fail(f"開通碼的 GPU 伺服器（{data['server']}）和臺北碼的（{t['server']}）不同：請臺北 IT "
                   "核對 Switch、VM 選單中的 GPU VPN 位址，並重印代碼")
    if not t["first"] <= data["port"] <= t["last"]:
        raise Fail(f"開通碼的容器埠 {data['port']} 不在臺北碼的範圍 {t['first']}–{t['last']}：請臺北 IT 確認 Switch 和 VM 上的 "
                   "taipei-it.py 是同一版")
    entry = ENTRY_OFFSET + data["port"]
    other = next((n for n, x in users.items() if n != name and x.get("entry") == entry), None)
    if other:
        raise Fail(f"入口埠 {entry}（容器埠 {data['port']}）已經分給 {other}：{other} 已經不用了的話，先選「移除同事」移除 {other}")
    if not (u.get("entry") == entry and service_active(unit_of(name))) and not entry_free(entry):
        raise Fail(f"這台的 {entry} 埠已經有別的程式在用，{name} 的入口開不起來。請先停掉那個程式"
                   f"（sudo ss -ltnp 'sport = :{entry}' 可以看是哪個程式），再貼一次開通碼")
    say(f"開通 {name}：")
    say(f"  1. 通道 tp-tunnel@{name}：以帳號 {TUNNEL_USER} 用 {name} 的通道金鑰連到臺北 Switch，")
    say(f"     在這台的 {ENTRY_HOST}:{entry} 等連線，經 Switch 轉到 {data['server']}:{data['port']}（{name} 的容器）。")
    say(f"  2. 確認經 {ENTRY_HOST}:{entry} 收到的主機金鑰就是 {name} 的容器的（開通碼裡的），不是 Switch 或別的機器。")
    say(f"  3. 轉送帳號 tp-relay 登記 {name} 的金鑰：只能從東京 Claude Code 伺服器登入，只能轉送到 {ENTRY_HOST}:{entry}。")
    if not yes("執行？"):
        return
    tunnel_start(name, entry, t, data["port"])
    say(f"等通道連上（最多 {TUNNEL_WAIT} 秒）…")
    r = tunnel_wait(entry, data["hostkey"])
    if r == "ok":
        ok(f"經 {ENTRY_HOST}:{entry} 連到 {name} 的容器，主機金鑰和開通碼裡的相同")
        if relay_register(name, u["key"], f"{ENTRY_HOST}:{entry}"):
            u.update(port=data["port"], entry=entry, hostkey=data["hostkey"], user=data["user"])
            save_state(st)
            show_access(name, u)
            return
    else:
        tunnel_report(name, r, entry)
    # 沒有開通成功：通道回到原本的狀態（以前開通過就照舊，沒有的話停掉），和這台記錄的一致
    if u.get("entry"):
        tunnel_start(name, u["entry"], t, u["port"])
        say(f"{name} 的通道照原本的設定繼續執行（入口 {ENTRY_HOST}:{u['entry']}）。")
    else:
        tunnel_stop(name)
    if r != "ok":
        raise Fail(f"{name} 的入口沒有通到他的容器（上面有原因），所以沒有登記他的金鑰，也沒有產生連線碼。"
                   "處理好之後，再選「開通同事」貼上同一個開通碼")


def jp_show_user(st):
    users = st.get("users", {})
    name = pick_name(sorted(users), "誰的代碼")
    if not name:
        return
    u = users[name]
    if u.get("entry"):
        show_access(name, u)
    else:
        say(f"{name} 還沒開通，下面是要交給臺北 IT 的申請碼：")
        show_apply(name, u)


def jp_remove(st):
    users = st.setdefault("users", {})
    registered = {k["name"] for k in relay_keys()}
    name = pick_name(sorted(set(users) | registered), "要移除誰")
    if not name or not yes(f"移除 {name}？會停掉他的通道（他正在用的連線會中斷）、刪掉通道金鑰和轉送帳號的登記"):
        return
    tunnel_stop(name)
    for f in (f"{TUNNEL_DIR}/users/{name}.env", f"{TUNNEL_DIR}/keys/{name}"):
        if os.path.exists(P(f)):
            os.remove(P(f))
            say(f"  刪除 {f}")
            log(f"刪除 {f}")
    if name in registered:
        relay("remove", name)
    users.pop(name, None)
    save_state(st)
    ok(f"已移除 {name}：他的通道已經停掉，他經過這台連到容器的連線也跟著中斷了")
    say("  （上面提到的 pkill 不用執行：他的金鑰只能轉送到他的入口，入口已經關了）")
    say(f"也請臺北 IT 移除 {name}：Switch 上的 taipei-it.py 選「移除同事」（刪掉通道金鑰），VM 裡的選「移除同事」（停掉容器）。")


def jp_list(st):
    users = st.get("users", {})
    if not users:
        say("（還沒有登記任何人）")
        return
    reg = {k["name"]: k for k in relay_keys()}
    for name in sorted(users):
        u = users[name]
        if not u.get("entry"):
            state = "等臺北 IT 的開通碼"
        else:
            run_state = "執行中" if service_active(unit_of(name)) else "沒有在執行"
            state = f"入口 {ENTRY_HOST}:{u['entry']} → 容器埠 {u['port']}，通道{run_state}"
            if name not in reg:
                state += "，轉送帳號沒有登記"
        say(f"  {name:<16} {state}")


def jp_check(st):
    relay("check", check=False)
    t = st["taipei"]
    switch = f"{t['switch']}:{t['port']}"
    got = keyscan(t["switch"], t["port"], t["hostkey"].split()[0])
    if t["hostkey"] in got:
        ok(f"從這台連得到臺北 Switch（{switch}），主機金鑰和臺北碼裡的相同")
    elif got:
        warn(f"臺北 Switch（{switch}）回傳的主機金鑰和臺北碼裡的不同：通道會拒絕連線。請和臺北 IT 核對指紋")
    else:
        warn(f"從這台連不到臺北 Switch（{switch}）的 SSH：請臺北 IT 確認雲端防火牆開放了 {st['from']}")
    problems = []
    if read_text(P(f"{TUNNEL_DIR}/ssh_config")) != tunnel_conf_text(t):
        problems.append(f"{TUNNEL_DIR}/ssh_config 和臺北碼不一致")
    if read_text(P(f"{TUNNEL_DIR}/known_hosts")) != f"tp-switch {t['hostkey']}\n":
        problems.append(f"{TUNNEL_DIR}/known_hosts 裡的 Switch 主機金鑰和臺北碼裡的不同")
    if read_text(P(f"/etc/systemd/system/{TUNNEL_UNIT}")) != read_text(os.path.join(KIT, "tokyo", "systemd", TUNNEL_UNIT)):
        problems.append(f"/etc/systemd/system/{TUNNEL_UNIT} 和這份設定包裡的不同")
    if any(os.path.exists(P(f)) for f in OLD_PROXY_FILES):
        problems.append("上一版的本機轉送埠 tp-switch-proxy 還在（直接轉到臺北 Switch 的 SSH 埠）")
    for p in problems:
        warn(p)
    if problems and yes("重新寫入通道的設定（並移除上一版的轉送埠），再重新啟動每位同事的通道？"):
        remove_old_proxy(st)
        tunnel_setup(t)
        tunnels_restart(st)
        return
    reg = {k["name"]: k for k in relay_keys()}
    users = granted(st)
    retry = []
    for name, u in users:
        started = False
        env = f"TP_FORWARD={ENTRY_HOST}:{u['entry']}:{t['server']}:{u['port']}"
        if env not in (read_text(P(f"{TUNNEL_DIR}/users/{name}.env")) or "").splitlines() or not tunnel_pub(name):
            warn(f"{name}：通道的設定檔或通道金鑰不見了或不對")
            if yes(f"重新寫入 {name} 的通道設定並重新啟動？（通道金鑰不見了的話，要重新登記他）"):
                tunnel_key(name)
                tunnel_start(name, u["entry"], t, u["port"])
                started = True
        elif not service_active(unit_of(name)):
            warn(f"{name}：通道 {unit_of(name)} 沒有在執行")
            if yes(f"啟動 {name} 的通道？"):
                tunnel_start(name, u["entry"], t, u["port"])
                started = True
        r = tunnel_wait(u["entry"], u["hostkey"]) if started else tunnel_probe(u["entry"], u["hostkey"])
        if r == "ok":
            ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器（主機金鑰和開通碼裡的相同）")
        else:
            tunnel_report(name, r, u["entry"])
            if r != "wrong" and not started:
                retry.append((name, u))
        k = reg.get(name)
        if not k or k["key"] != u["key"] or k["dest"] != f"{ENTRY_HOST}:{u['entry']}":
            warn(f"{name} 在轉送帳號 tp-relay 的登記和這台記錄的不同：選「開通同事」再貼一次他的開通碼")
    # 通道會自己重試；但臺北 IT 改過 Switch 的登記時，要重新連線才會生效
    if retry and yes(f"重新啟動沒有通的通道（{'、'.join(n for n, _ in retry)}）再試一次？"
                     "（臺北那邊處理好了的話；臺北 IT 改過 Switch 的登記後，通道要重新連線才會生效）"):
        for name, u in retry:
            tunnel_start(name, u["entry"], t, u["port"])
        for name, u in retry:
            r = tunnel_wait(u["entry"], u["hostkey"])
            if r == "ok":
                ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器（主機金鑰和開通碼裡的相同）")
            else:
                tunnel_report(name, r, u["entry"])
    for name in sorted(set(reg) - {n for n, _ in users}):
        warn(f"轉送帳號登記了 {name}，但他沒有開通的通道：不用的話選「移除同事」移除")
    pending = sorted(n for n, u in st.get("users", {}).items() if not u.get("entry"))
    if pending:
        say("等臺北 IT 開通碼的同事：" + "、".join(pending))


def jp_claude_changed(st):
    v = ask("東京 Claude Code 伺服器的新 IP（多個用逗號分開，也可以寫網段）", st["claude"], check=check_from)
    if v == st["claude"]:
        say("沒有變更。")
        return
    say(f"轉送帳號 tp-relay 改成只能從 {v} 登入；已登記的同事會一起更新。")
    if not yes("執行？"):
        return
    relay_setup(v, [entry_range(st["taipei"])])
    st["claude"] = v
    save_state(st)


# ======================================================================
# 東京 Claude Code 伺服器
# ======================================================================
TOOLS = {"ssh": "openssh-client", "ssh-keygen": "openssh-client", "ssh-keyscan": "openssh-client", "rsync": "rsync"}
SITE_HEADER = "# 東京管理員用 tokyo-admin.py 寫入的設定碼；同事的 install-tp.py 會讀這個檔案。不要手動修改。\n"


def claude_role():
    begin("tokyo-claude", "東京管理員：東京 Claude Code 伺服器")
    if (os.path.exists(state_file("tokyo-jump")) or os.path.exists(P(TUNNEL_DIR))
            or any(os.path.exists(P(path)) for path in OLD_PROXY_FILES)):
        raise Fail("這台已有跳板通道設定；請在獨立的東京 Claude Code 伺服器安裝同事端")
    st = load_state()
    if st.get("site"):
        try:
            code_decode(st["site"], "SITE")
        except CodeError:
            # 舊版的設定碼裡有臺北 Switch（或跳板本機的轉送埠）：這一版只有東京跳板
            say("這一版的設定碼格式不同（裡面只有東京跳板）。請在東京跳板上用這一版的 tokyo-admin.py 產生新的設定碼，再貼上；")
            say(f"之後每位同事要拿東京管理員給的連線碼，再執行一次 {INSTALL}。")
            st.pop("site")
            st["done"] = [k for k in st["done"] if k != "site"]
            save_state(st)
    run_steps(st, [
        ("tools", "確認 ssh、rsync（tp 用它們連線和同步專案）", cl_tools),
        ("site", f"貼上設定碼，把同事用的 install-tp.py、tp 放到 {OPT}", cl_site),
    ])
    say(f"新增同事：請這位同事在這台用自己的帳號執行 {INSTALL}（不要加 sudo）。")
    menu_loop("東京 Claude Code 伺服器", [
        ("1", "貼上新的設定碼", lambda: cl_site(st, again=True)),
        ("2", f"更新 {OPT} 的檔案（換了新版設定包後）", lambda: cl_install(st)),
        ("3", "檢查（也從這台連到東京跳板試試）", lambda: cl_check(st)),
    ])


def cl_tools(st):
    missing = sorted({pkg for cmd, pkg in TOOLS.items() if not shutil.which(cmd)})
    if not missing:
        ok("ssh、ssh-keygen、ssh-keyscan、rsync 都有")
        return
    say(f"缺少套件：{'、'.join(missing)}")
    if not yes(f"安裝（apt-get install {' '.join(missing)}）？"):
        raise Stop("選擇先不安裝")
    apt_install(missing)


def cl_site(st, again=False):
    data = code_read("SITE", "貼上設定碼（還沒拿到就直接按 Enter，先離開）：")
    if not data:
        if again:
            return
        raise Stop("等設定碼：在東京跳板上執行 sudo python3 -I tokyo-admin.py jump 會產生")
    verify_hostkey(data["hop1"], data["hop1_port"], data["hop1_key"], "東京跳板",
                   "可能位址或埠寫錯，或東京跳板的防火牆不讓這台連過去。")
    st["site"] = code_encode("SITE", data)
    save_state(st)
    cl_install(st)


def user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def others_can_modify(path):
    """除了 root 和執行這個腳本的管理員，還有別的帳號能修改 path 嗎？回傳原因，沒有就回傳空字串。
    群組可寫入只在群組是擁有者自己的（Ubuntu 預設每個帳號一個同名群組、umask 002）時才不算。"""
    st = os.lstat(path)
    admins = {0, os.getuid()}
    if os.environ.get("SUDO_UID", "").isdigit():
        admins.add(int(os.environ["SUDO_UID"]))
    if stat.S_ISLNK(st.st_mode):
        return "是符號連結"
    if st.st_uid not in admins:
        return f"擁有者是 {user_name(st.st_uid)}"
    if st.st_mode & 0o002:
        return "所有帳號都能修改"
    if st.st_mode & 0o020:
        owner = user_name(st.st_uid)
        try:
            g = grp.getgrgid(st.st_gid)
        except KeyError:
            return f"群組 {st.st_gid} 能修改"
        others = (set(g.gr_mem) | {p.pw_name for p in pwd.getpwall() if p.pw_gid == st.st_gid}) - {owner}
        if others or g.gr_name != owner:
            return f"群組 {g.gr_name}" + (f"（{'、'.join(sorted(others))}）" if others else "") + " 能修改"
    return ""


def cl_install(st):
    src = os.path.join(KIT, "tokyo")
    for f in ("install-tp.py", "tp"):
        if not os.path.isfile(os.path.join(src, f)):
            raise Fail(f"找不到 {os.path.join(src, f)}：Claude Code 端需要 tokyo-admin.py、tokyo/install-tp.py 和 tokyo/tp")
    # 每位同事都會執行 /opt 裡的 tp、install-tp.py：設定包要是別人也能改，就可能被換掉
    bad = [f"{p}：{why}" for p in (KIT, src, os.path.join(src, "install-tp.py"), os.path.join(src, "tp"))
           if (why := others_can_modify(p))]
    if bad:
        raise Fail("設定包別的帳號也能修改，不能放給同事用：\n    " + "\n    ".join(bad)
                   + f"\n  請執行 sudo chown -R root:root {shlex.quote(KIT)} && sudo chmod -R go-w {shlex.quote(KIT)}"
                   "（或把設定包複製到只有管理員能修改的地方），再執行一次")
    existed = os.path.exists(P(f"{OPT}/site.code"))
    mkdir(OPT)
    new_files = [f for f in ("install-tp.py", "tp") if install_file(os.path.join(src, f), f"{OPT}/{f}", 0o755)]
    changed = write_file(f"{OPT}/site.code", SITE_HEADER + st["site"] + "\n")
    ok(f"{OPT} 準備好了")
    say(f"請同事在這台用自己的帳號執行（不要加 sudo）：{INSTALL}")
    what = "、".join((["設定碼"] if changed else []) + new_files)
    if existed and what:
        say(f"{what} 換了新版：已經安裝過的同事也要再執行一次上面的指令，才會用新的設定、"
            "新的 tp 指令和新的 Claude Code 規則（他們用的 tp 是安裝時複製過去的）。")


def cl_check(st):
    d = code_decode(st["site"], "SITE")[1]
    for f in ("install-tp.py", "tp"):
        cur, kit = P(f"{OPT}/{f}"), os.path.join(KIT, "tokyo", f)
        if not os.path.isfile(cur):
            warn(f"{OPT}/{f} 不見了：選 2 重新放")
        elif read_text(cur) != read_text(kit):
            warn(f"{OPT}/{f} 和這份設定包裡的不同：要換成這一版的話選 2")
        else:
            ok(f"{OPT}/{f}")
    if (read_text(P(f"{OPT}/site.code")) or "") != SITE_HEADER + st["site"] + "\n":
        warn(f"{OPT}/site.code 和最後貼上的設定碼不同：選 2 重新寫入")
    else:
        ok(f"{OPT}/site.code")
    got = keyscan(d["hop1"], d["hop1_port"], d["hop1_key"].split()[0])
    if d["hop1_key"] in got:
        ok(f"從這台連得到東京跳板（{d['hop1']}:{d['hop1_port']}），主機金鑰和設定碼裡的相同")
    elif got:
        warn(f"東京跳板（{d['hop1']}:{d['hop1_port']}）回傳的主機金鑰和設定碼裡的不同：請在東京跳板上再印一次設定碼核對")
    else:
        warn(f"從這台連不到東京跳板（{d['hop1']}:{d['hop1_port']}）的 SSH")


# ======================================================================

def detect_role():
    for r in ("jump", "claude"):
        if os.path.exists(state_file("tokyo-" + r)):
            return r
    c = choose("這台是哪一台？", [("1", ROLES_NAME["jump"]), ("2", ROLES_NAME["claude"])])
    return {"1": "jump", "2": "claude"}.get(c)


def main(argv):
    roles = {"jump": jump_role, "claude": claude_role}
    if len(argv) > 2 or (len(argv) == 2 and argv[1] not in roles):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    prepare_env()
    if not TEST and os.geteuid() != 0:
        print("請用 sudo 執行：sudo python3 -I tokyo-admin.py" + (f" {argv[1]}" if len(argv) == 2 else ""),
              file=sys.stderr)
        return 2
    role = argv[1] if len(argv) == 2 else detect_role()
    if role is None:
        return 0
    return wrap(roles[role])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
