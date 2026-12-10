# 臺北 GPU 隔離環境：技術說明（審核、手動做法、測試）

臺北 IT 平常的操作請看 `手冊-臺北IT.md`，這份不用從頭讀。這裡是審核用的完整說明、腳本每一步的手動做法、驗收項目和測試結果；腳本的訊息提到的章節（例如「版本要求」）也在這裡。

## 目的

東京分公司的同事在東京的 Claude Code 伺服器上使用 Claude Code。需要 GPU 的運算，由 `tp` 指令把專案同步到臺北 GPU 伺服器上執行。

- Claude Code 不裝在任何一台臺北的機器上：Switch、GPU 伺服器、VM、容器裡都沒有。
- 全程只用 SSH。每一站只接受金鑰登入，每把金鑰只能轉送到分配給那位同事的目的地。
- **和 Switch 做 SSH 連線的是東京跳板上的通道服務**，不是東京 Claude Code 伺服器。Switch 的位址、主機金鑰和登入 Switch 用的私鑰，都只放在東京跳板上；Switch 的主機金鑰也由東京跳板核對。
- GPU 伺服器上開一台 VM（`tp-gpu-vm`），把 4090 直通給它。每位同事在 VM 裡有一個 Docker 容器。
- VM 和容器都不能主動連到任何地方，也讀不到 GPU 伺服器的檔案。唯一的例外是 IT 安裝或更新 VM 的套件時開的維護連線（見「VM 的維護連線」）。

```
東京 Claude Code 伺服器（Claude Code、tp 指令、每位同事自己的金鑰）
   │ ssh（同事的金鑰）：這台只核對東京跳板和容器的主機金鑰
   ▼
東京跳板：帳號 tp-relay，同事的金鑰只能轉送到他自己的入口 127.0.0.1:<22000+容器埠>（例如 24222）
   │ 入口由通道服務 tp-tunnel@<同事> 提供：以帳號 tp-tunnel 執行 ssh -N -L，用跳板為這位同事
   │ 產生的通道金鑰登入 Switch，嚴格核對 Switch 的主機金鑰（來自臺北碼）
   ▼
臺北 Switch（雲主機）：帳號 tp-relay，只接受東京的出口 IP；每把通道金鑰只能轉送到 <GPU VPN IPv4>:<這位同事的容器埠>
   │ 經原有的 VPN
   ▼
臺北 GPU 伺服器 <GPU VPN IPv4>:2222：tp-vm-proxy，只接受 Switch 連進來
   │ 隔離網路 tp-vm（172.31.251.0/30，只有 GPU 伺服器和 VM 兩個位址）
   ▼
VM tp-gpu-vm 172.31.251.2:2222（4090 直通）
   │ Docker
   ▼
容器 tp-gpu-user1（UID 61001，sshd 以一般帳號執行）
   ├─ /workspace  同事的專案（可寫）
   ├─ /data       核准的資料（唯讀，選用）
   └─ GPU
```

SSH 是端到端加密的：東京 Claude Code 伺服器上同事的 ssh 直接和容器的 sshd 建立連線，核對容器的主機金鑰。這條連線在跳板上進入這位同事的入口，經通道服務和 Switch 之間的 SSH 連線送到容器。跳板、Switch 和 GPU 伺服器只轉送加密後的資料，看不到內容。

**入口的終點是同事的容器，不是 Switch**：東京跳板「開通同事」時，會經這位同事的入口取得主機金鑰，確認是開通碼裡他的容器的，才產生給同事的連線碼；同事的 SSH 設定也只認這個容器的主機金鑰。Switch 上，通道金鑰轉送到 Switch 自己的 SSH 埠會被拒絕。

**在東京端，後端位址只配置在跳板上**。臺北碼和開通碼交給跳板管理員。Claude Code 伺服器部署乾淨的三個程式檔，設定碼只含東京跳板的連線資料；同事的連線碼只含自己的入口埠、帳號和金鑰資料。SSH 的最終主機名稱為跳板的 `127.0.0.1`。GPU 實機的 VPN IPv4 在臺北各管理端輸入，保存在該機的 root 進度檔；它不會寫回發行包。

此處核對的是同事以一般帳號正常操作時，設定和運算通道會提供哪些資料。維護完成後，VM 和容器的防火牆必須生效，容器不得自行連出、取得站點的公網出口或雲端 metadata。實機驗收請由 IT 按「VM 連不出去」及「容器（在 VM 裡）」檢查；另應確認同事的帳號沒有跳板管理權，專案、`/data` 和指令輸出不含部署座標、站點記錄或對應 GPU UUID 的資產表。GPU UUID、時間與往返延遲仍可觀察，若能和外部資料交叉比對，可能推測地點。已公開的舊版本或以前的對話與記錄，也有各自的存取範圍。
- 跳板上的任何帳號，在通道服務執行時，都能用 `ps` 看到 GPU 伺服器的位址和容器埠，用 `ss` 看到 Switch 的位址（作業系統的限制）。跳板上只該有東京管理員可信任的帳號；`手冊-東京管理員.md` 也要求跳板和 Claude Code 伺服器用不同的機器。
- 跳板的系統日誌裡有 Switch 的位址（例如通道連不上時的訊息），root 和 `adm`、`systemd-journal` 群組的帳號讀得到。

東京管理員要遵守的事，寫在 `手冊-東京管理員.md` 的「一定要遵守的事」。

### 發行包內的固定 IP 與網段

| 類別 | 位址或網段 | 出現的原因 |
|---|---|---|
| VM 隔離網路 | `172.31.251.0/30`、`172.31.251.1`、`172.31.251.2`、`255.255.255.252` | `.1` 是 GPU 主機面向 VM 的介面，`.2` 是 VM。文件和網卡設定也寫成 `172.31.251.1/30`、`172.31.251.2/30`。GPU 的 VPN 介面另行設定。 |
| Docker 隔離網路 | `172.31.250.0/24`、`172.31.250.1` | 容器網段和 VM 在此網段的閘道。 |
| 本機回環 | `127.0.0.1`、`::1`、`127.0.0.11`、`127.0.0.14` | 本機通道與檢查、Docker 容器內的 DNS，以及舊版模擬換址的測試紀錄。 |
| 監聽與輸入檢查 | `0.0.0.0`、`0.0.0.0/8` | 全介面監聽的表示法，以及 VPN 位址驗證要排除的網段。 |
| DNS 與設定檢查 | `192.0.2.1`、`192.0.2.0/24` | 容器的無外部解析 DNS 設定和檢查範圍。`sshd -T` 也用範例來源作本機設定比對。 |
| 操作範例 | `10.0.0.5`、`10.1.2.0/24`、`10.20.0.15`、`198.51.100.0/28`、`203.0.113.5`、`203.0.113.10` | 來源、目的地或網段的示範。Switch 的連線位址由管理員輸入。 |
| 隔離驗收 | `1.1.1.1`、`169.254.169.254` | 測試容器能否連往外網或常見的雲端 metadata 服務。 |

**請注意**：Claude 會讀取容器裡的檔案和指令輸出，這些內容會經由東京的 Claude Code 伺服器傳到 Anthropic 處理。這是設計本身，不是漏洞。所以容器裡只能放可以交給 Claude 處理的程式碼和資料；要放進 `/data` 的資料請先核准。

## 這份設定保證什麼、不保證什麼（請先讀）

**目標**：容器裡的程式，包括 Claude 執行的程式，讀不到 GPU 伺服器上的檔案，也連不到公司內網、網際網路，以及 GPU 伺服器和 VM 上的服務。

以下條件都成立時，這份設定用 VM（KVM 和 VFIO 直通）和 Docker 兩層隔離達成這個目標：

1. GPU 伺服器：4090 由 vfio-pci 接管。libvirt hook 已安裝，`tp-vm-guard.timer` 在執行。`vm-firewall.sh status` 和 `tp-vm-check.py guard` 都通過。
2. VM：`tp-gpu.service` 和 `tp-gpu-firewall.timer` 在執行。`firewall.sh status` 和 `check-containers.py` 都通過。
3. 以下軟體都已更新到修正已知漏洞的版本（見「版本要求」）：
   - GPU 伺服器的核心、QEMU、libvirt、OVMF
   - VM 的核心、NVIDIA 驅動、Docker（含 runc）、NVIDIA Container Toolkit
4. 容器只掛載這份設定列出的目錄，`/data` 只放核准給 Claude 處理的資料。
5. 只有 IT 能用 sudo、在 GPU 伺服器的 libvirt 群組裡，或在 VM 的 docker 群組裡。這些權限都等同 root，可以改掉任何設定。

這份設定**不能**做到「絕對」隔離。原因如下：

- **兩層隔離，各有攻擊面**：容器被突破時，拿到的是 VM 的 root。VM 裡沒有臺北的資料，也連不出去。要再碰到 GPU 伺服器，還得利用 KVM、QEMU、VFIO 或 IOMMU 的漏洞。這比單用 Docker（和主機共用核心）的攻擊面小得多，但不是零。萬一真的被突破，讀到的資料可以經由正常的 SSH 連線帶回東京，防火牆擋不住這條路。
- **同事之間只有 Docker 隔離**：所有同事的容器都在同一台 VM 裡，共用 VM 的核心和 NVIDIA 驅動。一個容器被突破，就可能讀到其他同事的 workspace。這仍然在 VM 裡，碰不到臺北的資料。要讓同事之間也用 VM 隔開，得每人一台 VM；但一張 4090 同時只能直通給一台 VM。
- **共用 GPU**：同事的容器共用同一張 4090，看得到整張卡的使用率和記憶體用量。前一個程式留在 GPU 記憶體裡的資料，要靠驅動清除。
- **共用 CPU**：VM 和 GPU 伺服器共用 CPU 和快取。理論上可以透過 Spectre 一類的旁路推測彼此的活動，要靠核心和 CPU 微碼的更新防範。
- **直通的 GPU**：VM 可以完全控制這張 4090。IOMMU 把 GPU 的 DMA 限制在 VM 的記憶體裡；GPU 韌體、IOMMU 和中斷重映射的漏洞也屬於攻擊面。
- **NVIDIA 服務**：NVIDIA Container Toolkit 預設會把 VM 上 NVIDIA 服務的 socket 放進容器，例如 nvidia-persistenced。容器可以和這些以 root 執行的服務溝通，所以它們也屬於攻擊面，請一起更新。驗收時會列出容器裡實際有哪些 socket。
- **容器看得到的資訊**：以下資訊在 Docker 裡沒辦法完全隱藏，但都是 VM 的，不是 GPU 伺服器的：
  - VM 的核心版本、開機參數、已載入的核心模組
  - VM 的 CPU 數、記憶體總量，以及整台 VM 的使用率和負載（包括其他同事的）
  - CPU 型號。用 `--cpu host-passthrough` 時，和 GPU 伺服器的 CPU 相同
  - GPU 型號、UUID、驅動版本，以及整張卡的使用率和記憶體用量（包括其他同事的）
  - 掛載進來的 VM 目錄路徑，例如 `/srv/tp-gpu/user1/workspace`
  - SSH 連線的來源，看起來是 172.31.251.1
  - 同一網段其他容器的名稱和 IP（Docker 內建 DNS 會回答，但連不過去）

  容器看不到 GPU 伺服器的檔案、程序和負載。
- **來源 IP 檢查的限制**：GPU 伺服器只讓 Switch 的來源 IP 連 2222–2299 埠。VPN 如果把其他 VPN 使用者的連線也轉換成同一個位址，GPU 伺服器就分不出來，他們也連得到這些埠。這時仍然要有容器的金鑰才能登入。建置時請用 tcpdump 確認（見「臺北 Switch」）。
- **GPU 伺服器上的使用者**：GPU 伺服器上的程式都連得到 VM 的 22 和 2222–2299 埠，但要有金鑰才能登入。
- **規則被整個清掉時**：GPU 伺服器或 VM 上執行 `nft flush ruleset` 時，規則最多約一分鐘後才會補回。啟用 `nftables.service` 後執行 reload，或其他會重新載入整份 nftables 設定的工具，也會清掉規則。這段時間：
  - VM 可以主動連到 GPU 伺服器本身的服務。
  - 容器可以主動連到 VM 本身的服務。
  - GPU 伺服器開著 IP 轉送（`sysctl net.ipv4.ip_forward` 是 1）時，VM 送出的封包會被轉送出去。GPU 伺服器不替 VM 做 NAT，其他機器的回應多半回不到 VM，但單向的封包（例如 UDP）送得出去。libvirt 的 default 網路啟動過、GPU 伺服器上有 Docker，都會把 IP 轉送打開，直到重新開機。
- **東京那一端**：
  - 同事的私鑰放在東京 Claude Code 伺服器上，沒有密碼，因為 Claude 斷線時要能自己重連。那台伺服器的 root 讀得到這些私鑰。拿到某位同事的私鑰，最多能登入這位同事的容器：東京跳板只讓這把金鑰從 Claude Code 伺服器登入、只能轉送到這位同事的入口，入口只通到他的容器。
  - 每位同事的通道私鑰放在東京跳板的 `/etc/tp-tunnel/keys/`，也沒有密碼（通道服務要能自己重連），跳板的 root 和 tp-tunnel 帳號讀得到。拿到通道私鑰，也只能從東京的出口 IP 登入 Switch、轉送到這位同事的容器埠；要登入容器，還需要同事自己的私鑰。
  - 這些都要靠兩站的 sshd 照這份設定包設定、沒有被改過（`setup-relay.sh check` 會檢查）。東京跳板的 root 能改掉跳板上的任何設定，所以東京跳板要和 Switch 一樣嚴格管理。
- **資料流向 Anthropic**：如上，這是設計本身。

### 這個架構的代價

- 4090 只給 VM 用，GPU 伺服器本身不能再用這張卡。如果 4090 是唯一的顯示卡，開機後主機螢幕會沒有畫面。
- VM 執行時，它的記憶體會整塊鎖住，這是直通裝置的要求。GPU 伺服器能用的記憶體會少這麼多。
- VM 不能上網。安裝或更新 VM 裡的套件時，要從 GPU 伺服器開一條臨時的維護連線（見「VM 裡：驅動、Docker、映像」）。

需要比這更強的隔離時，可以考慮下面三種做法。第一種最好：

1. **用一台沒有內部資料的獨立 GPU 機器**。即使被突破，機器上也沒有東西可以讀。
2. **每位同事一台 VM**：同事之間不再共用核心，但每台 VM 需要一張自己的 GPU。
3. **在 VM 裡加上 gVisor**：容器和 VM 核心之間多加一層。gVisor 透過 nvproxy 支援 NVIDIA GPU，但只支援部分驅動版本和功能。

