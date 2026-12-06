# 在 `model_server` 上调试远端 GPU

在 MacBook 上沿用现有的 Mosh 登录命令，经 `jumper` 进入 `model_server`。在 `model_server` 上执行 `ssh gpu-debug '命令'` 即可调用 `gpu_server` 的容器，读取真实项目文件、修改有写权限的代码，并收到标准输出、标准错误和退出码。

项目代码、真实数据和 GPU 在 `gpu_server` 上，调试工具（例如 AI 编程助手）在 `model_server` 上，两台机器不需要直接互通。部署后：

- `gpu_server` 不开放入站端口。连接由它主动经 `jumper` 建立，`jumper` 只转发加密流量。
- 调试命令只在一个隔离容器中运行：没有网络、不是 root、根文件系统只读，只挂载选定的项目目录和一张 GPU。
- 容器中隐藏真实主机名和 DNS 配置，安装时还会核查容器能看到的信息里有没有机房地名。

| 角色 | 用途 |
|---|---|
| MacBook | 使用已有的 Mosh 登录别名。部署时打开三个管理终端，分别进入下面三台服务器。 |
| `gpu_server` | 保存项目和数据，运行 GPU 容器，并向 `jumper` 发起 SSH 连接。 |
| `jumper` | 接收来自 `gpu_server` 的连接，转发到 `model_server` 的 SSH 端口。 |
| `model_server` | 运行调试工具，通过本机入口 `127.0.0.1:22022` 访问 GPU 容器。 |

这三个名称表示角色。脚本询问网络地址时，请填写相应机器实际可达的 IP 或 DNS 名称。

## 部署前准备

- **三台服务器**使用 Ubuntu 24.04、Python 3、OpenSSH、systemd 和 sudo。`jumper` 和 `model_server` 的 SSH 服务需启用 Ed25519 主机密钥，并使用 Ubuntu 默认的 `UsePAM yes`。如已有 SSH 账号准入名单，请在 `jumper` 上允许 `dbg-hop`，在 `model_server` 上允许 `dbg-relay`。
- **网络**需要两个目标地址。第一个是 `gpu_server` 可以访问的 `jumper` GA 地址，第二个是 `jumper` 可以访问的 `model_server` 内网地址。两端的 SSH TCP 端口默认均为 `22`。调试入口分别绑定在 `model_server` 的 `127.0.0.1:22022` 和 `gpu_server` 的 `127.0.0.1:22110`。GA 地址指 `gpu_server` 访问 `jumper` 时使用的入口，例如云厂商全球加速（Global Accelerator）分配的地址；能直连时填 `jumper` 的地址即可。脚本只支持 IPv4，请填写 IPv4 地址或能解析为 IPv4 的 DNS 名称。
- **`gpu_server`** 需要 NVIDIA 驱动、支持 `bind-recursive=disabled` 的 rootful Docker、NVIDIA Container Toolkit 和已下载的项目镜像。镜像需包含 `/bin/sh`、`/bin/sleep`、`cat` 和 `env`。容器里的普通用户必须能从默认 `PATH` 运行 `python3`（3.9 或更高版本）并导入 `ctypes`。容器离线运行，请将项目依赖装进镜像。用 `nvidia-smi -L` 查看设备，用 `sudo docker image ls` 查看本地镜像。

## 首次安装

在 MacBook 上取得脚本。已有仓库副本时，在仓库根目录执行 `git pull --ff-only`，再进入 `setup-gpu-server/`。

```bash
git clone git@github.com:zysubtle/cloud-host-setup.git
cd cloud-host-setup/setup-gpu-server
```

用现有的 SFTP 或文件传输方式，把下表中的脚本分别放到对应服务器的管理员工作目录。在 `gpu_server` 上，把安装脚本放在待挂载的项目目录之外。按表中顺序操作，每台服务器只需启动一个脚本。

| 顺序与机器 | 在脚本所在目录执行 | 这个窗口的下一步 |
|---|---|---|
| 1 · `gpu_server` · [脚本](./01_gpu_server.py) | `sudo python3 -I 01_gpu_server.py` | 复制以 `GPU1` 开头的整行，交给 `jumper`。保留窗口，等待 `MODEL_SERVER1`。 |
| 2 · `jumper` · [脚本](./02_jumper.py) | `sudo python3 -I 02_jumper.py` | 粘贴 `GPU1`，填写 `model_server` 的内网地址，需要时附上 `:端口`。把输出的 `JUMP1` 整行交给 `model_server`。此窗口可以关闭。 |
| 3 · `model_server` · [脚本](./03_model_server.py) | `sudo python3 -I 03_model_server.py` | 选择用于远程调试的普通 Linux 用户，粘贴 `JUMP1`。脚本会为该用户生成调试密钥，可以设置口令，也可以回车留空。把输出的 `MODEL_SERVER1` 整行粘贴回第 1 个窗口，保留本窗口等待验收。 |

