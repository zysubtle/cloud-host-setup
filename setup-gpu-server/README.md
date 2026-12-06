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

- **三台服务器**使用 Ubuntu 24.04、Python 3、OpenSSH、systemd 和 sudo。`jumper` 和 `model_server` 的 SSH 服务需启用 Ed25519 主机密钥，并使用 Ubuntu 默认的 `UsePAM yes`。如已配置 SSH 账号准入名单（`AllowUsers`、`AllowGroups`），需要放行专用账号：`jumper` 上放行 `dbg-hop`，经 GA 进来的来源地址不固定，可以不限地址；`model_server` 上放行来自 `jumper` 内网地址的 `dbg-relay`。建议写在单独的 `/etc/ssh/sshd_config.d/10-gpu-debug-allow.conf` 中，不必改动原有名单，多个文件中的 `AllowUsers` 会合并生效。名单缺少专用账号时，脚本会停下并给出要添加的那一行。
- **网络**需要两个目标地址。第一个是 `gpu_server` 可以访问的 `jumper` GA 地址，第二个是 `jumper` 可以访问的 `model_server` 内网地址。两端的 SSH TCP 端口默认均为 `22`。调试入口分别绑定在 `model_server` 的 `127.0.0.1:22022` 和 `gpu_server` 的 `127.0.0.1:22110`。GA 地址指 `gpu_server` 访问 `jumper` 时使用的入口，例如云厂商全球加速（Global Accelerator）分配的地址；能直连时填 `jumper` 的地址即可。脚本只支持 IPv4，请填写 IPv4 地址或能解析为 IPv4 的 DNS 名称。
- **`gpu_server`** 需要 NVIDIA 驱动、支持 `bind-recursive=disabled` 的 rootful Docker、NVIDIA Container Toolkit 和已下载的项目镜像。镜像需包含 `/bin/sh`、`/bin/sleep`、`cat` 和 `env`。容器里的普通用户必须能从默认 `PATH` 运行 `python3`（3.9 或更高版本）并导入 `ctypes`。容器离线运行，请将项目依赖装进镜像。个别缺少的 Python 包，调试时可以从 `model_server` 下载后补装到 `/work/debug`，见“日常调试”。用 `nvidia-smi -L` 查看设备，用 `sudo docker image ls` 查看本地镜像。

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

**用 Claude Code 调试。**

- 验收通过后，脚本会为调试用户生成 `~/gpu-work/CLAUDE.md`。内容包括容器环境、镜像里实际可用的工具、“改动只放 `/work/debug`”的规则，写文件、跑长任务的写法，下载数据、补 Python 依赖的方法和规则，多个项目共用容器时的规则，以及连接中断时的做法。文件已存在时不会覆盖你的改动；没改过的文件会在镜像变化后更新工具列表。
- 在 `model_server` 上执行 `cd ~/gpu-work && claude` 即可开始。
- Claude Code 执行 `ssh gpu-debug` 时默认逐条请你确认。在确认弹窗中选择“不再询问”只对当前目录生效。要让所有项目都免确认，在用户级的 `~/.claude/settings.json` 的 `permissions.allow` 中加入 `Bash(ssh gpu-debug:*)`。
- 免确认之前，先确认调试账号在 `/work` 中只能写 `/work/debug`：执行 `ssh gpu-debug 'find /work -xdev -writable ! -path "/work/debug*" | head'`，没有输出才说明满足。
- 需要下载数据或补 Python 依赖时，1 GB 以内的文件由 Claude 在 `model_server` 上下载，再经 `ssh gpu-debug` 写进 `/work/debug`。容器始终不联网，下载站看到的是 `model_server` 的地址，`gpu_server` 的出口地址不会暴露。超过 1 GB 的文件，Claude 会先问你，再按下文交给管理员在 `gpu_server` 上下载。说明里规定了下载来源（PyPI、Hugging Face、GitHub 和你指定的镜像站）、补依赖只用固定版本的 wheel，以及联网请求里不得带容器里看到的内容。你这边要做三件事：`curl`、`wget` 这类联网命令不要加入免确认名单，这样每次下载的地址都要经你确认；`gpu_server` 的内核和 NVIDIA 驱动保持更新；运行下载来的代码前，先按上一条确认 `/work` 中只有 `/work/debug` 可写。

