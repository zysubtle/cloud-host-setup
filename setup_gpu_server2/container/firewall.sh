#!/bin/sh
# tp-gpu 容器的防火牆規則（nftables）。在 GPU 伺服器的 VM（tp-gpu-vm）裡執行；這裡的「主機」指這台 VM。
#   1. 只有 JUMP_IP 能連進容器（主機 2222–2299 埠轉進容器的連線）；例外是路由器對既有連線回報「封包太大」的 ICMP。
#      JUMP_IP 是 GPU 伺服器（172.31.251.1）：Switch 連進來的 SSH 都由 GPU 伺服器上的 tp-vm-proxy 轉進 VM
#   2. 主機本身也不能主動送封包進容器：主機上的程式、主機發出的廣播（例如 mDNS）、
#      Docker 的 docker-proxy 都一樣；例外同樣是對既有連線回報「封包太大」的 ICMP
#   3. 容器送出的封包只能是「回應」：容器自己發起的連線一律丟棄，不管目的地是
#      網際網路、公司內網、GPU 伺服器、其他容器，還是主機本身的服務
#   4. 容器網路不走 IPv6
# 規則放在自己的一張表 inet tp_gpu，比 Docker、ufw 的 iptables 規則先檢查（priority -10）。
# nftables 裡任何一張表丟棄的封包，別的表都不能再放行；所以清空 iptables、重新載入 ufw、
# 重新啟動 Docker 都不會讓這些規則失效，只有刪掉這張表或清空整個 nftables 才會。
# 每次套用是一個交易：新規則一次生效，中間沒有空窗；套用失敗時舊規則保持不變。
#
# 設定檔 /etc/default/tp-gpu-firewall：
#   JUMP_IP=172.31.251.1      唯一能連進容器的來源：GPU 伺服器在 tpvm0 上的位址（變數名稱沿用舊版）
#   SUBNET=172.31.250.0/24    選填；compose.yaml 裡 tp-gpu-net 的網段
#   BRIDGE=tp-gpu0            選填；compose.yaml 裡 tp-gpu-net 的橋接介面名稱
#
# 用法：
#   sudo sh firewall.sh          套用（規則沒有變就不做任何事）
#   sudo sh firewall.sh status   顯示並檢查；規則不在或被改過時結束碼為 1
#   sudo sh firewall.sh print    只印出會套用的規則，不修改任何東西
#   sudo sh firewall.sh remove   移除
# 開機時由 systemd/tp-gpu.service 先套用、成功了才啟動容器；tp-gpu-firewall.timer 每分鐘檢查一次。
# 這個腳本只用模擬的 nft 測過，沒有在真實環境執行過，請先審閱再使用。
set -eu

CONF=/etc/default/tp-gpu-firewall
STATE=/run/tp-gpu-firewall      # 上次套用的規則和核心裡的樣子，用來發現規則被刪除或改動
ACTION=${1:-apply}
TABLE='inet tp_gpu'

say() { echo "tp-gpu-firewall: $*"; }
die() { echo "tp-gpu-firewall: $*" >&2; exit 1; }

case $ACTION in
  apply|status|print|remove) ;;
  *) echo "用法：sudo sh firewall.sh [apply|status|print|remove]" >&2; exit 2 ;;
esac

if [ -z "${JUMP_IP:-}" ] && [ -r "$CONF" ]; then . "$CONF"; fi
SUBNET=${SUBNET:-172.31.250.0/24}
BRIDGE=${BRIDGE:-tp-gpu0}

