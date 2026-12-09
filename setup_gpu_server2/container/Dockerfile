# 臺北 GPU 隔離容器：每位同事一個映像，彼此只差在帳號的 UID。
# 建立在共用映像 tp-gpu-base 之上（Dockerfile.base），只新增帳號，不需要網路；
# compose.yaml 以 network: none 建置：sudo docker compose build
ARG BASE=tp-gpu-base:latest
FROM ${BASE}

# 容器裡的帳號一律叫 dev，UID 每位同事不同（61001、61002…），VM 上也不能有這個 UID 的帳號：
# 萬一有程式逃出容器，它在 VM 上不是任何真人帳號，也讀不到其他同事的檔案。
# 61001 起：在一般帳號（1000 起）和 systemd 動態帳號（61184 起）之間，VM 上通常沒人用。
# 密碼欄設成 *：不能用密碼登入，也不會被 sshd 當成鎖定的帳號。
ARG USER_UID=61001
RUN groupadd -g "${USER_UID}" dev \
 && useradd -l -m -u "${USER_UID}" -g "${USER_UID}" -s /bin/bash dev \
 && usermod -p '*' dev \
 && install -d -o dev -g dev -m 700 /var/lib/tp-gpu \
 && install -d -o dev -g dev -m 750 /workspace

# check-containers.py 用這個標籤確認每個容器的 UID 不同，而且 VM 上沒有這個 UID 的帳號
LABEL tp-gpu.uid="${USER_UID}"

USER dev
WORKDIR /workspace
EXPOSE 2222
ENTRYPOINT ["/usr/local/bin/tp-entrypoint"]