**大文件由管理员在 `gpu_server` 下载。** 超过 1 GB 的文件，Claude 先问你，再把下载项写进本项目调试目录下的 `downloads/list.txt`，每行“下载地址 保存路径 sha256”；调试目录是 `/work/debug` 时，清单就是 `/work/debug/downloads/list.txt`。管理员在 `gpu_server` 运行 `sudo python3 -I 01_gpu_server.py`，选 `7`。脚本找出所有待处理的清单，逐份列出每一项，确认后直接下载到清单所在的 `downloads` 目录，速度不受隧道限制；结果写入同目录的 `result.txt`，Claude 在容器中即可使用。待处理的清单指新提交或改过的清单，以及上次有失败或中止项的清单；管理员不同意重试时，`result.txt` 保留上次的结果。宿主机经代理上网时，改为运行 `sudo https_proxy=http://代理地址:端口 python3 -I 01_gpu_server.py`。

- 挂载目录里只放清单，不放可执行的脚本。挂载目录对调试端可写，如果下载脚本放在那里，Claude 就能改动管理员在宿主机上以 root 执行的代码。下载程序是 01 脚本自带的，只把清单当数据读取。
- 只下载 https 地址，域名限于 `/etc/dbg-gpu/download-domains` 中的列表，默认是 PyPI、Hugging Face 和 GitHub。镜像站由管理员在这个文件中添加，调试端改不了它。跳转到列表以外的域名同样会被拒绝。
- 每一项都按 sha256 核对，不符即丢弃。这样容器只会拿到预先确定的文件，代理拦截页面这类可能带有公司网络信息的内容进不去。没有 sha256 的项需要管理员单独同意，返回网页的项一律拒收。写给调试端的 `result.txt` 只有固定的状态词，原始报错只显示在管理员的终端。
- 下载以 `dbg-run` 身份进行：读取清单之前就放弃 root，写入时不跟随符号链接，只能写进 `debug/downloads` 和 `debug/<名称>/downloads`。目录名含有其他字符的清单会被跳过，名称不会显示在管理员的终端上。磁盘剩余空间低于 2 GB 时停止。
- 宿主机下载时，下载站看到的是公司的出口地址，这和管理员平时在宿主机上下载一样。调试端只拿到核对过的文件和状态，看不到这些网络信息。

**在其他项目中使用。** 新项目的目录在 `model_server` 上任选。把 [`04_project.py`](./04_project.py) 也放到 `model_server` 上调试用户能读取的位置。进入项目目录后，以调试用户身份运行，不加 `sudo`：

```bash
mkdir -p ~/projects/demo && cd ~/projects/demo   # 已有项目直接进入它的目录
python3 -I /path/to/04_project.py                 # 换成脚本的实际路径
```

脚本依次完成以下几步，任何一步输入 `q` 都可以结束，确认前不做改动：

- 列出容器 `/work` 下的目录，请你选择本项目在容器中的位置，并确认调试账号能读取。项目代码要由 Claude 从头写时，可以填 `/work/debug` 下的新目录，脚本会新建它。本机目录名在 `/work` 下没有同名目录时没有默认值，要明确填写；填整个 `/work` 时要再确认一次，因为这只适合一个项目独用容器。
- 确定调试文件目录，默认是 `/work/debug/<本机目录名>`，只能是 `/work/debug` 下一级的目录。脚本在这个目录里记下本机项目的路径，选到本机另一个项目已在用的目录时会提示。
- 可选：填写项目要用的 Python 模块（`import` 时的名字），检查当前镜像里有没有。
- 在项目的 `CLAUDE.md` 开头写入一段带标记的说明：引用 `~/gpu-work/CLAUDE.md`，再写明本项目在容器中的目录和调试文件目录，通用说明里的 `/work/debug` 都指这个调试目录。写入前显示改动并请你确认，已有内容保留。重跑脚本只更新两行标记之间的内容，运行方式、数据位置等说明写在标记之外。