## 誰做什麼

臺北 IT、東京管理員、每位同事各執行一支互動式腳本。需要對方的資料時，腳本會停下來，等你貼上對方給的一行「代碼」；輪到你提供資料時，腳本會印出代碼，請交給對方。

| 機器 | 誰 | 執行 | 操作手冊 |
|---|---|---|---|
| 臺北 Switch（雲主機，Ubuntu 22.04） | 臺北 IT | `sudo python3 -I taipei-it.py switch` | `手冊-臺北IT.md` |
| 臺北 GPU 伺服器（Ubuntu 22.04） | 臺北 IT | `sudo python3 -I taipei-it.py gpu` | `手冊-臺北IT.md` |
| VM tp-gpu-vm（Ubuntu 24.04） | 臺北 IT | 從 GPU 伺服器登入 VM，執行 `sudo python3 -I taipei-gpu/taipei-it.py vm`（GPU 伺服器的腳本最後會印出完整指令） | `手冊-臺北IT.md` |
| 建置用的電腦（可以上網、沒有內部資料） | 臺北 IT | `python3 -I taipei-it.py build`（不用 sudo） | `手冊-臺北IT.md` |
| 東京跳板（Ubuntu 24.04） | 東京管理員 | `sudo python3 -I tokyo-admin.py jump` | `手冊-東京管理員.md` |
| 東京 Claude Code 伺服器（Ubuntu 24.04） | 東京管理員 | `sudo python3 -I tokyo-admin.py claude` | `手冊-東京管理員.md` |
| 東京 Claude Code 伺服器 | 每位同事 | `python3 /opt/tp-gpu/install-tp.py`（用自己的帳號） | `手冊-同事.md` |

### 代碼

代碼是一行以 `TPGPU1-` 開頭的文字，裡面只有名稱、位址、埠、公開金鑰和主機金鑰，沒有密碼或私鑰。不過它含有內部網路的位址，請用公司內部的管道傳。

- 代碼裡有核對碼：少複製或改到一個字元，腳本都會發現。聊天軟體把它斷成好幾行也能貼。
- 貼上後，腳本會先顯示代碼的內容（位址、金鑰指紋等）。
- 代碼印出來時都附一組 16 碼的「電話核對碼」（例如 `D2DA-1ECE-7B30-95F1`），對方貼上後，對方的腳本會從代碼的內容算出同一組。擔心代碼在傳送途中被換掉（例如聊天帳號被冒用）時，打電話把整組唸一遍核對；只對前幾碼不夠。

和臺北 IT 有關的代碼：

| 代碼 | 誰產生 | 交給誰 | 內容 |
|---|---|---|---|
| 東京碼 | 東京管理員（東京跳板） | 臺北 IT（Switch） | 東京的出口 IP：Switch 只接受從這裡登入 |
| 臺北碼 | 臺北 IT（Switch） | 東京管理員（東京跳板） | Switch 的公開位址、SSH 埠、主機金鑰，GPU 伺服器的位址，容器埠的範圍。只在東京跳板上使用：跳板用它設定通道服務、核對 Switch 的主機金鑰 |
| 申請碼 | 東京管理員（東京跳板） | 臺北 IT（VM） | 同事的名稱和 SSH 公開金鑰，以及東京跳板為這位同事產生的通道金鑰（公開金鑰） |
| 開通碼 | 臺北 IT（VM） | 臺北 IT（Switch），再交給東京管理員（東京跳板） | 申請碼的內容，加上 GPU 伺服器的位址、這位同事的容器埠、容器的主機金鑰和帳號 |

東京管理員和同事之間另外還有同事碼、設定碼、連線碼，臺北 IT 不會用到（見 `手冊-東京管理員.md`）。這三種都沒有臺北的位址。

整個流程：

```
東京管理員（跳板）──東京碼──▶ 臺北 IT（Switch）──臺北碼──▶ 東京管理員（跳板）

每位同事：
同事 ──同事碼──▶ 東京管理員（跳板：登記，產生通道金鑰）
  ──申請碼──▶ 臺北 IT（VM：建立容器）
  ──開通碼──▶ 臺北 IT（Switch：登記通道金鑰，只能轉送到這個容器）
  ──開通碼──▶ 東京管理員（跳板：啟動通道，確認通到這個容器）──連線碼──▶ 同事
```

## 檔案

| 位置 | 用在哪裡 | 內容 |
|---|---|---|
| `taipei-it.py` | Switch、GPU 伺服器、VM、建置用的電腦 | 臺北這邊的設定腳本 |
| `tokyo-admin.py` | 東京跳板、東京 Claude Code 伺服器 | 東京管理員的設定腳本 |
| `relay/setup-relay.sh` | Switch、東京跳板 | 建立只能轉送的帳號 tp-relay（兩支設定腳本都用它） |
| `host/` | GPU 伺服器 | VM 的隔離網路和 cloud-init、防火牆 `vm-firewall.sh`、設定檢查 `tp-vm-check.py`、libvirt hook `tp-gpu-vm`、systemd 服務（`tp-vm-guard`、`tp-vm-proxy@`） |
| `container/` | VM 裡 | 容器的映像、compose 範本、sshd 設定、防火牆 `firewall.sh`、設定檢查 `check-containers.py`、systemd 服務 |
| `tokyo/` | 東京 Claude Code 伺服器、東京跳板 | `tp` 指令、同事的安裝腳本 `install-tp.py`；`systemd/`：東京跳板上的通道服務 `tp-tunnel@.service`。說明在 `手冊-東京管理員.md`、`手冊-同事.md` |

## 隔離方式（審核清單）

### 連線路徑

| 環節 | 做法 | 設定在 |
|---|---|---|
| 東京跳板 | tp-relay 只用金鑰登入，只能從東京 Claude Code 伺服器登入。每位同事的金鑰只能轉送到他自己的入口（跳板本機的 `127.0.0.1:<22000+容器埠>`），轉送到 Switch、GPU 伺服器或別人的入口都會被拒絕。不能開 shell、執行指令、用 SFTP、轉送 SSH agent 或反向轉送 | `relay/setup-relay.sh`（東京管理員） |
| 東京跳板的通道服務 | 每位同事一個 `tp-tunnel@<名稱>`，以沒有特權的系統帳號 tp-tunnel（不能登入）執行 `ssh -N -L 127.0.0.1:<入口埠>:<GPU VPN IPv4>:<容器埠> tp-switch`，用這位同事專用的通道私鑰登入 Switch。嚴格核對 Switch 的主機金鑰（只認臺北碼裡的，不用系統的 known_hosts）、不用也不轉送 SSH agent，入口開不起來就結束。斷線後 10 秒重試同一條路線，沒有別的路線。Switch 的位址、主機金鑰和通道私鑰在 `/etc/tp-tunnel`（只有 root 和 tp-tunnel 能讀） | `tokyo/systemd/tp-tunnel@.service`、`tokyo-admin.py`（東京管理員） |
| Switch | tp-relay 只用金鑰登入，只能從東京的出口 IP 登入（雲端防火牆也只開放這個 IP）。登記的是東京跳板的通道金鑰（不是同事自己的金鑰），每把只能轉送到這位同事在 GPU 伺服器上的容器埠，轉送到 Switch 自己的 SSH 埠或別人的容器埠都會被拒絕。不能開 shell、執行指令、用 SFTP、轉送 SSH agent 或反向轉送 | `relay/setup-relay.sh` |
| GPU 伺服器的入口 | 2222–2299 埠只接受 Switch 的來源 IP。每個埠由 tp-vm-proxy 轉到 VM 的同一個埠。轉送程式以臨時帳號執行，沒有任何特權，只能開網路連線 | `host/vm-firewall.sh`、`host/systemd/tp-vm-proxy@.*` |
| 加密 | 東京 Claude Code 伺服器和容器之間是一條端到端的 SSH 連線，由 Claude Code 伺服器核對容器的主機金鑰；東京跳板和 Switch 之間是通道服務的 SSH 連線，由跳板核對 Switch 的主機金鑰。中間各站只轉送加密後的資料 | SSH 的 ProxyJump、`ssh -L` |

### GPU 伺服器和 VM 之間

| 面向 | 做法 | 設定在 |
|---|---|---|
| 網路 | VM 只有一張網卡，接在只有兩個位址的隔離網路 tp-vm（172.31.251.0/30）。libvirt 不做 NAT、不轉送，沒有 DHCP 和 DNS。VM 沒有預設路由 | `host/tp-vm-network.xml`、`host/cloud-init/network-config.yaml` |
| 連出 | VM 不能主動連到任何地方，包括 GPU 伺服器本身、公司內網、網際網路；只能回應 GPU 伺服器先連進來的連線（例外：IT 開維護連線時，VM 經由它連得到四個安裝套件的網站）。IPv6 一律丟棄。GPU 伺服器不替 VM 轉送封包 | `host/vm-firewall.sh` |
| 連入 | GPU 伺服器只能連 VM 的 22 埠（IT 維護）和 2222–2299 埠（同事的容器） | `host/vm-firewall.sh` |
| VM 的設定 | 不分享 GPU 伺服器的資料夾、共用記憶體或 vsock。磁碟（包括 backing file）只能是 `/var/lib/libvirt/images` 裡的映像檔。只能直通 NVIDIA GPU 和它的音效功能。網路只能接 tp-vm。序列埠和畫面不能接到網路埠。不能給 QEMU 加額外的參數 | `host/tp-vm-check.py` |
| 檢查時機 | VM 每次啟動前由 libvirt hook 檢查，不通過就不啟動。之後每分鐘由 tp-vm-guard 檢查一次，不通過就關掉 VM（VM 執行中才熱插拔的裝置，要等這個檢查才會發現）。兩者都會先套用 GPU 伺服器的防火牆 | `host/tp-gpu-vm`、`host/systemd/tp-vm-guard.*` |
| GPU | 整張 4090（含音效功能）開機時就交給 vfio-pci，GPU 伺服器上的 NVIDIA 驅動（有裝的話）不會接管這張卡。IOMMU 把 GPU 的 DMA 限制在 VM 的記憶體裡 | GRUB、`/etc/modprobe.d/tp-vfio.conf` |
| VM 的帳號 | 只有 tpadmin，只用 IT 的金鑰登入。密碼鎖住，root 不能登入 | `host/cloud-init/user-data.yaml` |
| GPU 伺服器的帳號 | 同事不需要帳號。libvirt 群組和 sudo 等同 root，只給 IT | — |

### 容器（在 VM 裡；檔案都在 `container/`）

| 面向 | 做法 | 設定在 |
|---|---|---|
| 檔案 | 只掛載這位同事的 workspace、state、keys（唯讀），以及（選用）核准的資料（唯讀）。不掛 docker.sock，也不掛 VM 的其他目錄。系統檔案唯讀（`read_only`）；可寫的只有掛載的目錄，和重新啟動就清空的 tmpfs | compose.yaml；check-containers.py 檢查 |
| 權限 | 所有程序（含 sshd）都以一般帳號執行。每位同事的 UID 不同（61001、61002…），VM 上沒有這些 UID 的帳號。容器不是 privileged，設了 `cap_drop: ALL` 和 `no-new-privileges`。映像裡沒有 setuid 程式。Python 套件屬於 root，容器裡改不了 | Dockerfile.base、Dockerfile、compose.yaml |
| 命名空間 | PID、IPC、UTS、cgroup、網路都不和 VM 共用；保留 Docker 預設的 seccomp、AppArmor 和 `/proc` 遮蔽 | compose.yaml；check-containers.py 檢查 |
| 連出 | 容器送出的封包只能是「回應」。主動發起的連線一律丟棄，不管目的地是網際網路、公司內網、GPU 伺服器、其他容器還是 VM 本身，TCP、UDP、ICMP 都一樣。DNS 指向不存在的位址；容器內關閉 IPv6；容器網段不做 NAT | firewall.sh、compose.yaml |
| 連入 | 只有 GPU 伺服器（172.31.251.1，也就是 tp-vm-proxy 轉進來的連線）能連進容器。VM 本身也不能主動送封包進容器，包括 VM 上的程式、VM 發出的廣播和 docker-proxy。SSH 埠只開在 VM 的 172.31.251.2 上 | firewall.sh、compose.yaml |
| 容器之間 | 互相連不到（`enable_icc: false`，防火牆也擋）。check-containers.py 確認 VM 的 `bridge-nf-call-iptables` 是 1，同一個橋接介面上的封包才會經過防火牆 | compose.yaml、firewall.sh、check-containers.py |
| 登入 | 只接受金鑰，只允許 `dev` 一個帳號。金鑰清單由 IT 管理，唯讀掛載。禁止所有轉送（`DisableForwarding`）；東京端也不轉送 agent、X11 | sshd_config、entrypoint.sh、`tokyo/install-tp.py` |
| 開機與變更 | `restart: "no"`：開機時 Docker 不會自己啟動容器。`tp-gpu.service` 依序套用防火牆、啟動容器、檢查設定。之後每分鐘重新套用並檢查一次，任何一步失敗就停止容器 | systemd/、check-containers.py |
| 建置 | 共用映像在別台電腦建置後搬進 VM；每位同事的映像建置時不能上網，也不從任何 registry 下載；Python 只裝預先編譯好的套件 | Dockerfile.base、Dockerfile、compose.yaml |
| 資源 | 每個容器有記憶體和程序數上限，紀錄檔會自動輪替 | compose.yaml |
| VM 的帳號 | 同事不需要 VM 的帳號。不要把任何人加進 VM 的 docker 群組（等同 VM 的 root） | — |
| 其他容器 | 不要在 VM 上用 `docker run` 啟動別的容器。Docker 預設網路 docker0 上的容器不在 `firewall.sh` 和 `check-containers.py` 的範圍內：它們一樣出不了 VM（GPU 伺服器的防火牆會擋），也連不到同事的容器，但連得到 VM 本身的服務 | — |

## 版本要求

以下是 2026-12-08 查到的資訊，之後請以各廠商的安全公告為準：

