#!/usr/bin/python3 -I
"""model_server · 在项目目录中运行，为 Claude Code 写好本项目使用 gpu-debug 的说明。以调试用户身份运行，不加 sudo。"""
import argparse
import difflib
import os
import posixpath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

GUIDE = Path.home() / "gpu-work" / "CLAUDE.md"
IMPORT = "@~/gpu-work/CLAUDE.md"
BEGIN, END = "<!-- BEGIN gpu-debug -->", "<!-- END gpu-debug -->"
# 调试目录是 /work/debug 下一级的 <名称>。01 的下载程序按同样的规则查找各项目的 downloads/list.txt。
DEBUG_NAME = re.compile(r"[\w+-][\w.+-]{0,99}")
OWNER = ".gpu-debug-project"  # 记下哪个本机项目在用这个调试目录
# Both run in the container through `python3 -`; they read only /work and the image's own modules.
LIST_WORK = r'''
import os
for entry in sorted(os.scandir("/work"), key=lambda e: e.name):
    if entry.is_dir() and entry.name not in ("debug", "lost+found") and entry.name.isprintable():
        print(entry.name)
'''
FIND_MODULES = r'''
import importlib.util, sys
for name in sys.argv[1:]:
    print(name, "ok" if importlib.util.find_spec(name) else "missing")
'''


class SetupError(Exception):
    pass


def need(ok, message):
    if not ok:
        raise SetupError(message)


def run(argv, *, data=None, check=True, timeout=60):
    p = subprocess.run([str(a) for a in argv], input=data, text=True, capture_output=True, timeout=timeout)
    if check and p.returncode:
        detail = p.stderr.strip() or p.stdout.strip() or f"退出码 {p.returncode}"
        raise SetupError(f"{Path(argv[0]).name} 运行失败\n{detail}")
    return p


def remote(command, data=None, timeout=60):
    return run(["ssh", "-T", "gpu-debug", command], data=data, check=False, timeout=timeout)


def ask(label, default=None, validate=None, optional=False):
    while True:
        value = input(label + (f" [{default}]" if default else "") + " > ").strip() or (default or "")
        if value == "q":
            raise SetupError("已结束，未做任何改动。")
        try:
            need(bool(value) or optional, "此项必填。")
            return validate(value) if validate else value
        except SetupError as exc:
            print(exc, file=sys.stderr)


def confirm(label):
    return input(label + " [y/N] > ").strip().lower() in ("y", "yes")


def gpu_server_steps(what):
    return ("这一步只能由 gpu_server 管理员操作：\n"
            f"  1. 在 gpu_server 运行 sudo python3 -I 01_gpu_server.py，选 6，{what}，其余回车沿用。\n"
            "  2. 在 model_server 运行 sudo python3 -I 03_model_server.py，选择调试用户后选 2 验收。\n"
            "  3. 回到本项目目录，重新运行本脚本。")


def container_path(value, under="/work"):
    # The path goes into shell commands and Markdown, so keep it to plain characters.
    need(re.fullmatch(r"[\w./@+=,:-]+", value), "路径只能包含文字、数字和 . / @ + = , : - _，不能有空格或引号。")
    path = posixpath.normpath(value)
    need(path == under or path.startswith(under + "/"), f"请填写 {under} 或其下的路径。")
    return path


def debug_name(path):
    name = path[len("/work/debug/"):] if path.startswith("/work/debug/") else ""
    return name if DEBUG_NAME.fullmatch(name) and name != "downloads" else None


def debug_dir(value, here):
    path = container_path(value, "/work/debug")
    need(debug_name(path), "调试目录要用 /work/debug 下一级的目录，例如 /work/debug/proj-a。"
         "名称只能用文字、数字和 . _ - +，不以 . 开头，也不能是 downloads。")
    p = remote(f"cat {shlex.quote(path + '/' + OWNER)} 2>/dev/null; exit 0")
    need(p.returncode == 0, connection_hint(p))
    owner = p.stdout.strip()
    if owner and owner != str(here):
        shown = owner if owner.isprintable() and len(owner) <= 300 else "（内容无法显示）"
        print(f"{path} 已被本机的另一个项目使用：{shown}\n"
              "两个项目共用调试目录，日志、补装的包和下载清单会互相覆盖。", file=sys.stderr)
        need(confirm("仍要使用这个目录吗"), "请换一个调试目录。")
    return path


def connection_hint(p):
    detail = (p.stderr or p.stdout).strip() or f"退出码 {p.returncode}"
    if "Permission denied" in detail:
        hint = "调试密钥可能还没解锁：在 model_server 运行 sudo python3 -I 03_model_server.py，选择本用户后选 2。"
    else:
        hint = "隧道可能没有连通：在 gpu_server 运行 01_gpu_server.py，选 3 查看状态，再按 README 的故障处理表排查。"
    return f"无法通过 ssh gpu-debug 连接容器。\n{detail}\n{hint}"


