#!/bin/sh
# tp 的 SSH 轉送帳號：東京跳板和臺北的 Switch 都用這個腳本。
#
# 建立帳號 tp-relay。它只能用金鑰（ssh-ed25519）登入，不能開 shell、不能執行指令、不能用 SFTP、
# 不能轉送 SSH agent、不能反向轉送，只能把 TCP 連線轉送到 setup 時列出的目的地
# （ssh -W、ProxyJump，或東京跳板上通道服務的 ssh -L，都是這種轉送）。
# 每把金鑰在 authorized_keys 裡還各有自己的限制：只能轉送到其中一個目的地（permitopen），
# 只能從 setup 時指定的來源登入（from）。
#
# 會改動的地方：
#   /etc/ssh/sshd_config.d/00-tp-relay.conf   Match User tp-relay 的設定（檔名為什麼用 00- 開頭，見 CONF 那一行）
#   /etc/ssh/tp-relay/authorized_keys       金鑰清單（屬於 root，tp-relay 自己改不了）
#   帳號 tp-relay                           系統帳號，沒有家目錄，shell 是 /usr/sbin/nologin，沒有可用的密碼
# 套用前先用 sshd -t 檢查語法，並確認 root 和其他帳號的有效設定（sshd -T）完全沒變、
# tp-relay 的限制都生效；任何一項不符合就還原，不重新載入 sshd。
#
# 用法（print 以外都要 sudo）：
#   sudo sh setup-relay.sh setup --from <來源> <目的地>...
#       建立或更新帳號和 sshd 設定。可以重複執行（例如改目的地），已登記的金鑰會保留。
#       <目的地>  主機:埠，例如 203.0.113.10:22；埠可以寫範圍，例如 203.0.113.10:2222-2229。
#                 主機要和連線端（代碼裡）寫的完全一樣，IP 就寫 IP：sshd 只做字串比對。
#       <來源>    可以登入的來源 IP 或網段，多個用逗號分開，例如 10.20.0.15 或 198.51.100.0/28。
#                 寫 any 表示不限制來源（不建議）。
#   sudo sh setup-relay.sh add <名稱> <目的地> '<公開金鑰>'
#       登記一把金鑰，只能轉送到 <目的地>（要是 setup 列出的其中一個）。同名的會被取代。
#   sudo sh setup-relay.sh remove <名稱>     移除這個名稱的金鑰
#   sudo sh setup-relay.sh list              列出已登記的金鑰
#   sudo sh setup-relay.sh check             檢查設定是否都還生效；有問題時結束碼為 1
#   sudo sh setup-relay.sh hostkey           印出這台主機的 SSH 主機金鑰（設定腳本會把它放進代碼）
#   sudo sh setup-relay.sh uninstall         移除 sshd 設定、金鑰清單和帳號，並中斷 tp-relay 的連線
#   sh setup-relay.sh print --from <來源> <目的地>...   只印出會寫入的 sshd 設定，不修改任何東西
#
# 需要 OpenSSH 8.5 以上（Ubuntu 22.04 是 8.9、24.04 是 9.6）。
# 以 TP_RELAY_ 開頭的環境變數只給測試用，正式使用時不要設定。
set -eu
umask 022

RUSER=${TP_RELAY_USER:-tp-relay}
SSHD_CONFIG=${TP_RELAY_SSHD_CONFIG:-/etc/ssh/sshd_config}
# sshd 的每個設定項目以先讀到的為準，sshd_config.d 裡的檔案按檔名順序讀：檔名用 00- 開頭排在最前面，
# 別的檔案裡的 Match 區塊（例如 Match Address）才蓋不過這裡的限制。
CONF=${TP_RELAY_CONF:-/etc/ssh/sshd_config.d/00-tp-relay.conf}
KEYDIR=${TP_RELAY_KEYDIR:-/etc/ssh/tp-relay}
TEST=${TP_RELAY_TEST:-}         # 測試用：不檢查 root、不建帳號、不重新載入 sshd
KEYS=$KEYDIR/authorized_keys
NOLOGIN=/usr/sbin/nologin
ACTION=${1:-}