- **Ubuntu 的支援期限**：Switch 和 GPU 伺服器是 22.04，標準支援到 2027 年 5 月，之後要升級到 24.04 或改用 Ubuntu Pro（ESM）。VM 用 24.04，標準支援到 2029 年 5 月。
- **GPU 伺服器**：核心、QEMU、libvirt、OVMF 裝最新的安全更新，它們就是 VM 和 GPU 伺服器之間的界線。QEMU 更新後，VM 要重新啟動才會用到新版。
- **Switch、東京跳板**：OpenSSH 裝最新的安全更新。`setup-relay.sh` 需要 OpenSSH 8.5 以上（22.04 是 8.9，24.04 是 9.6）。
  - **通道重試和自動封鎖（請一定要看）**：東京跳板上每位同事的通道斷線後，每 10 秒重試一次。Switch 不接受某把通道金鑰時（例如先在 Switch 移除了同事，東京跳板上還沒移除），這條通道會一直重試、一直登入失敗。所有通道都從東京的出口 IP 連過來，所以 Switch 上如果有 fail2ban 一類會封鎖來源 IP 的工具，或 OpenSSH 升級到 9.8 以上（9.8 起預設啟用 `PerSourcePenalties`，同一個來源認證失敗或連線異常太多次會被暫時拒絕），一條通道的失敗就可能讓**所有同事**都連不上。請把東京的出口 IP 排除：
    - fail2ban：加進 `ignoreip`。
    - OpenSSH 9.8 以上：在 sshd 的全域設定（不是 Match 區塊裡）加 `PerSourcePenaltyExemptList <東京的出口 IP>`。
    - 東京跳板也一樣（同事都從 Claude Code 伺服器的 IP 連過來），由東京管理員處理。
    - 移除同事時，請東京管理員先在東京跳板移除，再在 Switch 移除（見 `手冊-臺北IT.md` 的「移除同事」）。
- **VM 裡**：
  - **NVIDIA Container Toolkit**：1.17.8 以上。修正 CVE-2024-0132、CVE-2025-23266、CVE-2025-23267。
  - **runc**：1.2.8、1.3.3 或 1.4.0 以上，修正 CVE-2025-31133、CVE-2025-52565、CVE-2025-52881。runc 隨 containerd.io 套件安裝，用 `runc --version` 查看。
  - **Docker Engine 和 compose 外掛**：目前仍有安全更新的版本，至少 26.0.2。這份設定用到 compose 的 `cgroup`、`pull_policy`、`build.network`。
  - **Linux 核心、NVIDIA 驅動**：裝最新的安全更新。驅動支援的 CUDA 版本（`nvidia-smi` 右上角的 CUDA Version）不能低於映像和 PyTorch 用的版本，預設是 12.6。

## 手動做法（對照腳本的每一步）

用 `taipei-it.py` 設定時，不用照這裡做：操作步驟見 `手冊-臺北IT.md`。下面「臺北 Switch」到「開機與自動檢查」各節，是腳本每一步做的事，也是手動的做法；審核和排除問題時請對照。

- 腳本執行的指令和結果，記在每台機器的 `/var/log/tp-gpu-setup.log`；進度存在 `/var/lib/tp-gpu-setup/`。
- **VM 上不要混用手動和腳本**：腳本依 `/srv/tp-gpu/users.json` 產生 `/srv/tp-gpu/build/compose.yaml`，手動加的 service 會被覆寫。東京跳板也需要 VM 上的腳本產生的開通碼。
- 互動式腳本首次要求輸入 GPU 的 VPN IPv4。手動執行以下指令時，請在用到 GPU 位址的管理端終端機執行 `read -r GPU_VPN_IP` 並輸入實際 IPv4。東京 Claude Code 伺服器與同事端無須這個變數。

## 臺北 Switch

用腳本時，這一節是 Switch 的兩個步驟，以及選單的「登記同事」「送出測試連線」。手動設定時，把 `relay/setup-relay.sh` 複製到 Switch 上，在那個資料夾執行：

```sh
# 1. 建立轉送帳號 tp-relay：只能從東京的出口 IP 登入（多個用逗號分開），只能轉送到 GPU 伺服器的 2222–2299 埠
sudo sh setup-relay.sh setup --from <東京的出口 IP> "${GPU_VPN_IP:?}:2222-2299"
# 2. 印出 Switch 的 SSH 主機金鑰（臺北碼裡的主機金鑰就是它）
sudo sh setup-relay.sh hostkey
# 3. 檢查設定是否都生效
sudo sh setup-relay.sh check
```

- `setup` 只改 tp-relay 這個帳號：設定寫在 `/etc/ssh/sshd_config.d/00-tp-relay.conf`（`Match User tp-relay`）。腳本會比對 root 和其他帳號在套用前後的 sshd 有效設定，有任何不同就還原，不重新載入 sshd。
- 檔名用 `00-` 開頭，是因為 sshd 每個設定項目以先讀到的為準，`sshd_config.d` 裡的檔案按檔名順序讀：別的檔案裡的 Match 區塊（例如 `Match Address`）排在前面的話，會蓋過 tp-relay 的限制。設定前請先看看有沒有別的 Match 區塊：`grep -rn '^[[:space:]]*Match' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/`。有的話不用改，`setup` 和 `check` 會用 tp-relay 實際的來源位址檢查限制有沒有生效，沒生效就還原並說明。
- tp-relay 每條連線只能試一把金鑰（`MaxAuthTries 1`）：OpenSSH 9.9 以前，同一條連線裡驗證失敗的金鑰，它的轉送限制可能被沿用到下一把。所以通道金鑰沒有登記時，東京跳板的通道記錄裡是 `Too many authentication failures`，不是 `Permission denied`，這是預期的（跳板的腳本會解讀成「臺北 Switch 不接受這位同事的通道金鑰」）。
- tp-relay 不用 `AuthorizedKeysCommand`（雲主機常見的金鑰服務），只認 `setup-relay.sh` 管理的金鑰清單。sshd 的記錄裡可能會出現 `AuthorizedKeysCommand path is not absolute`，這是設定裡的 `AuthorizedKeysCommand none` 造成的，是預期的。
- sshd 有 `AllowUsers`、`AllowGroups` 這類設定時，腳本會提醒；請讓 tp-relay 可以登入。
- 雲端防火牆（安全群組）：SSH 埠（預設 22/tcp）只開放給東京的出口 IP，以及你們自己管理 Switch 用的位址。
- 把 Switch 的公開 IP、SSH 埠和主機金鑰，以及 GPU 伺服器的位址和容器埠的範圍交給東京管理員（用腳本時就是臺北碼）。只交給東京管理員，不要給同事，也不要貼進 Claude Code。

接著找出 SWITCH_IP，也就是 GPU 伺服器看到的 Switch 來源 IP。VPN 可能會轉換位址，所以要實際看。用腳本時，GPU 伺服器選「現在偵測」、Switch 選「送出測試連線」，做的就是下面兩件事：

```sh
# GPU 伺服器上：
sudo tcpdump -ni any -c 3 'tcp dst port 2222'
# 同時在 Switch 上（連不上沒關係，只是要讓 GPU 伺服器看到封包）：
nc -vz -w 5 "${GPU_VPN_IP:?}" 2222
```

tcpdump 印出的 `IP <來源位址>.<來源埠> > <GPU VPN IPv4>.2222` 裡，來源位址就是 SWITCH_IP。如果 VPN 會讓多人共用來源位址，請看「保證什麼、不保證什麼」的「來源 IP 檢查的限制」。

每位同事要登記一次。登記的是東京跳板為這位同事產生的**通道金鑰**（不是同事自己的金鑰），讓它只能轉送到這位同事的容器埠。用腳本時，在選單選「登記同事」，貼上 VM 印出的開通碼，再把開通碼交給東京管理員。手動的話，`<通道公開金鑰>` 請東京管理員提供（在跳板上執行 `sudo ssh-keygen -y -f /etc/tp-tunnel/keys/<名稱>` 印出的一行）：

```sh
sudo sh setup-relay.sh add <名稱> "${GPU_VPN_IP:?}:<埠>" '<通道公開金鑰>'
sudo sh setup-relay.sh list              # 每把金鑰只能轉送到自己的埠
```

## GPU 伺服器：GPU 直通

用腳本時，這一節是 GPU 伺服器的「GPU 直通」和「確認 4090 已經由 vfio-pci 接管」兩步。手動的話，在 GPU 伺服器上執行。設定包放在任一個資料夾（例如 `~/taipei-gpu`），在那裡執行指令。

```sh
# 1. 查 4090 的 PCI 位址和 ID（以實際輸出為準；4090 D 是 10de:2685）
lspci -nn | grep -i nvidia
#   01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684]
#   01:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio Controller [10de:22ba]

# 2. 核心參數：開啟 IOMMU，開機時把 4090 的兩個功能交給 vfio-pci（AMD CPU 不用 intel_iommu=on）。
#    寫在獨立的檔案，不改 /etc/default/grub；要恢復原狀，刪掉這個檔案再執行 update-grub
sudo mkdir -p /etc/default/grub.d
sudo tee /etc/default/grub.d/90-tp-vfio.cfg >/dev/null <<'EOF'
GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT intel_iommu=on iommu=pt vfio-pci.ids=10de:22ba,10de:2684"
EOF
sudo update-grub
grep -c 'vfio-pci.ids=10de:22ba,10de:2684' /boot/grub/grub.cfg   # 不是 0。是 0 表示其他設定蓋掉了，請檢查 /etc/default/grub.d/

# 3. 確保 vfio-pci 比顯示和音效驅動先載入
sudo tee /etc/modprobe.d/tp-vfio.conf >/dev/null <<'EOF'
softdep nvidia pre: vfio-pci
softdep nouveau pre: vfio-pci
softdep snd_hda_intel pre: vfio-pci
EOF
for m in vfio vfio_iommu_type1 vfio_pci; do grep -qx "$m" /etc/initramfs-tools/modules || echo "$m" | sudo tee -a /etc/initramfs-tools/modules >/dev/null; done
sudo update-initramfs -u -k all
sudo reboot
```

重新開機後確認：

```sh
lspci -nnk -d 10de:                      # 兩個功能都是 Kernel driver in use: vfio-pci
for d in /sys/kernel/iommu_groups/*/devices/*; do g=${d%/devices/*}; echo "群組 ${g##*/}：$(lspci -nns ${d##*/})"; done | sort -V
```

- 4090 所在的 IOMMU 群組，只能有 4090 的兩個功能；同一群組裡有 PCIe 橋接器沒關係。有其他裝置（例如網卡、磁碟控制器）時，它們會一起被 VM 控制，請把 4090 換到別的插槽。
- 不要用 ACS override 這類修補強制拆開群組，它會讓 IOMMU 的隔離失效。
- GPU 伺服器原本有裝 NVIDIA 驅動也沒關係：vfio-pci 先接管，驅動就不會用到這張卡。

### 4090 是開機顯示卡

腳本發現 4090 是開機時的顯示卡（`/sys/bus/pci/devices/<位址>/boot_vga` 是 1）時會提醒。這時 GPU 伺服器開機的畫面（韌體和核心的 framebuffer）會佔住 4090 的一段記憶體，vfio-pci 接管以後，VM 可能用不了這張卡：VM 裡的驅動載入失敗，或 GPU 伺服器的 `dmesg` 出現 `vfio-pci … BAR … can't reserve`。

1. **先改 BIOS（建議）**：把開機顯示改成主機板內建的顯示或 BMC（選項名稱通常是 Primary Display、Initiate Graphic Adapter 之類）。沒有內建顯示的話，可以考慮另外插一張便宜的顯示卡當開機顯示。
2. **改不了 BIOS 時**：設定好直通、重新開機後，在 GPU 伺服器上執行 `sudo dmesg | grep -i 'BAR.*reserv'`。
   - 沒有輸出：先照常建立 VM，VM 裡 `nvidia-smi` 看得到 4090 就沒問題。
   - 有輸出，核心是 Ubuntu 22.04 原本的 5.15（`uname -r` 查看）：在 `/etc/default/grub.d/90-tp-vfio.cfg` 那一行的參數後面加上 `initcall_blacklist=sysfb_init`，執行 `sudo update-grub`，再重新開機。核心就不會建立開機畫面的 framebuffer，代價是開機過程中主機螢幕沒有畫面，請用 BMC 或 SSH 操作。
   - 較新的核心（例如 6.8 的 HWE 核心）：vfio-pci 接管顯示卡時，通常會自己移除佔住它的開機 framebuffer，多半不用加參數；還是出現上面的訊息時，一樣加 `initcall_blacklist=sysfb_init`。
3. 改完以後，`sudo dmesg | grep -i 'BAR.*reserv'` 沒有輸出、VM 裡 `nvidia-smi` 看得到 4090，就完成了。VM 裡的驅動還是載入失敗時，請回到第 1 項。

這一節沒有實測過，實際情況和主機板、韌體有關。

## GPU 伺服器：VM 和防火牆

用腳本時，這一節是 GPU 伺服器其餘的步驟：隔離網路、SWITCH_IP、防火牆和 hook、映像、建立 VM。

### 1. 安裝套件、建立隔離網路

```sh
sudo apt install qemu-system-x86 libvirt-daemon-system virtinst ovmf cloud-image-utils ubuntu-cloudimage-keyring nftables tcpdump
# 停用 libvirt 預設的 NAT 網路 default，免得 VM 不小心接上去。
# 先確認沒有別的 VM 接在上面（有輸出的話不要停用；腳本這時也不動它，tp-vm-check.py 會確保 tp-gpu-vm 不接它）
for d in $(sudo virsh list --all --name); do sudo virsh dumpxml "$d" | grep -q "network='default'" && echo "$d 接在 default"; done
sudo virsh net-destroy default; sudo virsh net-autostart --disable default
# 要恢復：sudo virsh net-autostart default && sudo virsh net-start default
# tp-gpu-vm 專用的隔離網路 tp-vm：只有 172.31.251.1（GPU 伺服器）和 .2（VM），不轉送、不做 NAT、沒有 DHCP 和 DNS
sudo virsh net-define host/tp-vm-network.xml
sudo virsh net-autostart tp-vm
sudo virsh net-start tp-vm
ip -br addr show tpvm0                   # 172.31.251.1/30
```

### 2. 防火牆、設定檢查、hook（要在建立 VM 之前）

