#!/bin/sh
# 容器啟動：建立家目錄（在 tmpfs 上，每次啟動都是空的），第一次啟動時產生 SSH 主機金鑰
# （存在掛載的 state 目錄，重建容器也不會變），然後在前景執行 sshd。
set -eu
# 只用系統目錄裡的程式：這些目錄屬於 root，容器裡的使用者不能在裡面放東西
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

STATE=/var/lib/tp-gpu
KEY="$STATE/ssh_host_ed25519_key"
KEYS=/etc/tp-gpu/keys/authorized_keys
ME=$(id -un)

mkdir -p -m 700 "${HOME:?}"
if [ ! -w "$STATE" ]; then
  echo "tp-gpu: $STATE 不能寫入。請把 VM 上對應的 state 目錄擁有者設成 UID $(id -u)。" >&2
  exit 1
fi
if [ ! -f "$KEY" ]; then
  ssh-keygen -q -t ed25519 -N '' -C tp-gpu-host -f "$KEY"
fi
if [ ! -s "$KEYS" ]; then
  echo "tp-gpu: 警告：$KEYS 不存在或是空的，目前沒有人能登入。" >&2
fi

# sshd 不是 root，只能讓自己這個帳號登入；明確限定，其他帳號名稱一律拒絕
exec /usr/sbin/sshd -D -e -f /etc/tp-gpu/sshd_config -o "AllowUsers=$ME"