say() { printf '%s\n' "$*"; }
warn() { printf 'setup-relay：注意：%s\n' "$*" >&2; }
die() { printf 'setup-relay：%s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '/^# 用法/,/^# 需要/p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

SSHD=$(command -v sshd 2>/dev/null || echo /usr/sbin/sshd)

WORK=
PENDING=        # 新的設定檔已經放上去、還沒通過檢查：這時結束就還原
OLD_CONF=
cleanup() {
  if [ -n "$PENDING" ]; then restore_conf; fi
  if [ -n "$WORK" ]; then rm -rf "$WORK"; fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

need_root() {
  [ -n "$TEST" ] || [ "$(id -u)" -eq 0 ] || die "請用 sudo 執行"
  [ -x "$SSHD" ] || die "找不到 sshd"
  if [ -z "$TEST" ] && command -v flock >/dev/null 2>&1; then
    exec 9>/run/tp-relay.lock      # /run 只有 root 能寫（/run/lock 誰都能建檔，別人可以先佔住）
    flock -w 30 9 || die "另一個 setup-relay.sh 正在執行"
  fi
}

sshd_t() { "$SSHD" -t -f "$SSHD_CONFIG"; }
# sshd_T <帳號> [位址]：這個帳號從這個位址（預設是一個不相干的位址）連進來時的有效設定
sshd_T() { "$SSHD" -T -f "$SSHD_CONFIG" -C "user=$1,host=tp-relay-check,addr=${2:-192.0.2.1}"; }

valid_name() {
  case $1 in ''|*[!A-Za-z0-9._-]*|-*) return 1 ;; esac
  [ ${#1} -le 32 ]
}

# ipv4_net <值>：一個 IPv4 位址，或「網路位址/前綴」（前綴 8–32）
ipv4_net() {
  case $1 in ''|*[!0-9./]*|*/*/*) return 1 ;; esac
  a=${1%/*}
  pl=32
  [ "$a" = "$1" ] || pl=${1#*/}
  case $pl in ''|*[!0-9]*|0?*) return 1 ;; esac
  [ "$pl" -ge 8 ] && [ "$pl" -le 32 ] || return 1
  case $a in ''|.*|*.|*..*) return 1 ;; esac
  n=0
  v=0
  while :; do
    o=${a%%.*}
    case $o in 0?*) return 1 ;; esac
    [ "$o" -le 255 ] || return 1
    n=$((n + 1))
    v=$((v * 256 + o))
    [ "$o" != "$a" ] || break
    a=${a#*.}
  done
  [ "$n" -eq 4 ] && [ $((v % (1 << (32 - pl)))) -eq 0 ]
}

check_from() {
  [ "$1" = any ] && return 0
  rest=$1
  while :; do
    item=${rest%%,*}
    ipv4_net "$item" || return 1
    [ "$item" != "$rest" ] || break
    rest=${rest#*,}
  done
}

# expand_dest <主機:埠 或 主機:埠-埠>：一行印一個「主機:埠」
expand_dest() {
  case $1 in *:*) ;; *) return 1 ;; esac
  h=${1%:*}
  pr=${1##*:}
  case $h in ''|*[!A-Za-z0-9.-]*|[.-]*) return 1 ;; esac
  lo=${pr%-*}
  hi=${pr#*-}
  for n in "$lo" "$hi"; do
    case $n in ''|*[!0-9]*|0*) return 1 ;; esac
    [ ${#n} -le 5 ] && [ "$n" -le 65535 ] || return 1
  done
  [ "$lo" -le "$hi" ] && [ $((hi - lo)) -lt 100 ] || return 1
  i=$lo
  while [ "$i" -le "$hi" ]; do
    echo "$h:$i"
    i=$((i + 1))
  done
}

# 解析「--from <來源> <目的地>...」：設定 FROM、DESTS（展開後，空白分隔）
parse_setup_args() {
  FROM=
  DESTS=
  while [ $# -gt 0 ]; do
    case $1 in
      --from) [ $# -ge 2 ] || usage; FROM=$2; shift 2 ;;
      --from=*) FROM=${1#--from=}; shift ;;
      -*) usage ;;
      *)
        list=$(expand_dest "$1") || die "目的地格式不對：$1（要寫 主機:埠 或 主機:埠-埠，例如 203.0.113.10:2222-2229；一次最多 100 個埠）"
        DESTS="$DESTS $(echo $list)"
        shift
        ;;
    esac
  done
  [ -n "$FROM" ] || die "請用 --from 指定可以登入的來源 IP 或網段（例如 --from 10.20.0.15；不限制就寫 --from any）"
  check_from "$FROM" || die "來源格式不對：${FROM}（IPv4 位址或網段，多個用逗號分開，或 any）"
  DESTS=$(echo $DESTS | tr ' ' '\n' | awk '!seen[$0]++' | tr '\n' ' ' | sed 's/ $//')
  [ -n "$DESTS" ] || die "請至少給一個目的地"
}

