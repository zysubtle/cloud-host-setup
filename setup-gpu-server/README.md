# 从台北 Claude Code 调试远端 GPU

在 MacBook 上用现有的 `mosh jump2taipei-ga` 登录台北 Claude 主机，像平时一样运行 Claude Code。Claude 通过 `ssh gpu-debug '命令'` 调用远端 GPU 容器，能读取真实项目文件、修改有写权限的代码，并在台北终端收到标准输出、标准错误和退出码。

## 部署前准备

- **MacBook** 已能通过 `mosh jump2taipei-ga` 进入台北 Claude 主机。另开两个管理终端，分别登录 GPU 服务器和台北跳板机。
- **三台服务器** 使用 Ubuntu 24.04、Python 3、OpenSSH、systemd 和 sudo。台北两台主机的 SSH 服务需启用 Ed25519 主机密钥，使用 Ubuntu 默认的 `UsePAM yes`。如已有 SSH 账号准入名单，跳板机需允许 `dbg-hop`，Claude 主机需允许 `dbg-relay`。
- **网络** 准备两个不同的目标。一个是 GPU 服务器能访问的台北跳板机 GA 地址及 SSH TCP 端口，另一个是跳板机能访问的台北 Claude 主机内网地址及 SSH 端口。端口默认 `22`。连接由 GPU 端发起，调试入口在台北 Claude 主机绑定 `127.0.0.1:22022`，在 GPU 主机绑定 `127.0.0.1:22110`。
- **GPU 服务器** 需要可用的 NVIDIA 驱动、支持 `bind-recursive=disabled` 的 rootful Docker、NVIDIA Container Toolkit，以及已经下载到本机的项目镜像。镜像要有 `/bin/sh`、`/bin/sleep`、`cat`、`env` 和带 `ctypes` 的 Python 3.9+。容器离线运行，请把项目依赖装进镜像。可用 `nvidia-smi -L` 查看设备，用 `sudo docker image ls` 查看镜像。

## 首次安装

在 MacBook 上取得三个文件。已有仓库副本时，在仓库根目录执行 `git pull --ff-only`，再进入 `setup-gpu-server`。

```bash
git clone git@github.com:zysubtle/cloud-host-setup.git
cd cloud-host-setup/setup-gpu-server
```

用现有的 SFTP 或文件传输方式，把下表中对应的**一个脚本**放到各自服务器的管理员工作目录。GPU 上的安装脚本放在要挂载的项目目录之外。在三个终端中依次启动，每台机器只运行一次。配置行从开头的标记一直复制到行末，通过这三个管理终端传递。私钥保存在生成它的机器上。

| 顺序与机器 | 在脚本所在目录执行 | 在这个窗口做什么 | 文件 |
|---|---|---|---|
| 1 · GPU 服务器 | `sudo python3 -I 01_gpu.py` | 复制输出的 `GPU1` 整行，保留窗口等待 `CLAUDE1`。 | [01_gpu.py](./01_gpu.py) |
| 2 · 台北跳板机 | `sudo python3 -I 02_taipei_jump.py` | 粘贴 `GPU1`，填写**台北 Claude 主机的内网地址**，需要时附上 `:端口`。复制输出的 `JUMP1`，跳板机这一步就完成了。 | [02_taipei_jump.py](./02_taipei_jump.py) |
| 3 · 台北 Claude 主机 | `sudo python3 -I 03_taipei_claude.py` | 选择**平时运行 Claude Code 的普通 Linux 用户**，粘贴 `JUMP1`。把输出的 `CLAUDE1` 整行粘贴回第 1 个 GPU 窗口。保留本窗口等待验收。 | [03_taipei_claude.py](./03_taipei_claude.py) |

**回到 GPU 窗口。** 输入**跳板机 GA 地址**、真实项目目录的绝对路径、已有的镜像名及 GPU 编号。只分配一个设备，默认编号为 `0`。脚本会显示资源配置，按回车可沿用默认值。按提示在 GPU 本机输入要核查的机房地名或内部简称，多个词用 `|` 隔开。输入不回显。命中或读取失败时，先在 GPU 窗口处理，再重试。

**回到台北 Claude 窗口。** 等 GPU 窗口显示 **“GPU 本地配置完成”**，在台北窗口按回车。也可以输入一份真实文件的容器内路径，例如 `/work/data/example.csv`，额外验证可读权限。看到 **“这条台北会话已在远端容器使用 CUDA”**，表示回传、容器权限、工作目录，以及实际的 GPU 显存写入和读回均已通过。此时在 GPU 窗口按回车结束安装。

## 项目文件与日常调试

GPU 服务器上的一个项目目录整体挂载为 `/work`。例如选择 `/data/project` 后，`/data/project/data` 在容器中就是 `/work/data`。`/work/debug` 用于保存需要持久化的修改、日志和结果。已有文件沿用宿主机权限，请让 `dbg-run` 能读取输入并遍历目录。如果 `debug/` 已存在，也要确认该账号能写入。源目录下的嵌套挂载会被排除，数据在独立磁盘上时，可直接选该盘上的项目目录。

在**台北 Claude 主机**上，以安装时选定的普通用户检查工作目录，再启动 Claude Code。

```bash
ssh gpu-debug 'pwd'     # 预期输出 /work
claude
```

给 Claude 的指令可以这样写。

> 请通过 `ssh gpu-debug` 查看 `/work` 下的项目和真实输入，运行程序，读取错误日志。把调试改动和日志放到 `/work/debug`。

**位置核查范围。** 脚本在 GPU 本地检查容器可见的环境、DNS、内核启动参数、挂载来源和部分设备标签。即使项目文件内容很干净，项目的宿主机路径也可能出现在挂载信息中。通过表示所查字段未命中输入的词。跳板机或 GA 的连接记录仍可能含 GPU 侧的出口地址，台北 Claude 运行账号对这些管理日志的访问权限需单独控制。

## 复查与故障处理

| 现象或操作 | 在哪里处理 |
|---|---|
| 台北提示 `22022` 尚未监听 | 在仍打开的 **GPU 窗口**输入 `s` 查看隧道状态。核对 GPU 能否到达 GA 的 SSH TCP 端口、跳板机能否到达 Claude 内网 SSH 端口。修正后回台北原窗口按回车重试。 |
| `/work/debug` 写入失败，或真实文件无法读取 | 在 **GPU 主机**检查所选目录和 `dbg-run` 的读写权限。修正后在原窗口重试。 |
| 暂停、恢复或查看状态 | 在 **GPU 主机**重新运行同一个脚本。已有配置时，选 `5` 暂停隧道，选 `2` 使用上次授权启动，选 `3` 查看状态，选 `4` 重新核查位置线索。 |
| 只想重做端到端验收，或解锁已有调试密钥 | 在 **台北 Claude 主机**重新运行同一个脚本，选择原普通用户，再选 `2`。 |