`GPU1`、`JUMP1`、`MODEL_SERVER1` 是配对行开头的固定标记，复制时请保留整行。私钥保存在生成它的机器上。

**回到 `gpu_server` 窗口。** 填写 `jumper` 的 GA 地址和项目目录的绝对路径，再从两份本机列表中选择。

| 提示 | 如何选择 |
|---|---|
| Docker 镜像 | 每行显示选项编号、镜像名称及标签、短 ID。输入项目镜像左侧的编号，例如 `1`。首次只有一个镜像时，直接按回车；有多个镜像时，明确选一个。列表为空时，可在另一个终端导入或构建镜像，再回来按回车刷新。 |
| GPU 设备 | 每行显示实际 GPU 编号、型号和 UUID。要用第 `0` 号卡就选 `0`，首次出现默认值 `[0]` 时直接按回车。每次只分配一个设备。已划分的 MIG 实例也会列出，例如 `0.1` 表示第 `0` 号卡上的第 `1` 号 MIG 设备。 |

再次运行时，回车沿用列表中仍有效的上次选择。上次选择已不可用时，脚本会请你重新选。两份列表均可输入 `r` 刷新。随后核对资源配置，在本机输入要核查的机房地名或内部简称，多个词用 `|` 分隔，输入不回显，填写规则见下文“位置核查范围”。若有命中或读取失败，按提示在这个窗口处理并重试。

**回到 `model_server` 窗口。** 等第 1 个窗口显示 **“gpu_server 本地配置完成”**，在 `model_server` 按回车。也可以先输入一份真实文件的容器内路径，例如 `/work/data/example.csv`，额外验证可读权限。看到 **“model_server 已在 gpu_server 的容器中使用 CUDA”**，表示命令回传、容器权限、工作目录和 GPU 显存写入、读回均已通过。此时回到 `gpu_server` 窗口，按回车结束。

## 日常调试

在 MacBook 上使用平时的 Mosh 登录命令。进入 `model_server` 后，以部署时选定的普通用户确认容器工作目录。

```bash
ssh gpu-debug 'pwd'     # 预期输出 /work
```

在同一终端启动平时使用的调试工具后，可以输入以下指令。

> 请通过 `ssh gpu-debug` 查看 `/work` 下的项目和真实输入，运行程序，读取错误日志。把调试改动和日志放到 `/work/debug`。

`gpu_server` 上选定的项目目录整体挂载到 `/work`。例如选择 `/data/project` 后，`/data/project/data` 在容器中就是 `/work/data`。`/work/debug` 用于保存修改、日志和结果。已有文件沿用宿主机权限，请让 `dbg-run` 能读取输入并遍历目录。如果 `debug/` 已存在，也要确认该账号能写入。源目录下的嵌套挂载会被排除，数据在独立磁盘上时，可直接选该盘上的项目目录。

**使用须知。**

- 每条 `ssh gpu-debug` 都会重新建立连接并复核容器，固定开销明显高于本地命令。连续的多步操作可以合并成一条，例如 `ssh gpu-debug 'python3 prepare.py && python3 train.py --dry-run'`。
- SSH 断开（包括调试工具因超时中止命令）不会结束容器里已经启动的程序。长时间运行的命令请用 `timeout` 包住，例如 `ssh gpu-debug 'timeout 30m python3 train.py'`。用 `ssh gpu-debug 'ps -eo pid,etime,args'` 查看残留进程，再用 `ssh gpu-debug 'kill 进程号'` 结束。
- 连接不分配终端，`top`、Python 交互模式这类交互式程序无法使用。
- `gpu_server` 只登记一把调试公钥，同一时间只有部署时选定的那个 `model_server` 用户能使用 `gpu-debug`。换用户需要三台机器按首次安装的顺序重新配对。
- 调试密钥设了口令时，口令由 `model_server` 上的专用 ssh-agent 保管，`model_server` 重启后需要重新解锁，见下文故障处理表。

**位置核查范围。** `gpu_server` 在本地检查容器可见的环境、DNS、内核启动参数、挂载来源和部分设备标签。项目的宿主机路径也可能出现在挂载信息中。检查通过表示所查字段未命中输入的词。`/work` 中的项目文件和镜像内的文件不在检查范围内。`jumper` 或 GA 的连接记录仍可能包含 `gpu_server` 的出口地址，应单独管理 `model_server` 上调试账号对这些日志的访问权限。

