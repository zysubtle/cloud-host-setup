# 用 Claude Code 调试远端 GPU

在 MacBook 上沿用现有的 Mosh 登录命令，经 `jumper` 进入 `model_server`，在那里运行 Claude Code。`model_server` 通过 `ssh gpu-debug '命令'` 调用 `gpu_server` 的容器，可以读取真实项目文件、修改有写权限的代码，并收到标准输出、标准错误和退出码。

| 角色 | 用途 |
|---|---|
| MacBook | 使用已有的 Mosh 登录别名。部署时打开三个管理终端，分别进入下面三台服务器。 |
| `gpu_server` | 保存项目和数据，运行 GPU 容器，并向 `jumper` 发起 SSH 连接。 |
| `jumper` | 接收来自 `gpu_server` 的连接，转发到 `model_server` 的 SSH 端口。 |
| `model_server` | 运行 Claude Code，提供本地调试入口 `127.0.0.1:22022`。 |

这三个名称表示角色。脚本询问网络地址时，请填写相应机器实际可达的 IP 或 DNS 名称。

## 部署前准备

- **三台服务器**使用 Ubuntu 24.04、Python 3、OpenSSH、systemd 和 sudo。`jumper` 和 `model_server` 的 SSH 服务需启用 Ed25519 主机密钥，并使用 Ubuntu 默认的 `UsePAM yes`。如已有 SSH 账号准入名单，请在 `jumper` 上允许 `dbg-hop`，在 `model_server` 上允许 `dbg-relay`。
- **网络**需要两个目标地址。第一个是 `gpu_server` 可以访问的 `jumper` GA 地址，第二个是 `jumper` 可以访问的 `model_server` 内网地址。两端的 SSH TCP 端口默认均为 `22`。调试入口分别绑定在 `model_server` 的 `127.0.0.1:22022` 和 `gpu_server` 的 `127.0.0.1:22110`。
- **`gpu_server`** 需要 NVIDIA 驱动、支持 `bind-recursive=disabled` 的 rootful Docker、NVIDIA Container Toolkit 和已下载的项目镜像。镜像需包含 `/bin/sh`、`/bin/sleep`、`cat`、`env` 和带 `ctypes` 的 Python 3.9+。容器离线运行，请将项目依赖装进镜像。用 `nvidia-smi -L` 查看设备，用 `sudo docker image ls` 查看本地镜像。

## 首次安装

在 MacBook 上取得脚本。已有仓库副本时，在仓库根目录执行 `git pull --ff-only`，再进入 `setup-gpu-server/`。

```bash
git clone git@github.com:zysubtle/cloud-host-setup.git
cd cloud-host-setup/setup-gpu-server
```

用现有的 SFTP 或文件传输方式，把下表中的脚本分别放到对应服务器的管理员工作目录。在 `gpu_server` 上，把安装脚本放在待挂载的项目目录之外。按表中顺序操作，每台服务器只需启动一个脚本。

| 顺序与机器 | 在脚本所在目录执行 | 这个窗口的下一步 |
|---|---|---|
| 1 · `gpu_server` · [脚本](./01_gpu_server.py) | `sudo python3 -I 01_gpu_server.py` | 复制以 `GPU1` 开头的整行，交给 `jumper`。保留窗口，等待 `CLAUDE1`。 |
| 2 · `jumper` · [脚本](./02_jumper.py) | `sudo python3 -I 02_jumper.py` | 粘贴 `GPU1`，填写 `model_server` 的内网地址，需要时附上 `:端口`。把输出的 `JUMP1` 整行交给 `model_server`。此窗口可以关闭。 |
| 3 · `model_server` · [脚本](./03_model_server.py) | `sudo python3 -I 03_model_server.py` | 选择平时运行 Claude Code 的普通 Linux 用户，粘贴 `JUMP1`。把输出的 `CLAUDE1` 整行粘贴回第 1 个窗口，保留本窗口等待验收。 |

`GPU1`、`JUMP1`、`CLAUDE1` 是配对行开头的固定标记，复制时请保留整行。私钥保存在生成它的机器上。

**回到 `gpu_server` 窗口。** 填写 `jumper` 的 GA 地址和项目目录的绝对路径，再从两份本机列表中选择。