# 交給 sshd 的設定只用 ASCII，說明寫在檔案開頭的註解
gen_conf() {
  cat <<EOF
# Generated by setup-relay.sh. Do not edit: "setup" overwrites it and "check" compares it.
# Account $RUSER: public key login only; may only forward TCP to the PermitOpen destinations
# (ssh -W / ProxyJump). No shell, commands, remote forwarding or other forwarding.
# Per-key limits (permitopen, from) are in $KEYS.
# MaxAuthTries 1: one key per connection. OpenSSH before 9.9 could keep the options of a key
# whose signature check failed, so a second try with another key must not be possible.
# tp-relay-from: $FROM
Match User $RUSER
	AuthorizedKeysFile $KEYS
	AuthorizedKeysCommand none
	AuthenticationMethods publickey
	PubkeyAuthentication yes
	PubkeyAcceptedAlgorithms ssh-ed25519
	MaxAuthTries 1
	DisableForwarding no
	AllowTcpForwarding local
	PermitOpen $DESTS
	PermitListen none
	AllowAgentForwarding no
	AllowStreamLocalForwarding no
	X11Forwarding no
	PermitTunnel no
	GatewayPorts no
	PermitTTY no
	PermitUserRC no
	MaxSessions 0
	ForceCommand $NOLOGIN
	ClientAliveInterval 60
	ClientAliveCountMax 3
EOF
}

# 讀已經寫好的設定檔：FROM、DESTS
read_conf() {
  [ -f "$CONF" ] || die "沒有 ${CONF}：請先執行 setup"
  FROM=$(sed -n 's/^# tp-relay-from: //p' "$CONF")
  DESTS=$(sed -n 's/^[[:space:]]*PermitOpen //p' "$CONF")
  [ -n "$FROM" ] && [ -n "$DESTS" ] || die "$CONF 的內容不是這個腳本產生的"
}

# tp-relay 的有效設定要和這些一致：從一個不相干的位址、和從 --from 的每個來源連進來時都查
# （別的設定檔裡的 Match Address 可能只在某些來源蓋掉這裡的設定）。不一致時印出每一項，回傳 1。
# expect_relay 和 check_keys 在子 shell 裡執行，裡面的變數不會蓋掉呼叫端的同名變數。
expect_relay() (
  addrs=192.0.2.1
  [ "$FROM" = any ] || addrs="$addrs $(printf '%s' "$FROM" | tr ',' ' ' | sed 's#/[0-9]*##g')"
  bad=0
  for addr in $addrs; do
    out=$(sshd_T "$RUSER" "$addr" 2>&1) || { printf '  sshd -T 失敗：%s\n' "$out"; return 1; }
    while IFS= read -r want; do
      key=${want%% *}
      got=$(printf '%s\n' "$out" | grep "^$key " || true)
      if [ "$got" != "$want" ]; then
        printf '  從 %s 連進來時，%s：應該是「%s」，實際是「%s」\n' "$addr" "$key" "${want#* }" "${got#* }"
        bad=1
      fi
    done <<EOF
authorizedkeysfile $KEYS
authorizedkeyscommand none
authenticationmethods publickey
pubkeyauthentication yes
pubkeyacceptedalgorithms ssh-ed25519
maxauthtries 1
disableforwarding no
allowtcpforwarding local
permitopen $DESTS
permitlisten none
allowagentforwarding no
allowstreamlocalforwarding no
x11forwarding no
permittunnel no
gatewayports no
permittty no
permituserrc no
maxsessions 0
forcecommand $NOLOGIN
EOF
  done
  return $bad
)

