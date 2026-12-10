#!/usr/bin/env python3
"""臺北 GPU（tp）安裝。每位同事在東京 Claude Code 伺服器上，用自己的帳號執行（不要加 sudo）：

  python3 /opt/tp-gpu/install-tp.py

第一次執行：產生專用的 SSH 金鑰 ~/.ssh/tp_gpu_ed25519，印出「同事碼」。把同事碼交給東京管理員；
東京管理員向臺北 IT 申請、開通後，會給你一個「連線碼」，再執行一次這個腳本貼上。接著腳本會寫好 SSH 設定
（~/.ssh/tp-gpu.conf）、測試連線，通過後安裝 tp 指令（~/.local/bin/tp）和給 Claude Code 的使用規則
（~/.claude/CLAUDE.md）。連不上時，會指出卡在哪裡、該找誰。

可以重複執行：金鑰不會重產，其他設定會更新成這一版。改動既有檔案前會留備份。
只用 Python 標準函式庫。
"""
import base64
import binascii
import hashlib
import ipaddress
import json
import os
import pwd
import re
import shutil
import signal
import socket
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


HERE = os.path.dirname(os.path.realpath(__file__))
AGAIN = f"python3 {os.path.join(HERE, 'install-tp.py')}"
HOME = os.path.expanduser("~")
SSH_DIR = os.path.join(HOME, ".ssh")
KEY = os.path.join(SSH_DIR, "tp_gpu_ed25519")
CONF = os.path.join(SSH_DIR, "tp-gpu.conf")
KNOWN = os.path.join(SSH_DIR, "tp-gpu.known_hosts")
CONFIG = os.path.join(SSH_DIR, "config")
STATE = os.path.join(SSH_DIR, "tp-gpu.json")
BIN_DIR = os.path.join(HOME, ".local", "bin")
CLAUDE_MD = os.path.join(HOME, ".claude", "CLAUDE.md")
BEGIN_MARK = "<!-- >>> tp-gpu >>> -->"
END_MARK = "<!-- <<< tp-gpu <<< -->"
PATH_MARK = "# tp-gpu: PATH"

try:
    _PW = pwd.getpwuid(os.getuid())
except KeyError:
    _PW = None
# ssh 把設定檔裡的 ~ 展開成帳號的家目錄（不看 $HOME）。$HOME 不是帳號的家目錄時（例如測試），改寫完整路徑。
SAME_HOME = _PW is not None and os.path.realpath(_PW.pw_dir) == os.path.realpath(HOME)