| 提示 | 如何选择 |
|---|---|
| Docker 镜像 | 每行显示选项编号、镜像名称及标签、短 ID。输入项目镜像左侧的编号，例如 `1`。首次只有一个镜像时，直接按回车；有多个镜像时，明确选一个。列表为空时，可在另一个终端导入或构建镜像，再回来按回车刷新。 |
| GPU 设备 | 每行显示实际 GPU 编号、型号和 UUID。要用第 `0` 号卡就选 `0`，首次出现默认值 `[0]` 时直接按回车。每次只分配一个设备。已划分的 MIG 实例也会列出，例如 `0.1` 表示第 `0` 号卡上的第 `1` 号 MIG 设备。 |

再次运行时，回车沿用列表中仍有效的上次选择。上次选择已不可用时，脚本会请你重新选。两份列表均可输入 `r` 刷新。随后核对资源配置，在本机输入要核查的机房地名或内部简称，多个词用 `|` 分隔，输入不回显。若有命中或读取失败，按提示在这个窗口处理并重试。

**回到 `model_server` 窗口。** 等第 1 个窗口显示 **“gpu_server 本地配置完成”**，在 `model_server` 按回车。也可以先输入一份真实文件的容器内路径，例如 `/work/data/example.csv`，额外验证可读权限。看到 **“model_server 已在 gpu_server 的容器中使用 CUDA”**，表示命令回传、容器权限、工作目录和 GPU 显存写入、读回均已通过。此时回到 `gpu_server` 窗口，按回车结束。

## 日常调试

在 MacBook 上使用平时的 Mosh 登录命令。进入 `model_server` 后，以部署时选定的普通用户运行以下命令。

```bash
ssh gpu-debug 'pwd'     # 预期输出 /work
claude
```

给 Claude 的调试指令可以这样写。

> 请通过 `ssh gpu-debug` 查看 `/work` 下的项目和真实输入，运行程序，读取错误日志。把调试改动和日志放到 `/work/debug`。

`gpu_server` 上选定的项目目录整体挂载到 `/work`。例如选择 `/data/project` 后，`/data/project/data` 在容器中就是 `/work/data`。`/work/debug` 用于保存修改、日志和结果。已有文件沿用宿主机权限，请让 `dbg-run` 能读取输入并遍历目录。如果 `debug/` 已存在，也要确认该账号能写入。源目录下的嵌套挂载会被排除，数据在独立磁盘上时，可直接选该盘上的项目目录。

**位置核查范围。** `gpu_server` 在本地检查容器可见的环境、DNS、内核启动参数、挂载来源和部分设备标签。项目的宿主机路径也可能出现在挂载信息中。检查通过表示所查字段未命中输入的词。`jumper` 或 GA 的连接记录仍可能包含 `gpu_server` 的出口地址，应单独管理 `model_server` 上 Claude 运行账号对这些日志的访问权限。

## 升级、复查与故障处理

| 场景 | 操作 |
|---|---|
| 已用旧版安装，希望使用新的角色名 | 把新脚本放到各自服务器上。在 `gpu_server` 运行新脚本，选 `2` 使用上次授权启动。脚本按原配置核对两个角色的主机公钥，并用新别名写入 SSH 配置。已有隧道正在运行时，重新发布会短暂断开连接。 |
| 更换镜像或 GPU | 在 `gpu_server` 重跑脚本，选 `2`，然后从对应列表选择新项。原容器仍在时，在修改容器名的提示输入 `y`，为新配置取一个未使用的容器名。沿用同一项目目录即可继续使用 `/work` 下的文件。 |
| `model_server` 提示 `22022` 尚未监听 | 在仍打开的 `gpu_server` 窗口输入 `s` 查看隧道状态。核对 `gpu_server` 到 `jumper` GA 端口、`jumper` 到 `model_server` 内网 SSH 端口的连接。修正后回到 `model_server` 原窗口按回车重试。 |
| `/work/debug` 写入失败，或真实文件无法读取 | 在 `gpu_server` 检查项目目录和 `dbg-run` 的读写权限，修正后在原窗口重试。 |
| 暂停、恢复或查看状态 | 在 `gpu_server` 重新运行同一脚本。选 `5` 暂停隧道，选 `2` 用上次授权启动，选 `3` 查看状态，选 `4` 复查位置线索。 |
| 重新验收或解锁调试密钥 | 在 `model_server` 重新运行同一脚本，选择原普通用户，再选 `2`。 |