**核查词怎么填。** 多个词用 `|` 分隔，全角 `｜`、全角空格和词两侧的空格会自动处理，英文不区分大小写。3 个字符以内的纯字母数字简称（如 `sh`、`bj`、`us`）按独立的词匹配：能命中 `sh01`、`sh-dc1`，不会误命中 `/dev/shm`、`/usr` 这类通用文本。内部编号是 `shdc1` 这种字母连写时，请直接输入完整编号。其他词只要出现在内容中就算命中。

## 升级、复查与故障处理

已有配对可继续使用原密钥和配置。若新旧脚本混用，且正在粘贴本次 `model_server` 回传的最后一行，只需把第一个空格前的标记改为 `gpu_server` 窗口提示的值，空格后的 JSON 原样保留。

| 场景 | 操作 |
|---|---|
| 已用旧版安装，希望使用新的角色名 | 把新脚本放到各自服务器上。在 `gpu_server` 运行新脚本，选 `2` 使用上次授权启动。脚本按原配置核对两个角色的主机公钥，并用新别名写入 SSH 配置。已有隧道正在运行时，重新发布会短暂断开连接。 |
| 更换镜像或 GPU | 在 `gpu_server` 重跑脚本，选 `2`，然后从对应列表选择新项。原容器仍在时，在修改容器名的提示输入 `y`，为新配置取一个未使用的容器名。沿用同一项目目录即可继续使用 `/work` 下的文件。 |
| `model_server` 提示 `22022` 尚未监听 | 在仍打开的 `gpu_server` 窗口输入 `s` 查看隧道状态。核对 `gpu_server` 到 `jumper` GA 端口、`jumper` 到 `model_server` 内网 SSH 端口的连接。修正后回到 `model_server` 原窗口按回车重试。 |
| `/work/debug` 写入失败，或真实文件无法读取 | 在 `gpu_server` 检查项目目录和 `dbg-run` 的读写权限，修正后在原窗口重试。 |
| 暂停、恢复或查看状态 | 在 `gpu_server` 重新运行同一脚本。选 `5` 暂停隧道，选 `2` 用上次授权启动，选 `3` 查看状态，选 `4` 复查位置线索。 |
| 重新验收或解锁调试密钥 | 在 `model_server` 重新运行同一脚本，选择原普通用户，再选 `2`。 |
| 为已有部署补上断线自动恢复 | 新版在 `jumper` 和 `model_server` 的 sshd 规则中加入了会话保活，网络中断后约 2 分钟内清理失效会话。把新脚本放到这两台机器：在 `jumper` 运行 `02_jumper.py` 选 `2`，沿用已有授权更新规则；在 `model_server` 运行 `03_model_server.py`，选择原普通用户后选 `3`。`gpu_server` 不需要改动。新规则只对之后建立的连接生效；要让正在运行的隧道立即用上，在 `gpu_server` 执行 `sudo systemctl restart dbg-gpu-uplink`，连接会短暂中断后自动恢复。 |
| `model_server` 上 `22022` 在监听，但 `ssh gpu-debug` 超时（提示 `banner exchange`） | 网络中断后，旧会话可能仍占着端口，新隧道无法接管。在 `gpu_server` 执行 `sudo journalctl -u dbg-gpu-uplink -n 20`，如果看到 `remote port forwarding failed`，就在 `model_server` 执行 `sudo pkill -u dbg-relay`，隧道约 15 秒后自动重连。更新到新版规则后，这类会话会被自动清理。 |
| `ssh gpu-debug` 提示 `Permission denied (publickey)`，`model_server` 刚重启过 | 调试密钥设了口令，专用 agent 已随重启退出。在 `model_server` 重新运行 `03_model_server.py`，选择原普通用户，再选 `2` 解锁。 |
| 换镜像或 GPU 后旧容器仍在运行 | 新配置发布完成时，脚本会列出本脚本之前创建的容器，它们已不再接受调试命令。确认不再需要后，在 `gpu_server` 执行 `sudo docker rm -f 旧容器名`。`/work` 中的项目文件不受影响。 |
| 位置核查一直命中 | 输出只显示类别，不显示内容。先在 `gpu_server` 本机核对该类别的内容；命中的是与位置无关的通用文本时，改用更具体的核查词，规则见“核查词怎么填”。 |

### 镜像中找不到 python3

出现 `exec: "python3": executable file not found in $PATH` 时，安装脚本已经在宿主机上运行。报错的是所选镜像里的 Python。新版会在暂停现有隧道、创建正式调试容器前，用一个临时容器检查解释器版本和 `ctypes`。临时容器使用调试账号，检查时不挂载项目目录。