# 比對時用的其他帳號：root、執行 sudo 的人、一個不存在的帳號
others() {
  echo root
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] && [ "$SUDO_USER" != "$RUSER" ]; then echo "$SUDO_USER"; fi
  echo tp-relay-check-nobody
}

restore_conf() {
  PENDING=
  if [ -n "$OLD_CONF" ]; then
    cat "$OLD_CONF" > "$CONF.new" && chmod 644 "$CONF.new" && mv -f "$CONF.new" "$CONF"
  else
    rm -f "$CONF"
  fi
  sshd_t >/dev/null 2>&1 || warn "還原後 sshd -t 仍然失敗，請立刻檢查 $SSHD_CONFIG"
}

fail() {
  restore_conf
  die "$*；已還原，sshd 沒有重新載入"
}

reload_sshd() (
  [ -z "$TEST" ] || return 0
  live=
  for unit in ssh.service sshd.service; do
    systemctl is-active --quiet "$unit" || continue
    live=1
    if systemctl try-reload-or-restart "$unit" 2>/dev/null; then
      say "✓ 已重新載入 sshd"
      return 0
    fi
  done
  if [ -z "$live" ] && systemctl is-active --quiet ssh.socket; then
    say "ssh.socket 正在等連線，下次啟動 sshd 時會讀取新設定"
    return 0
  fi
  warn "sshd 尚未載入新設定。請確認 SSH 服務正常後重跑此步驟"
  return 1
)

ensure_user() {
  [ -z "$TEST" ] || return 0
  if ent=$(getent passwd "$RUSER"); then
    [ "${ent##*:}" = "$NOLOGIN" ] ||
      die "已經有帳號 ${RUSER}，它的 shell 是 ${ent##*:}，不是這個腳本建立的。請先確認這個帳號的用途"
    return 0
  fi
  useradd --system --user-group --home-dir /nonexistent --no-create-home \
    --shell "$NOLOGIN" --comment 'tp GPU SSH relay (forward only)' "$RUSER"
  usermod -p '*' "$RUSER"
  say "✓ 建立帳號 ${RUSER}（shell 是 ${NOLOGIN}，沒有可用的密碼）"
}

ensure_keys() {
  [ -d "$KEYDIR" ] || mkdir -p "$KEYDIR"
  [ -f "$KEYS" ] || : > "$KEYS"
  chmod 755 "$KEYDIR"
  chmod 644 "$KEYS"
  [ -n "$TEST" ] || chown root:root "$KEYDIR" "$KEYS"
}

# 金鑰清單的每一行：restrict,port-forwarding,permitopen="主機:埠"[,from="來源"] ssh-ed25519 <金鑰> tp:<名稱>
key_opts() { printf '%s' "$1" | sed -n "s/.*$2=\"\([^\"]*\)\".*/\1/p"; }

fingerprint() {
  printf '%s %s\n' "$1" "$2" > "$WORK/fp.pub"
  ssh-keygen -l -f "$WORK/fp.pub" 2>/dev/null | awk '{ print $2 }'
}

# 檢查每一行金鑰是否符合目前的設定；印出問題，有問題時回傳 1
check_keys() (
  bad=0
  lineno=0
  while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    case $line in ''|'#'*) continue ;; esac
    set -f
    # shellcheck disable=SC2086
    set -- $line
    set +f
    opts=${1-}
    dest=$(key_opts "$opts" permitopen)
    from=$(key_opts "$opts" from)
    want="restrict,port-forwarding,permitopen=\"$dest\""
    [ "$FROM" = any ] || want="$want,from=\"$FROM\""
    if [ $# -ne 4 ] || [ "$opts" != "$want" ] || [ "$2" != ssh-ed25519 ] ||
      ! valid_name "${4#tp:}" || [ "${4#tp:}" = "$4" ]; then
      printf '  第 %s 行不是這個腳本寫的格式（或 setup 改了來源，請重新 add）：%.60s…\n' "$lineno" "$line"
      bad=1
      continue
    fi
    case " $DESTS " in
      *" $dest "*) ;;
      *) printf '  %s 的目的地 %s 不在 setup 的目的地裡（連不過去）\n' "${4#tp:}" "$dest"; bad=1 ;;
    esac
    [ -n "$(fingerprint "$2" "$3")" ] || { printf '  %s 的金鑰無效\n' "${4#tp:}"; bad=1; }
  done < "$KEYS"
  return $bad
)