镜像和挂载目录只能由管理员在 `gpu_server` 上更换。这是隔离设计的一部分：`model_server` 上的调试端无法改动宿主机。项目不在 `/work` 下，或镜像缺少所需模块时，脚本会给出 `gpu_server` 上的操作步骤，即下文“更换镜像、GPU 或项目目录”。

- 手动编写时，`@~/gpu-work/CLAUDE.md` 要单独占一行，不能放在反引号或代码块里，否则不生效。如果 Claude Code 询问是否允许引用项目以外的文件，选允许。
- `~/gpu-work` 要保留。删掉后，所有引用它的项目都会失去通用说明。项目目录放在 `~/gpu-work` 之下时不需要引用，Claude Code 会自动读入上级目录的 `CLAUDE.md`。
- 同一时间只能挂载一个目录。如果多个项目都在同一个上层目录下，也可以直接挂载这个上层目录，代价是：上层目录中的全部内容都对调试端可见；上层目录下如果挂着另一块磁盘，那部分在容器中看不到。多个项目共用一个容器的做法见下文。

`gpu_server` 上选定的项目目录整体挂载到 `/work`。例如选择 `/data/project` 后，`/data/project/data` 在容器中就是 `/work/data`。`/work/debug` 用于保存修改、日志和结果。已有文件沿用宿主机权限，请让 `dbg-run` 能读取输入并遍历目录。如果 `debug/` 已存在，也要确认该账号能写入。源目录下的嵌套挂载会被排除，数据在独立磁盘上时，可直接选该盘上的项目目录。

**多个项目共用一个容器。** 几个项目能用同一个镜像，代码都在当前挂载的目录下，又不会同时长时间占用 GPU 时，可以共用一个容器，各开一个 Claude Code 会话。每个会话只读入自己项目目录及上级目录的 `CLAUDE.md`，对话记录和自动记忆也按本机目录分开，所以对话本身不会混；要分开的是容器里的目录和进程。

1. 在 `model_server` 上为每个项目建一个本机目录。目录要并列，不能一个套在另一个里，否则里层项目的会话会同时读到外层项目的说明。
2. 在每个目录里运行一次 `04_project.py`，各自选择本项目在容器中的目录和调试目录，例如 `/work/proj-a` 配 `/work/debug/proj-a`，`/work/proj-b` 配 `/work/debug/proj-b`。
3. 分别在两个目录里执行 `claude`。会话开始时可以先问一句“本项目在容器中的目录和调试目录是什么”，确认它读到的是自己的说明。

通用说明为共用容器规定了几条规则：说明中的 `/work/debug` 都指本项目的调试目录，日志、补装的包和大文件清单因此按项目分开；查看和修改限于本项目的目录；后台任务记下进程号，只结束自己启动的进程；显存或内存被占用时先问你。两个会话用同一个账号进入同一个容器，能看到也能结束对方的进程，这几条规则靠 Claude 遵守，不是强制隔离。GPU、内存、CPU、进程数上限和 2 GB 的 `/tmp` 也是共用的，两个项目都要长时间占用 GPU 时，要错开运行时间。

以前把整个 `/work/debug` 作为调试目录的项目，重跑 04 后改用 `/work/debug/<名称>`。原来放在 `/work/debug` 下的日志、补装的包等文件，由该项目的会话在没有任务运行时移到新目录，并改掉脚本里写死的旧路径。`/work/debug/downloads/list.txt` 仍然有效。

**使用须知。**