# 給 Claude Code 的規則（使用者層 CLAUDE.md，所有專案都適用）
CLAUDE_BLOCK = """\
<!-- >>> tp-gpu >>> -->
<!-- 這一段由 install-tp.py 管理：重新執行時會整段換成新版。要補充規則，請寫在這一段的外面。 -->
## 臺北 GPU 容器（tp 指令）

這台東京 Claude Code 伺服器可以用 `tp` 把目前的專案同步到臺北總公司的 GPU 容器上執行（經東京跳板的通道、臺北 Switch 轉送；容器與公司內網、網際網路隔離）。

何時使用
- 需要 GPU 或長時間運算（模型訓練、大量資料處理、耗時的實驗）時用 `tp`；讀程式碼、改檔案、幾秒鐘就跑完的測試留在這台伺服器。
- 使用者說「用臺北 GPU」「丟到臺北跑」時就用 `tp`。
- 專案的 CLAUDE.md 指定了在哪裡處理（例如全部在東京、全部在臺北）時，照專案的規定，不用上面的判斷。

第一次在某個專案使用：一定要先得到使用者同意
- 先執行 `tp info`（不會傳任何東西）：它列出會同步哪個資料夾、到容器的哪裡、多少檔案、多大、最大的檔案、檔名像機密的檔案。
- 把這些告訴使用者，問可不可以同步到臺北。使用者同意後才執行 `tp sync`，不要自己決定。有不該傳的檔案時，請使用者決定要不要寫進專案根目錄的 `.tpignore`。
- 還沒 `tp sync` 過的資料夾，`tp run`、`tp bg`、`tp push` 等指令會拒絕，並提示這一步。
- 同步的資料夾不對（例如不是 git 專案、卻在子資料夾執行）時，請使用者在正確的專案根目錄建立 `.tp-project` 檔。`tp` 說容器裡的目錄已經是另一個資料夾在用時，把訊息裡的兩種處理方式告訴使用者，讓使用者選。

怎麼用
- 短指令（約 1 分鐘內結束）：`tp run "<指令>"`，指令整段加引號，例如 `tp run "python eval.py --split val"`。
- 長任務：`tp bg <名稱> "<指令>"`，會立刻返回；之後用 `tp log <名稱> [行數]` 看輸出、`tp ps` 看狀態和 GPU 使用量、`tp kill <名稱>` 停止。長任務不要用 `tp run` 等它跑完，會碰到指令逾時。
- `tp run`、`tp bg` 會先把專案同步過去（以這裡為準：容器裡的同名檔案會被覆蓋），然後在容器裡對應目前子資料夾的位置執行。程式一律改這裡的檔案，不要在容器裡改。`tp sh "<指令>"` 不同步，直接在容器執行（看檔案、查環境用）。
- 背景任務在跑的時候執行 `tp run`、`tp bg`，改過的檔案會同步過去，正在跑的任務之後讀到的就是新的版本。
- 不會自動同步：任何一層的 `.git .venv __pycache__ .claude`、機密檔案（`.env`、`*.pem`、`id_rsa*` 等）、專案根目錄的 `data/ outputs/ runs/ checkpoints/ wandb/ venv/`，以及 `.tpignore` 列出的路徑。需要時用 `tp push <路徑>` 傳上去；傳資料前先問使用者。
- 結果寫到專案的 `outputs/`，模型權重寫到 `checkpoints/`。`tp pull` 只能拉這些不會同步的路徑；只拉需要的檔案（例如 `tp pull outputs/metrics.json`），不要整批拉回模型權重。超過 1 GB 會被拒絕，使用者同意了才加 `--big`。
- 在這裡刪掉或改名的檔案，舊檔還留在容器裡，程式可能誤用到。`tp prune` 會列出這些檔案；使用者確認後才執行 `tp prune --yes`。
- IT 核准的資料集（如果有）在容器的 `/data`，唯讀。

限制
- GPU 只有一張（RTX 4090，24 GB），所有同事共用，容器的磁碟也是。跑大任務前先 `tp ps` 看 GPU 使用量；GPU 被別人的任務佔用、顯示記憶體不足（CUDA out of memory）時，告訴使用者，不要一直重試。
- 只停止這次對話裡自己啟動的背景任務；其他任務要停之前先問使用者。
- 容器不能上網：`pip install`、下載資料集或預訓練權重都會失敗。缺套件時請使用者找臺北 IT 加進映像。
- 指令輸出會進到對話裡：只印摘要（指標、形狀、少量樣本），不要把整份資料印出來。
- `tp` 的結束碼 255 一定是連不上（在容器裡執行的指令自己的 255 會回報成 254）：可以自己執行一次 `tp up` 重新連線（只用金鑰，不需要人輸入）；還是失敗就停下來，把 `tp up` 的訊息告訴使用者。不要修改 SSH 設定，也不要重產金鑰。
- 執行時直接寫 `tp …`：不要先檢查 `tp` 在不在（例如 `command -v tp ||`），不要在前面加環境變數，也不要寫完整路徑，不然使用者允許過的 `tp` 指令還會再問一次。只有出現 `tp: command not found`（zsh 是 `command not found: tp`）時，才改用 `~/.local/bin/tp`。
<!-- <<< tp-gpu <<< -->
"""


class Stop(Exception):
    """先停在這裡（等連線碼等）：之後再執行一次。"""


class Fail(Exception):
    """失敗：修正後再執行一次。"""


def say(msg=""):
    print(msg, flush=True)


def ok(msg):
    say("✓ " + msg)


def warn(msg):
    say("！" + msg)


def ask(prompt, default=None, check=None):
    while True:
        shown = f"{prompt} [{default}]：" if default else f"{prompt}："
        try:
            v = input(shown).strip()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        v = v or default or ""
        if not v:
            say("  不能是空的")
            continue
        err = check(v) if check else None
        if err:
            say("  " + err)
            continue
        return v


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
        say("  請輸入 " + "、".join(keys) + "，或直接按 Enter")


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def put(path, text, mode=0o600, backup=None):
    """寫入自己的檔案（原子替換）。內容沒變就不動，回傳是否有改。backup：改動前把舊檔複製成 path+backup。"""
    old = read(path)
    if old == text:
        os.chmod(path, mode)
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if old is not None and backup:
        shutil.copy2(path, path + backup)
    tmp = path + ".tp-new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return True