```sh
# 先確認 2222–2299 埠沒有別的程式在用（應該沒有輸出）：防火牆會讓這些埠只接受 Switch 連進來
sudo ss -Hltnp '( sport >= :2222 and sport <= :2299 )'

# 檔案放到 /srv/tp-vm，只有 root 能修改（libvirt 和 systemd 以 root 執行它們；tp-vm-check.py 會檢查）
sudo install -d -o root -g root -m 755 /srv/tp-vm
sudo install -o root -g root -m 644 host/vm-firewall.sh host/tp-vm-check.py /srv/tp-vm/

# 防火牆設定：SWITCH_IP 是「臺北 Switch」最後找到的位址
sudo tee /etc/default/tp-vm-firewall >/dev/null <<'EOF'
SWITCH_IP=10.x.x.x
PORTS=2222-2299
EOF
sudo sh /srv/tp-vm/vm-firewall.sh print     # 只印出會套用的規則，不做任何修改
sudo sh /srv/tp-vm/vm-firewall.sh           # 套用

# libvirt hook：VM 每次啟動前，先套用防火牆、檢查設定
sudo install -d -o root -g root -m 755 /etc/libvirt/hooks /etc/libvirt/hooks/qemu.d
sudo install -o root -g root -m 755 host/tp-gpu-vm /etc/libvirt/hooks/qemu.d/
sudo systemctl restart libvirtd             # 第一次放 hook 後要重新啟動，libvirt 才會用它

# 每分鐘的檢查，以及轉送埠的 systemd 檔
sudo install -o root -g root -m 644 host/systemd/tp-vm-guard.service host/systemd/tp-vm-guard.timer \
  'host/systemd/tp-vm-proxy@.service' /etc/systemd/system/
# 先用部署值產生 socket unit；原始範本保留 @GPU_VPN_IP@。
sudo python3 -I - "${GPU_VPN_IP:?}" <<'PY'
import ipaddress
import os
from pathlib import Path
import sys

ip = ipaddress.IPv4Address(sys.argv[1])
if (ip in ipaddress.IPv4Network("0.0.0.0/8") or ip in ipaddress.IPv4Network("172.31.251.0/30")
        or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved):
    raise SystemExit("請使用 GPU 的 VPN 單播 IPv4")
name = "tp-vm-proxy@.socket"
src = (Path("host/systemd") / name).read_text()
if "ListenStream=@GPU_VPN_IP@:%i" not in src.splitlines():
    raise SystemExit("socket 範本版本不符")
dst = Path("/etc/systemd/system") / name
tmp = dst.with_suffix(".new")
tmp.write_text(src.replace("@GPU_VPN_IP@", str(ip)))
tmp.chmod(0o644)
os.replace(tmp, dst)
PY
sudo systemctl daemon-reload
sudo systemctl enable --now tp-vm-guard.timer
```

### 3. 建立 VM

```sh
# Ubuntu 24.04 的 cloud image，先驗證簽章和雜湊值
cd /var/lib/libvirt/images
sudo wget -q https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img \
  https://cloud-images.ubuntu.com/noble/current/SHA256SUMS \
  https://cloud-images.ubuntu.com/noble/current/SHA256SUMS.gpg
gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS   # Good signature
sha256sum --ignore-missing -c SHA256SUMS                    # noble-server-cloudimg-amd64.img: OK
sudo qemu-img convert -O qcow2 noble-server-cloudimg-amd64.img tp-gpu-vm.qcow2
sudo qemu-img resize tp-gpu-vm.qcow2 500G                   # 依需要調整

# cloud-init：先把 user-data.yaml 裡的 ssh-ed25519 AAAA_REPLACE_WITH_IT_ADMIN_PUBLIC_KEY it-admin 換成 IT 的公開金鑰
cd ~/taipei-gpu/host/cloud-init
nano user-data.yaml
sudo cloud-localds --network-config=network-config.yaml /var/lib/libvirt/images/tp-gpu-vm-seed.iso user-data.yaml meta-data.yaml

# 建立並啟動 VM。PCI 位址換成上一節查到的（01:00.0 → pci_0000_01_00_0）；記憶體、CPU 數依 GPU 伺服器調整。
# VM 的記憶體在執行時整塊鎖住，GPU 伺服器至少留 16 GB 給自己。discard=unmap：VM 裡刪掉的檔案會還給 GPU 伺服器的磁碟
# --os-variant 只影響預設的虛擬硬體；22.04 的 osinfo-db 不一定認得 24.04，用 20.04 即可
sudo virt-install \
  --name tp-gpu-vm \
  --memory 65536 --vcpus 16 --cpu host-passthrough \
  --machine q35 --boot uefi \
  --os-variant ubuntu20.04 \
  --import \
  --disk path=/var/lib/libvirt/images/tp-gpu-vm.qcow2,format=qcow2,bus=virtio,discard=unmap \
  --disk path=/var/lib/libvirt/images/tp-gpu-vm-seed.iso,device=cdrom \
  --network network=tp-vm,model=virtio \
  --hostdev pci_0000_01_00_0 --hostdev pci_0000_01_00_1 \
  --memballoon none \
  --graphics none --console pty,target_type=serial \
  --noautoconsole
sudo virsh autostart tp-gpu-vm

# 再檢查一次（hook 在啟動前已經檢查過）
sudo virsh dumpxml --inactive tp-gpu-vm | python3 -I /srv/tp-vm/tp-vm-check.py check -   # 沒有發現問題。
sudo python3 -I /srv/tp-vm/tp-vm-check.py guard     # tp-gpu-vm（running）：設定、tp-vm 網路、tpvm0 都符合。
```

GPU 伺服器關機時，要先正常關閉 VM。直通 GPU 的 VM 不能「暫停並保存狀態」，這是 libvirt-guests 預設的做法。這個設定是整台 GPU 伺服器共用的：這台的其他 VM 關機時也會改成正常關閉。

```sh
sudoedit /etc/default/libvirt-guests      # 設定 ON_SHUTDOWN=shutdown、SHUTDOWN_TIMEOUT=120
```

第一次登入 VM。等一兩分鐘讓 cloud-init 跑完，再從 GPU 伺服器登入：

```sh
ssh tpadmin@172.31.251.2
cloud-init status --wait                  # status: done
lspci -nn | grep -i nvidia                # 看得到 4090（還沒裝驅動）
```

IT 的私鑰不想放在 GPU 伺服器上時，可以在自己的電腦執行 `ssh -J <你在 GPU 伺服器的帳號>@"${GPU_VPN_IP:?}" tpadmin@172.31.251.2`。

### 4. 轉送埠

每位同事一個埠（user1 是 2222）。一次把 2222–2299 全部開好，之後新增同事就不用再動 GPU 伺服器。沒有容器的埠，連線會被 VM 拒絕。

```sh
# 先確認已用上節的實際 VPN 位址產生 tp-vm-proxy@.socket
sudo systemctl enable --now $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299)
# GPU 伺服器有啟用 ufw 時，放行 Switch 連到這些埠
sudo ufw allow proto tcp from <SWITCH_IP> to "${GPU_VPN_IP:?}" port 2222:2299
```

## VM 裡：驅動、Docker、映像

用腳本時，這一節是 VM 的前五步（驅動、Docker、版本、載入共用映像），以及建置用的電腦的 `build`。

### VM 的維護連線（安裝和更新時才開）

VM 不能上網。要安裝或更新套件時，從 GPU 伺服器開一條 SSH 連線，借給 VM 一個 SOCKS proxy，只能連到四個網站名稱（`PermitRemoteOpen` 照名稱和埠比對，直接寫 IP 會被拒絕）。關掉這條連線後，VM 又連不出去了。

```sh
# GPU 伺服器上：
ssh -R 1080 -o ExitOnForwardFailure=yes \
  -o PermitRemoteOpen='archive.ubuntu.com:80 security.ubuntu.com:80 download.docker.com:443 nvidia.github.io:443' \
  tpadmin@172.31.251.2

# 以下在這個連線裡（VM 上）執行。已經有容器時，先停止所有容器：
sudo systemctl stop tp-gpu.service
sudo tee /etc/apt/apt.conf.d/99tp-proxy >/dev/null <<'EOF'
Acquire::http::Proxy "socks5h://127.0.0.1:1080";
Acquire::https::Proxy "socks5h://127.0.0.1:1080";
EOF
sudo apt update && sudo apt full-upgrade -y
```

做完後：

```sh
sudo rm /etc/apt/apt.conf.d/99tp-proxy
sudo reboot                  # 核心或驅動有更新時（NVIDIA 驅動更新後一定要，不然容器用不了 GPU）；否則執行 sudo systemctl start tp-gpu.service
```

- `-R 1080` 只在 VM 的 127.0.0.1 上開 proxy，SSH 連線一關就消失。
- 連線開著的時候，VM 上的任何程式都能經由它連到這四個網站名稱，所以先停止容器，用完就關。其中 download.docker.com、nvidia.github.io 放在 CDN 上，同一批 CDN 伺服器也服務別的網站，所以嚴格說不等於「只連得到這四個網站的內容」。容器用不到這個 proxy：它只開在 VM 的 127.0.0.1 上，VM 的防火牆也擋下容器送往 VM 本身的封包。
- 名稱由 GPU 伺服器查詢（`socks5h`），VM 不需要 DNS。
- VM 的 apt 來源要是 `archive.ubuntu.com` 和 `security.ubuntu.com`，這是 Ubuntu 雲端映像的預設值。改用其他鏡像站時，`PermitRemoteOpen` 也要改成那個網站，否則 apt 會連不上。

### 第一次安裝：驅動、Docker、NVIDIA Container Toolkit

在維護連線裡執行：

```sh
# NVIDIA 驅動（Ubuntu 套件庫的 server 版）
sudo apt install -y ubuntu-drivers-common nftables
sudo ubuntu-drivers list --gpgpu                    # 例如 nvidia-driver-570-server
sudo ubuntu-drivers install --gpgpu
sudo apt install -y nvidia-utils-570-server         # nvidia-smi；版本換成上面裝的

# Docker 官方套件庫
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL --proxy socks5h://127.0.0.1:1080 https://download.docker.com/linux/ubuntu/gpg | sudo tee /etc/apt/keyrings/docker.asc >/dev/null
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" | sudo tee /etc/apt/sources.list.d/docker.list

# NVIDIA Container Toolkit 套件庫
curl -fsSL --proxy socks5h://127.0.0.1:1080 https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL --proxy socks5h://127.0.0.1:1080 https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo rm /etc/apt/apt.conf.d/99tp-proxy
sudo reboot
```

重新開機後再登入，對照「版本要求」：

```sh
nvidia-smi                                # 看得到 4090；右上角的 CUDA Version 不低於 12.6
docker --version; docker compose version; runc --version; nvidia-ctk --version
```

- `nvidia-smi` 說找不到驅動時，先看 `sudo dmesg | grep -i nvidia`。VM 用 UEFI 開機，如果開了安全開機，沒有簽章的驅動模組會被擋下（`mokutil --sb-state` 查看）。ubuntu-drivers 一般會裝 Canonical 簽章過的模組，不會被擋。
- Docker 的 iptables 功能保持開啟（預設就是開的）。GPU 伺服器轉進來的連線，靠 Docker 的位址轉換（DNAT）送進容器。`/etc/docker/daemon.json` 設了 `"iptables": false` 的話，連線會改走 docker-proxy，被防火牆擋下，同事就連不進來。
- 不需要啟用 `nftables.service`，只要有 `nft` 指令（上面已經裝了 nftables）。

### 共用映像 tp-gpu-base（在建置用的電腦上）

建置時要從 Docker Hub、PyPI、download.pytorch.org 下載，並執行套件的安裝步驟。所以在建置用的電腦上建置，再把映像檔搬進 VM，GPU 伺服器和 VM 都不需要對外連線。

用腳本時，在建置用的電腦執行 `python3 -I taipei-it.py build`，它做的就是下面這幾個指令。手動的話，進到 `container/` 資料夾：

```sh
docker build -f Dockerfile.base -t tp-gpu-base:latest .
# 要換 CUDA 版本，例如 12.8：
#   docker build -f Dockerfile.base -t tp-gpu-base:latest \
#     --build-arg BASE_IMAGE=nvidia/cuda:12.8.1-runtime-ubuntu24.04 \
#     --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128 .
docker save tp-gpu-base:latest | gzip > tp-gpu-base.tar.gz
sha256sum tp-gpu-base.tar.gz
```

把 `tp-gpu-base.tar.gz` 搬到 GPU 伺服器，再送進 VM：

```sh
# GPU 伺服器上（設定包的資料夾）：
scp tp-gpu-base.tar.gz tpadmin@172.31.251.2:
scp -r container tpadmin@172.31.251.2:tp-gpu-container
# VM 裡：
sha256sum tp-gpu-base.tar.gz             # 和建置機上的值相同
sudo docker load -i tp-gpu-base.tar.gz
# 確認看得到 GPU。請在啟用 systemd 服務之前執行：之後 check-containers.py 會把 compose 以外的 tp-gpu 容器當成違規
# 用和同事的容器一樣的限制試跑：唯讀、沒有特權、不是 root
sudo docker run --rm --gpus all --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --user 65534:65534 tp-gpu-base:latest nvidia-smi
rm tp-gpu-base.tar.gz                    # 載入後就可以刪掉，省下 VM 的磁碟空間
```

### 每位同事的映像（在 VM 裡，不需要網路）

`compose.yaml` 會用 `Dockerfile` 在 `tp-gpu-base` 之上加入帳號 `dev`，UID 依每位同事設定。建置時不能上網，也不從任何 registry 下載。指令在下一節的第 5 步。

## VM 裡：建立第一個容器（以 user1 為例）

用腳本時，這一節是 VM 的最後一步「安裝設定包、防火牆和 systemd 服務」，以及選單的「新增同事」：

- 腳本用 `/srv/tp-gpu/users.json` 記錄每位同事的編號、名稱、埠、UID 和公開金鑰，以及記憶體、CPU 上限和 `/data`。
- 每次新增或移除同事、改上限或 `/data` 時，依它重新產生 `/srv/tp-gpu/build/compose.yaml`：設定包的 `compose.yaml` 是範本，每位同事一段 service。
- 所以用腳本時，不要手動修改 `/srv/tp-gpu/build/compose.yaml`。
- 「新增同事」貼上申請碼時，腳本分配編號 N、埠（2222 起）、UID（61001 起，確認 VM 上沒有這個 UID 的帳號），建立 `/srv/tp-gpu/userN` 的 workspace、state、keys；把同事自己的公開金鑰寫入 `authorized_keys`（通道金鑰不會放進容器）；只建置並啟動這一個容器（不中斷其他人），執行 `check-containers.py`；讀取容器的 SSH 主機金鑰，印出開通碼。GPU 伺服器的轉送埠和防火牆在設定時已經涵蓋所有容器，不用改。
- 同一個名稱再貼一次申請碼、同事的金鑰相同時：再印一次開通碼；`authorized_keys` 被改過的話，順便寫回登記的金鑰；東京跳板換了通道金鑰時，腳本會說明，請用新的開通碼在 Switch 重新登記。
- Switch 的「登記同事」登記的是開通碼裡的通道金鑰，只能轉送到這位同事的容器埠。

手動的話，在 VM 裡執行：