- 每条 `ssh gpu-debug` 都会重新建立连接并复核容器，固定开销明显高于本地命令。连续的多步操作可以合并成一条，例如 `ssh gpu-debug 'python3 prepare.py && python3 train.py --dry-run'`。
- SSH 断开（包括调试工具因超时中止命令）不会结束容器里已经启动的程序。长时间运行的命令请用 `timeout` 包住，例如 `ssh gpu-debug 'timeout 30m python3 train.py'`。用 `ssh gpu-debug 'ps -eo pid,etime,args'` 查看残留进程，再用 `ssh gpu-debug 'kill 进程号'` 结束。多个项目共用容器时，只结束自己项目启动的进程。
- 网络中断后，`gpu_server` 每 15 秒重连一次，失效的旧会话约 90 秒后自动清理，一般在网络恢复后几分钟内就能继续使用。容器不受影响，后台任务照常运行。`gpu_server` 重启后容器会自动启动，但其中的进程和 `/tmp` 不会保留。超过 5 分钟仍连不上时，按下文故障处理表排查。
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
| 更换镜像、GPU 或项目目录 | 不需要重新配对。在 `gpu_server` 运行脚本选 `6`，完整步骤见下文“更换镜像、GPU 或项目目录”。 |
| `model_server` 提示 `22022` 尚未监听 | 在仍打开的 `gpu_server` 窗口输入 `s`，查看隧道状态和最近的日志，再按下面两行判断问题出在哪一跳。日志里是连接 GA 超时或被拒时，核对 `gpu_server` 到 `jumper` GA 端口的连接。修正后不用重跑脚本，隧道每 15 秒自动重连，回到 `model_server` 原窗口按回车重试。 |
| 隧道日志显示 `dbg-hop@…: Permission denied (publickey)` | `jumper` 拒绝了 `dbg-hop`。在 `jumper` 执行 `sudo journalctl -u ssh --since -15min \| grep dbg-hop`，看到 `not allowed because not listed in AllowUsers` 时，按“部署前准备”放行。显示的是 `dbg-relay@…` 时，同样在 `model_server` 上处理。 |
| 隧道日志显示 `Connection to UNKNOWN port 65535 timed out` | `jumper` 转发不到 `model_server`。最常见的原因是配对时在 `jumper` 上填错了 `model_server` 地址，在 `jumper` 执行 `sudo grep -o 'permitopen="[^"]*"' /etc/ssh/dbg-keys/dbg-hop` 核对。地址不对时，按首次安装的顺序重新配对，在 `jumper` 上填入正确地址；`gpu_server` 窗口里输入 `r` 改不了这个地址。地址正确时，检查 `jumper` 到 `model_server` 22 端口的防火墙。 |
| `/work/debug` 写入失败，或真实文件无法读取 | 在 `gpu_server` 检查项目目录和 `dbg-run` 的读写权限，修正后在原窗口重试。 |
| 暂停、恢复或查看状态 | 在 `gpu_server` 重新运行同一脚本。选 `5` 暂停隧道，选 `2` 用上次授权启动，选 `3` 查看状态，选 `4` 复查位置线索，选 `6` 更换镜像、GPU 或项目目录，选 `7` 按调试端的清单下载文件。 |
| 重新验收或解锁调试密钥 | 在 `model_server` 重新运行同一脚本，选择原普通用户，再选 `2`。 |
| 为已有部署补上断线自动恢复 | 新版在 `jumper` 和 `model_server` 的 sshd 规则中加入了会话保活，网络中断后约 2 分钟内清理失效会话。把新脚本放到这两台机器：在 `jumper` 运行 `02_jumper.py` 选 `2`，沿用已有授权更新规则；在 `model_server` 运行 `03_model_server.py`，选择原普通用户后选 `3`。`gpu_server` 不需要改动。新规则只对之后建立的连接生效；要让正在运行的隧道立即用上，在 `gpu_server` 执行 `sudo systemctl restart dbg-gpu-uplink`，连接会短暂中断后自动恢复。 |
| `model_server` 上 `22022` 在监听，但 `ssh gpu-debug` 超时（提示 `banner exchange`） | 网络中断后，旧会话可能仍占着端口，新隧道无法接管。在 `gpu_server` 执行 `sudo journalctl -u dbg-gpu-uplink -n 20`，如果看到 `remote port forwarding failed`，就在 `model_server` 执行 `sudo pkill -u dbg-relay`，隧道约 15 秒后自动重连。更新到新版规则后，这类会话会被自动清理。 |
| `ssh gpu-debug` 提示 `Permission denied (publickey)`，`model_server` 刚重启过 | 调试密钥设了口令，专用 agent 已随重启退出。在 `model_server` 重新运行 `03_model_server.py`，选择原普通用户，再选 `2` 解锁。 |
| `ssh gpu-debug` 提示“GPU 调试入口拒绝执行”，`gpu_server` 刚重启过 | 容器没有随 Docker 启动起来。在 `gpu_server` 运行脚本选 `2`，脚本发现登记的容器已停止时，会询问是否启动它。 |
| 更换后旧容器仍在运行 | 见下文“更换镜像、GPU 或项目目录”第 4 步。 |
| 位置核查一直命中 | 输出只显示类别，不显示内容。先在 `gpu_server` 本机核对该类别的内容；命中的是与位置无关的通用文本时，改用更具体的核查词，规则见“核查词怎么填”。 |