def parse_block(text):
    """Read the paths written by an earlier run, if the marked block is still there."""
    if not text or BEGIN not in text or END not in text:
        return {}
    block = text[text.index(BEGIN):text.index(END)]
    found = {}
    for key, pattern in (("project", r"目录是 `([^`]+)`"), ("debug", r"调试文件放在 `([^`]+)`")):
        m = re.search(pattern, block)
        if m:
            found[key] = m.group(1)
    return found


def render_block(project, debug, nested):
    lines = [BEGIN]
    if not nested:
        lines += [IMPORT, ""]
    lines += ["## 在 gpu_server 上调试本项目", "",
              f"- 本项目在容器中的目录是 `{project}`。每条命令先进入这个目录，例如 `ssh gpu-debug 'cd {project} && ls'`。",
              f"- 本项目的调试文件放在 `{debug}`。通用说明里的 `/work/debug` 都指这个目录，"
              f"例如补装的包放在 `{debug}/pydeps`，大文件清单写在 `{debug}/downloads/list.txt`。",
              END]
    return "\n".join(lines) + "\n"


def merged(old, block):
    if old is None:
        return block
    lines = old.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.strip() == BEGIN]
    ends = [i for i, line in enumerate(lines) if line.strip() == END]
    need(len(starts) == len(ends) <= 1 and (not starts or starts[0] < ends[0]),
         "CLAUDE.md 中的 gpu-debug 标记不完整，请先手动检查这两行标记。")
    if starts:
        return "".join(lines[:starts[0]]) + block + "".join(lines[ends[0] + 1:])
    # The block carries the import; a copy added by hand would load the guide twice. Drop it with one blank line after it.
    kept, after_import = [], False
    for line in lines:
        if line.strip() == IMPORT or (after_import and not line.strip()):
            after_import = line.strip() == IMPORT
            continue
        after_import = False
        kept.append(line)
    rest = "".join(kept).lstrip("\n")
    return block + ("\n" + rest if rest else "")


def write(path, text):
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
    else:
        mask = os.umask(0)
        os.umask(mask)
        mode = 0o666 & ~mask
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".CLAUDE.md.", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), mode)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def module_names(value):
    names = value.replace(",", " ").replace("，", " ").split()
    for name in names:
        need(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), f"{name} 不是顶层模块名。请填 import 时用的名字，例如 cv2、sklearn。")
    return names


def check_modules(names):
    p = remote("python3 - " + " ".join(names), data=FIND_MODULES, timeout=120)
    need(p.returncode == 0, connection_hint(p))
    missing = [line.split()[0] for line in p.stdout.splitlines() if line.endswith(" missing")]
    if not missing:
        print("这些模块在当前镜像里都能找到。")
        return
    print(f"当前镜像里找不到：{'、'.join(missing)}。容器不能联网安装，要换成包含这些模块的镜像。")
    print(gpu_server_steps("镜像选择包含这些模块的新镜像（新镜像要先导入 gpu_server）"))
    need(confirm("先继续写好本项目的说明吗"), "已结束，未做任何改动。")