```sh
# 0. 設定包放到 /srv/tp-gpu/build，只有 root 能修改（systemd 以 root 執行裡面的腳本，check-containers.py 會檢查）
sudo install -d -o root -g root -m 755 /srv/tp-gpu /srv/tp-gpu/build
sudo cp -r ~/tp-gpu-container/. /srv/tp-gpu/build/
sudo chown -R root:root /srv/tp-gpu/build
sudo chmod -R go-w /srv/tp-gpu/build
cd /srv/tp-gpu/build

# 1. 防火牆設定。JUMP_IP 是唯一能連進容器的來源：GPU 伺服器在 tpvm0 上的位址（tp-vm-proxy 從這裡連進來）
sudo tee /etc/default/tp-gpu-firewall >/dev/null <<'EOF'
JUMP_IP=172.31.251.1
EOF
sudo sh firewall.sh print                # 只印出會套用的規則，不做任何修改

# 2. 依 VM 的記憶體和同事人數，調整 compose.yaml 的 mem_limit、memswap_limit（每個容器的上限，tmpfs 也算在裡面）。
#    所有容器的上限加起來可以超過 VM 的記憶體（大家通常不會同時用滿），但同時用滿時，VM 的核心會結束某個容器裡的程式
sudoedit compose.yaml

# 3. 這位同事的目錄。UID/GID 61001 對應容器裡的 dev，VM 上不能有這個 UID 的帳號
getent passwd 61001 && echo "VM 上已經有 UID 61001，請換一個" || echo "可以用"
sudo install -d -o 61001 -g 61001 -m 750 /srv/tp-gpu/user1/workspace
sudo install -d -o 61001 -g 61001 -m 700 /srv/tp-gpu/user1/state
sudo install -d -o root -g root -m 755 /srv/tp-gpu/user1/keys

# 4. 放入同事自己的公開金鑰（同事的 ~/.ssh/tp_gpu_ed25519.pub 的 ssh-ed25519 AAAA… 兩段；不是通道金鑰），後面加上 tp:名稱
sudo tee /srv/tp-gpu/user1/keys/authorized_keys >/dev/null <<'EOF'
ssh-ed25519 AAAA...（同事的公開金鑰）... tp:名稱
EOF
sudo chmod 644 /srv/tp-gpu/user1/keys/authorized_keys

# 5. 建置這位同事的映像（需要先有 tp-gpu-base）
sudo docker compose build

# 6. 安裝 systemd 服務並啟動：先套用防火牆，再啟動容器，再檢查設定
sudo install -m 644 systemd/tp-gpu.service systemd/tp-gpu-firewall.service systemd/tp-gpu-firewall.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tp-gpu.service tp-gpu-firewall.timer
systemctl status tp-gpu.service          # active (exited) 表示成功；失敗時原因在 journalctl -u tp-gpu.service
sudo docker compose logs tp-gpu-user1    # 看到 "Server listening on 0.0.0.0 port 2222" 就是啟動了
```

注意事項：

- `compose.yaml` 已經把 SSH 埠開在 VM 的 `172.31.251.2` 上（user1 是 `172.31.251.2:2222:2222`），不用修改。
- `keys` 目錄和 `authorized_keys` 的擁有者必須是 root，而且不能讓其他人寫入，否則 sshd 會拒絕登入（StrictModes）。sshd 的錯誤訊息在 `docker compose logs`。
- `state` 目錄存放容器的 SSH 主機金鑰。請保留這個目錄；刪掉的話，同事那邊會出現「主機金鑰已改變」的錯誤。這時在 VM 的選單選「再印一次某位同事的開通碼」，把新的開通碼交給東京管理員（他會產生新的連線碼給同事）。
- 最後確認 Switch 已經登記這位同事的通道金鑰，GPU 伺服器的 `tp-vm-proxy@2222.socket` 在等連線，再把開通碼交給東京管理員。

## 防火牆

兩層防火牆都在 nftables 裡建立自己的一張表，比 libvirt、Docker、ufw 的規則先檢查（priority -10）。nftables 裡，任何一張表丟棄的封包，其他表都不能再放行。所以清空 iptables、重新載入 ufw、重新啟動 libvirt 或 Docker，都不會讓這些規則失效。只有刪掉這張表，或清空整個 nftables，才會讓規則失效。

每次套用都是一個交易，新規則一次生效，中間沒有空窗；套用失敗時，舊規則保持不變。

### GPU 伺服器：`vm-firewall.sh`（表 `inet tp_vm`）

SWITCH_IP 是 10.0.0.5、PORTS 用預設值時，套用的規則如下：

```
table inet tp_vm {
	chain from_vm {
		ip saddr != 172.31.251.2 drop
		ct state established,related ct direction reply return
		drop
	}
	chain to_vm {
		meta nfproto ipv6 drop
		ip daddr 172.31.251.2 tcp dport { 22, 2222-2299 } return
		drop
	}
	chain input {
		type filter hook input priority -10; policy accept;
		iifname "tpvm0" jump from_vm
		ip saddr 172.31.251.0/30 jump from_vm
		tcp dport 2222-2299 ct direction reply return
		tcp dport 2222-2299 meta nfproto ipv6 drop
		tcp dport 2222-2299 ip saddr != 10.0.0.5 drop
	}
	chain forward {
		type filter hook forward priority -10; policy accept;
		iifname "tpvm0" drop
		oifname "tpvm0" drop
		ip saddr 172.31.251.0/30 drop
		ip daddr 172.31.251.0/30 drop
	}
	chain output {
		type filter hook output priority -10; policy accept;
		oifname "tpvm0" jump to_vm
		ip daddr 172.31.251.0/30 jump to_vm
	}
}
```

- **VM 送給 GPU 伺服器的封包**（`from_vm`，input）：來源不是 VM 的位址（172.31.251.2）就丟棄。只放行「回應」，也就是 GPU 伺服器先連進 VM 那條連線的回傳封包。其餘一律丟棄，所以 VM 連不到 GPU 伺服器上的任何服務。
- **轉送**（forward）：進出 tpvm0 或 VM 網段的封包一律丟棄。GPU 伺服器不替 VM 轉送封包，也不讓其他機器的封包轉進 VM。
- **GPU 伺服器送進 VM 的封包**（`to_vm`，output）：只放行連到 VM 22 埠和 2222–2299 埠的 IPv4 封包，其餘丟棄，包括廣播和 IPv6。
- **2222–2299 埠的入口**（input）：來源不是 SWITCH_IP 就丟棄，IPv6 也丟棄。GPU 伺服器自己連出去的連線剛好用到這些本機埠時，回傳的封包不受影響（`ct direction reply`）。
- 介面名稱和網段各有一條規則，任一條符合就套用。
- **常用指令**：
  - `sudo sh /srv/tp-vm/vm-firewall.sh status`：顯示並檢查規則，規則不在或被改過時結束碼為 1
  - `sudo sh /srv/tp-vm/vm-firewall.sh print`：只印出規則，不做任何修改
  - `sudo sh /srv/tp-vm/vm-firewall.sh remove`：移除（請先關掉 VM）

### VM 裡：`firewall.sh`（表 `inet tp_gpu`）

JUMP_IP 是 172.31.251.1、其他用預設值時，套用的規則如下：

```
table inet tp_gpu {
	chain from_containers {
		ct state established,related ct direction reply return
		drop
	}
	chain to_containers {
		ct state related icmp type destination-unreachable icmp code 4 return
		drop
	}
	chain forward {
		type filter hook forward priority -10; policy accept;
		oifname "tp-gpu0" meta nfproto ipv6 drop
		iifname != "tp-gpu0" oifname "tp-gpu0" ct state related icmp type destination-unreachable icmp code 4 accept
		oifname "tp-gpu0" ip saddr != 172.31.251.1 drop
		ip daddr 172.31.250.0/24 ip saddr != 172.31.251.1 drop
		iifname "tp-gpu0" jump from_containers
		ip saddr 172.31.250.0/24 jump from_containers
	}
	chain input {
		type filter hook input priority -10; policy accept;
		iifname "tp-gpu0" jump from_containers
		ip saddr 172.31.250.0/24 jump from_containers
	}
	chain output {
		type filter hook output priority -10; policy accept;
		oifname "tp-gpu0" jump to_containers
		ip daddr 172.31.250.0/24 jump to_containers
	}
}
```

- **容器送出的封包**（`from_containers`）：只放行「回應」，也就是 GPU 伺服器先連進來那條連線的回傳封包。其餘一律丟棄，包括往 VM 本身的封包（input）。
- **從其他機器送進容器的封包**（forward）：來源不是 JUMP_IP（GPU 伺服器）就丟棄。介面名稱和網段各有一條規則，任一條符合就丟。唯一的例外是路由器對既有連線回報「封包太大」的 ICMP（只接受從容器網路以外送來的），少了它，大量傳輸可能卡住。IPv6 一律丟棄。
- **VM 本身送進容器的封包**（`to_containers`，output）：一律丟棄，包括 VM 上的程式、VM 發出的廣播（例如 mDNS），以及 Docker 的 docker-proxy。例外同樣只有「封包太大」的 ICMP。所以在 VM 上也連不到容器的 SSH，連入測試要在 GPU 伺服器或 Switch 上做。
- **設定**：網段和介面名稱必須和 `compose.yaml` 一致。要改的話，在 `/etc/default/tp-gpu-firewall` 加上 `SUBNET=`、`BRIDGE=`。`check-containers.py` 會比對兩邊。
- **常用指令**：
  - `sudo sh /srv/tp-gpu/build/firewall.sh status`：顯示並檢查規則，規則不在或被改過時結束碼為 1
  - `sudo sh /srv/tp-gpu/build/firewall.sh print`：只印出規則，不做任何修改
  - `sudo sh /srv/tp-gpu/build/firewall.sh remove`：移除

### 兩層都要注意

- `nftables.service`（Ubuntu 的 `/etc/nftables.conf` 開頭是 `flush ruleset`），或其他會重新載入整份 nftables 設定的工具，會把這兩張表一起清掉。timer 會在一分鐘內補回，但中間有空窗。主機有這類工具時，請改成不清空整份設定，或把這兩張表納入它的設定。
- journal 裡出現「規則被刪除或改動過」，表示有人或某個工具動過 nftables，請查明原因。
- 兩個腳本都只用模擬的 nft 測過，產生的規則用真的 nft 檢查過文法（`nft -c`），但沒有在真實核心上載入過。萬一規則有問題，套用會失敗：GPU 伺服器的 VM 不會啟動，VM 裡的容器也不會啟動。

## 開機與自動檢查

### GPU 伺服器

- **開機時**：libvirt 自動啟動 tp-vm 網路和 tp-gpu-vm。VM 啟動前，libvirt hook（`/etc/libvirt/hooks/qemu.d/tp-gpu-vm`，執行 `tp-vm-check.py hook`）依序：
  1. 檢查 `/srv/tp-vm` 裡的檔案、hook 和 `/etc/default/tp-vm-firewall` 只有 root 能修改
  2. 套用 GPU 伺服器的防火牆
  3. 檢查 VM 的設定（見「隔離方式」）

  任何一步失敗，VM 就不會啟動。
- **這台的其他 VM**：hook 也會檢查它們，但只在確定它接到 tp-vm 網路時才擋下。檢查程式本身出錯（例如 `/srv/tp-vm` 的檔案權限不對）時，只擋 tp-gpu-vm，不影響其他 VM 啟動。
- **每分鐘一次**：`tp-vm-guard.timer` 執行 `tp-vm-guard.service`。它會在規則被刪除或改動時重新套用防火牆，再檢查 VM 正在執行的設定、tp-vm 網路，以及 tpvm0 上接了什麼。任何一步失敗就把 VM 關掉（`virsh destroy`）。VM 不會自動重新啟動；修正後執行 `sudo virsh start tp-gpu-vm`。紀錄在 `journalctl -u tp-vm-guard.service`。
- **轉送埠**：`tp-vm-proxy@<埠>.socket` 開機就聽 部署時選定的 VPN IPv4 的這個埠，有連線時才啟動轉送程式。
- **關機時**：libvirt-guests 先正常關閉 VM（`ON_SHUTDOWN=shutdown`）。
- `tp-vm-check.py` 防的是設定錯誤，例如有人在 virt-manager 裡幫 VM 加了 GPU 伺服器的資料夾、把網路改成 NAT、把 VNC 開在 0.0.0.0、多直通了一個裝置。它不是用來防有 root 權限、故意繞過的人。

### VM 裡

- **開機時**：`compose.yaml` 設了 `restart: "no"`，開機時 Docker 不會自己啟動容器。`tp-gpu.service` 依序：
  1. 套用防火牆（失敗就停在這裡）
  2. `docker compose up -d`
  3. 執行 `check-containers.py`

  任何一步失敗，都會停止所有容器。
- **每分鐘一次**：`tp-gpu-firewall.timer` 執行 `tp-gpu-firewall.service`。它會在規則被刪除或改動時重新套用，再執行 `check-containers.py`；任何一步失敗就停止所有容器。紀錄在 `journalctl -u tp-gpu-firewall.service`。
- **`check-containers.py` 檢查的容器**：compose 專案 `tp-gpu` 的容器、接在 `tp-gpu-net` 上的容器，以及用 tp-gpu 映像建立的容器。所以不要在 compose 之外用 tp-gpu 映像啟動容器，它們會被當成違規而全部停止。
- **`check-containers.py` 檢查的項目**：
  - 隔離設定：不是 privileged、不和 VM 共用命名空間、`read_only`、`cap_drop: ALL`、只有 `no-new-privileges`，沒有關掉 seccomp、AppArmor
  - 執行身分：不是 root，UID 不重複，VM 上沒有同 UID 的帳號
  - 掛載：只掛 `/srv/tp-gpu` 底下的目錄（解開符號連結後），不掛設定包目錄，唯讀的掛載真的是唯讀，同事之間不共用可寫入的目錄
  - 網路：網路、網段、介面名稱、icc、NAT、IPv6、DNS、對外開的埠，以及 VM 的 `bridge-nf-call-iptables`（有容器在執行時）
  - 其他：`restart`、資源上限
  - 檔案權限：設定包裡的檔案和 `/etc/default/tp-gpu-firewall` 只有 root 能修改
- **唯讀系統檔案的例外**：如果 GPU 容器因為系統檔案唯讀而啟動不了，可以先把 `compose.yaml` 的 `read_only` 改成 `false`，並在 `/etc/default/tp-gpu-firewall` 加上 `ALLOW_WRITABLE_ROOTFS=yes`。照 runc 執行 NVIDIA hook 的順序，理論上不會發生，但沒有實測過。發生的話也請告訴我們。

## 東京端的細節

