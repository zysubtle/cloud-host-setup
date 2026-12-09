#!/bin/sh
# 臺北 GPU 伺服器（實體機）的防火牆規則（nftables）：守住主機和 VM（tp-gpu-vm）之間的界線
#   1. VM 不能主動連到任何地方：主機本身、公司內網、網際網路都不行；VM 只能回應主機先連過去的連線
#   2. 主機只能連 VM 的 SSH 埠：22（IT 維護）和 2222–2299（同事的容器，由 tp-vm-proxy 轉送）
#   3. 主機上的 2222–2299 埠（轉送到 VM 的入口）只接受 Switch 連進來
#   4. VM 的網路不走 IPv6；主機也不替 VM 轉送任何封包
# 規則放在自己的一張表 inet tp_vm，比 libvirt、Docker、ufw 的規則先檢查（priority -10）。
# nftables 裡任何一張表丟棄的封包，別的表都不能再放行；所以清空 iptables、重新載入 ufw、
# 重新啟動 libvirt 都不會讓這些規則失效，只有刪掉這張表或清空整個 nftables 才會。
# 每次套用是一個交易：新規則一次生效，中間沒有空窗；套用失敗時舊規則保持不變。
#
# 設定檔 /etc/default/tp-vm-firewall：
#   SWITCH_IP=10.x.x.x     GPU 伺服器看到的 Switch 來源 IP（或涵蓋它的 /24–/32 網段）
#   PORTS=2222-2299        選填；轉送到 VM 的埠範圍（tp-vm-proxy@<埠>.socket 用到的埠都要在裡面）
# VM 的橋接介面 tpvm0、網段 172.31.251.0/30、VM 的 IP 172.31.251.2 是固定的
# （tp-vm-network.xml、cloud-init、tp-vm-check.py 都用同樣的值），不從設定檔讀。
#
# 用法：
#   sudo sh vm-firewall.sh          套用（規則沒有變就不做任何事）
#   sudo sh vm-firewall.sh status   顯示並檢查；規則不在或被改過時結束碼為 1
#   sudo sh vm-firewall.sh print    只印出會套用的規則，不修改任何東西
#   sudo sh vm-firewall.sh remove   移除
# VM 啟動前由 libvirt hook（tp-vm-check.py）先套用，失敗時 VM 不會啟動；
# tp-vm-guard.timer 每分鐘再套用一次，失敗時關掉 VM。
# 這個腳本只用模擬的 nft 測過，沒有在真實環境執行過，請先審閱再使用。
set -eu

CONF=/etc/default/tp-vm-firewall
STATE=/run/tp-vm-firewall      # 上次套用的規則和核心裡的樣子，用來發現規則被刪除或改動
ACTION=${1:-apply}
TABLE='inet tp_vm'
VM_BRIDGE=tpvm0
VM_NET=172.31.251.0/30
VM_IP=172.31.251.2

say() { echo "tp-vm-firewall: $*"; }
die() { echo "tp-vm-firewall: $*" >&2; exit 1; }

case $ACTION in
  apply|status|print|remove) ;;
  *) echo "用法：sudo sh vm-firewall.sh [apply|status|print|remove]" >&2; exit 2 ;;
esac

if [ -z "${SWITCH_IP:-}" ] && [ -r "$CONF" ]; then . "$CONF"; fi
PORTS=${PORTS:-2222-2299}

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
  [ -n "${SWITCH_IP:-}" ] || die "請在 $CONF 寫入 SWITCH_IP=<GPU 伺服器看到的 Switch 來源 IP>"
  ipv4_net "$SWITCH_IP" 24 ||
    die "SWITCH_IP 要是一個 IPv4 位址，或 /24 到 /32 的網段（例如 10.1.2.0/24；不能寫主機名稱、多個位址或更大的網段）：$SWITCH_IP"
  lo=${PORTS%%-*}
  hi=${PORTS#*-}
  case $PORTS in [1-9]*-[1-9]*) ;; *) die "PORTS 要寫成 起-迄，例如 2222-2299：$PORTS" ;; esac
  case $lo$hi in *[!0-9]*) die "PORTS 要寫成 起-迄，例如 2222-2299：$PORTS" ;; esac
  [ ${#lo} -le 5 ] && [ ${#hi} -le 5 ] && [ "$lo" -ge 1024 ] && [ "$hi" -le 65535 ] && [ "$lo" -le "$hi" ] ||
    die "PORTS 要在 1024–65535 之間，而且起始不大於結束：$PORTS"
}

# 交給 nft 的規則只用 ASCII，說明寫在這裡：
#   from_vm   VM 送到主機的封包：來源不是 VM 的 IP 就丟棄；只放行「回應」（主機先連過去的連線），其餘一律丟棄
#   to_vm     主機送進 VM 網路的封包：只放行 IPv4、目的地是 VM 的 SSH 埠（22 和 ${PORTS}），其餘丟棄
#   input     從 VM 網路進來的封包（介面名稱和網段各一條）交給 from_vm；
#             $PORTS 埠：主機自己連出去的連線，回應放行；其餘 IPv6 一律丟棄，來源不是 Switch 也丟棄
#   forward   進出 VM 網路的轉送一律丟棄（VM 不能經過主機連到任何地方，別人也不能經過主機連進 VM）
#   output    主機送往 VM 網路的封包都交給 to_vm
rules() {
  cat <<EOF
table $TABLE {
	chain from_vm {
		ip saddr != $VM_IP drop
		ct state established,related ct direction reply return
		drop
	}
	chain to_vm {
		meta nfproto ipv6 drop
		ip daddr $VM_IP tcp dport { 22, $PORTS } return
		drop
	}
	chain input {
		type filter hook input priority -10; policy accept;
		iifname "$VM_BRIDGE" jump from_vm
		ip saddr $VM_NET jump from_vm
		tcp dport $PORTS ct direction reply return
		tcp dport $PORTS meta nfproto ipv6 drop
		tcp dport $PORTS ip saddr != $SWITCH_IP drop
	}
	chain forward {
		type filter hook forward priority -10; policy accept;
		iifname "$VM_BRIDGE" drop
		oifname "$VM_BRIDGE" drop
		ip saddr $VM_NET drop
		ip daddr $VM_NET drop
	}
	chain output {
		type filter hook output priority -10; policy accept;
		oifname "$VM_BRIDGE" jump to_vm
		ip daddr $VM_NET jump to_vm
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

# 同一時間只讓一個 vm-firewall.sh 執行（libvirt hook 和每分鐘的檢查可能同時跑）
if command -v flock >/dev/null 2>&1; then
  exec 9>"$STATE.lock"
  flock -w 60 9 || die "等不到 $STATE.lock"
fi

current() { nft list table $TABLE 2>/dev/null; }

if [ "$ACTION" = remove ]; then
  if current >/dev/null; then nft delete table $TABLE; fi
  rm -f "$STATE.rules" "$STATE.listing"
  say "已移除 tp-vm 的規則"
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
  echo "規則不在、被改過，或設定改了還沒套用：請執行 sudo sh vm-firewall.sh"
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
say "${why:+${why}，}已套用：VM（${VM_IP}，${VM_BRIDGE}）不能主動連出；主機只能連 VM 的 22 和 $PORTS 埠；$PORTS 埠只接受 ${SWITCH_IP}；不走 IPv6、不轉送"