def project_wizard():
    need(os.geteuid() != 0, "请以调试用户身份运行，不要加 sudo。")
    here = Path.cwd().resolve()
    shared = GUIDE.parent.resolve()
    need(here not in (Path.home().resolve(), Path("/")),
         "请先进入项目目录再运行。在主目录写 CLAUDE.md 会影响主目录下的所有项目。")
    need(here != shared, "~/gpu-work 存放的是通用说明，请在具体项目的目录中运行。")
    config = run(["ssh", "-G", "gpu-debug"], check=False).stdout.splitlines()
    need("port 22022" in config,
         "当前用户没有 gpu-debug 的连接配置。只有部署时选定的调试用户能使用 gpu-debug，请换成该用户运行。")
    need(GUIDE.is_file(), f"还没有 {GUIDE}。请先在 model_server 运行 sudo python3 -I 03_model_server.py，"
         "选择本用户后选 2 验收，通过后会自动生成。")
    target = here / "CLAUDE.md"
    need(not target.is_symlink(), f"{target} 是符号链接，请直接编辑它指向的文件。")
    need(not target.exists() or (target.is_file() and os.access(target, os.W_OK)), f"当前用户不能修改 {target}。")
    need(os.access(here, os.W_OK), f"当前用户不能写入 {here}。")
    old = target.read_text(encoding="utf-8") if target.exists() else None
    previous = parse_block(old)
    print(f"本机项目目录：{here}\n本脚本在其中的 CLAUDE.md 写入使用 gpu-debug 的说明，写入前会显示改动并请你确认。"
          "任何一步输入 q 都可以结束，确认前不做改动。\n正在连接 gpu-debug……")
    p = remote("python3 -", data=LIST_WORK)
    need(p.returncode == 0, connection_hint(p))
    dirs = p.stdout.splitlines()
    print("\n容器 /work 下的目录（/work 是 gpu_server 当前挂载的项目目录）：")
    for number, name in enumerate(dirs[:40], 1):
        print(f"  {number}) /work/{name}")
    if len(dirs) > 40:
        print(f"  ……共 {len(dirs)} 个，其余可以直接输入路径。")
    if not dirs:
        print("  （没有子目录）")

    def project_dir(value):
        if value.isdigit() and 1 <= int(value) <= min(len(dirs), 40):
            value = "/work/" + dirs[int(value) - 1]
        path = container_path(value)
        if path == "/work":
            need(confirm("/work 是 gpu_server 挂载进来的整个目录，只适合一个项目独用这个容器。"
                         "多个项目共用容器时，每个项目要选自己的子目录。确定把整个 /work 作为本项目吗"),
                 "请填写本项目自己的目录。")
            return path
        q = shlex.quote(path)
        p = remote(f"test -d {q} && test -r {q} && test -x {q}")
        if p.returncode == 0:
            return path
        need(p.returncode == 1, connection_hint(p))
        if path.startswith("/work/debug/") and confirm(f"容器中还没有 {path}。作为新项目在这里新建吗"):
            p = remote(f"mkdir -p {q}")
            need(p.returncode == 0, f"无法新建 {path}。{(p.stderr or p.stdout).strip()}")
            return path
        raise SetupError(f"容器中没有 {path}，或者调试账号无权读取它。\n如果本项目不在 gpu_server 当前挂载的目录中，"
                         "要先切换挂载目录。" + gpu_server_steps("项目目录填本项目在 gpu_server 上的绝对路径")
                         + "\n换目录后，所有调试会话看到的 /work 都会变成新目录。路径填错时直接重新输入。")

    # Without a same-named folder there is no default: pressing Enter must not make the whole /work this project.
    project = ask("本项目在容器中的目录，填编号或路径",
                  previous.get("project", f"/work/{here.name}" if here.name in dirs else None), project_dir)
    candidates = [previous.get("debug")] if previous.get("project") == project else []
    candidates.append("/work/debug/" + re.sub(r"[^\w.+-]+", "-", here.name).lstrip("."))
    default = next((c for c in candidates if c and debug_name(c)), None)
    debug = ask("本项目的调试文件目录（/work/debug 下一级）", default, lambda v: debug_dir(v, here))
    modules = ask("本项目要用的 Python 模块（import 时的名字，如 torch numpy cv2），检查当前镜像里有没有；回车跳过",
                  validate=module_names, optional=True)
    if modules:
        check_modules(modules)

    nested = here.is_relative_to(shared)
    new = merged(old, render_block(project, debug, nested))
    if new == old:
        print(f"\n{target} 已是最新，不需要改动。")
    else:
        print(f"\n将要写入 {target}：")
        sys.stdout.writelines(difflib.unified_diff((old or "").splitlines(keepends=True),
                                                   new.splitlines(keepends=True), "原内容", "新内容"))
        need(confirm("\n确认写入吗"), "已结束，未做任何改动。")
    q = shlex.quote(debug)
    p = remote(f"mkdir -p {q} && test -w {q} && cat > {q}/{OWNER}", data=str(here) + "\n")
    need(p.returncode == 0, f"无法在容器中创建或写入 {debug}，CLAUDE.md 未改动。请 gpu_server 管理员检查 /work/debug 的权限。"
         + ("\n" + (p.stderr or p.stdout).strip() if (p.stderr or p.stdout).strip() else ""))
    if new != old:
        write(target, new)
        print(f"已写好 {target}。")
    if nested:
        print("本目录在 ~/gpu-work 之下，Claude Code 会自动读入上级的通用说明，所以没有再写引用。")
    try:
        tracked = run(["git", "-C", here, "ls-files", "--error-unmatch", "CLAUDE.md"], check=False).returncode == 0
    except OSError:
        tracked = False
    if tracked:
        print("提示：CLAUDE.md 已纳入 git。标记之间的内容只适用于本机的 gpu-debug，提交前请确认是否要和别人共享。")
    print("在本目录执行 claude 即可开始，已经打开的 Claude Code 会话要重开才会读到。\n"
          "运行方式、数据位置等本项目说明，写在 CLAUDE.md 中两行标记之外；重跑本脚本只更新标记之间的内容。")


def start_wizard(title, run_wizard):
    parser = argparse.ArgumentParser(description=title, epilog="在项目目录中直接运行本文件即可进入引导。")
    parser.parse_args()
    print(title, flush=True)
    try:
        run_wizard()
    except (SetupError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt, EOFError) as exc:
        print(f"\n操作已停止。{exc or '输入结束。'}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    start_wizard("model_server · 为当前项目写好 gpu-debug 调试说明", project_wizard)