### 更换镜像、GPU 或项目目录

不需要重新配对，`jumper` 和 `model_server` 的配置也不用改。容器同一时间只挂载一个项目目录。换目录后，所有调试会话看到的 `/work` 都会变成新目录。

**1. 准备镜像。** 把新镜像放到 `gpu_server` 本地：能联网时执行 `sudo docker pull 镜像:标签`，离线时按下文“离线导入”操作。镜像要求见“部署前准备”。只换 GPU 或项目目录时跳过这一步。

**2. 重新发布。** 在 `gpu_server` 运行 `sudo python3 -I 01_gpu_server.py`，选 `6`。连接和资源配置沿用上次，只问下面几项。

| 提示 | 如何填写 |
|---|---|
| 项目目录 | 不换时回车沿用，`/work` 下的文件和 `/work/debug` 都会保留。换项目时填新目录的绝对路径，脚本会在新目录下建 `debug/`，原目录中的文件留在原处。 |
| Docker 镜像、GPU 设备 | 输入新选项左侧的编号，不换的一项回车沿用。刚导入的镜像不在列表里时，输入 `r` 刷新。 |
| 现在暂停旧隧道并重新发布吗 | 输入 `y`。从这里到发布完成，`model_server` 上的调试连接会中断。 |
| 位置核查词 | 照常输入。 |

容器名由脚本自动处理。新配置会用一个未被占用的新容器名，例如 `dbg-gpu-debug-2`，原容器保留不动；切回以前用过的配置时，会直接复用当时的容器。还要修改 GA 地址、容器名或资源上限时，改选 `2`，按提示逐项填写。

脚本先用临时容器检查新镜像中的 `python3`，通过后才暂停隧道。检查不通过时，现有连接不受影响，处理方法见“镜像中找不到 python3”。如果暂停隧道后放弃发布，隧道会一直处于暂停状态。这时再运行一次脚本选 `6`，所有提示都回车：脚本保存的仍是上次成功发布的配置，会直接复用原容器，恢复原状。

**3. 验收。** 在 `model_server` 运行 `sudo python3 -I 03_model_server.py`，选择原普通用户后选 `2`。`~/gpu-work/CLAUDE.md` 没改过时，会按新镜像更新其中的工具列表；改过时，会提示该行应改成的内容。换了项目目录时，再到相关项目的目录重跑 `04_project.py`，更新 `CLAUDE.md` 中容器内的目录。验收后新开 Claude Code 会话，已经打开的会话仍按旧说明工作。

**4. 处理原容器。** 发布完成时，脚本会列出原容器。原容器不再接受调试命令，但其中已经启动的任务会继续运行，新旧容器用同一张 GPU 时还会占用这张卡。先在 `gpu_server` 执行 `sudo docker exec 原容器名 ps -eo pid,etime,args`，确认没有要保留的任务，再执行 `sudo docker rm -f 原容器名`。删除容器不影响 `/work` 中的文件。如果以后可能切回原来的配置，可以先不删：切回时按第 2 步选回原来的镜像、GPU 和项目目录，脚本会自动复用原容器。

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
sudo rm -f /etc/ssh/sshd_config.d/10-gpu-debug-allow.conf   # 为准入名单添加的放行规则，没有时忽略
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

`~/.ssh/config.before-gpu-debug` 是首次修改前的备份，确认不再需要后可以删除。`~/gpu-work` 是脚本生成的 Claude Code 说明目录，里面如果有你自己的文件，先备份再删除。各项目 `CLAUDE.md` 中 `<!-- BEGIN gpu-debug -->` 与 `<!-- END gpu-debug -->` 之间的内容由 `04_project.py` 写入，可以连同这两行标记一起删除。