1. 保留 `gpu_server` 的安装窗口。在「处理后回车重试」按回车，沿用已有地址和项目目录，重新选择带 Python 的项目镜像。如果在另一个终端刚准备好镜像，可在镜像菜单输入 `r` 刷新。本轮会复用已经粘贴的 `MODEL_SERVER1`。
2. 如果旧版已经用原镜像启动了容器，在「需要修改上述容器名或资源配置吗」输入 `y`，另取一个未使用的容器名，例如 `dbg-gpu-debug-py`。继续选用原来的项目目录即可保留 `/work` 里的代码和数据。

**只有基础镜像时。** 如果原项目镜像基于 Ubuntu 22.04 或 24.04，且构建机能访问 APT 软件源，可在另一个终端执行以下命令。输入原项目镜像的实际名称和标签，构建出的新镜像会继承它的文件和依赖。

```bash
read -r -p '原 Ubuntu 项目镜像的名称和标签 > ' base_image
sudo docker build --pull=false --build-arg "BASE_IMAGE=${base_image:?请填写原项目镜像名}" -t gpu-project:py3 - <<'DOCKERFILE'
ARG BASE_IMAGE=ubuntu:24.04
FROM ${BASE_IMAGE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3 \
    && python3 -c 'import ctypes, sys; sys.exit(sys.version_info < (3, 9))' \
    && rm -rf /var/lib/apt/lists/*
DOCKERFILE
```

构建成功后，在镜像菜单选 `gpu-project:py3`。如果 Python 已经装在镜像的 Conda 环境里，也可以在原项目的 Dockerfile 中用 `ENV PATH` 加入实际环境的 `bin` 目录，使调试账号能直接运行 `python3`。

**离线导入。** 可以在能访问软件源、目标架构与 `gpu_server` 一致的机器上构建，再用 `docker save -o gpu-project-py3.tar gpu-project:py3` 导出。将文件传到 `gpu_server` 后执行 `sudo docker load -i gpu-project-py3.tar`，回到原窗口重试。

## 卸载

按 `gpu_server`、`jumper`、`model_server` 的顺序执行。先停掉隧道，另外两台机器上的专用账号才不会被占用。

**`gpu_server`**

```bash
sudo systemctl disable --now dbg-gpu-uplink.service dbg-gpu-sshd.service
sudo docker ps -a --filter label=local.gpu-debug.setup --format '{{.Names}}'   # 列出本脚本创建的容器
sudo docker rm -f dbg-gpu-debug   # 换成上一行列出的名称，项目目录中的文件不受影响
sudo rm -f /etc/systemd/system/dbg-gpu-uplink.service /etc/systemd/system/dbg-gpu-sshd.service \
  /etc/sudoers.d/dbg-gpu /usr/local/sbin/dbg-container-exec /usr/local/libexec/dbg-ssh-command
sudo systemctl daemon-reload
sudo rm -rf /etc/dbg-gpu /etc/dbg-uplink /var/lib/dbg-uplink /var/lib/dbg-run
sudo userdel dbg-uplink
sudo userdel dbg-run
```

项目目录中的文件都会保留。调试命令写入的文件，以及安装脚本新建的 `debug/`，属主会显示为原 `dbg-run` 的数字 UID，请按需删除或修改属主。

**`jumper` 和 `model_server`**（在 `model_server` 上把命令中的 `dbg-hop` 换成 `dbg-relay`）

```bash
sudo sed -i '/^# BEGIN gpu-debug dbg-hop$/,/^# END gpu-debug dbg-hop$/d' /etc/ssh/sshd_config
sudo sshd -t && sudo systemctl try-reload-or-restart ssh.service
sudo pkill -u dbg-hop || true
sudo rm -f /etc/ssh/dbg-keys/dbg-hop
sudo rmdir --ignore-fail-on-non-empty /etc/ssh/dbg-keys
sudo userdel dbg-hop
```

`/etc/ssh/sshd_config.before-gpu-debug` 是首次安装前的配置备份，确认不再需要后可以删除。

**`model_server` 上的调试用户**（以该用户身份执行，不加 sudo）

```bash
sed -i '/^# BEGIN gpu-debug client$/,/^# END gpu-debug client$/d' ~/.ssh/config
pkill -u "$USER" -f 'gpu-debug-agent/socket' || true
rm -rf ~/.ssh/id_ed25519_dbg_gpu ~/.ssh/id_ed25519_dbg_gpu.pub ~/.ssh/known_hosts_dbg_gpu \
  ~/.ssh/gpu-debug-agent ~/.ssh/.gpu-debug-setup.lock
```

`~/.ssh/config.before-gpu-debug` 是首次修改前的备份，确认不再需要后可以删除。