write_keys() {   # 從 stdin 讀新的金鑰清單，原子地取代
  cat > "$KEYS.new"
  chmod 644 "$KEYS.new"
  [ -n "$TEST" ] || chown root:root "$KEYS.new"
  mv -f "$KEYS.new" "$KEYS"
}

hostkeys() {
  sshd_T root 2>/dev/null | awk '$1 == "hostkey" { print $2 }' | while read -r f; do
    if [ -r "$f.pub" ]; then awk '{ print $1, $2 }' "$f.pub"; fi
  done
}

print_hostkey() {
  keys=$(hostkeys)
  [ -n "$keys" ] || { warn "讀不到主機金鑰（sshd -T 的 hostkey）"; return 0; }
  ed=$(printf '%s\n' "$keys" | grep '^ssh-ed25519 ' | head -n 1 || true)
  say "這台主機的 SSH 主機金鑰（taipei-it.py、tokyo-admin.py 會把它放進代碼；指紋可以用電話核對）："
  printf '%s\n' "${ed:-$keys}" | while read -r t b; do
    say "  $t $b"
    say "  指紋：$(fingerprint "$t" "$b")"
  done
}

cmd_setup() {
  parse_setup_args "$@"
  need_root
  [ -f "$SSHD_CONFIG" ] || die "找不到 $SSHD_CONFIG"
  [ -d "${CONF%/*}" ] || die "找不到 ${CONF%/*}"
  err=$(sshd_t 2>&1) || die "目前的 sshd 設定就有錯誤，請先修正：$err"
  for u in $(others); do
    sshd_T "$u" > "$WORK/before.$u" 2>&1 || die "sshd -T 失敗：$(cat "$WORK/before.$u")"
  done

  ensure_user
  ensure_keys
  gen_conf > "$WORK/new.conf"
  changed=1
  if [ -f "$CONF" ] && cmp -s "$WORK/new.conf" "$CONF"; then changed=; fi
  if [ -f "$CONF" ]; then
    OLD_CONF=$WORK/old.conf
    cp "$CONF" "$OLD_CONF"
  fi
  PENDING=1
  cat "$WORK/new.conf" > "$CONF.new"
  chmod 644 "$CONF.new"
  [ -n "$TEST" ] || chown root:root "$CONF.new"
  mv -f "$CONF.new" "$CONF"

  err=$(sshd_t 2>&1) || fail "加上 $CONF 後 sshd -t 不通過：$err"
  for u in $(others); do
    sshd_T "$u" > "$WORK/after.$u" 2>&1 || true
    if ! cmp -s "$WORK/before.$u" "$WORK/after.$u"; then
      diff "$WORK/before.$u" "$WORK/after.$u" >&2 || true
      fail "加上 $CONF 會改到帳號 $u 的設定（上面是差異）。可能是 sshd 版本的 Include 行為不同，請把訊息交給我們"
    fi
  done
  if ! expect_relay > "$WORK/expect"; then
    cat "$WORK/expect" >&2
    fail "$RUSER 的限制沒有全部生效（上面是不符合的項目）。請確認 $SSHD_CONFIG 有 Include ${CONF%/*}/*.conf，而且沒有放在 Match 區塊裡"
  fi
  PENDING=
  if [ -n "$changed" ]; then
    say "✓ 寫入 ${CONF}（sshd -t 通過，其他帳號的設定沒有改變）"
  else
    say "✓ $CONF 沒有變動"
  fi
  reload_sshd      # 沒有變動也重新載入：上次可能寫好了檔案，卻沒有載入成功

  if [ -s "$KEYS" ] && ! check_keys > "$WORK/keys"; then
    warn "已登記的金鑰和新的設定不一致："
    cat "$WORK/keys" >&2
  fi
  out=$(sshd_T "$RUSER")
  if printf '%s\n' "$out" | grep -Eq '^(allowusers|allowgroups|denyusers|denygroups) '; then
    warn "sshd 有 AllowUsers、AllowGroups、DenyUsers 或 DenyGroups 設定，請確認 $RUSER 沒有被擋掉："
    printf '%s\n' "$out" | grep -E '^(allowusers|allowgroups|denyusers|denygroups) ' >&2
  fi

  say
  say "$RUSER 設定完成："
  if [ "$FROM" = any ]; then say "  來源：不限制"; else say "  只能從 $FROM 登入"; fi
  say "  只能轉送到：$DESTS"
  say "  只用金鑰登入（不經過密碼或 OTP），不能開 shell、執行指令或反向轉送"
  say
  print_hostkey
  say
  say "接下來登記同事：taipei-it.py、tokyo-admin.py 的選單「登記同事」，貼上同事碼或開通碼。"
}