def rewrite(path, text):
    """改寫使用者自己的設定檔（~/.ssh/config、CLAUDE.md）：直接寫入，保留權限，也保留符號連結。"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def cfg_path(rel):
    """寫進 SSH 設定的路徑。"""
    if SAME_HOME:
        return "~/" + rel
    p = os.path.join(HOME, rel)
    return f'"{p}"' if re.search(r"\s", p) else p


def load_state():
    text = read(STATE)
    try:
        st = json.loads(text) if text else {}
    except ValueError:
        warn(f"{STATE} 壞了，重新開始（金鑰不受影響）")
        st = {}
    return st if isinstance(st, dict) else {}


def save_state(st):
    put(STATE, json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


# ---- 設定碼、名稱、金鑰 ----

def check_tools():
    missing = [c for c in ("ssh", "ssh-keygen", "rsync") if not shutil.which(c)]
    if missing:
        raise Fail(f"這台找不到 {'、'.join(missing)}：請東京管理員安裝（在這台執行 sudo python3 -I tokyo-admin.py claude）")
    if not os.path.isfile(os.path.join(HERE, "tp")):
        raise Fail(f"找不到 {os.path.join(HERE, 'tp')}：請東京管理員在這台再執行一次 tokyo-admin.py claude")


def load_site(st):
    """設定碼：東京管理員放在 install-tp.py 旁邊的 site.code；沒有的話請使用者貼上。"""
    path = os.path.join(HERE, "site.code")
    text = read(path)
    if text is not None:
        body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        try:
            site = code_decode(body, "SITE")[1]
        except CodeError as e:
            raise Fail(f"{path} 有問題：{e}。請東京管理員在這台重新貼上設定碼（tokyo-admin.py claude）") from None
        if "site" in st and st["site"] != code_encode("SITE", site):
            st["site"] = code_encode("SITE", site)
            save_state(st)
        return site
    if st.get("site"):
        try:
            return code_decode(st["site"], "SITE")[1]
        except CodeError:
            st.pop("site")
            save_state(st)
    say(f"找不到 {path}（東京管理員用 tokyo-admin.py 放在這裡的設定碼），也可以直接貼上東京管理員給你的設定碼。")
    d = code_read("SITE", "貼上設定碼（直接按 Enter 離開）：")
    if not d:
        raise Stop("請東京管理員在這台執行 sudo python3 -I tokyo-admin.py claude，或給你設定碼")
    st["site"] = code_encode("SITE", d)
    save_state(st)
    return d


def get_name(st):
    if valid_name(st.get("name")):
        return st["name"]
    login = _PW.pw_name if _PW else ""
    say("登記用的名稱：東京管理員和臺北 IT 用它辨認你（通常用你的帳號）。")
    st["name"] = ask("登記用的名稱（英數字和 . _ -，最多 32 個字元）", login if valid_name(login) else None,
                     check=lambda v: None if valid_name(v) else "只能用英數字和 . _ -，最多 32 個字元，不能以 . 或 - 開頭")
    save_state(st)
    return st["name"]


def ensure_key():
    os.makedirs(SSH_DIR, exist_ok=True)
    os.chmod(SSH_DIR, 0o700)
    if os.path.exists(KEY):
        ok(f"沿用已有的金鑰 {KEY}")
    else:
        who = f"{_PW.pw_name if _PW else os.getuid()}@{socket.gethostname().split('.')[0]}"
        r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"tp-gpu {who}", "-f", KEY])
        if r.returncode != 0:
            raise Fail("ssh-keygen 失敗")
        ok(f"產生金鑰 {KEY}（沒有密碼：Claude Code 斷線後要能自己重連；這把金鑰只能經東京跳板轉送到你的容器）")
    if not os.path.exists(KEY + ".pub"):
        r = subprocess.run(["ssh-keygen", "-y", "-f", KEY], stdout=subprocess.PIPE, text=True)
        if r.returncode != 0:
            raise Fail(f"讀不出 {KEY} 的公開金鑰")
        put(KEY + ".pub", r.stdout, 0o644)
    try:
        return ssh_key(read(KEY + ".pub") or "")
    except ValueError as e:
        raise Fail(f"{KEY}.pub 不能用（{e}）：請把 {KEY} 和 {KEY}.pub 改名備份後再執行一次，會產生新的金鑰") from None


def show_user_code(name, pub, again=False):
    code_show("USER", {"name": name, "key": pub}, "東京管理員")
    if again:
        say("（這是之前印過的同一個同事碼；已經交出去的話，不用再給。）")
        return
    say("把上面的同事碼交給東京管理員（Email、聊天軟體都可以：裡面只有名稱和公開金鑰；"
        f"{KEY} 是私鑰，不要給任何人）。")
    say("東京管理員會向臺北 IT 申請；臺北 IT 建好你的容器、東京管理員開通你的入口後，會給你一個連線碼。")


def read_access(name, pub):
    d = code_read("ACCESS", "貼上連線碼（還沒拿到就直接按 Enter，先離開）：")
    if not d:
        return None
    if d["key"] != pub:
        raise Fail(f"這個連線碼是給另一把金鑰的（連線碼裡的指紋 {fingerprint(d['key'])}，你的金鑰 {fingerprint(pub)}）。"
                   "換過金鑰的話，請把新的同事碼交給東京管理員重新登記")
    if d["name"] != name:
        warn(f"連線碼上的名稱是 {d['name']}，你登記的名稱是 {name}（金鑰相同，仍然可以用）")
    return d


# ---- SSH 設定 ----

def ssh_conf_text(site, acc):
    key, known = cfg_path(".ssh/tp_gpu_ed25519"), cfg_path(".ssh/tp-gpu.known_hosts")
    lines = [
        "# 由 install-tp.py 產生；重新執行 install-tp.py 會覆寫這個檔案。",
        "# 臺北 GPU 容器：ssh tp-gpu。路線：東京跳板 → 你的入口（東京跳板上的通道）→ 臺北 Switch → 你的容器。",
        f"# 東京跳板用 tp_gpu_ed25519 登入轉送帳號 {site['user']}（不能開 shell，只能轉送到你的入口）。",
        f"# 終點的 127.0.0.1:{acc['port']} 是東京跳板上你的入口（在跳板上解讀）：跳板上的通道服務連到臺北 Switch，",
        "# 由 Switch 轉到你的容器。臺北 Switch 的位址和主機金鑰只在東京跳板上，由跳板核對。",
        "# 東京跳板和你的容器的主機金鑰來自設定碼、連線碼，寫在 tp-gpu.known_hosts，不符合就不連線。",
        "# 這個檔案 Include 在 ~/.ssh/config 的最前面：ssh 的每個設定以先讀到的為準，所以下面寫了的項目，",
        "# ~/.ssh/config 裡其他的 Host * 設定都改不了（例如 ProxyCommand、RemoteCommand、RequestTTY、ssh-agent）。",
    ]
    # 只用這一把金鑰、不經過 ssh-agent：轉送帳號一次連線只能試一把金鑰（sshd 設了 MaxAuthTries 1）
    pin = [f"  IdentityFile {key}", "  IdentitiesOnly yes", "  IdentityAgent none", "  AddKeysToAgent no",
           "  PubkeyAuthentication yes", "  PreferredAuthentications publickey", "  BatchMode yes",
           "  GlobalKnownHostsFile /dev/null", "  UpdateHostKeys no", "  CheckHostIP no", "  CanonicalizeHostname no",
           "  ForwardAgent no", "  ForwardX11 no", "  ClearAllForwardings yes", "  PermitLocalCommand no",
           "  RemoteCommand none"]
    lines += ["", "# 東京跳板", "Host tp-hop1",
              f"  HostName {site['hop1']}", f"  Port {site['hop1_port']}", f"  User {site['user']}",
              "  HostKeyAlias tp-hop1", f"  UserKnownHostsFile {known}", "  StrictHostKeyChecking yes",
              "  ProxyJump none", "  ProxyCommand none",
              *pin, "  RequestTTY no", "  ControlMaster no", "  ControlPath none", "  LogLevel ERROR",
              "  ServerAliveInterval 15", "  ServerAliveCountMax 4", "  ConnectTimeout 15"]
    lines += [
        "", f"# 終點：你的容器（經東京跳板上你的入口 127.0.0.1:{acc['port']}）", "Host tp-gpu",
        "  HostName 127.0.0.1", f"  Port {acc['port']}", f"  User {acc['user']}", "  ProxyJump tp-hop1",
        "  HostKeyAlias tp-gpu", f"  UserKnownHostsFile {known}", "  StrictHostKeyChecking yes",
        "  # 不把這台伺服器的 ssh-agent、X11、連接埠轉送給容器（容器端也全部關閉）",
        *pin, "  RequestTTY auto",
        "  ControlMaster auto", f"  ControlPath {cfg_path('.ssh/cm-%C')}", "  ControlPersist 8h",
        "  ServerAliveInterval 15", "  ServerAliveCountMax 4", "  ConnectTimeout 30",
    ]
    return "\n".join(lines) + "\n"


def has_old_switch_route(path):
    # 舊版把 Switch 作為獨立的 tp-hop2 主機，也可能在 ProxyJump 中引用它。
    return bool(re.search(r"^[ \t]*(?:Host|ProxyJump|HostKeyAlias)[\s=]+[^#\r\n]*\btp-hop2\b",
                          read(path) or "", re.I | re.M))


def check_old_ssh_files():
    paths = [p for p in (CONF + ".bak", CONFIG, CONFIG + ".bak-tp-gpu") if has_old_switch_route(p)]
    if paths:
        raise Fail("同事帳號仍可從這些 SSH 檔案讀到舊版 Switch 路線：" + "、".join(paths)
                   + "。請由管理員將舊路線或備份移至此帳號無權讀取的位置，再重跑安裝。")


def setup_ssh(site, acc):
    # 這個檔案可由代碼重建。升級舊路線時不要把 Switch 位址複製到同事可讀的備份。
    backup = None if has_old_switch_route(CONF) else ".bak"
    if put(CONF, ssh_conf_text(site, acc), backup=backup):
        ok(f"寫入 {CONF}")
    else:
        ok(f"{CONF} 沒有變動")
    mine = {"tp-hop1": site["hop1_key"], "tp-gpu": acc["hostkey"]}
    ours = set(mine) | {"tp-hop2"}      # tp-hop2：舊版的臺北 Switch，這一版不用，刪掉
    keep = [line for line in (read(KNOWN) or "").splitlines() if line.split()[:1] and line.split()[0] not in ours]
    if put(KNOWN, "\n".join(keep + [f"{h} {k}" for h, k in mine.items()]) + "\n"):
        ok(f"把東京跳板和你的容器的主機金鑰寫進 {KNOWN}")
    else:
        ok(f"{KNOWN} 沒有變動")
    include = f"Include {cfg_path('.ssh/tp-gpu.conf')}"
    old = read(CONFIG)
    if old is not None and include in old.splitlines():
        ok("~/.ssh/config 已經有 Include")
    elif old is not None:
        shutil.copy2(CONFIG, CONFIG + ".bak-tp-gpu")
        rewrite(CONFIG, include + "\n\n" + old)
        ok(f"在 ~/.ssh/config 開頭加上「{include}」（原檔備份在 {CONFIG}.bak-tp-gpu）")
    else:
        put(CONFIG, include + "\n")
        ok("建立 ~/.ssh/config")


# ---- 連線測試 ----

def ssh_run(args, timeout, own_conf=True):
    """執行 ssh，不共用連線。own_conf：只用 tp-gpu.conf；否則和 tp 一樣讀 ~/.ssh/config。
    回傳 (結束碼, stdout bytes, stderr 文字)；逾時的結束碼是 None。"""
    cmd = ["ssh", *(["-F", CONF] if own_conf else []), "-o", "ControlMaster=no", "-o", "ControlPath=none", *args]
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)       # 連同 ProxyJump 啟動的 ssh 一起結束
        except ProcessLookupError:
            pass
        out, err = p.communicate()
        rc = None
        err += b"\n(timed out)"
    return rc, out, err.decode(errors="replace")


def ssh_msg(err):
    lines = [x for x in err.splitlines() if x.strip() and not x.startswith("Warning: Permanently added")]
    return " ".join(lines[-3:])


def kind_of(err):
    # ssh 什麼都沒說（連線被收下後就沒有回應、或被默默關掉；逾時也算）：轉送的這一站收下了連線，但下一站沒有回應
    if not ssh_msg(err.replace("(timed out)", "")):
        return "silent"
    if "Host key verification failed" in err or "REMOTE HOST IDENTIFICATION" in err or "HOST KEY" in err:
        return "hostkey"
    # 兩站的轉送帳號設了 MaxAuthTries 1：金鑰不被接受時，ssh 印的是 Too many authentication failures
    if "Permission denied" in err or "Too many authentication failures" in err:
        return "denied"
    if "administratively prohibited" in err:
        return "prohibited"
    if "connect failed" in err:
        return "connect"
    if re.search(r"timed out|Connection refused|No route|Could not resolve|Network is unreachable", err):
        return "unreachable"
    return "other"


def explain(where, kind, site, acc):
    """依卡住的地方和 ssh 的錯誤，說明原因和該找誰。where：hop1（東京跳板到你的入口）或 box（你的容器）。"""
    entry = f"127.0.0.1:{acc['port']}"
    msgs = {
        ("hop1", "denied"): "東京跳板不接受你的金鑰：東京管理員還沒開通你、開通後又移除了，或轉送帳號設定的 Claude Code 伺服器 IP "
                            "不對。請問東京管理員（tokyo-admin.py 選「檢查設定」）。",
        ("hop1", "prohibited"): f"東京跳板不肯轉送到你的入口（{entry}）：跳板登記的入口和你的連線碼不同。"
                                "請東京管理員再給你一次連線碼（tokyo-admin.py 選「再印一次某位同事的申請碼或連線碼」）。",
        ("hop1", "connect"): f"東京跳板上你的入口（{entry}）沒有在等連線：你的通道沒有在執行，或連不上臺北 Switch。"
                             "請東京管理員在跳板上執行 tokyo-admin.py，選「檢查設定」（會指出原因）。",
        ("hop1", "silent"): "東京跳板上你的通道收下了連線，但臺北那邊沒有回應：臺北 Switch 不肯轉送，或連不到你的容器"
                            "（VPN、GPU 伺服器、VM、容器）。請東京管理員在跳板上執行 tokyo-admin.py，選「檢查設定」"
                            "（會指出是哪一段，需要時再找臺北 IT）。",
        ("hop1", "hostkey"): "東京跳板的主機金鑰和設定碼裡的不同：可能跳板重新安裝過，或連到了別台。請問東京管理員，"
                             "不要自己刪 known_hosts。",
        ("hop1", "unreachable"): f"連不到東京跳板（{site['hop1']}:{site['hop1_port']}）：網路不通、位址不對，或它的 SSH 沒開。"
                                 "請問東京管理員。",
        ("hop1", "other"): "東京跳板轉送失敗。請把上面 ssh 的訊息交給東京管理員。",
        ("box", "denied"): "你的容器不接受你的金鑰：容器裡沒有你的公開金鑰，或帳號不對。請東京管理員向臺北 IT 確認"
                           "（VM 裡的 taipei-it.py 選「列出同事和容器」）。",
        ("box", "hostkey"): "經你的入口收到的主機金鑰和連線碼裡的不同，所以沒有連線：可能你的容器重建過，或入口接到了別的地方。"
                            "請東京管理員在跳板上選「檢查設定」；容器重建過的話，東京管理員會給你新的連線碼，"
                            "選「貼上新的連線碼」。不要自己刪 known_hosts。",
    }
    return msgs.get((where, kind)) or "連到你的容器時失敗。請把上面 ssh 的訊息交給東京管理員。"


def probe(hop, target):
    """經 hop 用 ssh -W 連到 target：收到對方的 SSH 版本字串，就表示到 target 為止都正常。"""
    rc, out, err = ssh_run(["-o", "LogLevel=INFO", "-W", target, hop], timeout=45)
    return out.startswith(b"SSH-"), err


def connection_test(site, acc):
    say()
    say("測試連線（經東京跳板、你的入口連到你的容器）…")
    rc, out, err = ssh_run(["tp-gpu", "true"], timeout=90)
    if rc == 0:
        ok("連上你的容器了")
        rc, out, _ = ssh_run(["tp-gpu", "nvidia-smi -L"], timeout=60)
        gpus = [x for x in out.decode(errors="replace").splitlines() if x.startswith("GPU")]
        if rc == 0 and gpus:
            ok("看得到 GPU：" + "；".join(gpus))
        else:
            warn("連得上容器，但看不到 GPU（nvidia-smi -L 失敗）：tp 仍然可以用，但只有 CPU。請東京管理員轉告臺北 IT 檢查 VM 的驅動。")
        check_include(acc)
        return True
    say("✗ 連不上。逐段檢查：")
    entry = f"127.0.0.1:{acc['port']}"
    good, perr = probe("tp-hop1", entry)
    if not good:
        msg = ssh_msg(perr)
        say(f"  ✗ 東京跳板：轉不到你的入口（{entry}，在東京跳板上）。" + (f"ssh 的訊息：{msg}" if msg else "ssh 沒有說原因。"))
        say("    → " + explain("hop1", kind_of(perr), site, acc))
        return False
    say(f"  ✓ 東京跳板 → 你的入口（{entry}）→ 臺北：收到 SSH 回應")
    msg = ssh_msg(err)
    rc2, _, err2 = ssh_run(["tp-gpu", "true"], timeout=90)
    if rc2 == 0:
        ok("你的容器可以登入了（剛才可能只是暫時斷線）")
        return connection_test(site, acc)
    say("  ✗ 你的容器：前面都正常，但容器不讓你登入。"
        + (f"ssh 的訊息：{ssh_msg(err2) or msg}" if (ssh_msg(err2) or msg) else ""))
    say("    → " + explain("box", kind_of(err2 or err), site, acc))
    return False


def check_include(acc):
    """確認 ~/.ssh/config 的 Include 生效：tp 用的是一般的 ssh tp-gpu。"""
    if not SAME_HOME:
        return
    r = subprocess.run(["ssh", "-G", "tp-gpu"], capture_output=True, text=True)
    got = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        got.setdefault(k, v)
    want = {"hostname": "127.0.0.1", "port": str(acc["port"]), "user": acc["user"], "proxyjump": "tp-hop1"}
    bad = [k for k, v in want.items() if got.get(k) != v]
    if r.returncode != 0 or bad:
        warn("ssh tp-gpu 沒有用到 ~/.ssh/tp-gpu.conf 的設定（" + "、".join(bad or ["ssh -G 失敗"]) + " 不同）："
             "請確認 ~/.ssh/config 第一行是 Include ~/.ssh/tp-gpu.conf，前面沒有其他 Host 或 Match 設定")
        return
    rc, _, err = ssh_run(["tp-gpu", "true"], timeout=90, own_conf=False)
    if rc == 0:
        ok("用 ~/.ssh/config 也連得上（tp 指令就是這樣連的）")
    else:
        warn("只用 tp-gpu.conf 連得上，但經過 ~/.ssh/config 連不上（tp 指令就是這樣連的）"
             + (f"：{ssh_msg(err)}" if ssh_msg(err) else "")
             + "。請確認 ~/.ssh/config 第一行是 Include ~/.ssh/tp-gpu.conf，前面沒有其他 Host 或 Match 設定")


# ---- tp、PATH、CLAUDE.md ----

def install_tp():
    os.makedirs(BIN_DIR, exist_ok=True)
    with open(os.path.join(HERE, "tp"), encoding="utf-8") as f:
        text = f.read()
    dst = os.path.join(BIN_DIR, "tp")
    if put(dst, text, 0o755):
        ok(f"安裝 tp 到 {dst}")
    else:
        ok(f"{dst} 已經是這一版")


def ensure_path():
    """~/.local/bin 不在 PATH 裡時，加到登入時讀的檔案。回傳是否剛加上（要重新登入才生效）。"""
    if BIN_DIR in os.environ.get("PATH", "").split(os.pathsep):
        return False
    if os.environ.get("SHELL", "").endswith("/zsh"):
        rc = os.path.join(HOME, ".zshrc")
    else:      # bash 登入時依序找 ~/.bash_profile、~/.bash_login、~/.profile，只讀第一個
        rc = next((os.path.join(HOME, f) for f in (".bash_profile", ".bash_login")
                   if os.path.isfile(os.path.join(HOME, f))), os.path.join(HOME, ".profile"))
    if PATH_MARK in (read(rc) or ""):
        ok(f"{rc} 已經有 PATH 設定")
    else:
        with open(rc, "a", encoding="utf-8") as f:
            f.write(f'\nexport PATH="$HOME/.local/bin:$PATH"  {PATH_MARK}\n')
        ok(f"在 {rc} 加上 PATH")
    return True


def ensure_claude_md():
    """使用者層的 CLAUDE.md：已經有 tp-gpu 區塊就整段換成這一版（區塊外的內容不動），沒有就加在最後。"""
    os.makedirs(os.path.dirname(CLAUDE_MD), exist_ok=True)
    old = read(CLAUDE_MD)
    lines = (old or "").splitlines()
    begins = [i for i, line in enumerate(lines) if line.strip() == BEGIN_MARK]
    ends = [i for i, line in enumerate(lines) if line.strip() == END_MARK]
    if begins or ends:
        if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
            raise Fail(f"{CLAUDE_MD} 裡的 tp-gpu 區塊不完整或不只一個（「{BEGIN_MARK}」和「{END_MARK}」要各有一行、"
                       "依序出現）：請手動刪掉舊的 tp-gpu 區塊後再執行一次")
        new = "\n".join(lines[:begins[0]] + CLAUDE_BLOCK.splitlines() + lines[ends[0] + 1:]) + "\n"
        if new == old:
            ok(f"{CLAUDE_MD} 的 tp-gpu 規則沒有變動")
        else:
            bak = f"{CLAUDE_MD}.bak-tp-gpu-{time.strftime('%Y%m%d-%H%M%S')}"
            shutil.copy2(CLAUDE_MD, bak)
            rewrite(CLAUDE_MD, new)
            ok(f"更新 {CLAUDE_MD} 的 tp-gpu 規則（原檔備份在 {bak}）")
    elif old:
        rewrite(CLAUDE_MD, old + ("" if old.endswith("\n") else "\n") + "\n" + CLAUDE_BLOCK)
        ok(f"在 {CLAUDE_MD} 加上 tp-gpu 規則")
    elif old is not None:
        rewrite(CLAUDE_MD, CLAUDE_BLOCK)
        ok(f"在 {CLAUDE_MD} 加上 tp-gpu 規則")
    else:
        put(CLAUDE_MD, CLAUDE_BLOCK)
        ok(f"在 {CLAUDE_MD} 加上 tp-gpu 規則")


# ---- 主流程 ----

def install():
    say("==== 臺北 GPU（tp）安裝 ====")
    check_tools()
    check_old_ssh_files()
    st = load_state()
    site = load_site(st)
    say(f"連線路線：這台伺服器 → 東京跳板（{site['hop1']}）→ 你的入口（東京跳板上的通道）→ 臺北 Switch → 你的容器")
    say()
    name = get_name(st)
    pub = ensure_key()
    if "grant" in st:
        # 舊版：開通碼由臺北 IT 直接給同事，路線經過臺北 Switch 的 SSH。這一版由東京管理員給連線碼
        warn("這一版改成用東京管理員給的連線碼（你的 SSH 設定裡不再有臺北 Switch）：之前的開通碼不能用了。")
        for k in ("grant", "done", "shown"):
            st.pop(k, None)
        save_state(st)
    acc = st.get("access")
    if acc is not None and not (isinstance(acc, dict) and set(acc) == set(CODE_FIELDS["ACCESS"])
                                and all(CODE_FIELDS["ACCESS"][k](acc[k]) for k in acc) and acc["key"] == pub):
        warn("你的金鑰和之前開通的不同（或記錄壞了），之前的連線碼不能用了：要用新的同事碼重新登記。")
        acc = None
        st.pop("access", None)
        st.pop("done", None)
        save_state(st)
    if not acc:
        show_user_code(name, pub, again=st.get("shown") == pub)
        st["shown"] = pub
        save_state(st)
        acc = read_access(name, pub)
        if not acc:
            raise Stop("拿到東京管理員的連線碼後")
        st["access"] = acc
        save_state(st)
    say()
    setup_ssh(site, acc)
    while not connection_test(site, acc):
        c = choose("連線測試沒有通過。要做什麼？（直接按 Enter 離開，處理好之後再執行一次）",
                   [("1", "再測一次（對方說處理好了）"), ("2", "貼上新的連線碼"), ("3", "再印一次同事碼")])
        if c == "q":
            raise Stop("連線處理好之後")
        if c == "2":
            try:
                a = read_access(name, pub)
            except Fail as e:
                say(f"✗ {e}")
                continue
            if a:
                acc = st["access"] = a
                save_state(st)
                setup_ssh(site, acc)
        elif c == "3":
            show_user_code(name, pub, again=True)
    say()
    install_tp()
    new_path = ensure_path()
    ensure_claude_md()
    st["done"] = True
    save_state(st)
    say()
    say("==== 完成 ====")
    say("1. 進到任一個專案資料夾執行：tp ps   → 看得到 GPU 就成功了")
    say("2. 重新開啟 Claude Code，跟它說「用臺北 GPU 跑」。第一次在某個專案使用時，它會先執行 tp info，")
    say("   告訴你會把哪個資料夾同步到臺北，你同意後才執行 tp sync。")
    say("3. Claude 第一次執行各個 tp 指令時會問你是否允許。tp sync、tp push 會把檔案傳到臺北，請看清楚再允許；")
    say("   tp run、tp bg、tp log、tp ps 等可以選「不再詢問」（只對那個專案有效）。")
    say("   要所有專案都不用問：在 Claude Code 輸入 /permissions，把 Bash(tp run:*)、Bash(tp bg:*)、Bash(tp log:*)、")
    say("   Bash(tp ps)、Bash(tp info) 加到使用者設定（User settings）。不建議加 Bash(tp:*)：那樣 tp sync 也不會再問。")
    if new_path:
        say()
        say(f"※ 目前的 PATH 還沒有 {BIN_DIR}：重新登入（或開新的終端機）後 tp 指令才找得到；"
            f"在那之前可以用 {os.path.join(BIN_DIR, 'tp')}。")
    say(f"之後東京管理員換了設定碼，或給你新的連線碼時，再執行一次：{AGAIN}")


def main(argv):
    if len(argv) > 1:
        print("\n\n".join(__doc__.split("\n\n")[:2]), file=sys.stderr)
        return 2
    if os.geteuid() == 0:
        print(f"請用你自己的帳號執行，不要加 sudo：{AGAIN}", file=sys.stderr)
        return 2
    os.umask(0o077)
    try:
        install()
        return 0
    except Stop as e:
        say()
        say(f"先停在這裡。{e}，再執行一次：{AGAIN}")
        return 3
    except Fail as e:
        say()
        say(f"✗ {e}")
        return 1
    except KeyboardInterrupt:
        say()
        say(f"已中斷。之後再執行一次：{AGAIN}")
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv))