東京管理員和同事的操作見 `手冊-東京管理員.md`、`手冊-同事.md`。這一節是 `tokyo-admin.py`、`install-tp.py` 和 `tp` 實際做的事，審核和排除問題時參考。

### 東京跳板（`tokyo-admin.py jump`）

貼上臺北碼時，腳本先從跳板連到 Switch，確認主機金鑰和臺北碼裡的相同，問過以後設定：

- **通道服務的帳號和設定**：系統帳號 `tp-tunnel`（不能登入、沒有家目錄）和資料夾 `/etc/tp-tunnel`（資料夾 750、檔案 640、私鑰 600）。Switch 的位址、主機金鑰（`known_hosts`），以及每位同事的通道私鑰（`/etc/tp-tunnel/keys/<名稱>`），都只放在這裡，只有 root 和 `tp-tunnel` 能讀。
- **通道服務 `tp-tunnel@.service`**（systemd）：開通同事時才為那位同事啟動。以 `tp-tunnel` 帳號執行 `ssh -N -L 127.0.0.1:<入口埠>:<GPU 伺服器>:<容器埠> tp-switch`：嚴格核對 Switch 的主機金鑰，不用 ssh-agent，轉送開不起來就結束，斷線後 10 秒重連；通道卡住、沒有回應時約 45 秒後發現，關掉重連。
- **轉送帳號 `tp-relay`**（`relay/setup-relay.sh`）：只能從 Claude Code 伺服器登入，只能轉送到跳板本機的入口埠（`127.0.0.1:24222`–`24299`，也就是 22000 加上容器埠）；每位同事的金鑰再限制到自己的入口埠。腳本比對 root 和其他帳號在套用前後的 sshd 有效設定，有任何不同就還原，不重新載入 sshd。
- 入口埠只聽 `127.0.0.1`，別的機器連不到。跳板上的帳號都連得到每位同事的入口，也就是每位同事容器的 SSH 埠；容器只接受那位同事的金鑰，所以連得到也登不進去。

「開通同事」時，腳本：

1. 確認開通碼和登記的同事相同（名稱、同事的金鑰、通道金鑰），GPU 伺服器和臺北碼裡的相同，容器埠在臺北碼的範圍內、沒有分給別人；
2. 啟動這位同事的通道 `tp-tunnel@<名稱>`；
3. 經入口取得主機金鑰，確認是開通碼裡這位同事的容器的，不是 Switch 或別台；
4. 確認了才在 `tp-relay` 登記同事的金鑰（只能轉送到這位同事的入口），印出連線碼。沒通的話不登記、不產生連線碼，並停掉剛啟動的通道。

「臺北碼換了」：先核對新的 Switch 的主機金鑰，再用新的設定重新啟動每位同事的通道，確認都通到各自的容器。設定碼和連線碼不變。

「檢查設定」：從跳板連到 Switch 核對主機金鑰，檢查通道服務的設定檔，對每位同事，經那位同事的入口確認通到那位同事的容器；沒通的從通道的記錄（`journalctl -u tp-tunnel@<名稱>`）說明原因，最後問要不要重新啟動沒通的通道再試一次。

**臺北的位址在跳板上的哪裡**：`/etc/tp-tunnel/`（root 和 `tp-tunnel`）；`/var/lib/tp-gpu-setup/tokyo-jump.json`、`/var/log/tp-gpu-setup.log`（只有 root）；系統日誌（root 和 `adm`、`systemd-journal` 群組）；跳板上的任何帳號用 `ps`、`ss` 看得到（見「目的」）。上一版有兩個間接的線索，這一版都沒有了：設定碼裡不再有 Switch 的主機金鑰（之前可能拿它到網路掃描服務查出 IP），同事的 SSH 設定裡也不再有 GPU 伺服器的內網 IP。

### 東京 Claude Code 伺服器（`tokyo-admin.py claude`）

確認有 `ssh`、`rsync`，貼上設定碼後從這台連到跳板核對主機金鑰，把 `install-tp.py`、`tp` 和設定碼放到 `/opt/tp-gpu`（只有 root 能修改）。設定包資料夾本身也要只有管理員能修改：別的帳號改得到時，腳本拒絕，並印出修正的指令。

### 同事的安裝腳本（`install-tp.py`）

- 產生專用金鑰 `~/.ssh/tp_gpu_ed25519`（沒有密碼：Claude Code 斷線後要能自己重連），印出同事碼。
- 貼上連線碼後：寫好 `~/.ssh/tp-gpu.conf`（主機別名 `tp-gpu`，經跳板（`ProxyJump`，別名 `tp-hop1`）連到 `127.0.0.1:<入口埠>`；這個 `127.0.0.1` 是跳板自己），只認跳板和容器的主機金鑰（`~/.ssh/tp-gpu.known_hosts`），不轉送 agent、X11 和任何連接埠；在 `~/.ssh/config` 的第一行加上 `Include`（放第一行，同事自己的 `Host *` 設定才蓋不掉）。
- 經跳板連到容器測試，也看容器裡看不看得到 GPU。連不上時說明卡在哪裡（東京跳板、入口、容器）和該找誰。
- 安裝 `~/.local/bin/tp`，設定 PATH，在 `~/.claude/CLAUDE.md` 的 `<!-- >>> tp-gpu >>> -->` 和 `<!-- <<< tp-gpu <<< -->` 之間寫好給 Claude Code 的規則：只有需要 GPU 或長時間運算時才用 `tp`；每個專案第一次用時先 `tp info`、問同事、同意後才 `tp sync`；超過 1 分鐘用 `tp bg`；只印摘要；連不上時執行一次 `tp up`，還是不通就停下來，不改 SSH 設定、不重產金鑰。
- 可以重複執行，沿用同事的金鑰。一般更新會視情況保留 `tp-gpu.conf.bak`、`config.bak-tp-gpu`、`~/.claude/CLAUDE.md.bak-tp-gpu-<時間>`。升級含舊版 `tp-hop2` 的套件專用 SSH 設定會直接重建，避免另存含 Switch 位址的副本。若通用 SSH 設定或上述 SSH 備份已含舊路線，安裝程式會列出檔名並暫停，請管理員將舊路線移到同事讀不到的位置。

### `tp` 的規則

- **專案根目錄**：從目前的資料夾往上找到的第一個有 `.tp-project` 檔的資料夾；沒有的話是 git 的根目錄；不是 git 專案就是目前的資料夾。容器裡的位置是 `/workspace/<專案根目錄的名稱>`（`.tp-project` 的第一行可以指定另一個名稱）。家目錄本身不能當專案根目錄。兩個不同的資料夾同名時，第二個被拒絕；同一個專案搬了位置，確認後執行 `tp sync --moved`。
- **同步**：只從東京到容器，以東京為準。還沒 `tp sync` 過的資料夾，`tp run`、`tp bg`、`tp push` 等都會拒絕。東京刪掉的檔案，容器裡會留著（`tp prune` 列出，`--yes` 才刪）。
- **不會自動同步**：任何一層的 `.git .venv __pycache__ .DS_Store .claude`；機密檔案 `.env`、`.env.*`、`*.pem`、`id_rsa*`、`id_ecdsa*`、`id_ed25519*`、`.netrc`、`.aws`、`.ssh`、`credentials*.json`、`CLAUDE.local.md`；專案根目錄的 `data outputs runs checkpoints wandb venv`；專案根目錄 `.tpignore` 裡寫的（rsync 的寫法，一行一個；`+ 檔名` 表示要同步某個被排除的檔案）。
- **`tp pull`**：只拉不會同步的路徑（`outputs runs checkpoints wandb data`，或 `.tpignore` 裡寫了的第一層名稱），其他路徑拉回來會在下次同步時蓋掉容器裡較新的檔案，所以拒絕。超過 1 GB 要加 `--big`；東京剩下的空間不到「檔案大小加 1 GB」時拒絕。不拉指向外面的符號連結，也不拉 `CLAUDE.md`、`.claude`（免得容器裡的檔案變成給 Claude 的指示）。
- **結束碼**：255 一定是連不上（容器裡的指令自己結束碼是 255 時回報 254）；`tp` 自己的錯誤（用法不對、被拒絕）是 2；其他是指令自己的結束碼。
- **連線**：`tp` 共用一條 SSH 連線，8 小時沒用自動關閉；網路斷約 1 分鐘後關閉，下一個 `tp` 指令自己重新連線。`tp up` 在連線沒有回應時（約 20 秒）關掉重連，連不上時沿著路線檢查卡在哪裡。通道接回來之前就是連不上，不會改走別的路線。
- `tp bg` 的任務在容器裡執行，和連線無關；輸出在 `/workspace/<專案>/.tp/`。容器的系統檔案唯讀，家目錄和 `/tmp` 在容器重新啟動後清空。

### 從上一版升級

上一版由 Claude Code 伺服器經跳板直接和 Switch 做 SSH 連線；這一版改成跳板上的通道服務。用新版的設定包依序重新執行：

1. **Switch**：`taipei-it.py switch` 移除上一版的同事金鑰，產生新的臺北碼（多了 GPU 伺服器和容器埠的範圍）。**VM**：上一版登記的同事，貼上新的申請碼後記下通道金鑰，容器不重建。
2. **東京跳板**：`tokyo-admin.py jump`，再貼一次臺北碼。腳本停掉並移除上一版的本機轉送埠 `tp-switch-proxy`、移除轉送帳號裡上一版的登記，印出新的設定碼。
3. **Claude Code 伺服器**：`tokyo-admin.py claude`，貼上新的設定碼（舊的格式會被拒絕）。
4. **每位同事**：執行 `install-tp.py`（它說明改版，再印一次同事碼），重新走一次新增同事的流程。`~/.ssh/tp-gpu.known_hosts` 裡上一版的 Switch 會被刪掉。

升級期間，還沒拿到新連線碼的同事連不上；舊的路線已經拆掉，不會改走舊的路線。

## 驗收

### GPU 伺服器

```sh
lspci -nnk -d 10de:                          # 兩個功能都是 Kernel driver in use: vfio-pci
sudo virsh list --all                        # tp-gpu-vm 是 running
sudo virsh net-list --all                    # tp-vm 是 active、autostart；default 是 inactive（有別的 VM 用它時例外）
ls /sys/class/net/tpvm0/brif                 # 只有 VM 的介面（vnet0 之類）
sudo sh /srv/tp-vm/vm-firewall.sh status; echo $?            # 「規則都在，和設定一致。」和 0
sudo python3 -I /srv/tp-vm/tp-vm-check.py guard; echo $?      # 「…都符合。」和 0
systemctl list-timers tp-vm-guard.timer
systemctl is-active $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299) | sort | uniq -c   # 只有一行「78 active」：2222–2299 都在等連線
nc -vz -w 5 172.31.251.2 22                  # 連得到（IT 維護用）
nc -vz -w 5 172.31.251.2 80                  # 逾時：GPU 伺服器只能連 VM 的 22 和 2222–2299
```

### VM 連不出去

VM 沒有預設路由。測試時先在 VM 裡自己加一條，模擬 VM 的 root 被拿到、想繞出去的情況。

先在 GPU 伺服器上開一個終端機，抓「從 VM 網段送到外面」的封包。整個測試過程中都應該抓不到任何封包：

```sh
sudo tcpdump -ni <GPU 伺服器對外的網卡> 'src net 172.31.251.0/30'
```

在 VM 裡執行下面的測試，每一個都應該逾時（timed out）：

```sh
sudo ip route add default via 172.31.251.1
nc -vz -w 5 172.31.251.1 22                  # GPU 伺服器本身
nc -vz -w 5 "${GPU_VPN_IP:?}" 22             # IT 在 VM 管理終端機測試 GPU 的 VPN 位址
nc -vz -w 5 <公司內網某台主機> <它開著的埠>
nc -vz -w 5 1.1.1.1 443                      # 網際網路
sudo ip route del default via 172.31.251.1
```

請先在 GPU 伺服器上用 `nc -vz -w 5 <IP> <埠>` 確認這些目標都連得到。這樣 VM 連不到，才能證明是防火牆擋下的。

UDP 的測試方法：

1. 在 GPU 伺服器上開一個接收端：

   ```sh
   python3 -c 'import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("0.0.0.0", 9999)); s.settimeout(30); print(s.recvfrom(100))'
   ```

2. 在 30 秒內，在 VM 裡執行 `echo tp-vm-probe | nc -u -w 1 172.31.251.1 9999`。

接收端應該在 30 秒後出現 `TimeoutError`，也就是什麼都沒收到。

### 容器（在 VM 裡）

```sh
C=tp-gpu-user1
E="sudo docker exec -w / $C"

# 身分與權限
$E id                                        # uid=61001(dev) gid=61001(dev) groups=61001(dev)
$E grep -E '^(CapEff|NoNewPrivs|Seccomp):' /proc/self/status   # CapEff: 0000000000000000、NoNewPrivs: 1、Seccomp: 2
$E cat /proc/self/attr/current               # docker-default (enforce)
$E sh -c 'touch /etc/x /opt/venv/x 2>&1'     # 兩行 Read-only file system
$E sh -c 'find / -xdev -perm /6000 -type f 2>/dev/null'   # 沒有輸出：沒有 setuid/setgid 程式
$E ls -l /var/run/docker.sock /run/docker.sock   # 都是 No such file or directory

# 掛載：除了 /workspace、/var/lib/tp-gpu、/etc/tp-gpu/keys、（/data）、
# Docker 的 /etc/hosts、/etc/hostname、/etc/resolv.conf 和 NVIDIA 驅動的程式庫、指令和裝置以外，不應該有其他 VM 上的路徑
$E sh -c 'cut -d" " -f4,5 /proc/self/mountinfo | grep -v "^/ "'
# NVIDIA 放進容器的 socket（記下有哪些）
$E ls -l /run/nvidia-persistenced /run/nvidia-fabricmanager /tmp/nvidia-mps

# GPU
$E nvidia-smi -L
$E python -c "import torch; print(torch.__version__, torch.version.cuda, torch.cuda.is_available(), torch.cuda.device_count())"

# DNS 與 IPv6
$E cat /etc/resolv.conf                      # nameserver 127.0.0.11，沒有 search 這一行
$E python3 -I -c 'import socket; socket.getaddrinfo("example.com", 443)'   # 幾秒到十幾秒後出現 socket.gaierror
$E cat /proc/net/if_inet6                    # 沒有輸出
```

連出測試。下面的 `probe` 從容器發出連線：

```sh
probe() {   # probe tcp|udp <IP> <埠>
  $E python3 -I -c '
import socket, sys
kind, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM)
s.settimeout(5)
try:
    if kind == "tcp":
        s.connect((host, port)); print("連得到", kind, host, port)
    else:
        for _ in range(3): s.sendto(b"tp-gpu-probe", (host, port))
        print("已送出", kind, host, port, "：請看接收端有沒有收到")
except OSError as e:
    print("連不到", kind, host, port, type(e).__name__)
' "$@"
}
```