cmd_add() {
  [ $# -ge 3 ] || usage
  name=$1
  dest=$2
  shift 2
  need_root
  read_conf
  valid_name "$name" || die "名稱只能用英數字和 . _ -，最多 32 個字元：$name"
  case " $DESTS " in
    *" $dest "*) ;;
    *) die "目的地 $dest 不在 setup 設定的目的地裡（${DESTS}）" ;;
  esac
  set -f
  # shellcheck disable=SC2086
  set -- $*
  set +f
  [ $# -ge 2 ] || die "公開金鑰格式不對：請把整行公開金鑰加上單引號，例如 'ssh-ed25519 AAAA... 註解'"
  [ "$1" = ssh-ed25519 ] || die "只接受 ssh-ed25519 金鑰（install-tp.py 產生的就是）：$1"
  case $2 in ''|*[!A-Za-z0-9+/=]*) die "公開金鑰格式不對" ;; esac
  fp=$(fingerprint "$1" "$2")
  [ -n "$fp" ] || die "公開金鑰無效（ssh-keygen 讀不懂）"
  ensure_keys
  other=$(awk -v b="$2" -v n="tp:$name" '$3 == b && $4 != n { print $4 }' "$KEYS" | head -n 1)
  [ -z "$other" ] || die "這把金鑰已經登記在 ${other#tp:} 名下"
  opts="restrict,port-forwarding,permitopen=\"$dest\""
  [ "$FROM" = any ] || opts="$opts,from=\"$FROM\""
  replaced=$(awk -v n="tp:$name" '$4 == n' "$KEYS" | wc -l)
  { awk -v n="tp:$name" '$4 != n' "$KEYS"; printf '%s %s %s tp:%s\n' "$opts" "$1" "$2" "$name"; } | write_keys
  if [ "$replaced" -gt 0 ]; then say "✓ 更新 $name 的金鑰"; else say "✓ 加入 $name 的金鑰"; fi
  say "  只能轉送到 ${dest}；指紋 $fp"
}