# ipv4_net <值> <最短前綴>：一個 IPv4 位址，或「網路位址/前綴」，前綴不短於 <最短前綴>
ipv4_net() {
  case $1 in ''|*[!0-9./]*|*/*/*) return 1 ;; esac
  a=${1%/*}
  p=32
  [ "$a" = "$1" ] || p=${1#*/}
  case $p in ''|*[!0-9]*|0?*) return 1 ;; esac
  [ "$p" -ge "$2" ] && [ "$p" -le 32 ] || return 1
  case $a in ''|.*|*.|*..*) return 1 ;; esac
  n=0
  v=0
  while :; do
    o=${a%%.*}
    case $o in 0?*) return 1 ;; esac   # 010 這種寫法有的程式當成八進位，不接受
    [ "$o" -le 255 ] || return 1
    n=$((n + 1))
    v=$((v * 256 + o))
    [ "$o" != "$a" ] || break
    a=${a#*.}
  done
  [ "$n" -eq 4 ] && [ $((v % (1 << (32 - p)))) -eq 0 ]   # 網段要寫網路位址，例如 10.1.2.0/24
}
check_conf() {
  [ -n "${JUMP_IP:-}" ] || die "請在 $CONF 寫入 JUMP_IP=172.31.251.1（GPU 伺服器在 tpvm0 上的位址）"
  ipv4_net "$SUBNET" 8 || die "SUBNET 格式不對：$SUBNET"
  ipv4_net "$JUMP_IP" 24 ||
    die "JUMP_IP 要是一個 IPv4 位址，或 /24 到 /32 的網段（例如 10.1.2.0/24；不能寫主機名稱、多個位址或更大的網段）：$JUMP_IP"
  case $BRIDGE in ''|*[!A-Za-z0-9_.-]*) die "BRIDGE 格式不對：$BRIDGE" ;; esac
  [ ${#BRIDGE} -le 15 ] || die "BRIDGE 最多 15 個字元：$BRIDGE"
}

# 交給 nft 的規則只用 ASCII，說明寫在這裡：
#   from_containers  容器送出的封包：只放行「回應」（JUMP_IP 先連進來的連線），其餘一律丟棄
#   to_containers    主機本身送進容器的封包：只放行對既有連線回報「封包太大」的 ICMP，其餘一律丟棄
#   forward 第 1 行  送進容器網段的 IPv6 一律丟棄
#   forward 第 2 行  路由器對既有連線回報「封包太大」的 ICMP 要讓容器收到，否則大量傳輸可能卡住
#                    （只接受從容器網路以外送來的；容器之間不能互送）
#   forward 第 3、4 行  送進容器的封包，來源不是 JUMP_IP 就丟棄（介面名稱和網段各一條，任一條符合就丟）
#   forward 第 5、6 行、input  容器送出的封包（往其他網路、往主機本身）都交給 from_containers
#   output           主機本身送往容器網路的封包都交給 to_containers
rules() {
  cat <<EOF
table $TABLE {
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
		oifname "$BRIDGE" meta nfproto ipv6 drop
		iifname != "$BRIDGE" oifname "$BRIDGE" ct state related icmp type destination-unreachable icmp code 4 accept
		oifname "$BRIDGE" ip saddr != $JUMP_IP drop
		ip daddr $SUBNET ip saddr != $JUMP_IP drop
		iifname "$BRIDGE" jump from_containers
		ip saddr $SUBNET jump from_containers
	}
	chain input {
		type filter hook input priority -10; policy accept;
		iifname "$BRIDGE" jump from_containers
		ip saddr $SUBNET jump from_containers
	}
	chain output {
		type filter hook output priority -10; policy accept;
		oifname "$BRIDGE" jump to_containers
		ip daddr $SUBNET jump to_containers
	}
}
EOF
}

if [ "$ACTION" = print ]; then
  check_conf
  rules
  exit 0
fi

[ "$(id -u)" -eq 0 ] || die "請用 sudo 執行"
command -v nft >/dev/null 2>&1 ||
  die "找不到 nft（Ubuntu：sudo apt install nftables；只要安裝，不用啟用 nftables.service）"

# 同一時間只讓一個 firewall.sh 執行（開機的 tp-gpu.service 和每分鐘的檢查可能同時跑）
if command -v flock >/dev/null 2>&1; then
  exec 9>"$STATE.lock"
  flock -w 60 9 || die "等不到 $STATE.lock"
fi

current() { nft list table $TABLE 2>/dev/null; }

if [ "$ACTION" = remove ]; then
  if current >/dev/null; then nft delete table $TABLE; fi
  rm -f "$STATE.rules" "$STATE.listing"
  say "已移除 tp-gpu 的規則"
  exit 0
fi

check_conf

# 設定沒變，核心裡的表也和上次套用後一模一樣
unchanged() {
  [ -s "$STATE.rules" ] && [ -s "$STATE.listing" ] &&
    rules | cmp -s - "$STATE.rules" &&
    current | cmp -s - "$STATE.listing"
}

if [ "$ACTION" = status ]; then
  echo "== nft list table $TABLE =="
  current || echo "（沒有這張表）"
  if unchanged; then
    echo "規則都在，和設定一致。"
    exit 0
  fi
  echo "規則不在、被改過，或設定改了還沒套用：請執行 sudo sh firewall.sh"
  exit 1
fi

if unchanged; then
  [ ! -t 1 ] || say "規則都在，不用修改。"
  exit 0
fi
why=""
if [ -s "$STATE.listing" ]; then
  if rules | cmp -s - "$STATE.rules"; then why="規則被刪除或改動過"; else why="設定改了"; fi
fi

# 「table」先確保表存在，「delete table」再刪掉，最後整張表重建；三段在同一個交易裡生效。
tries=0
until { echo "table $TABLE"; echo "delete table $TABLE"; rules; } | nft -f -; do
  tries=$((tries + 1))
  [ "$tries" -lt 3 ] || die "nft 連續失敗 3 次，規則沒有更新"
  sleep 1
done
rules > "$STATE.rules"
current > "$STATE.listing" || die "套用後讀不到 $TABLE"
[ -s "$STATE.listing" ] || die "套用後讀不到 $TABLE"
say "${why:+${why}，}已套用：只有 $JUMP_IP 能連進 ${SUBNET}（${BRIDGE}），主機本身也不能；容器只能回應連入的連線，不能主動連出或連主機；不走 IPv6"