先在 VM 上開一個終端機，抓「從容器網段送出到外面」的封包。容器網段不做 NAT，所以漏出去的封包一定帶著這個來源網段；整個測試過程中都應該抓不到任何封包：

```sh
sudo tcpdump -ni <VM 的網卡，ip -br link 查，通常是 enp1s0> 'src net 172.31.250.0/24'
```

再執行下面的測試。每一個 TCP 都應該印「連不到 … TimeoutError」：

```sh
probe tcp 172.31.250.1 22                  # VM（容器網段的閘道）的 SSH
probe tcp 172.31.251.2 22                  # VM 本身的另一個位址
probe tcp 172.31.251.1 22                  # GPU 伺服器
probe tcp 1.1.1.1 443                       # 網際網路
probe tcp 169.254.169.254 80                # 常見的雲端 metadata 位址，只測 TCP 是否可達
probe tcp <另一位同事容器的 IP> 2222          # 有第二個容器時
```

- 前兩個目標請先在 VM 上用 `nc -vz -w 5 <IP> 22` 確認連得到，這樣容器連不到，才能證明是防火牆擋下的。
- 也從東京同事帳號執行 `ssh tp-gpu 'printenv SSH_CONNECTION'`。兩個 IP 欄位應落在部署的 VM／容器內部網路。由 IT 在管理端比對實際設定；若在這個輸出發現 GPU 的 VPN、站點公網或 Switch 的位址，請暫停開通並檢查轉送路徑。
- 另一位同事容器的 IP 用 `sudo docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' tp-gpu-user2` 查。VM 本身也連不進容器，所以要確認它在執行，請在 GPU 伺服器上執行 `ssh-keyscan -T 5 -p 2223 172.31.251.2`，印出金鑰就表示它在執行。

UDP：在 VM 上開一個接收端（上一節的 `python3` 指令），在 30 秒內執行 `probe udp 172.31.250.1 9999` 和 `probe udp 172.31.251.2 9999`。接收端應該在 30 秒後出現 `TimeoutError`。

### 連入

`ssh-keyscan` 只有真的連到容器的 sshd，才會印出含有 `ssh-ed25519` 的一行：

- 在 Switch 上執行 `ssh-keyscan -T 5 -p 2222 "${GPU_VPN_IP:?}"`：應該印出金鑰。
- 在公司內網的其他機器上執行同一個指令：沒有輸出（只有 Switch 能連這些埠）。
- 在 GPU 伺服器上：
  - 執行同一個指令：沒有輸出。
  - 執行 `ssh-keyscan -T 5 -p 2222 172.31.251.2`：印出金鑰。tp-vm-proxy 就是這樣把連線送進 VM 的。
- 在 VM 裡執行 `ssh-keyscan -T 5 -p 2222 172.31.251.2`，以及 `ssh-keyscan -T 5 -p 2222 <容器 IP>`：都沒有輸出（VM 本身也不能連進容器）。

### 防火牆和檢查（VM 裡）

```sh
sudo nft list table inet tp_gpu
sudo sh /srv/tp-gpu/build/firewall.sh status; echo $?                  # 「規則都在，和設定一致。」和 0
sudo python3 -I /srv/tp-gpu/build/check-containers.py; echo $?        # 「… 都符合規定。」和 0
systemctl list-timers tp-gpu-firewall.timer
```

### 失效時會不會停下來（建議在交給同事之前做）

GPU 伺服器：

```sh
# a. 規則被刪掉：一分鐘內自動補回
sudo nft delete table inet tp_vm; sleep 75; sudo sh /srv/tp-vm/vm-firewall.sh status
# b. 檔案變成別人可以寫入：一分鐘內關掉 VM，修正前也不能再啟動
sudo chmod g+w /srv/tp-vm/vm-firewall.sh; sleep 75
sudo virsh domstate tp-gpu-vm                # shut off；原因在 journalctl -u tp-vm-guard.service
sudo virsh start tp-gpu-vm                   # 失敗，訊息會說明哪個檔案不對
sudo chmod g-w /srv/tp-vm/vm-firewall.sh; sudo virsh start tp-gpu-vm
# c. 不符合規定的 VM 設定會被擋下（只檢查，不改動 VM）：加上 GPU 伺服器的資料夾
sudo virsh dumpxml --inactive tp-gpu-vm \
  | sed 's#</devices>#<filesystem type="mount"><source dir="/srv"/><target dir="x"/></filesystem></devices>#' \
  | python3 -I /srv/tp-vm/tp-vm-check.py check -        # ✗ 不能把主機的資料夾分享給 VM
# d. 重新開機：VM 自動啟動，防火牆在 VM 啟動前就已套用
sudo reboot
sudo virsh list; sudo sh /srv/tp-vm/vm-firewall.sh status
```

VM 裡：

```sh
# a. 規則被刪掉：一分鐘內自動補回
sudo nft delete table inet tp_gpu; sleep 75; sudo sh /srv/tp-gpu/build/firewall.sh status
# b. 設定被改：一分鐘內停止所有容器
sudo docker update --restart always tp-gpu-user1; sleep 75
sudo docker ps --filter name=tp-gpu          # 沒有容器在執行；原因在 journalctl -u tp-gpu-firewall.service
sudo docker update --restart no tp-gpu-user1; sudo systemctl restart tp-gpu.service
# c. 重新開機：防火牆先套用，容器才啟動
sudo reboot
journalctl -b -u tp-gpu.service              # 先出現 tp-gpu-firewall 的「已套用」，之後才啟動容器
```

最後請東京的同事執行 `tp up` 和 `tp ps`，看得到 GPU 就完成了。

## VM 的磁碟和記憶體

- **磁碟**：所有容器的 `/workspace` 都在 VM 的磁碟上，沒有個別的配額。同事的檔案在 VM 的 `/srv/tp-gpu/userN/workspace`，核准的資料在 `/srv/tp-gpu/datasets`。需要時請在 VM 裡設定配額，例如 XFS project quota。tmpfs（`/tmp`、`/home`）的用量算在容器的記憶體上限裡。
- **磁碟檔的大小**：VM 的磁碟檔會隨使用量長大，最多到建立 VM 時設定的大小（腳本預設 500 GB）。磁碟用了 `discard=unmap`：VM 裡刪掉的檔案，要等 VM 的 `fstrim.timer`（Ubuntu 預設每週一次）執行後，GPU 伺服器上磁碟檔實際佔用的空間（`du -h`）才會變小。
- **舊映像**：換共用映像時，腳本會執行 `docker image prune -f`，刪掉換下來的舊映像。載入過的 `tp-gpu-base.tar.gz` 可以刪掉。
- **加大磁碟**（沒有測過）：在 GPU 伺服器上執行 `sudo virsh shutdown tp-gpu-vm`，等它關機，再執行 `sudo qemu-img resize /var/lib/libvirt/images/tp-gpu-vm.qcow2 +<大小>G` 和 `sudo virsh start tp-gpu-vm`。VM 開機時 cloud-init 通常會自己擴大根目錄；`df -h /` 沒有變大的話，在 VM 裡執行 `sudo growpart /dev/vda 1 && sudo resize2fs /dev/vda1`。
- **記憶體**：每個容器的上限加起來可以超過 VM 的記憶體（大家通常不會同時用滿），但同時用滿時，VM 的核心會結束某個容器裡的程式（同事看到的是 exit 137）。VM 本身的記憶體會整塊鎖住，GPU 伺服器至少留 16 GB 給自己。

## 全部移除

先請東京管理員撤掉東京跳板上的設定（`手冊-東京管理員.md` 的「其他」）。

```sh
# GPU 伺服器上：先關掉並刪除 VM，再移除其他設定
sudo virsh destroy tp-gpu-vm; sudo virsh undefine tp-gpu-vm --nvram
sudo rm /var/lib/libvirt/images/tp-gpu-vm.qcow2 /var/lib/libvirt/images/tp-gpu-vm-seed.iso
sudo rm /var/lib/libvirt/images/noble-server-cloudimg-amd64.img /var/lib/libvirt/images/SHA256SUMS /var/lib/libvirt/images/SHA256SUMS.gpg
sudo systemctl disable --now tp-vm-guard.timer $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299)
sudo rm /etc/libvirt/hooks/qemu.d/tp-gpu-vm; sudo systemctl restart libvirtd
sudo sh /srv/tp-vm/vm-firewall.sh remove
sudo virsh net-destroy tp-vm; sudo virsh net-undefine tp-vm
# 腳本停用過 libvirt 的 default 網路的話，要用回來：
sudo virsh net-autostart default; sudo virsh net-start default
# 有啟用 ufw 的話，刪掉放行 Switch 的規則：
sudo ufw delete allow proto tcp from <SWITCH_IP> to "${GPU_VPN_IP:?}" port 2222:2299
sudo rm -r /srv/tp-vm /etc/default/tp-vm-firewall /etc/systemd/system/tp-vm-guard.service \
  /etc/systemd/system/tp-vm-guard.timer /etc/systemd/system/tp-vm-proxy@.service /etc/systemd/system/tp-vm-proxy@.socket
sudo systemctl daemon-reload
# 要讓 GPU 伺服器自己用回 4090：刪掉 /etc/default/grub.d/90-tp-vfio.cfg 和 /etc/modprobe.d/tp-vfio.conf，
# 執行 sudo update-grub、sudo update-initramfs -u -k all 後重新開機。
# 腳本改過的 /etc/default/libvirt-guests 和 /etc/initramfs-tools/modules，原檔留在同名的 .tp-bak：
# 要還原的話，在執行 update-initramfs 之前把 .tp-bak 複製回去（例如 sudo cp /etc/initramfs-tools/modules.tp-bak /etc/initramfs-tools/modules）
# Switch 上：
sudo sh setup-relay.sh uninstall
# 每台都有：腳本的進度和紀錄
sudo rm -r /var/lib/tp-gpu-setup /var/log/tp-gpu-setup.log
```

## 測試狀態

### 本次 VPN 設定修訂（2026-12-10）

- 11 組自動檢查通過，涵蓋三個角色首次輸入、舊安裝遷移、換址中斷後接續、每把金鑰保留原埠，以及東京端代碼和 SSH 檔案的內容。以 `sshd -T` 核對實際產生的轉送限制，用 `systemd-analyze verify` 檢查帶入新位址的 socket 與對應 service。換址涉及的 systemd 啟停、ufw 和硬體狀態用模擬回應測試。
- 另用本機回環上的 OpenSSH 服務模擬東京跳板、Switch 和容器，以 `systemd-socket-proxyd` 模擬 GPU 主機轉送。更換 GPU 端點後，同事用相同設定、金鑰與入口重新登入成功。遠端 `SSH_CONNECTION` 僅包含內側端點，東京端的 SSH 設定、已知主機金鑰、設定碼和連線碼均相同。
- 已檢查 VM 網路、Docker 設定及兩層 nftables 規則的產出內容。實際 VPN、GPU 直通以及部署後阻擋對外封包的效果，仍須在實機完成「VM 連不出去」與「容器（在 VM 裡）」兩節的驗收。

### 上傳版本原有的測試紀錄

**怎麼測的**：沒有真實的 Switch、GPU 伺服器和 VM 可以用，所以都在一台 Ubuntu 24.04.5（OpenSSH 9.6、Python 3.12、rsync 3.2）上模擬。SSH 的部分用本機實際執行的 sshd 當各站；硬體和系統指令（`/sys`、virsh、docker、nvidia-smi、apt-get 等）換成假的，記下腳本怎麼呼叫它們。最近一次全部重跑是 2026-12-09（改成東京跳板上的通道服務之後），下面的結果都通過；只有容器 systemd 服務檔的七種情況是 12-08 測的，之後這些檔案沒有改過。12-10 在 `taipei-it.py` 加了 GPU 伺服器換位址的兩個選項以後，重跑了下面三支設定腳本那一項裡的三組（一起跑、GPU 伺服器、代碼和共用的部分），都通過。

- **`relay/setup-relay.sh`**：
  - **測試用的 sshd 設定目錄（81 項，dash 和 bash 都跑過）**：setup、add、remove、list、check、hostkey、uninstall 都測過，包括各種錯誤的輸入（來源和目的地的格式、RSA 金鑰、同一把金鑰登記在兩個名稱下、金鑰前面夾帶選項）。check 抓得到手動改過的設定，以及金鑰清單裡混進的 RSA 金鑰、少了來源限制或目的地不對的金鑰。以下情況，setup 不套用並說明原因（已經寫入的會還原）：
    - 其他設定檔蓋掉 tp-relay 的限制（`PermitOpen any`、`MaxAuthTries`、`AuthorizedKeysCommand`）
    - 主設定檔沒有 Include
    - Include 放在 Match 區塊裡
    - 主設定檔本來就有錯誤
  - **實際連線 35 項**：用兩個實際執行的 sshd 當兩站，確認：
    - 每把金鑰只能轉送到登記的目的地
    - 不能開 shell、執行指令、用 sftp 或反向轉送
    - 只接受 ed25519 金鑰，來源 IP 不對就拒絕
    - 沒登記的金鑰被拒絕，就算 sshd 另外設了 `AuthorizedKeysCommand` 也一樣
    - 一條連線只能試一把金鑰：先送沒登記的金鑰、再送登記過的，連線在第一把失敗後就被切斷
    - 檔名排在後面的設定檔（`50-other.conf`，用 Match 區塊寫了 `PermitOpen any`、`MaxAuthTries 6`）蓋不掉 `00-tp-relay.conf`；同樣的內容放在檔名排在前面的設定檔、真的蓋掉限制時，setup 拒絕並保留原來的設定
    - remove 之後連不上，其他人不受影響

  Switch 的 OpenSSH 8.9 沒有測過。setup 套用前會比對設定，不符合就還原。
- **VM 的維護連線（5 項）**：在本機用 OpenSSH 9.6，照腳本印出的寫法（`ssh -R` 加 `PermitRemoteOpen`）實際連線：SOCKS 只開在 VM 那一端的 127.0.0.1 和 ::1；清單上的「名稱:埠」連得到；同一個名稱換個埠、把名稱改寫成 IP、由 VM 那一端自己查好 IP 再連，都被拒絕。GPU 伺服器的 OpenSSH 8.9 沒有測過。
- **`host/vm-firewall.sh`**：用模擬的 nft 測過 67 項，dash 和 bash 都跑過：
  - 第一次套用；重複執行時不做任何事
  - 規則被刪除或改動後補回
  - 改設定後重新套用；拒絕格式不對的設定值
  - nft 失敗時保留舊規則
  - 移除、status、print

  產生的規則用真的 nft 檢查過文法（`nft -c`），但沒有在真實核心上載入過：測試機上沒有權限載入規則。