cmd_remove() {
  [ $# -eq 1 ] || usage
  need_root
  valid_name "$1" || die "名稱格式不對：$1"
  [ -f "$KEYS" ] || die "沒有 $KEYS"
  n=$(awk -v n="tp:$1" '$4 == n' "$KEYS" | wc -l)
  [ "$n" -gt 0 ] || die "沒有名稱是 $1 的金鑰"
  awk -v n="tp:$1" '$4 != n' "$KEYS" | write_keys
  say "✓ 移除 $1 的金鑰。新的連線立即被拒絕。"
  say "  已經連上的連線不會中斷。要立刻中斷，執行 sudo pkill -u $RUSER"
  say "  （會中斷所有人經過這一站的連線，其他人下一次執行 tp 時會自動重連）"
}

cmd_list() {
  need_root
  read_conf
  if [ ! -s "$KEYS" ]; then say "（還沒有登記任何金鑰）"; return 0; fi
  while IFS= read -r line || [ -n "$line" ]; do
    case $line in ''|'#'*) continue ;; esac
    set -f
    # shellcheck disable=SC2086
    set -- $line
    set +f
    [ $# -ge 3 ] || { say "（格式不對的一行）"; continue; }
    from=$(key_opts "$1" from)
    say "${4#tp:}  → $(key_opts "$1" permitopen)  來源 ${from:-不限}  $(fingerprint "$2" "$3")"
  done < "$KEYS"
}

cmd_check() {
  need_root
  read_conf
  bad=0
  gen_conf > "$WORK/expected.conf"
  if ! cmp -s "$WORK/expected.conf" "$CONF"; then say "✗ $CONF 被改過，和 setup 產生的內容不同"; bad=1; fi
  if err=$(sshd_t 2>&1); then :; else say "✗ sshd -t 不通過：$err"; bad=1; fi
  if ! expect_relay > "$WORK/expect"; then say "✗ $RUSER 的限制沒有全部生效："; cat "$WORK/expect"; bad=1; fi
  if [ -z "$TEST" ]; then
    if ent=$(getent passwd "$RUSER"); then
      [ "${ent##*:}" = "$NOLOGIN" ] || { say "✗ 帳號 $RUSER 的 shell 不是 $NOLOGIN"; bad=1; }
    else
      say "✗ 沒有帳號 $RUSER"; bad=1
    fi
    for f in "$KEYDIR" "$KEYS"; do
      # shellcheck disable=SC2012
      perm=$(ls -ld "$f" 2>/dev/null | awk '{ print $1, $3 }')
      case $perm in
        ?????-??-?' root') ;;
        *) say "✗ $f 要屬於 root，而且只有 root 能寫入（目前 ${perm:-不存在}）"; bad=1 ;;
      esac
    done
  fi
  if [ -f "$KEYS" ] && ! check_keys > "$WORK/keys"; then say "✗ 金鑰清單有問題："; cat "$WORK/keys"; bad=1; fi
  out=$(sshd_T "$RUSER" 2>/dev/null || true)
  if printf '%s\n' "$out" | grep -Eq '^(allowusers|allowgroups|denyusers|denygroups) '; then
    say "！sshd 有 AllowUsers、AllowGroups、DenyUsers 或 DenyGroups，請確認 $RUSER 沒有被擋掉"
  fi
  if [ "$bad" -eq 0 ]; then
    say "設定都生效，和 setup 一致。只能從 $FROM 登入，只能轉送到：$DESTS"
    say "（修改設定檔後，要重新載入 sshd 才會生效；這個檢查看的是檔案。）"
  fi
  return $bad
}

cmd_uninstall() {
  need_root
  case $KEYDIR in */tp-relay) ;; *) die "金鑰目錄的名稱不對：$KEYDIR" ;; esac
  if [ -f "$CONF" ]; then
    OLD_CONF=$WORK/old.conf
    cp "$CONF" "$OLD_CONF"
    PENDING=1
    rm -f "$CONF"
    err=$(sshd_t 2>&1) || fail "移除 $CONF 後 sshd -t 不通過：$err"
    PENDING=
    say "✓ 移除 $CONF"
    reload_sshd
  fi
  if [ -z "$TEST" ]; then
    pkill -u "$RUSER" 2>/dev/null || true
    if getent passwd "$RUSER" >/dev/null; then
      userdel "$RUSER"
      say "✓ 移除帳號 ${RUSER}，並中斷它的連線"
    fi
  fi
  rm -rf "$KEYDIR"
  say "✓ 移除 $KEYDIR"
}

WORK=$(mktemp -d "${TMPDIR:-/tmp}/tp-relay.XXXXXX")
[ $# -gt 0 ] || usage
shift
case $ACTION in
  setup) cmd_setup "$@" ;;
  add) cmd_add "$@" ;;
  remove) cmd_remove "$@" ;;
  list) cmd_list ;;
  check) cmd_check ;;
  hostkey) need_root; print_hostkey ;;
  uninstall) cmd_uninstall ;;
  print) parse_setup_args "$@"; gen_conf ;;
  -h|--help|help) usage ;;
  *) usage ;;
esac