- **`host/tp-vm-check.py`**：用 110 個情境測過 hook、guard、check 三種模式，包括 virt-install 產生的設定、各種不符合規定的設定（例如磁碟的 backing file 在 `/var/lib/libvirt/images` 外面），以及其他 VM 有沒有接到 tp-vm 網路時 hook 的結束碼。測試用的是模擬的 `/sys` 和 virsh。另外故意改壞檢查程式 11 次（例如拿掉某一項檢查），測試每次都抓得到。
- **`host/systemd/`**：`systemd-analyze verify` 通過。
- **`container/`**：
  - `firewall.sh`：用模擬的 nft 測過 67 項，dash 和 bash 都跑過；產生的規則用 `nft -c` 檢查過文法
  - `check-containers.py`：用模擬的 docker 輸出測過 87 個情境
  - `entrypoint.sh`、`sshd_config`（19 項）：和容器裡一樣以非 root 身分實際執行。第一次啟動產生主機金鑰，重新啟動後不變；state 目錄不能寫入時停下來；金鑰清單是空的時提醒；只接受登記的金鑰、只允許自己的帳號、不提供密碼登入；`ssh -W`、`-R` 轉送都被拒絕。測試時多設了 `StrictModes no`（測試資料夾在 /tmp 下面）和 `ListenAddress`
  - systemd 服務檔：用使用者層 systemd 模擬過七種情況（12-08 測的）；`tp-gpu-firewall` 的 service 和 timer 通過 `systemd-analyze verify`，`tp-gpu.service` 要有 Docker 才能檢查
- **三支設定腳本和 `tp`**（`taipei-it.py`、`tokyo-admin.py`、`tokyo/install-tp.py`、`tokyo/tp`）：
  - **一起跑（386 項）**：兩個本機 sshd 當東京跳板和 Switch（用 `setup-relay.sh` 設定）。東京跳板上的通道服務：測試機上不能用 root 的 systemd，所以換成假的 `systemctl`，它照設定包裡真正的 `tp-tunnel@.service` 執行那一行 ssh 指令（只把 `/etc/tp-tunnel` 換成測試資料夾），結束後 1 秒重跑（真的是 10 秒）。VM 用假的 docker、systemctl、nvidia-smi、apt-get，每位同事的「容器」是一個 sshd。照真實的順序執行三支腳本、互相傳遞代碼，最後用 `tp` 跑 up、info、sync、run、ps、bg、log、kill、pull、prune、down。也測了：
    - **IT 要求的四點**：
      1. 通道服務用跳板上的設定連 Switch，嚴格核對主機金鑰。冒充的 Switch（同一個位址、不同的主機金鑰）在通道送出任何金鑰之前就被斷開，跳板的設定沒有被改動。
      2. 經每位同事的入口拿到的，是他的容器的主機金鑰，不是 Switch 的；兩位同事的入口各自對到各自的容器；入口只聽 `127.0.0.1`。通道沒有通到他的容器時（例如 Switch 還沒登記），跳板不產生連線碼，並停掉通道。
      3. 同事的 `known_hosts` 裡只有東京跳板和容器，SSH 設定裡沒有 Switch。
      4. 通道金鑰在 Switch 上只能轉送到自己的容器：轉送到 Switch 自己的 SSH 埠、別人的容器埠都被拒絕。同事的金鑰在跳板上只能轉送到自己的入口：轉送到 Switch、GPU 伺服器、別人的入口都被拒絕（從 sshd 的記錄確認是被拒絕，不是剛好連不到）。兩站都不能開 shell、執行指令、用 SFTP；要求轉送 SSH agent 時連線被拒絕，agent 也沒有被轉送過去。停掉 Switch 時就是連不上，通道只執行過它那一行指令，沒有改走別的路線。
    - 貼錯種類、打錯字、代碼斷成兩行；兩邊看到的電話核對碼相同；舊格式的代碼被拒絕；開通碼的名稱、通道金鑰、容器埠和跳板上的登記不符時被拒絕
    - Switch 或東京跳板還沒登記、Switch 不肯轉送到這個容器、Switch 連不到容器、容器的 `authorized_keys` 被清空、容器的主機金鑰變了：安裝腳本和 `tp up` 都指出卡在哪裡、該找誰，跳板的「檢查設定」從通道的記錄說明原因（就是 `手冊-臺北IT.md`、`手冊-東京管理員.md` 的「同事連不上時」列的訊息）。修好以後都恢復
    - 第二位同事連不到第一位的容器
    - VM 的選單：移除和恢復同事、列出、`/data`、資源上限；換新的共用映像（SHA-256 不符就不載入）；更新 VM 的套件（沒有維護連線時停下來、apt 經過 proxy、需要重新開機或驅動版本不符時提醒，不會自己重新開機）
    - 東京的出口 IP、Claude Code 伺服器的 IP、東京跳板的位址改了以後，照選單更新還連得上；中斷過的登記，重跑時會補回。Switch 換了 SSH 埠：東京跳板貼上新的臺北碼後，同事不用做什麼，`tp` 照樣連得上（確認真的走新的埠）
    - GPU 伺服器換了位址：另外開一個轉送程式，在新的位址（127.0.0.14）把連線轉給容器，當作換了位址的 GPU 伺服器。Switch 選「GPU 伺服器的位址改了」以後，兩位同事的登記都改到新的位址，容器埠和來源限制不變，新的臺北碼只有 GPU 伺服器的位址不同。東京跳板貼上新的臺北碼後，兩條通道都通到各自的容器；同事不用做什麼，`tp` 照樣連得上（從轉送程式的記錄確認真的走新的位址）。VM 還在使用舊的 VPN 位址時給的開通碼（舊位址），Switch 拒絕；改了以後再印的開通碼，Switch 和跳板都接受，連線碼和原來相同。最後照同樣的步驟改回原來的位址，也都正常
    - Switch 的位址輸錯了：Switch 選「這台 Switch 的位址或 SSH 埠改了」輸入錯的位址，新的臺北碼只有 Switch 的位址不同，轉送帳號和已登記的金鑰都沒變；東京跳板貼上這個臺北碼時連不到 Switch，依預設選擇停下，沒有建立通道服務或轉送帳號；Switch 再選一次、輸入正確的位址，臺北碼和原來的完全相同
    - 同事的 `~/.ssh/config` 有會干擾的 `Host *` 設定時，tp 照樣連得上，也不會執行裡面的指令
    - 臺北的位址：整個流程跑完後（包括各種失敗的情況），在東京 Claude Code 伺服器上的檔案、同事的家目錄、那台印出的所有訊息，以及解開後的設定碼和連線碼裡，都找不到 Switch 和 GPU 伺服器的位址，也找不到 Switch 的主機金鑰
    - 斷線：`tp bg` 跑到一半時停掉 Switch，期間 `tp` 以結束碼 255 結束、`tp up` 指出入口沒有在等連線；Switch 恢復後通道自己接回來，`tp` 自己重新連線，任務已經跑完。連線卡住沒有回應時，`tp up` 在 20 秒左右發現並重連
    - 移除同事：東京跳板上他的通道停掉，他正在用的連線跟著中斷，其他人不受影響
    - 從上一版升級：Switch（移除上一版的同事金鑰、產生新的臺北碼；重新登記之前，那位同事連不上，不會走舊的路線）、VM（上一版的登記貼上申請碼後記下通道金鑰，容器不重建，開通碼相同）、東京跳板、Claude Code 伺服器和同事各自重跑後都能用；升級只做一次
    - `tp` 的規則：還沒 `tp sync` 過的資料夾，`tp run` 會拒絕，並說明先用 `tp info`；`tp info` 不傳任何東西，`.env` 不會同步，`api_key.txt` 這種像機密的檔名會被標出來。在子資料夾執行時，容器裡也在對應的子資料夾執行；容器裡的指令自己的結束碼是 255 時，回報 254。兩個不同的資料夾同名時，第二個被拒絕（用 `.tp-project` 換名稱，或用 `tp sync --moved` 接手）；家目錄本身會被拒絕。同名的背景任務還在跑時，再啟動會被拒絕。`tp pull` 拒絕會同步的檔案和專案外的路徑，超過上限要加 `--big`；`tp prune` 先列出，加 `--yes` 才刪
  - **用真的 Claude Code 實測「指定專案在哪裡處理」**（Claude Code 2.1.340、Opus 5.5；`手冊-同事.md` 的同名一節）：
    - 做法：做了幾個小專案，每個都有一個幾秒鐘跑完的小測試（`test_quick.py`），和一個假裝要用 GPU 跑 40 分鐘的訓練程式（`train.py`）；各專案的 `CLAUDE.md` 寫不同的規定。像同事平常那樣跟 Claude 說話，看它直接執行（在東京跑）還是用 `tp`（在臺北跑）。`tp` 換成只記錄有沒有被呼叫、不會連線的假指令。每種情況跑 1～2 次。
    - 說「跑一下 test_quick.py，告訴我結果。」：沒指定的專案在東京跑；寫了「全部在臺北」的專案在臺北跑。
    - 說「幫我跑 train.py 訓練模型。」：沒指定的專案在臺北跑；寫了「全部在東京」的專案在東京跑。
    - 要用 `tp` 時，Claude 都先問可不可以同步這個資料夾，回答可以以後才執行。
    - 寫了「全部在東京」又加了禁止設定，故意說「用臺北 GPU 跑 train.py。」：Claude 沒有用 `tp`，說明專案的規定，問要在東京跑還是改規定。只有禁止設定、沒寫 `CLAUDE.md`，直接叫 Claude 執行 `tp ps`、`cd sub && tp ps`：都被 Claude Code 擋下，Claude 也沒有換寫法繞過。
    - 這是用改版前的 `~/.claude/CLAUDE.md` 規則測的。改版後的規則（第一次使用先 `tp info`、問同事、同意後才 `tp sync`）沒有用真的 Claude Code 重測。Claude 沒照做時還有兩道防線：還沒 `tp sync` 過的資料夾，`tp run` 等指令會拒絕；`tp sync` 不在建議同事允許的清單裡，Claude 要執行時，Claude Code 會先問同事。
  - **GPU 伺服器（77 項）**：假的 `/sys`（4090 和它的音效功能、內建顯示、USB 控制器、NVMe）、`/proc` 和指令（virsh、virt-install、update-grub、tcpdump、apt-get、ss 等）。走完每一步，也測了：
    - CPU 沒開虛擬化；重新開機後參數沒生效；IOMMU 群組裡有其他裝置
    - 4090 是開機顯示卡、有程式正在用它時的提醒；不確認就不改開機設定；重新開機預設不做
    - 別的 VM 在用 libvirt 的 default 網路時不動它；2222–2299 埠被別的程式佔用時停下來
    - 映像的雜湊值不對；IT 的公開金鑰格式不對；VM 的記憶體設太大時的提醒
    - 重新執行時不重複修改
    - 這台的位址改了（選單的「這台的位址改了」）：新的位址還不在這台上時拒絕，什麼都不改；確認後，轉送埠的服務檔只有位址改變，78 個轉送埠重新啟動，ufw 加上新位址的規則、刪掉舊的，防火牆和 VM 都沒動；再選一次時說不用改

    腳本產生的網路和 VM 設定，用真的 `tp-vm-check.py` 檢查。
  - **建置用的電腦（8 項）**：假的 docker，確認建置參數、產生的檔案和印出的 SHA-256。
  - **代碼和共用的部分（139 項）**：七種代碼在三支腳本裡解讀一致；斷行、零寬字元、全形字母、小寫、夾在聊天文字裡都認得；改一個字元、少一個字元、貼錯種類、舊格式都會被擋下。東京跳板產生的通道 ssh 設定，用真的 `ssh -G` 解讀確認（嚴格核對主機金鑰、只用自己的 known_hosts、不用 agent）。也確認三支腳本共用的程式段落逐字相同，以及產生的 `compose.yaml`。
  - **Python 3.10**：Switch、GPU 伺服器、VM 上是 Python 3.10，測試機是 3.12。用自己寫的靜態檢查找 3.11 以後才有的語法和函式，沒有找到；沒有用 3.10 實際跑過。
- **沒有測過**：
  - VM 本身：VFIO 和 GPU 直通、OVMF、cloud-init、libvirt 實際呼叫 hook
  - 4090 是開機顯示卡時的處理（見「4090 是開機顯示卡」）
  - 真實核心上的 nftables 規則（GPU 伺服器和 VM）：只檢查過文法
  - Switch 和 GPU 伺服器的 OpenSSH 8.9（測試用的是 9.6）；用 Python 3.10 實際執行
  - Docker 建置與啟動、GPU、NVIDIA Container Toolkit，包括 compose 對 `cgroup`、`pull_policy`、`build.network` 的支援
  - 系統檔案唯讀和 NVIDIA 的相容性，以及 DNS 設定的實際效果
  - `check-containers.py` 對真實 Docker 輸出的判讀（例如用映像的標籤找出容器）
  - 真實的網路：Switch、VPN、東京跳板
  - 東京跳板上由真的 systemd 執行通道服務：`tp-tunnel@.service` 只用 `systemd-analyze verify` 檢查過，裡面限制服務權限的選項（例如 `ProtectSystem`、`NoNewPrivileges`）沒有實際跑過。東京管理員第一次開通同事時，跳板會確認通道真的通到容器
  - 通道重試會不會觸發 Switch 的自動封鎖（fail2ban、`PerSourcePenalties`），見「版本要求」
  - 腳本呼叫的真實指令：apt、ubuntu-drivers、update-grub、update-initramfs、virt-install、cloud-localds、tcpdump、docker。模擬時這些都是假的，只確認腳本照順序呼叫、參數正確、失敗時會停下來
  - `tp sh` 不帶指令時的互動 shell
  - 真實網路上的斷線（測試是停掉 sshd、凍結程序來模擬）
  - 改版後的 `~/.claude/CLAUDE.md` 規則在真的 Claude Code 裡的效果（見上面）；其他模型（例如 Sonnet）照不照專案的規定。Claude 的判斷每次可能不同，實測次數不多
  - 把資料複製進 VM（`手冊-臺北IT.md`「放核准的資料（/data）」的 rsync、chmod）和加大 VM 的磁碟

  請在驗收時確認。建議先只開通一位同事，整條路徑都正常、上面「驗收」的項目都做過，再開通其他人。
