# -*- coding: utf-8 -*-
"""
DSH 多档案切换台（profile switcher）

独立桌面应用（pywebview + WebView2 原生窗口，不依附浏览器）：站在所有 DSH profile
外面，管它们的启停与切换。管理面板自己是一个窗口，每个档案各开一个窗口。

双通道：
  - 独占(exclusive)：一次只保活一个档案。切换 = 停掉其它并关掉它们的窗口 → 起目标
    → 开目标窗口，等效「重启换 profile」。
  - 共存(coexist)：多档案同跑、各占一个窗口。切换 = 确保目标在跑 → 聚焦/打开它的
    窗口，其它不动。

它没有身份，不绑定任何 profile，因此绕开「一个进程绑死一个 profile」的死结。
底层只做四件事：列档案 / 探状态 / 启停 / 开窗。不碰任何 profile 的人设、记忆、配置。

启动：python switcher.py [--port 3400] [--browser] [--no-open]
（--browser 退回系统浏览器；默认是原生窗口，WebView2 不可用时自动退回浏览器）
"""

import argparse
import ctypes
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import unquote
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "1.0.4"

# --------------------------------------------------------------------------
# 路径与配置
# --------------------------------------------------------------------------

CONFIG_DIR = os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"),
    "dsh-profile-switcher",
)
CONFIG_PATH = (os.environ.get("DSH_SWITCHER_CONFIG")
               or os.path.join(CONFIG_DIR, "config.json"))  # 测试可用环境变量指到临时目录
CONFIG_BAK = CONFIG_PATH + ".bak"
# 配置读坏时的处理结果，界面上要明说（ok / recovered / reset）
CONFIG_STATE = {"state": "ok", "detail": ""}

# 静态资源（模式选择页背景、图标）：开发时在同目录 assets/，打包后在 _MEIPASS/assets/
ASSETS_DIR = os.path.join(
    getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets")

DESKTOP_PROFILE = "desktop"     # DSH 桌面端固件把 Electron App 硬绑在这个档案上
WINDOW_TITLE = "DSH 多档案切换台"


def ensure_dirs():
    # 配置被 DSH_SWITCHER_CONFIG 指到别处时，那个目录也得先建出来
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    os.makedirs(os.path.join(CONFIG_DIR, "logs"), exist_ok=True)


def logpath(name):
    return os.path.join(CONFIG_DIR, "logs", name + ".log")


def _log(msg, name="switcher"):
    """安全日志：写日志文件。
    GUI 子系统（无控制台）进程的 stderr 句柄无效，向它写会阻塞，
    导致 serve_forever 永远执行不到。故所有运行日志一律落文件。"""
    try:
        line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(logpath(name), "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


_HK_MODS = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002,
            "shift": 0x0004, "win": 0x0008}


def _parse_hotkey(text):
    """'Alt+Q' / 'Ctrl+Alt+K' / 'Ctrl+Shift+F2' → (mods, vk, '规范写法')。

    必须带修饰键；不合法返回 (0, 0, "")。mods 的数值就是 MOD_* 常量。
    """
    parts = [p.strip() for p in (text or "").split("+") if p.strip()]
    if not parts:
        return (0, 0, "")
    mods, key = 0, ""
    for p in parts:
        low = p.lower()
        if low in _HK_MODS:
            mods |= _HK_MODS[low]
        else:
            key = p.upper()
    if not mods or not key:
        return (0, 0, "")
    names = []
    for m, n in ((0x0002, "Ctrl"), (0x0001, "Alt"), (0x0004, "Shift"), (0x0008, "Win")):
        if mods & m:
            names.append(n)
    if len(key) == 1 and key.isalnum():
        vk = ord(key)
    elif key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    else:
        return (0, 0, "")
    return (mods, vk, "+".join(names + [key]))


def _hk_err_text(e):
    """把 RegisterHotKey 的原始报错折成一句人话。"""
    s = str(e)
    if "1409" in s:
        return "已被别的程序占用"
    if "1401" in s:
        return "组合键不合法"
    return s or "注册失败"


SETTING_KEYS = ("hkEnabled", "hkToggle", "hkSlots", "snapEnabled",
                "snapBeforeSwitch", "autoStart", "rememberLast", "snapKeep")


def settings_view(cfg):
    cfg = cfg or load_config()
    return dict((k, cfg.get(k)) for k in SETTING_KEYS)


def reload_hotkeys():
    """让托盘线程按当前配置重新注册热键（不重启进程）。"""
    hwnd = TRAY_STATE.get("hwnd")
    if os.name != "nt" or not hwnd:
        return False
    try:
        import win32con
        import win32gui
        win32gui.PostMessage(hwnd, win32con.WM_USER + 28, 0, 0)
        return True
    except Exception as e:
        _log("重载热键失败: %s" % e)
        return False


def apply_autostart(cfg):
    r"""开机自启：写/删 HKCU\...\Run 下的 DSH-Switcher。"""
    if os.name != "nt":
        return {"ok": False, "error": "非 Windows，跳过"}
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run",
                             0, winreg.KEY_SET_VALUE)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    try:
        if cfg.get("autoStart"):
            if getattr(sys, "frozen", False):
                cmd = '"%s"' % sys.executable
            else:
                cmd = '"%s" "%s"' % (sys.executable, os.path.abspath(__file__))
            winreg.SetValueEx(key, "DSH-Switcher", 0, winreg.REG_SZ, cmd)
            _log("已设置开机自启：%s" % cmd)
        else:
            try:
                winreg.DeleteValue(key, "DSH-Switcher")
                _log("已取消开机自启")
            except FileNotFoundError:
                pass
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        try:
            key.Close()
        except Exception:
            pass
    return {"ok": True}


def apply_settings(body, cfg):
    """面板上的开关/热键都走这里：校验 → 落盘 → 热键重载 → 自启同步。"""
    for k in SETTING_KEYS:
        if k not in body:
            continue
        if k == "hkToggle":
            mod, _vk, norm = _parse_hotkey(body.get(k))
            if not mod:
                return {"ok": False,
                        "error": "热键格式不对：要带修饰键，如 Alt+Q、Ctrl+Alt+K、Ctrl+Shift+F2"}
            cfg[k] = norm
        elif k == "snapKeep":
            try:
                cfg[k] = max(1, min(50, int(body.get(k))))
            except Exception:
                return {"ok": False, "error": "每面保留份数要填 1~50 的整数"}
        else:
            cfg[k] = bool(body.get(k))
    save_config(cfg)
    reload_hotkeys()
    auto = apply_autostart(cfg)
    invalidate_state()
    _log("设置已更新：%s" % json.dumps(settings_view(cfg), ensure_ascii=False))
    return {"ok": True, "settings": settings_view(cfg), "autostart": auto,
            "tray": tray_view()}


def detect_dsh():
    """自动探测 DeepSeek Harness 可执行与 cli.js，以及 DSH_HOME。"""
    exe_candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "DeepSeek Harness", "DeepSeek Harness.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "DeepSeek Harness", "DeepSeek Harness.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "DeepSeek Harness", "DeepSeek Harness.exe"),
    ]
    exe = None
    for c in exe_candidates:
        if c and os.path.exists(c):
            exe = c
            break
    cli = None
    if exe:
        base = os.path.dirname(exe)
        cli = os.path.join(
            base, "resources", "app.asar", "dsh", "node_modules",
            "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js",
        )
    dsh_home = os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")
    return exe, cli, dsh_home


def default_config():
    exe, cli, dsh_home = detect_dsh()
    return {
        "dshHome": dsh_home,
        "dshExe": exe,
        "cliJs": cli,
        "switcherPort": 3400,
        "mode": "coexist",        # exclusive | coexist
        "rememberMode": False,    # 记住上次选择
        "active": "",             # 当前所在档案
        "profiles": {},           # { name: { "port": int } }
        # 开关与偏好
        "hkEnabled": True,        # 全局热键总开关
        "hkToggle": "Alt+Q",      # 切到另一面的组合键（必须带修饰键）
        "hkSlots": True,          # Alt+1~9 直接切第 N 面
        "snapEnabled": True,      # 快照功能总开关
        "snapBeforeSwitch": False,  # 切换前自动给离开的面拍一份
        "autoStart": False,       # 开机自启（写 HKCU Run）
        "rememberLast": False,    # 启动后自动回到上次那一面
        "snapKeep": 10,           # 每面最多留几份快照
        "lastSwitch": None,       # 上次切换 {"from","to","at","mode"}
        "panelGeometry": None,    # 面板窗口上次的位置和尺寸
    }


def _read_cfg_file(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("配置不是对象")
    # 兜底补字段，但不覆盖已有值
    base = default_config()
    for k, v in base.items():
        cfg.setdefault(k, v)
    return cfg


def load_config():
    """读配置。读坏了先试 .bak，再回默认——别让档案映射悄悄消失。"""
    ensure_dirs()
    if not os.path.exists(CONFIG_PATH):
        cfg = default_config()
        save_config(cfg)
        CONFIG_STATE.update({"state": "ok", "detail": ""})
        return cfg
    detail = ""
    try:
        cfg = _read_cfg_file(CONFIG_PATH)
        CONFIG_STATE.update({"state": "ok", "detail": ""})
        return cfg
    except Exception as e:
        detail = str(e)
    if os.path.exists(CONFIG_BAK):
        try:
            cfg = _read_cfg_file(CONFIG_BAK)
            shutil.copyfile(CONFIG_BAK, CONFIG_PATH)
            CONFIG_STATE.update({
                "state": "recovered",
                "detail": "配置文件读坏了（%s），已用备份恢复，档案映射都还在。" % detail})
            _log("配置文件损坏，已用备份恢复：%s" % CONFIG_BAK)
            return cfg
        except Exception as e2:
            detail += "；备份也读不了：" + str(e2)
    bad = CONFIG_PATH + ".broken-" + time.strftime("%Y%m%d-%H%M%S")
    try:
        shutil.copyfile(CONFIG_PATH, bad)
    except Exception:
        bad = "（旧文件没能另存）"
    CONFIG_STATE.update({
        "state": "reset",
        "detail": "配置文件读坏了（%s），已重置：档案列表需要重新扫描，端口分配会重排；旧文件另存为 %s"
                  % (detail, bad)})
    _log("配置文件损坏已重置，旧文件另存：%s" % bad)
    cfg = default_config()
    save_config(cfg)
    return cfg


_CFG_LOCK = threading.RLock()


def save_config(cfg):
    """先留 .bak，再写临时文件后原子替换：写一半被杀也能从 .bak 捞回来。

    面板是 ThreadingHTTPServer，并发保存若都写同一个 config.json.tmp，
    轻则互相覆盖字段，重则读到半截文件；这里串行化，临时名再带线程号，
    彻底避开撞车。
    """
    with _CFG_LOCK:
        ensure_dirs()
        try:
            if os.path.exists(CONFIG_PATH) and os.path.getsize(CONFIG_PATH) > 2:
                shutil.copyfile(CONFIG_PATH, CONFIG_BAK)
        except Exception:
            pass
        tmp = "%s.tmp-%d-%d" % (CONFIG_PATH, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            os.replace(tmp, CONFIG_PATH)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass


# --------------------------------------------------------------------------
# 档案扫描 / 端口探测
# --------------------------------------------------------------------------

def scan_profiles(dsh_home):
    """列出 $DSH_HOME/profiles 下所有档案名。"""
    profiles_dir = os.path.join(dsh_home, "profiles")
    names = []
    if os.path.isdir(profiles_dir):
        for entry in os.listdir(profiles_dir):
            full = os.path.join(profiles_dir, entry)
            if os.path.isdir(full):
                names.append(entry)
    return sorted(names)


def port_open(port, host="127.0.0.1", timeout=0.8):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def is_healthy(port, host="127.0.0.1", timeout=1.5):
    """端口能连 + HTTP 有响应 = 健康。"""
    if not port_open(port, host, timeout=0.6):
        return False
    try:
        req = urllib.request.Request("http://%s:%d/" % (host, port), method="GET")
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# 子进程统一出口
#
# GUI 子系统（--noconsole）的 exe 里 spawn 任何控制台程序，不屏蔽就闪一个命令窗；
# 面板每 4 秒轮询一次状态，用户看到的就是「命令框频闪」。所以除了「故意要留在
# 外面独立跑的进程」（用 DETACHED_PROCESS），全部走这一个出口，
# test_switch_logic.py 里有自检扫源码，防止以后新增调用再漏。
# --------------------------------------------------------------------------

def _run_quiet(cmd, **kw):
    """跑一个子进程并屏蔽控制台窗口，默认收 stdout/stderr。"""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        **kw,
    )


def listen_table():
    """一次 netstat -ano 拿到 {端口: PID}。

    逐个端口 spawn netstat 时，8 个档案就要跑 8 次，/api/state 会拖到 7 秒以上；
    这里一次取全表，build_state 复用。
    """
    table = {}
    try:
        out = _run_quiet(["netstat", "-ano"], encoding="gbk", errors="ignore").stdout
    except Exception:
        return table
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING" and ":" in parts[1]:
            try:
                table[int(parts[1].rsplit(":", 1)[1])] = int(parts[4])
            except (ValueError, IndexError):
                pass
    return table


def pid_by_port(port, table=None):
    """netstat 找监听该端口的 PID（中文 Windows 用 gbk 解码）。"""
    if table is None:
        table = listen_table()
    return table.get(port)


def profile_app(name, cfg=None):
    """读档案 package.json 的 bundles，判断启动的是哪种应用。
    返回 'desktop'（DSH 桌面端独占的档案）/ 'web'（含 dsh-web-app，认 --no-open/--port）
    / 'headless' / 'other' / 'unknown'。"""
    if name == DESKTOP_PROFILE:
        return "desktop"
    cfg = cfg or load_config()
    pkg = os.path.join(cfg.get("dshHome", ""), "profiles", name, "package.json")
    if not os.path.exists(pkg):
        return "unknown"
    try:
        with open(pkg, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        bundles = (data.get("dsh", {}).get("profile", {}).get("bundles", []) or [])
        if "@deepseek-ai/dsh-web-app" in bundles:
            return "web"
        if "@deepseek-ai/dsh-headless" in bundles:
            return "headless"
        return "other"
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------
# 进程命令行探测（纯 ctypes，不 spawn 子进程）
# GUI 子系统（无控制台）进程里调 powershell 会卡死，所以改用原生 API 读 PEB。
# --------------------------------------------------------------------------

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _cmdlines_of(exe_name):
    """返回 {pid: 命令行字符串}，只含 exe_name（不区分大小写）的进程。
    失败返回空 dict，绝不抛异常。"""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

        kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_ulong, ctypes.c_ulong]
        kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = ctypes.c_int
        kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        ntdll.NtQueryInformationProcess.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ]

        snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap in (None, ctypes.c_void_p(-1).value):
            return {}
        result = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)) == 0:
                return {}
            while True:
                name = entry.szExeFile
                if name and name.lower() == exe_name.lower():
                    pid = entry.th32ProcessID
                    cl = _read_cmdline(kernel32, ntdll, pid)
                    if cl is not None:
                        result[pid] = cl
                if kernel32.Process32NextW(snap, ctypes.byref(entry)) == 0:
                    break
        finally:
            kernel32.CloseHandle(snap)
        return result
    except Exception:
        return {}


def _read_cmdline(kernel32, ntdll, pid):
    """用 ProcessCommandLineInformation(class 60) 读指定 pid 的宽字符命令行。
    只需 PROCESS_QUERY_LIMITED_INFORMATION，不读内存、不依赖 SeDebugPrivilege，
    控制台/GUI 子系统都稳。失败返回 None。"""
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        return None
    try:
        # 缓冲区开头是 UNICODE_STRING 头（16 字节），字符串数据紧跟其后、也在本缓冲区内
        buf = ctypes.create_unicode_buffer(4096)
        ret = ctypes.c_ulong()
        status = ntdll.NtQueryInformationProcess(
            handle, 60, ctypes.byref(buf), 8192, ctypes.byref(ret)
        )
        if status != 0:
            return None
        length = ctypes.c_ushort.from_address(ctypes.addressof(buf)).value
        if length == 0:
            return ""
        data = ctypes.create_unicode_buffer(length // 2 + 1)
        ctypes.memmove(data, ctypes.addressof(buf) + 16, length)
        return data.value
    except Exception:
        return None
    finally:
        kernel32.CloseHandle(handle)


def pid_by_profile(name):
    """按 --profile <name> 在 DeepSeek Harness 进程命令行里找主进程 PID。
    用于非网页应用（无端口可探）。用纯 ctypes 读 PEB 命令行，避免在
    GUI（无控制台）子系统里 spawn powershell 卡死。
    排除 runner.js / subprocess-local 子进程，避免探针命令行自匹配。"""
    try:
        for pid, cl in _cmdlines_of("DeepSeek Harness.exe").items():
            if "--profile" not in cl:
                continue
            # 精确匹配 --profile 后紧跟目标档案名（容忍参数间空格）
            tokens = cl.split()
            for i, tok in enumerate(tokens):
                if tok == "--profile" and i + 1 < len(tokens) and tokens[i + 1] == name:
                    if "runner.js" not in cl and "subprocess-local" not in cl:
                        return pid
            # 兼容 --profile=<name> 形式
            for tok in tokens:
                if tok.startswith("--profile=") and tok.split("=", 1)[1] == name:
                    if "runner.js" not in cl and "subprocess-local" not in cl:
                        return pid
        return None
    except Exception:
        return None


def _pid_profile(pid):
    """某 PID 的命令行里带的 --profile 值。

    返回档案名 / ""（读到了但没有 --profile，如桌面端主进程）/ None（读不到）。
    用来判断「端口被谁占着」，别把别的档案当成自己已经在跑。
    """
    try:
        cl = _cmdlines_of("DeepSeek Harness.exe").get(int(pid))
    except Exception:
        return None
    if cl is None:
        return None
    tokens = cl.split()
    for i, tok in enumerate(tokens):
        if tok == "--profile" and i + 1 < len(tokens):
            return tokens[i + 1]
        if tok.startswith("--profile="):
            return tok.split("=", 1)[1]
    return ""


def desktop_pid():
    """DSH 桌面端主进程 PID（Electron 主进程：没有 --profile，也不是 --type= 子进程）。"""
    try:
        for pid, cl in _cmdlines_of("DeepSeek Harness.exe").items():
            # 主进程只有 exe 路径；--type= 是渲染/工具子进程，--expose-internals 是
            # dsh-desktop-host 的 node 子进程，--profile 是别的档案
            if "--profile" in cl or "--type=" in cl or "--expose-internals" in cl:
                continue
            if "runner.js" in cl:
                continue
            return pid
    except Exception:
        pass
    return None


def launch_desktop_app(cfg):
    """拉起/聚焦 DSH 桌面端。

    桌面端固件自己做了单实例锁 + second-instance 聚焦主窗口，所以「再启动一次」
    就是最稳的聚焦手段：已在跑时新进程会自己退出并把旧窗口提到前台。
    """
    exe = cfg.get("dshExe")
    if not exe or not os.path.exists(exe):
        return {"ok": False, "error": "未找到 DeepSeek Harness 可执行文件，请在设置里填路径"}
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)
    try:
        subprocess.Popen(
            [exe], cwd=os.path.dirname(exe), env=env, close_fds=True,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    except Exception as e:
        return {"ok": False, "error": "唤起 DSH 桌面端失败: %s" % e}
    return {"ok": True, "app": "desktop"}


def profile_pid(app, name, port):
    """某档案当前的主进程 PID：网页应用按端口，桌面端按主进程，其余按 --profile。"""
    if app == "desktop":
        return desktop_pid()
    if app == "web" and port:
        return pid_by_port(port)
    return pid_by_profile(name)


_BS = chr(92)
_LONG = _BS + _BS + "?" + _BS            # Windows 长路径前缀
_UNC = _BS + _BS + "?" + _BS + "UNC"     # 网络路径上的同款前缀


def _lp(path):
    """路径超过 240 字符时套上 Windows 长路径前缀，深目录/长文件名才搬得动。"""
    if os.name != "nt":
        return path
    p = os.path.abspath(path)
    if len(p) < 240 or p.startswith(_LONG):
        return p
    if p.startswith(_BS + _BS):
        return _UNC + p[1:]
    return _LONG + p


def _pid_name(pid):
    """PID → 进程名（ctypes，不 spawn 子进程）。"""
    if not pid or os.name != "nt":
        return ""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong)]
        h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if k32.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf,
                                              ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:
        return ""
    return ""


def _port_conflict(port, cfg, who):
    """端口撞车时给一句人话 + 一个能直接用的替代端口。"""
    owner = pid_by_port(port) or 0
    nm = _pid_name(owner)
    used = set(v.get("port") for v in (cfg.get("profiles") or {}).values() if v.get("port"))
    used.add(cfg.get("switcherPort", 3400))
    used.add(port)
    alt = suggest_port(exclude=used)
    held = ("PID %s %s" % (owner, nm)).strip() if owner else "别的进程"
    return {"ok": False, "owner": owner, "ownerName": nm, "altPort": alt,
            "hint": ("建议改用端口 %d（现在就空着）" % alt) if alt else "找一个空闲端口换上",
            "error": "端口 %d 正被%s占着（不是 %s 自己），换个端口再启动。" % (port, held, who)}


def suggest_port(exclude=()):
    """从 3400 起找一个空闲端口（绑定测试，比连接测试更准）。
    exclude：需要避开的端口集合（切换台自身端口、已分配给档案的端口）。"""
    exclude = set(exclude)
    for p in range(3400, 3500):
        if p in exclude:
            continue
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    return 0


# --------------------------------------------------------------------------
# 启停 / 切换
# --------------------------------------------------------------------------

_RE_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_RE_WEB_URL = re.compile(r"(?:https?://)?(?:127\.0\.0\.1|localhost):(\d+)/?\?token=([A-Za-z0-9_\-]+)")
_RE_MANAGED = re.compile(r"managed exclusively", re.I)
_RE_BUSY = re.compile(r"EADDRINUSE|address already in use", re.I)


def _file_size(path):
    try:
        return os.path.getsize(path)
    except Exception:
        return 0


def _scan_start_log(name, offset=0):
    """读启动日志在 offset 之后新增的部分，抓 DSH 自己打印的真实访问地址。

    档案可以在自己的 cordis.patch.yml 里钉死端口，此时 --port 被忽略；
    只认映射端口会「等满 20 秒判失败，进程其实早跑在别的端口」。
    返回 {} / {"url","port","token"} / {"managed": True}。
    """
    try:
        with open(logpath(name), "rb") as f:
            f.seek(offset)
            raw = f.read(300000)
    except Exception:
        return {}
    text = _RE_ANSI.sub("", raw.decode("utf-8", "ignore"))
    info = {}
    if _RE_MANAGED.search(text):
        info["managed"] = True
    if _RE_BUSY.search(text):
        info["busy"] = True
    found = _RE_WEB_URL.findall(text)
    if found:
        port, token = found[-1]
        info["port"] = int(port)
        info["token"] = token
        info["url"] = "http://127.0.0.1:%s/?token=%s" % (port, token)
    return info


def _needs_install(name, cfg):
    """这一面启动时需不需要先装依赖：有 dependencies 但还没有 node_modules。

    空白档案（bundles 随 DSH 运行时走、dependencies 为空）不需要装，
    别把「拉起进程」说成「装包」，进度要诚实。
    """
    base = os.path.join(cfg.get("dshHome", ""), "profiles", name)
    if os.path.isdir(os.path.join(base, "node_modules")):
        return False
    try:
        with open(os.path.join(base, "package.json"), "r", encoding="utf-8-sig") as f:
            deps = json.load(f).get("dependencies") or {}
    except Exception:
        return False
    return bool(deps)


# 会动进程 / 档案数据的操作共用这把锁：同一时刻只放一个进来，后来的立刻
# 拿到「忙」的回复，而不是排队干等。用 RLock 是因为切换内部会再调 start/stop。
_OP_LOCK = threading.RLock()
_OP_NOW = {}


def _op(label):
    """给重操作加锁：并发时直接回忙碌，避免连点把两个档案同时拉起来。"""
    def deco(fn):
        def wrapper(*args, **kwargs):
            if not _OP_LOCK.acquire(False):
                return {"ok": False, "busy": True,
                        "error": "「%s」正在进行，等它结束再点"
                                 % (_OP_NOW.get("label") or "另一个操作")}
            prev = _OP_NOW.get("label")
            _OP_NOW["label"] = label
            try:
                return fn(*args, **kwargs)
            finally:
                _OP_NOW["label"] = prev
                _OP_LOCK.release()
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        return wrapper
    return deco


@_op("启动档案")
def start_profile(name, cfg=None):
    cfg = cfg or load_config()
    entry = cfg["profiles"].get(name)
    if not entry:
        return {"ok": False, "error": "该档案未在映射表中"}
    app = profile_app(name, cfg)
    port = entry.get("port") or 0
    if app == "desktop":
        # 桌面端档案由官方 Electron App 独占管理，命令行拉不起来；交给它自己。
        return launch_desktop_app(cfg)
    # 网页应用：先探端口。端口开着还得看是不是它自己——
    # 档案若把端口钉成别的档案正在用的（如 desktop 的 3200），
    # 直接当「已在跑」会把用户悄悄送进另一个档案的页面。
    if app == "web":
        if port and port_open(port):
            holder = pid_by_port(port)
            hp = _pid_profile(holder) if holder else None
            if hp is not None and hp != name:
                who = ("档案 " + hp) if hp else "另一个进程"
                r = _port_conflict(port, cfg, name)
                r["error"] = "端口 %d 正被%s占着（不是 %s 自己），换个端口再启动。" % (port, who, name)
                return r
            return {"ok": True, "already": True, "port": port, "app": app}
    else:
        # 非网页应用：先探进程，已在跑则直接返回
        if pid_by_profile(name):
            return {"ok": True, "already": True, "app": app}
    exe, cli = cfg.get("dshExe"), cfg.get("cliJs")
    if not exe or not cli:
        return {"ok": False, "error": "未找到 DeepSeek Harness 可执行或 cli.js，请在设置里填路径"}
    if _needs_install(name, cfg):
        set_phase(name, "首次启动，正在安装插件依赖")
    else:
        set_phase(name, "正在拉起进程")
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    env["DSH_HOME"] = cfg.get("dshHome", "")
    cmd = [exe, "--expose-internals", cli, "--profile", name]
    if app == "web" and port:
        cmd += ["--no-open", "--port", str(port)]
    offset = _file_size(logpath(name))
    try:
        logf = open(logpath(name), "ab")
        subprocess.Popen(
            cmd, cwd=cfg.get("dshHome", ""), env=env,
            stdout=logf, stderr=logf, close_fds=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
        )
    except Exception as e:
        return {"ok": False, "error": "启动失败: %s" % e}
    set_phase(name, ("进程已起，等待端口 %d 就绪" % port) if port else "进程已起，等待就绪")
    # 轮询（最多 20 秒）：网页应用优先认日志里的真实地址，其次认映射端口。
    actual_port, url = 0, ""
    for _ in range(40):
        time.sleep(0.5)
        if app != "web":
            if pid_by_profile(name):
                return {"ok": True, "app": app}
            continue
        info = _scan_start_log(name, offset)
        if info.get("managed"):
            return {"ok": False,
                    "error": "该档案由 DSH 桌面端独占管理，命令行拉不起来；请直接开 DSH 桌面端切到它。"}
        if info.get("busy"):
            r = _port_conflict(port, cfg, name)
            r["error"] = "目标端口被别的进程占用（档案自身配置钉死的端口撞车了），先停掉占用方或换个端口。"
            return r
        if info.get("url"):
            actual_port, url = info["port"], info["url"]
            break
        if port and port_open(port):
            actual_port = port
            break
    if not actual_port:
        return {"ok": False,
                "error": ("启动后端口 %d 未在 20 秒内监听" % port if app == "web"
                          else "启动后进程未在 20 秒内出现"),
                "port": port}
    if port and actual_port != port:
        entry["port"] = actual_port
        cfg["profiles"][name] = entry
        save_config(cfg)
        invalidate_state()
        _log("档案 %s 自身配置把端口钉在 %d（映射表是 %d），已自动校正"
             % (name, actual_port, port))
    set_phase(name, "已就绪（端口 %d）" % actual_port)
    return {"ok": True, "port": actual_port, "app": app, "url": url}


@_op("停止档案")
def stop_profile(name, cfg=None):
    cfg = cfg or load_config()
    entry = cfg["profiles"].get(name)
    if not entry:
        return {"ok": False, "error": "该档案未在映射表中"}
    app = profile_app(name, cfg)
    port = entry.get("port") or 0
    pid = profile_pid(app, name, port)
    if not pid:
        return {"ok": True, "already": True, "port": port}
    try:
        # taskkill 是控制台程序；父进程是 GUI 子系统（无控制台），
        # 不屏蔽会每次闪一个控制台窗（独占模式停多个档案就闪好几下）。
        r = _run_quiet(["taskkill", "/PID", str(pid), "/T", "/F"],
                       encoding="gbk", errors="ignore")
    except Exception as e:
        return {"ok": False, "error": "停止失败: %s" % e}
    # detached 进程跨会话时 /T 可能报「操作不受支持」，但进程可能已自己退出
    # （如 headless 一次性任务答完即退）。以实际是否还在为准，避免假阴性。
    if r.returncode != 0:
        still = profile_pid(app, name, port)
        if still is None:
            return {"ok": True, "already": True, "pid": pid, "port": port,
                    "note": "taskkill 报错但进程已不存在，视为已停止"}
    return {"ok": r.returncode == 0, "pid": pid, "port": port,
            "stderr": r.stderr or ""}


def _token_works(port, token):
    """实探 token 是否有效。

    有效时 dsh web 回 303 + Set-Cookie（拿 token 换鉴权 cookie），无效回 401。
    这里必须不跟随跳转：跟随会落到没带 cookie 的 / 上返回 401，把有效 token 误判为失效。
    """
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        conn.request("GET", "/?token=%s" % token)
        r = conn.getresponse()
        code = r.status
        r.read()
        conn.close()
        return code < 400
    except Exception:
        return False


def _profile_url(name, port):
    """从该档案的启动日志里抓 dsh web 的访问 token，拼成可直接打开的完整 URL。

    返回 (url, warn)。token 抓不到或已失效时 url 退回裸地址，并给出 warn，
    由界面明确提示，不静默跳到鉴权页假装切换成功。

    DSH 网页端必须带 token（换 dsh-auth cookie），裸 / 会停在鉴权页，
    看起来就像「切换没反应」。token 在启动日志里：
        dsh web: http://127.0.0.1:3300/?token=xxxxxxxx
    """
    bare = "http://127.0.0.1:%d/" % port
    native = os.path.join(os.path.expanduser("~"), ".dsh", "logs",
                          "ds-harness-remote", name + ".log")

    def _read_tail(path):
        # 先看切换台自己拉起时的启动日志（切换台拉起的档案，token 行在这里）；
        # 没有则回退 DSH 原生日志（非切换台拉起的档案，如桌面端 App 自跑）。
        # 日志会跨月累积，只从文件尾 seek 读 20KB，别整文件读进来再切片。
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 20000))
                return f.read().decode("utf-8", "ignore")
        except Exception:
            return ""

    token = ""
    # 刚被切换台拉起的档案，那行 token 可能晚一两秒才落盘，轮询等一下。
    # 注意：日志里还有上一次运行的旧 token，只「找到就算」会拿旧值去试而误判失效，
    # 必须一直等到某个 token 实探有效为止。
    last_port = port
    for _ in range(24):
        tail = _read_tail(logpath(name))
        if "token=" not in tail:
            tail = _read_tail(native)
        # 取最后一条：同一档案重启会追加新 token 行，老的已失效。
        # 端口也一起取：端口被占时 DSH 会落到别的端口，用配置里的端口实探会假失效。
        found = re.findall(r"(?:127\.0\.0\.1|localhost):(\d+)/?\?token=([A-Za-z0-9_\-]+)", tail)
        if found:
            last_port, token = found[-1]
            if _token_works(int(last_port), token):
                return "http://127.0.0.1:%s/?token=%s" % (last_port, token), ""
        time.sleep(0.5)
    if not token:
        return bare, ("该档案不是切换台拉起的（由 DSH 桌面端管理），拿不到这次的访问 token。"
                      "在这个浏览器登录过它就点「打开」；没登录过请先用 DSH 打印的 URL 开一次。")
    return bare, ("这一面还没打印出有效的访问 token（多半是刚启动、还没起来，也可能端口被占）。"
                  "窗口先不开了，避免停在鉴权页；稍等几秒再点一次「启动」。")


def _mark_switch(cfg, name):
    """记一笔「上次从哪面切到哪面」，选择页右下角给一眼看得见的提示。"""
    prev = cfg.get("active") or ""
    cfg["lastSwitch"] = {"from": prev if prev != name else "", "to": name,
                         "at": int(time.time()), "mode": cfg.get("mode", "coexist")}


@_op("切换档案")
def switch_to(name, cfg=None):
    cfg = cfg or load_config()
    mode = cfg.get("mode", "coexist")
    entry = cfg["profiles"].get(name)
    if not entry:
        return {"ok": False, "error": "该档案未在映射表中"}
    app = profile_app(name, cfg)
    port = entry.get("port") or 0
    if cfg.get("snapEnabled") and cfg.get("snapBeforeSwitch"):
        prev = cfg.get("active") or ""
        if prev and prev != name and prev in cfg["profiles"] and _is_isolated(prev, cfg):
            try:
                r = snapshot_profile(prev, cfg, stop=(mode == "exclusive"))
                _log("切换前自动快照 %s：%s" % (prev, r.get("id") or r.get("error")))
            except Exception as e:
                _log("切换前自动快照失败: %s" % e)
    if mode == "exclusive":
        # 独占：先停掉所有其它在跑的档案，保证一次只活一个
        for n in list(cfg["profiles"].keys()):
            if n != name:
                stop_profile(n, cfg)
    if app == "desktop":
        # 桌面端档案交给官方 App：已在跑则聚焦，没跑则拉起
        r = launch_desktop_app(cfg)
        if not r.get("ok"):
            return r
        _mark_switch(cfg, name)
        cfg["active"] = name
        save_config(cfg)
        invalidate_state()
        return {"ok": True, "url": "", "mode": mode, "port": port, "app": "desktop"}
    url = ""
    if app == "web":
        if not (port and port_open(port)):
            r = start_profile(name, cfg)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error", "")}
            port = r.get("port") or port
            url = r.get("url") or ""
    else:
        if not pid_by_profile(name):
            r = start_profile(name, cfg)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error", "")}
    _mark_switch(cfg, name)
    cfg["active"] = name
    save_config(cfg)
    invalidate_state()
    warn = ""
    if app == "web" and not url:
        # 本来就是跑着的（不是这次拉起的），只能回去翻日志里的 token 并实探
        url, warn = _profile_url(name, port)
    result = {"ok": True, "url": url, "mode": mode, "port": port, "app": app}
    if warn:
        # token 拿不到/已失效：带上原因，界面据此给明确提示而不是假绿
        result["warn"] = warn
    return result


_STATE_CACHE = {"t": 0.0, "data": None}


def invalidate_state():
    """任何启停/切换/改配置之后都要调，别让前端看到缓存里的旧状态。"""
    _STATE_CACHE["t"] = 0.0
    _STATE_CACHE["data"] = None
    _BIN_CACHE["t"], _BIN_CACHE["data"] = 0.0, None   # 回收站提醒别停在旧数字上


# --------------------------------------------------------------------------
# 启动阶段（界面上显示进度，别让用户对着「启动中…」干等 20 秒）
# --------------------------------------------------------------------------

_PHASE = {}   # {name: {"text": str, "ts": float}}：最近一次启动走到了哪一步


def set_phase(name, text):
    _PHASE[name] = {"text": text, "ts": time.time()}


def _phase_text(name):
    item = _PHASE.get(name)
    return item["text"] if item else ""


def _profile_status(item, cfg, table):
    name, entry = item
    port = entry.get("port") or 0
    app = profile_app(name, cfg)
    if app == "desktop":
        pid = desktop_pid()
        running = bool(pid)
        healthy = running
    elif app == "web":
        running = bool(port and port_open(port))
        # 端口没开就别再探健康：那会白等一个超时
        healthy = bool(port and running and is_healthy(port))
        pid = pid_by_port(port, table) if port else None
    else:
        pid = pid_by_profile(name)
        running = bool(pid)
        healthy = bool(pid)
    res = {"port": port, "mem": None, "cpu": None, "sessions": count_sessions(name, cfg)}
    if pid:
        res["mem"] = _proc_mem_mb(pid)
        res["cpu"] = _proc_cpu_pct(pid)
    return {"name": name, "label": entry.get("label", ""), "port": port, "app": app,
            "running": running, "healthy": healthy, "pid": pid,
            "isolated": (app != "desktop" and _is_isolated(name, cfg)),
            "res": res,
            "phase": _phase_text(name), "color": face_color(name)}


def build_state(cfg=None):
    cfg = cfg or load_config()
    # 补齐扫描：发现新档案就分配端口并入库
    known = cfg.get("profiles", {})
    used = set(v.get("port") for v in known.values() if v.get("port"))
    used.add(cfg.get("switcherPort", 3400))
    changed = False
    for n in scan_profiles(cfg.get("dshHome", "")):
        if n not in known:
            p = suggest_port(exclude=used)
            known[n] = {"port": p}
            if p:
                used.add(p)
            changed = True
    if changed:
        cfg["profiles"] = known
        save_config(cfg)
        invalidate_state()
    cached = _STATE_CACHE["data"]
    if cached is not None and (time.time() - _STATE_CACHE["t"]) < 1.2:
        return cached
    table = listen_table()   # 一次 netstat 全表，别逐档案再 spawn
    items = list(known.items())
    # 并行探测：未运行档案的端口实探会各耗一个超时，串行时 /api/state 拖到 7 秒
    with ThreadPoolExecutor(max_workers=8) as pool:
        profs = list(pool.map(lambda it: _profile_status(it, cfg, table), items))
    # 残留进程：一次扫完全部命令行，别每面各扫一遍
    try:
        strays = _stray_map(cfg)
    except Exception:
        strays = {}
    for p in profs:
        p["strayPids"] = (strays.get(p["name"]) or {}).get("pids") or []
    data = {
        "version": __version__,
        "profiles": profs,
        "mode": cfg.get("mode", "coexist"),
        "rememberMode": cfg.get("rememberMode", False),
        "active": cfg.get("active", ""),
        "dshHome": cfg.get("dshHome", ""),
        "dshExe": cfg.get("dshExe", ""),
        "cliJs": cfg.get("cliJs", ""),
        "switcherPort": cfg.get("switcherPort", 3400),
        "lastSwitch": cfg.get("lastSwitch") or None,
        "configState": dict(CONFIG_STATE),
        "bin": bin_hint(cfg),
    }
    _STATE_CACHE["t"] = time.time()
    _STATE_CACHE["data"] = data
    return data


# --------------------------------------------------------------------------
# 开通另一面（全新空白档案）+ 命名
# --------------------------------------------------------------------------

_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _write_blank_profile(path, name):
    """兜底：老版本 DSH 没有 --from-default-profile 时，手写最小档案四件套。"""
    os.makedirs(path, exist_ok=True)
    pkg = {
        "name": "dsh-profile-%s" % name,
        "private": True,
        "dependencies": {},
        "dsh": {"profile": {"bundles": [
            "@deepseek-ai/dsh-base",
            "@deepseek-ai/dsh-web-app",
        ]}},
    }
    with open(os.path.join(path, "package.json"), "w", encoding="utf-8") as f:
        json.dump(pkg, f, ensure_ascii=False, indent=2)
    for fn in ("cordis.yml", "cordis.patch.yml"):
        with open(os.path.join(path, fn), "w", encoding="utf-8") as f:
            f.write("[]\n")
    with open(os.path.join(path, "pnpm-workspace.yaml"), "w", encoding="utf-8") as f:
        f.write("packages:\n  - .\n\nnodeLinker: hoisted\nautoInstallPeers: false\n")


def _profile_store(name, cfg):
    """这一面实际生效的存储根：(sessions_root, storages_root)。"""
    if _is_isolated(name, cfg):
        base = os.path.join(faces_root(cfg), name)
        return os.path.join(base, "sessions"), os.path.join(base, "storages")
    return (os.path.join(cfg.get("dshHome", ""), "sessions"),
            os.path.join(cfg.get("dshHome", ""), "storages"))


def _strip_isolation(text):
    """把切换台自己写的隔离段从配置里摘掉（复制别人的插件配置时要摘干净）。

    否则新档案会带着 faces/<老档案>/... 的路径，直接看到老那一面的数据。
    """
    lines = []
    for ln in (text or "").splitlines():
        if _FACES_MARK in ln:
            break
        lines.append(ln)
    return ("\n".join(lines).rstrip() + "\n") if lines else ""


def _copy_sessions(src_name, dst_name, cfg, merge=False):
    """复制源面的会话与工作区登记到新面（复制，不移动；原件一个字节不动）。

    会话按工作区分目录，所以工作区登记也得一起复制，否则会话挂不到工作区下面。
    """
    src_s, src_g = _profile_store(src_name, cfg)
    dst_s, dst_g = _profile_store(dst_name, cfg)
    os.makedirs(dst_s, exist_ok=True)
    os.makedirs(dst_g, exist_ok=True)
    n = 0
    if os.path.isdir(src_s):
        for key in os.listdir(src_s):
            s = os.path.join(src_s, key)
            d = os.path.join(dst_s, key)
            if not os.path.isdir(s) or os.path.exists(d):
                continue
            try:
                shutil.copytree(s, d)
                n += len([x for x in os.listdir(d)])
            except Exception as e:
                _log("复制会话 %s 失败: %s" % (s, e))
    wj = os.path.join(src_g, "workspace.json")
    if os.path.isfile(wj):
        dstd = os.path.join(dst_g, "workspace.json")
        try:
            if merge and os.path.isfile(dstd):
                _merge_workspace_json(wj, dstd)     # 并集，别把目标已有的盖掉
            else:
                shutil.copy2(wj, dstd)
        except Exception as e:
            _log("复制工作区登记失败: %s" % e)
    return n


def _copy_plugins(src_name, dst_name, cfg, merge_patch=False):
    """把源面的插件配置带过去：cordis.patch.yml（摘掉隔离段）+ package.json 的依赖/包。"""
    home = cfg.get("dshHome", "")
    sdir = os.path.join(home, "profiles", src_name)
    ddir = os.path.join(home, "profiles", dst_name)
    added = []
    try:
        with open(os.path.join(sdir, "cordis.patch.yml"), "r", encoding="utf-8") as f:
            body = _strip_isolation(f.read())
        dstp = os.path.join(ddir, "cordis.patch.yml")
        if merge_patch:
            try:
                with open(dstp, "r", encoding="utf-8") as f:
                    dst_text = f.read()
            except Exception:
                dst_text = ""
            merged, added = _merge_patch_text(dst_text, body)
            if added:
                with open(dstp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(merged)
        elif body.strip() and body.strip() != "[]":
            with open(dstp, "w", encoding="utf-8", newline="\n") as f:
                f.write(body)
            added = ["*"]
    except Exception as e:
        _log("复制插件配置失败: %s" % e)
    try:
        with open(os.path.join(sdir, "package.json"), "r", encoding="utf-8") as f:
            sp = json.load(f)
        with open(os.path.join(ddir, "package.json"), "r", encoding="utf-8") as f:
            dp = json.load(f)
        deps = sp.get("dependencies") or {}
        if deps:
            dp.setdefault("dependencies", {}).update(deps)
            ok = True
        sb = ((sp.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        db = ((dp.get("dsh") or {}).get("profile") or {}).setdefault("bundles", [])
        for b in sb:
            if b not in db:
                db.append(b)
                ok = True
        with open(os.path.join(ddir, "package.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(dp, f, ensure_ascii=False, indent=2)
    except Exception as e:
        _log("合并插件依赖失败: %s" % e)
    return added


def _merge_workspace_json(src_path, dst_path):
    """把源面的工作区登记并进目标面：同路径的并集 sessionIds，其余整条带过来。"""
    with open(src_path, "r", encoding="utf-8") as f:
        s = json.load(f)
    try:
        with open(dst_path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    d.setdefault("unit", s.get("unit") or {"name": "workspace", "version": 2})
    dg = d.setdefault("global", {})
    sg = s.get("global") or {}
    sws = (s.get("tables") or {}).get("workspaces") or {}
    dws = (d.setdefault("tables", {})).setdefault("workspaces", {})
    by_path = {}
    for wid, w in dws.items():
        by_path[(w.get("path") or "").lower()] = wid
    ids = dg.setdefault("workspaceIds", [])
    for wid, w in sws.items():
        key = (w.get("path") or "").lower()
        if key in by_path:                      # 同一个工作区：只把缺的会话补上
            t = dws[by_path[key]]
            have = set(t.get("sessionIds") or [])
            for sid in w.get("sessionIds") or []:
                if sid not in have:
                    t.setdefault("sessionIds", []).append(sid)
            continue
        nid = wid
        if nid in dws:                          # id 撞了就换一个，绝不覆盖
            nid = "ws-%d" % int(time.time() * 1000)
        dws[nid] = w
        if nid not in ids:
            ids.append(nid)
    if not dg.get("defaultWorkspaceId") and ids:
        dg["defaultWorkspaceId"] = ids[0]
    for k in ("archivedSessionIds", "pinnedSessionIds"):
        merged = list(dg.get(k) or [])
        for x in sg.get(k) or []:
            if x not in merged:
                merged.append(x)
        dg[k] = merged
    dg.setdefault("initialized", True)
    with open(dst_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def _merge_patch_text(dst_text, src_text):
    """按插件 id 去重合并 patch：目标已有的条目不覆盖，源里多出来的追加。"""
    def blocks_of(text):
        out, cur = [], []
        for ln in (text or "").splitlines():
            if ln.startswith("- id: "):
                if cur:
                    out.append(cur)
                cur = [ln]
            elif cur is not None and cur:
                cur.append(ln)
        if cur:
            out.append(cur)
        return out

    def pid_of(block):
        return block[0][6:].split()[0].strip("'\"")

    dst_lines = [ln for ln in (dst_text or "").splitlines() if ln.strip() != "[]"]
    have = set(pid_of(b) for b in blocks_of(dst_text))
    out = list(dst_lines)
    added = []
    for b in blocks_of(src_text):
        pid = pid_of(b)
        if not pid or pid in have:
            continue
        out.extend([ln for ln in b if ln.strip() != ""] + [""])
        have.add(pid)
        added.append(pid)
    return ("\n".join(out).rstrip() + "\n") if out else "[]\n", added


def adopt_into_profile(name, src, what, cfg=None):
    """把一个已有档案当成目标，从另一个面复制数据进来（合并，不覆盖、不动源面）。

    what: "sessions" / "plugins" / "all"。带会话要求目标面已经隔离，否则
    会把别人的历史写进共用区 —— 那正是我们要避免的。
    """
    cfg = cfg or load_config()
    what = (what or "all").lower()
    if what not in ("sessions", "plugins", "all"):
        what = "all"
    for n in (name, src):
        if not n or n not in cfg.get("profiles", {}):
            return {"ok": False, "error": "档案不存在（先重新扫描）"}
        if n == DESKTOP_PROFILE or profile_app(n, cfg) == "desktop":
            return {"ok": False, "error": "desktop 是官方 App 独占的档案，不动它"}
    if name == src:
        return {"ok": False, "error": "来源和目标不能是同一个面"}
    if what in ("sessions", "all") and not _is_isolated(name, cfg):
        return {"ok": False,
                "error": "目标面还在和别人共用历史；先给它「隔离」（不动原会话），再带会话"}
    stop_profile(name, cfg)              # 复制完要重启才认新数据
    out = {"ok": True, "name": name, "from": src, "what": what,
           "sessions": 0, "plugins": []}
    if what in ("sessions", "all"):
        out["sessions"] = _copy_sessions(src, name, cfg, merge=True)
    if what in ("plugins", "all"):
        ids = _copy_plugins(src, name, cfg, merge_patch=True)
        out["plugins"] = [i for i in ids if i != "*"]
    invalidate_state()
    _log("已把 %s 的数据带到 %s（%s：%d 个会话，插件 %s）"
         % (src, name, what, out["sessions"], out["plugins"]))
    return out


def create_profile(name, label="", cfg=None, carry="none", carry_from=""):
    """从 DSH 自带的 web 模板开一个全新档案：不启动、不装插件、不碰现有档案。

    只用官方入口 `dsh <name> --from-default-profile web --dump-config`：
    它把档案四件套写进 $DSH_HOME/profiles/<name>，打印组合后的配置就退出。
    （2026-12-23 实测：4 个小文件、几秒，不落任何进程。）
    """
    cfg = cfg or load_config()
    name = (name or "").strip().lower()
    if not (name and _PROFILE_NAME_RE.match(name)) or name == DESKTOP_PROFILE:
        return {"ok": False,
                "error": "档案名只能用小写字母/数字/-_，1~32 位；desktop 是桌面端独占的，不能用"}
    target = os.path.join(cfg.get("dshHome", ""), "profiles", name)
    if name in cfg.get("profiles", {}) or os.path.exists(target):
        return {"ok": False, "error": "已经有叫 %s 的档案了，换个名字" % name}
    exe, cli = cfg.get("dshExe"), cfg.get("cliJs")
    if not exe or not cli:
        return {"ok": False, "error": "未找到 DeepSeek Harness 可执行或 cli.js，请在设置里填路径"}
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    env["DSH_HOME"] = cfg.get("dshHome", "")
    cmd = [exe, "--expose-internals", cli, name,
           "--from-default-profile", "web", "--dump-config"]
    created = False
    try:
        r = _run_quiet(cmd, cwd=cfg.get("dshHome", ""), env=env,
                       encoding="utf-8", errors="ignore", timeout=180)
        created = os.path.isfile(os.path.join(target, "package.json"))
        if not created:
            _log("创建档案 %s：CLI 没写出档案，输出尾部: %s"
                 % (name, ((r.stdout or "") + (r.stderr or ""))[-800:]))
    except Exception as e:
        _log("创建档案 %s 调 CLI 失败: %s" % (name, e))
    if not created:
        try:
            _write_blank_profile(target, name)
            created = True
            _log("创建档案 %s：已用最小配置兜底写入 %s" % (name, target))
        except Exception as e:
            return {"ok": False, "error": "创建档案失败: %s" % e}
    carry = (carry or "none").lower()
    if carry not in ("none", "sessions", "plugins", "all"):
        carry = "none"
    origin = carry_from or next(
        (n for n in cfg.get("profiles", {}) if n != name and profile_app(n, cfg) != "desktop"),
        "")
    carried = {"from": origin, "sessions": 0, "plugins": False}
    if origin and carry in ("plugins", "all"):
        carried["plugins"] = bool(_copy_plugins(origin, name, cfg))
    # 带会话就必须沿用同一个工作区：会话是挂在工作区下面的，换了工作区就找不着了。
    iso = _isolate_profile(name, cfg,
                           fresh_workspace=(carry not in ("sessions", "all")))
    if origin and carry in ("sessions", "all"):
        carried["sessions"] = _copy_sessions(origin, name, cfg)
    isolated = False
    if iso.get("ok"):
        ok, err = _check_profile_config(name, cfg)
        isolated = bool(ok)
        if not ok:
            # 隔离配置没被 DSH 认下来：回退原样。宁可这一面跟别的面共用历史，
            # 也不能让它因为一段没解析通过的配置直接起不来。
            try:
                with open(iso["path"], "w", encoding="utf-8", newline="\n") as f:
                    f.write(iso["backup"])
            except Exception:
                pass
            _log("档案 %s 的隔离配置没通过校验（%s），已回退为共用" % (name, err))
    else:
        _log("档案 %s 写隔离配置失败: %s" % (name, iso.get("error", "")))
    used = set(v.get("port") for v in cfg["profiles"].values() if v.get("port"))
    used.add(cfg.get("switcherPort", 3400))
    port = suggest_port(exclude=used)
    cfg.setdefault("profiles", {})[name] = {"port": port,
                                           "label": (label or "").strip()[:24]}
    save_config(cfg)
    invalidate_state()
    same_ws = carry in ("sessions", "all")
    _log("已开通新档案 %s（port=%s，隔离=%s，带过去=%s/%d 个会话）"
         % (name, port, isolated, carry, carried["sessions"]))
    return {"ok": True, "name": name, "port": port, "isolated": isolated,
            "carried": carried,
            "workspace": "" if same_ws else (
                face_workspace_dir(name, cfg) if isolated else "")}


def set_label(name, label, cfg=None):
    """只改面板里显示的名字（label），不动档案真名/目录。

    真名改名不做：DSH 侧的插件存储、统计、日志都按档案名记账，改目录名会让
    那些数据对不上号。新档案的真名在开通时由用户自己定。
    """
    cfg = cfg or load_config()
    if name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    cfg["profiles"][name]["label"] = (label or "").strip()[:24]
    save_config(cfg)
    invalidate_state()
    return {"ok": True, "name": name, "label": cfg["profiles"][name]["label"]}


# --------------------------------------------------------------------------
# 全新一面的数据隔离 / 删除档案
#
# 为什么光建一个档案不够：DSH 的会话根是 $DSH_HOME/sessions（所有档案共用），
# 会话再按「工作区路径」分目录；工作区登记在 $DSH_HOME/storages/workspace.json，
# 也是全局一份。所以新档案原样启动，打开就是旧会话、旧工作区 —— 不像新装的。
# 这里只改新档案自己的 cordis.patch.yml（配置层，不动插件代码），把三样指到
# $DSH_HOME/faces/<name>/ 下：会话根、存储根（含工作区登记）、默认工作区。
# 登录/凭据在 $DSH_HOME 根上，仍然共用同一个 DSH 账号。
# --------------------------------------------------------------------------

_FACES_MARK = "# 切换台：这一面的数据自成一套"


def faces_root(cfg):
    """新开的一面放自己数据的根目录。"""
    return os.path.join(cfg.get("dshHome", ""), "faces")


def face_documents_dir(name, cfg):
    """这一面专属的「文档」根；DSH 会在它下面再建 deepseek-harness/default-workspace。"""
    return os.path.join(faces_root(cfg), name, "workspace")


def face_workspace_dir(name, cfg):
    """这一面第一次打开时 DSH 自动建出来的默认工作区（真正干活的地方）。"""
    return os.path.join(face_documents_dir(name, cfg), "deepseek-harness", "default-workspace")


def _isolate_profile(name, cfg, fresh_workspace=True):
    """把档案改成自成一套。返回 {"ok", "path", "backup"} 或 {"ok": False, "error"}。

    目标行都是 dsh-base / dsh-web-app 自带的：
      storage-json               → faces/<name>/storages（工作区登记、设置）
      session-persistence-jsonl  → faces/<name>/sessions（会话历史）
      workspace-controller       → 默认工作区落在 faces/<name>/workspace 下
    """
    path = os.path.join(cfg.get("dshHome", ""), "profiles", name, "cordis.patch.yml")
    try:
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
    except Exception:
        src = ""
    if _FACES_MARK in src:
        return {"ok": True, "path": path, "backup": src, "already": True}
    # 模板里写过 `[]`（空数组即整个文档）；直接往后追加会变成两个 YAML 文档，
    # 解析器会报 "end of the stream or a document separator is expected"。
    body = "\n".join(ln for ln in src.splitlines() if ln.strip() != "[]").rstrip()
    docs = face_documents_dir(name, cfg).replace("'", "''")
    lines = [
        _FACES_MARK + "（会话 / 存储都与别的面隔离）",
        "- id: storage-json",
        "  config:",
        "    root: !!js dshHomePath('faces', '%s', 'storages')" % name,
        "- id: session-persistence-jsonl",
        "  config:",
        "    root: !!js dshHomePath('faces', '%s', 'sessions')" % name,
    ]
    # 已有档案补隔离时默认不换工作区：工作区路径照旧（还是自己的文件），
    # 只是会话/存储换成自己的一套，别人的历史从此看不见，也不动别人的。
    if fresh_workspace:
        lines += [
            "- id: workspace-controller",
            "  config:",
            "    documentsDirectory: '%s'" % docs,
        ]
    block = "\n".join(lines)
    out = (body + "\n\n" + block + "\n") if body else (block + "\n")
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(out)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "path": path, "backup": src}


def _check_profile_config(name, cfg):
    """用 DSH 自己的 --dump-config 验一遍档案配置能不能解析（只组合，不启动）。"""
    exe, cli = cfg.get("dshExe"), cfg.get("cliJs")
    if not exe or not cli:
        return True, ""      # 路径没配好时别拦着建档案，启动那步会报
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    env["DSH_HOME"] = cfg.get("dshHome", "")
    try:
        r = _run_quiet([exe, "--expose-internals", cli, name, "--dump-config"],
                       cwd=cfg.get("dshHome", ""), env=env,
                       encoding="utf-8", errors="ignore", timeout=90)
    except Exception as e:
        return False, str(e)
    if r.returncode == 0:
        return True, ""
    tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
    return False, (tail[0] if tail else ("exit %d" % r.returncode))


def _is_isolated(name, cfg):
    """这一面是不是已经自成一套（配置里有切换台写的隔离段）。"""
    path = os.path.join(cfg.get("dshHome", ""), "profiles", name, "cordis.patch.yml")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _FACES_MARK in f.read()
    except Exception:
        return False


def isolate_existing_profile(name, cfg=None, fresh_workspace=False):
    """给已有档案补上隔离：只拆「会话 + 存储」，默认连工作区都不动。

    原会话一个字节都不碰 —— 它们留在共用区（$DSH_HOME/sessions、
    $DSH_HOME/storages），工作那一面照旧全都能看到；这一面从这里起只看
    $DSH_HOME/faces/<name>/ 下自己的东西。「工作 / 养鱼互不干扰」就是这么落地的：
    不是删掉谁的历史，而是各看各的。
    """
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if name == DESKTOP_PROFILE or profile_app(name, cfg) == "desktop":
        return {"ok": False, "error": "desktop 是官方 App 独占的档案，切换台不改它的配置"}
    if _is_isolated(name, cfg):
        return {"ok": True, "name": name, "isolated": True, "already": True,
                "workspace": ""}
    stop_profile(name, cfg)          # 配置改了必须重起才生效
    r = _isolate_profile(name, cfg, fresh_workspace)
    if not r.get("ok"):
        return r
    ok, why = _check_profile_config(name, cfg)
    if not ok:
        try:
            with open(r["path"], "w", encoding="utf-8", newline="\n") as f:
                f.write(r.get("backup") or "[]\n")
        except Exception as e:
            _log("隔离回退失败 %s: %s" % (name, e))
        return {"ok": False, "error": "隔离后配置解析不过，已回退：%s" % why}
    invalidate_state()
    _log("已给档案 %s 加隔离（工作区%s）" % (name, "新建" if fresh_workspace else "沿用"))
    return {"ok": True, "name": name, "isolated": True,
            "workspace": face_workspace_dir(name, cfg) if fresh_workspace else ""}


@_op("清历史")
def clear_face_history(name, cfg=None):
    """只清「这一面自己」的历史：整份 store 挪进 faces/.removed 备份，再建空的。

    共用区（$DSH_HOME/sessions、$DSH_HOME/storages）一律不碰，所以别的面、
    原会话都不受影响。没隔离的档案直接拒绝 —— 那才会动到共用区。
    """
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if not _is_isolated(name, cfg):
        return {"ok": False,
                "error": "这一面还在和别人共用历史；先点「隔离」（不动原会话），再来清"}
    stats = preview_clear(name, cfg)
    if not stats.get("ok"):
        return stats
    stop_profile(name, cfg)          # 先停：快照才不会拍到写了一半的会话
    snap = None
    if stats.get("sessions") and stats.get("snapAuto"):
        snap = snapshot_profile(name, cfg, stop=False)   # 先留一份，再动手
        if not snap.get("ok"):
            try:
                start_profile(name, cfg)     # 快照没打成，把刚停掉的进程拉回来
            except Exception:
                pass
            return {"ok": False,
                    "error": "清之前的自动快照没打成（%s），为安全先不清；"
                             "不想备份可在设置里关掉「启用快照」再来"
                             % (snap.get("error") or "未知原因")}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst_dir = os.path.join(faces_root(cfg), ".removed")
    os.makedirs(dst_dir, exist_ok=True)
    base = os.path.join(faces_root(cfg), name)
    moved = []
    for sub in ("sessions", os.path.join("storages", "workspace.json"),
                os.path.join("storages", "session_projcache")):
        src = os.path.join(base, sub)
        if not os.path.exists(src):
            continue
        tag = sub.replace(os.sep, "-").replace(".", "")
        dst = os.path.join(dst_dir, "%s-%s-%s" % (name, tag, stamp))
        try:
            shutil.move(src, dst)
            moved.append(dst)
        except Exception as e:
            _log("清理 %s 失败: %s" % (src, e))
    try:      # 留个空的，DSH 起来直接用
        os.makedirs(os.path.join(base, "sessions"), exist_ok=True)
    except Exception:
        pass
    invalidate_state()
    _log("已清空 %s 自己的历史（%d 个会话 / %s，备份 %d 份）"
         % (name, stats.get("sessions", 0), stats.get("size", "-"), len(moved)))
    return {"ok": True, "name": name, "moved": moved,
            "sessions": stats.get("sessions", 0), "size": stats.get("size", "-"),
            "snapshot": (snap or {}).get("id") or ""}


SNAP_DIRNAME = ".snapshots"


def snapshots_root(cfg):
    return os.path.join(faces_root(cfg), SNAP_DIRNAME)


def _snap_files(name, cfg):
    root = snapshots_root(cfg)
    if not os.path.isdir(root):
        return []
    pref = (name or "") + "-"
    return sorted(os.path.join(root, f) for f in os.listdir(root)
                  if f.startswith(pref) and f.endswith(".zip"))


@_op("拍快照")
def snapshot_profile(name, cfg=None, stop=True):
    """给一面拍存档：只打包它自己的 sessions / storages（不碰共用区）。

    stop=True 时先停进程（手动拍照时用）；切换前的自动快照在共存模式下
    不能停别人，就传 stop=False，接受「可能拍到写一半的会话」。
    """
    cfg = cfg or load_config()
    if not cfg.get("snapEnabled", True):
        return {"ok": False, "error": "快照功能已关闭（面板设置里可打开）"}
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if not _is_isolated(name, cfg):
        return {"ok": False, "error": "只有隔离过的面才有自己的数据可存；先点「隔离」"}
    base = os.path.join(faces_root(cfg), name)
    if not os.path.isdir(base):
        return {"ok": False, "error": "这一面还没有自己的数据目录（先启动一次）"}
    if stop:
        stop_profile(name, cfg)          # 停一下，避免打包到写一半的会话
    root = snapshots_root(cfg)
    os.makedirs(root, exist_ok=True)
    sid = "%s-%s" % (name, time.strftime("%Y%m%d-%H%M%S"))
    path = os.path.join(root, sid + ".zip")
    seq = 1
    while os.path.exists(path):        # 同一秒连拍两份：加序号，别互相盖掉
        seq += 1
        sid = "%s-%s-%d" % (name, time.strftime("%Y%m%d-%H%M%S"), seq)
        path = os.path.join(root, sid + ".zip")
    files = 0
    tmp_zip = path + ".part"
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.writestr("manifest.json", json.dumps(
                {"name": name, "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False))
            for sub in ("sessions", "storages"):
                for dirpath, _dirs, fns in os.walk(os.path.join(base, sub)):
                    for fn in fns:
                        fp = os.path.join(dirpath, fn)
                        z.write(fp, os.path.relpath(fp, base).replace("\\", "/"))
                        files += 1
        os.replace(tmp_zip, path)    # 打完整才转正，半成品不会混进快照列表
    except Exception as e:
        try:
            os.remove(tmp_zip)       # 失败就清干净，别留个坏存档
        except Exception:
            pass
        return {"ok": False, "error": "打包失败：%s" % e}
    keep = max(1, min(50, int(cfg.get("snapKeep") or 10)))
    for old in _snap_files(name, cfg)[:-keep]:    # 每面只留最近 keep 份（设置里可改）
        try:
            os.remove(old)
        except Exception:
            pass
    mb = round(os.path.getsize(path) / 1048576.0, 1)
    invalidate_state()
    _log("已给 %s 打快照 %s（%d 个文件，%.1f MB）" % (name, sid, files, mb))
    return {"ok": True, "id": sid, "files": files, "mb": mb}


def list_snapshots(name, cfg=None):
    cfg = cfg or load_config()
    out = []
    for p in reversed(_snap_files(name, cfg)):
        st = os.stat(p)
        out.append({"id": os.path.basename(p)[:-4],
                    "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                    "mb": round(st.st_size / 1048576.0, 1)})
    return {"ok": True, "snapshots": out}


def _safe_extract(z, dest):
    """只解落在 dest 里的成员：绝对路径和 .. 一律跳过。

    快照和完整包都是本机产物，但解包是数据落盘的最后一道口子，
    不该因为某个坏 zip 就写到目录外面去。
    """
    root = os.path.abspath(dest)
    for m in z.infolist():
        rel = m.filename.replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            continue
        out = os.path.abspath(os.path.join(root, rel))
        if out != root and not out.startswith(root + os.sep):
            continue
        z.extract(m, root)


@_op("回滚快照")
def restore_snapshot(name, sid, cfg=None):
    """回到某个存档：当前数据先挪进 .removed 备份，再解包回去。"""
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if not _is_isolated(name, cfg):
        return {"ok": False, "error": "只有隔离过的面才谈得上回滚"}
    root = snapshots_root(cfg)
    path = os.path.join(root, "%s.zip" % (sid or ""))
    if not (sid or "").startswith(name + "-") or not os.path.isfile(path):
        return {"ok": False, "error": "找不到这个存档"}
    stop_profile(name, cfg)
    base = os.path.join(faces_root(cfg), name)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(faces_root(cfg), ".removed", "%s-before-restore-%s" % (name, stamp))
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    if os.path.isdir(base):
        try:
            shutil.move(base, backup)
        except Exception as e:
            return {"ok": False, "error": "挪走当前数据失败：%s" % e}
    try:
        os.makedirs(base, exist_ok=True)
        with zipfile.ZipFile(path) as z:
            _safe_extract(z, base)
    except Exception as e:
        return {"ok": False, "error": "解包失败（回滚前的数据在 %s）：%s" % (backup, e)}
    invalidate_state()
    _log("已把 %s 回滚到 %s（回滚前数据在 %s）" % (name, sid, backup))
    return {"ok": True, "name": name, "id": sid, "backup": backup}


def _archive_face_data(name, cfg):
    """把 faces/<name> 改名进 faces/.removed/：数据还在，但同名重开不会翻出旧会话。"""
    src = os.path.join(faces_root(cfg), name)
    if not os.path.isdir(src):
        return ""
    dst_dir = os.path.join(faces_root(cfg), ".removed")
    dst = os.path.join(dst_dir, "%s-%s" % (name, time.strftime("%Y%m%d-%H%M%S")))
    for _ in range(3):
        try:
            os.makedirs(dst_dir, exist_ok=True)
            shutil.move(src, dst)
            return dst
        except Exception as e:
            _log("归档 %s 失败（重试）: %s" % (src, e))
            time.sleep(0.5)
    return src      # 归档不成也把位置告诉用户，绝不静默删数据


def delete_profile(name, cfg=None):
    """删掉一个档案：先停进程，再删档案目录，最后从映射表里摘掉。

    只删 $DSH_HOME/profiles/<name> 这一份档案；这一面的数据（faces/<name> 下的
    会话与工作区）改名归档到 faces/.removed/ —— 同名再开一面照样是全新的，
    误删也还找得回来。
    """
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "该档案未在映射表中"}
    if name == DESKTOP_PROFILE or profile_app(name, cfg) == "desktop":
        return {"ok": False, "error": "desktop 是 DSH 桌面端独占的档案，切换台不删它"}
    stop_profile(name, cfg)          # 没在跑也无所谓
    target = os.path.join(cfg.get("dshHome", ""), "profiles", name)
    last = ""
    if os.path.isdir(target):
        for _ in range(4):
            try:
                shutil.rmtree(target)
                break
            except Exception as e:
                last = str(e)
                time.sleep(0.5)
        if os.path.isdir(target):
            return {"ok": False,
                    "error": "档案目录删不掉（可能还有进程占着它）：%s" % last}
    archived = _archive_face_data(name, cfg)
    cfg["profiles"].pop(name, None)
    if cfg.get("active") == name:
        cfg["active"] = ""
    save_config(cfg)
    invalidate_state()
    _log("已删除档案 %s%s" % (name, ("；数据已归档到 " + archived) if archived else ""))
    return {"ok": True, "name": name, "archived": archived}


# --------------------------------------------------------------------------
# 原生窗口壳（pywebview / WebView2）
# --------------------------------------------------------------------------

def load_webview():
    """按需加载 pywebview；没装或运行环境缺 WebView2 时返回 None，调用方退回浏览器。"""
    try:
        import webview as _wv
        return _wv
    except Exception as e:
        _log("pywebview 不可用，退回系统浏览器: %s" % e)
        return None


def panel_geometry(cfg):
    """面板窗口上次的位置和尺寸；越界（比如副屏拔了）就退回默认 1020x820。"""
    g = cfg.get("panelGeometry") or {}
    try:
        w = max(760, min(3840, int(g.get("w") or 1020)))
        h = max(560, min(2400, int(g.get("h") or 820)))
    except Exception:
        w, h = 1020, 820
    x = y = None
    try:
        if g.get("x") is not None:
            x = int(g["x"])
        if g.get("y") is not None:
            y = int(g["y"])
    except Exception:
        x = y = None
    if x is not None and not (-40 <= x <= 8000):
        x = None
    if y is not None and not (-40 <= y <= 8000):
        y = None
    return w, h, x, y


def _bind_panel_geometry(win, cfg_holder):
    """窗口动了/关了就把位置尺寸记下来，下次照原样开（多显示器别每次跳回主屏）。"""
    last = {"t": 0.0}

    def save(force=False):
        if not force and time.time() - last["t"] < 1.0:
            return
        last["t"] = time.time()
        try:
            g = {"w": int(win.width), "h": int(win.height)}
        except Exception:
            return
        try:
            g["x"], g["y"] = int(win.x), int(win.y)
        except Exception:
            pass
        cfg_holder["cfg"]["panelGeometry"] = g
        try:
            save_config(cfg_holder["cfg"])
        except Exception:
            pass

    for ev, fn in (("resized", lambda *a: save(False)),
                   ("moved", lambda *a: save(False)),
                   ("closed", lambda *a: save(True))):
        try:
            getattr(win.events, ev).__iadd__(fn)
        except Exception:
            pass


def create_panel(wv, url, cfg, cfg_holder=None):
    """按上次记下的位置尺寸开面板窗口；老版本 pywebview 不认 x/y 就只带尺寸。"""
    w, h, x, y = panel_geometry(cfg)
    kw = dict(width=w, height=h, min_size=(760, 560), background_color="#0f1419")
    if x is not None and y is not None:
        kw["x"], kw["y"] = x, y
    try:
        win = wv.create_window(WINDOW_TITLE, url, **kw)
    except TypeError:
        kw.pop("x", None)
        kw.pop("y", None)
        win = wv.create_window(WINDOW_TITLE, url, **kw)
    if win is not None and cfg_holder is not None:
        _bind_panel_geometry(win, cfg_holder)
    return win


class WindowManager:
    """把「切换」做成「换一个独立窗口」，而不是在浏览器里跳来跳去。

    - 管理面板自己也是一个原生窗口；
    - 每个档案一个窗口（标题=档案名），各用独立的 WebView2 数据目录，登录态互不串；
    - 独占切换：先关掉别的档案窗口再开目标窗口，等效「重启换 profile」；
    - 共存切换：其它窗口不动，目标窗口没有就开、已有就刷新并前置；
    - pywebview 不可用时 enabled=False，所有方法都是安全空操作，行为退回旧版浏览器。
    """

    def __init__(self, wv=None):
        self.wv = wv
        self.windows = {}
        self.panel = None            # 管理面板自己的窗口（托盘点一下拉起来用）
        self.lock = threading.Lock()

    @property
    def enabled(self):
        return self.wv is not None

    def _forget(self, name, win):
        with self.lock:
            if self.windows.get(name) is win:
                self.windows.pop(name, None)

    def open(self, name, url):
        """开（或复用/前置）某个档案的窗口。返回是否成功。"""
        if not self.enabled:
            return False
        with self.lock:
            win = self.windows.get(name)
        if win is not None:
            try:
                win.load_url(url)
                win.show()
                win.restore()
                return True
            except Exception as e:
                _log("复用档案窗口 %s 失败，重开一个: %s" % (name, e))
                self._forget(name, win)
        try:
            win = self.wv.create_window(
                "%s · DSH" % name, url,
                width=1360, height=900, min_size=(900, 600),
            )
        except Exception as e:
            _log("打开档案窗口 %s 失败: %s" % (name, e))
            return False
        if win is None:
            return False
        with self.lock:
            self.windows[name] = win
        try:
            win.events.closed += lambda *a: self._forget(name, win)
        except Exception:
            pass
        return True

    def close(self, name):
        """关掉某个档案的窗口（进程已停 / 独占切走时用）。"""
        with self.lock:
            win = self.windows.pop(name, None)
        if win is not None:
            try:
                win.destroy()
            except Exception as e:
                _log("关闭档案窗口 %s 失败: %s" % (name, e))

    def close_others(self, keep):
        for n in list(self.windows.keys()):
            if n != keep:
                self.close(n)

    def show_panel(self):
        """把管理面板窗口拉到前台（托盘左键 / 菜单用）。"""
        win = self.panel
        if win is None:
            return False
        try:
            win.show()
            win.restore()
            return True
        except Exception as e:
            _log("拉起面板窗口失败: %s" % e)
            return False


def attach_windows(wm, name, result):
    """切换/启动成功之后，把「该看到的东西」带到前台。

    没有原生窗口壳时只把 native=False 标回去，由前端退回浏览器跳转（旧行为）。
    """
    result["native"] = bool(wm and wm.enabled)
    if not (wm and wm.enabled):
        return result
    app = result.get("app")
    if app == "desktop":
        return result          # 桌面端自己就是窗口，已经拉起/聚焦过了
    if app != "web":
        return result          # 无头/其它：只保活进程，没有页面可开
    url = result.get("url") or ""
    if not url:
        port = result.get("port") or 0
        if port:
            url, warn = _profile_url(name, port)
            result["url"] = url
            if warn:
                result["warn"] = warn
    if not url:
        return result
    if result.get("warn") and not result.get("_restarted"):
        # DSH 的访问令牌随进程走：进程跑久了令牌会失效，日志里就只剩旧值。
        # 档案还在跑但令牌已废时，重启一次进程换新令牌（只自动试一次），
        # 再用新日志里的令牌开窗口；不这样做，用户只能看到一个鉴权页。
        try:
            _log("档案 %s 令牌已失效，自动重启换新令牌" % name)
            stop_profile(name)
            time.sleep(1.0)
            start_profile(name)
            url2, warn2 = _profile_url(name, result.get("port") or 0)
            result["_restarted"] = True
            result.pop("warn", None)
            result["url"] = url2
            if warn2:
                result["warn"] = warn2
                return result
            result["opened"] = wm.open(name, url2)
            return result
        except Exception as e:
            _log("自动重启换令牌失败 %s: %s" % (name, e))
        return result
    if result.get("warn"):
        return result
    result["opened"] = wm.open(name, url)
    if not result["opened"]:
        result["warn"] = "独立窗口没能打开（WebView2 可能不可用），已退回浏览器打开。"
    return result


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------

class _QuietServer(ThreadingHTTPServer):
    """请求处理异常只落文件，不写 stderr。

    GUI 子系统（--noconsole 的 exe）里 sys.stderr 不可用/写它会阻塞，
    浏览器中途断开之类的连接异常本来只影响单个请求线程，不该拖住整个面板。
    """

    def handle_error(self, request, client_address):
        try:
            _log("[error] %s: %s" % (client_address, sys.exc_info()[1]))
        except Exception:
            pass


TRAY_STATE = {"running": False, "hotkeys": [], "error": "", "note": ""}


def tray_view():
    """给前端的托盘状态：去掉内部窗口句柄。"""
    return dict((k, v) for k, v in TRAY_STATE.items() if k != "hwnd")


def start_tray(wm, cfg_holder):
    """托盘图标 + 全局热键：Alt+Q 切到另一面，Alt+1..9 切第 N 面。

    托盘：左键拉起面板；右键菜单「打开面板 / 切到某面 / 退出」。
    pywin32 缺失或注册失败只记日志，不影响主功能。
    """
    if os.name != "nt":
        TRAY_STATE["note"] = "非 Windows，跳过"
        return None
    try:
        import win32api
        import win32con
        import win32gui
    except Exception as e:
        TRAY_STATE["error"] = "pywin32 不可用：%s" % e
        _log("托盘/热键不可用：%s" % e)
        return None

    WM_TRAY = win32con.WM_USER + 21
    WM_RELOAD_HK = win32con.WM_USER + 28
    HK_TOGGLE = 1
    HK_BASE = 10
    actions = {}
    MENU_OPEN, MENU_QUIT, MENU_LOGS, MENU_BIN, MENU_SWITCH = 1, 2, 3, 4, 100

    def names():
        cfg = cfg_holder["cfg"]
        return [n for n in cfg.get("profiles", {}) if profile_app(n, cfg) != "desktop"]

    def switch_async(name):
        def run():
            try:
                cfg = cfg_holder["cfg"]
                r = switch_to(name, cfg)
                if r.get("ok"):
                    if r.get("mode") == "exclusive" and wm is not None:
                        wm.close_others(name)
                    attach_windows(wm, name, r)
                invalidate_state()
                _log("热键/托盘切到 %s：%s" % (name, "ok" if r.get("ok") else r.get("error")))
            except Exception as e:
                _log("热键/托盘切换 %s 失败: %s" % (name, e))
        threading.Thread(target=run, daemon=True).start()

    def on_hotkey(hwnd, msg, wparam, lparam):
        lst = names()
        if wparam == HK_TOGGLE:
            if lst:
                cur = cfg_holder["cfg"].get("active") or ""
                idx = lst.index(cur) if cur in lst else -1
                switch_async(lst[(idx + 1) % len(lst)])
        elif wparam > HK_BASE:
            i = wparam - HK_BASE - 1
            if 0 <= i < len(lst):
                switch_async(lst[i])
        return True

    def on_tray(hwnd, msg, wparam, lparam):
        if lparam == win32con.WM_LBUTTONUP:
            if wm is not None:
                wm.show_panel()
            return True
        if lparam != win32con.WM_RBUTTONUP:
            return True
        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_OPEN, "打开面板")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, None)
        lst = names()
        for i, n in enumerate(lst[:9]):
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_SWITCH + i,
                                "切到 %s（Alt+%d）" % (n, i + 1))
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, None)
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_LOGS, "打开日志目录")
        try:
            bin_txt = "回收站：%s" % _human_mb(list_removed(cfg_holder["cfg"])["totalMb"])
        except Exception:
            bin_txt = "回收站"
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_BIN, bin_txt)
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, None)
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_QUIT, "退出切换台")
        x, y = win32api.GetCursorPos()
        win32gui.SetForegroundWindow(hwnd)
        cmd = win32gui.TrackPopupMenu(
            menu, win32con.TPM_LEFTALIGN | win32con.TPM_RETURNCMD | win32con.TPM_NONOTIFY,
            x, y, 0, hwnd, None)
        win32gui.PostMessage(hwnd, win32con.WM_NULL, 0, 0)
        if cmd == MENU_OPEN:
            if wm is not None:
                wm.show_panel()
        elif cmd == MENU_LOGS:
            open_folder("logs", cfg_holder["cfg"])
        elif cmd == MENU_BIN:
            open_folder("removed", cfg_holder["cfg"])
        elif cmd == MENU_QUIT:
            _log("托盘菜单退出")
            os._exit(0)
        elif cmd >= MENU_SWITCH:
            i = cmd - MENU_SWITCH
            if i < len(lst):
                switch_async(lst[i])
        return True

    def on_reload(hwnd, msg, wparam, lparam):
        try:
            actions["register"]()
        except Exception as e:
            _log("重载热键失败: %s" % e)
        return True

    def run():
        try:
            wc = win32gui.WNDCLASS()
            wc.hInstance = win32api.GetModuleHandle(None)
            wc.lpszClassName = "DSHSwitcherTray"
            wc.lpfnWndProc = {WM_TRAY: on_tray, win32con.WM_HOTKEY: on_hotkey,
                              WM_RELOAD_HK: on_reload}
            try:
                win32gui.RegisterClass(wc)
            except Exception:
                pass                      # 已经注册过（重复起实例）
            hwnd = win32gui.CreateWindow("DSHSwitcherTray", "DSH 切换台", 0,
                                         0, 0, 0, 0, 0, 0, wc.hInstance, None)
            TRAY_STATE["hwnd"] = hwnd
            ico = os.path.join(ASSETS_DIR, "app.ico")
            hicon = 0
            if os.path.isfile(ico):
                hicon = win32gui.LoadImage(0, ico, win32con.IMAGE_ICON, 0, 0,
                                           win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE)
            win32gui.Shell_NotifyIcon(
                win32gui.NIM_ADD,
                (hwnd, 0, win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
                 WM_TRAY, hicon, "DSH 切换台 · 左键开面板，Alt+Q 切面"))
            def register():
                """按当前配置注册热键：先全撤再按需注册（设置改完就调它）。"""
                for hid in [HK_TOGGLE] + [HK_BASE + i for i in range(1, 10)]:
                    try:
                        win32gui.UnregisterHotKey(hwnd, hid)
                    except Exception:
                        pass
                cfg_now = cfg_holder["cfg"]
                got, bad = [], []
                if not cfg_now.get("hkEnabled", True):
                    TRAY_STATE.update({"hotkeys": [], "hotkeyError": "", "note": "热键已关闭"})
                    return
                mod, vk, norm = _parse_hotkey(cfg_now.get("hkToggle") or "Alt+Q")
                if mod:
                    try:
                        win32gui.RegisterHotKey(hwnd, HK_TOGGLE, mod, vk)
                        got.append(norm)
                    except Exception as e:
                        bad.append("%s（%s）" % (norm, _hk_err_text(e)))
                else:
                    bad.append("切换键格式不对：%s" % (cfg_now.get("hkToggle") or ""))
                if cfg_now.get("hkSlots", True):
                    for i in range(1, 10):
                        try:
                            win32gui.RegisterHotKey(hwnd, HK_BASE + i, win32con.MOD_ALT,
                                                    ord(str(i)))
                            got.append("Alt+%d" % i)
                        except Exception:
                            bad.append("Alt+%d" % i)
                TRAY_STATE.update({"hotkeys": got, "hotkeyError": "、".join(bad), "error": ""})
                _log("热键已注册：%s%s" % ("、".join(got) or "无",
                                         ("；未注册：" + "、".join(bad)) if bad else ""))

            actions["register"] = register
            register()
            TRAY_STATE["running"] = True
            win32gui.PumpMessages()
        except Exception as e:
            TRAY_STATE["error"] = str(e)
            _log("托盘/热键线程异常：%s" % e)

    threading.Thread(target=run, daemon=True, name="tray").start()
    return None


def make_handler(cfg_holder, wm=None):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if "text/html" in ctype or "json" in ctype:
                self.send_header("Cache-Control", "no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False))

        def _same_site(self):
            """只认面板自己发的请求：别的网页用 img/form 顺手打进来的一律拒。

            本机 curl / 测试脚本不带这些头，照常放行；Chromium 内核一定会带
            Sec-Fetch-Site，跨站就是 cross-site。
            """
            site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if site and site not in ("same-origin", "none"):
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            host = (self.headers.get("Host") or "").strip()
            return bool(host) and origin in ("http://" + host, "https://" + host)

        def _read_body(self):
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except Exception:
                length = 0
            if length <= 0 or length > 64 * 1048576:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self):
            path = self.path.split("?", 1)[0]   # 面板地址可能带 ?native=1
            if not self._same_site():
                self._json(403, {"ok": False, "error": "只接受面板本体的请求"})
                return
            if path in ("/", "/index.html"):
                self._send(200, UI_HTML.replace("{{VER}}", __version__),
                       "text/html; charset=utf-8")
            elif path.startswith("/assets/"):
                root = os.path.abspath(ASSETS_DIR)
                fn = os.path.abspath(os.path.join(root, path[len("/assets/"):]))
                if fn.startswith(root + os.sep) and os.path.isfile(fn):
                    ctype = ("image/x-icon" if fn.endswith(".ico") else
                             "image/png" if fn.endswith(".png") else "image/jpeg")
                    with open(fn, "rb") as f:
                        self._send(200, f.read(), ctype)
                else:
                    self._json(404, {"ok": False, "error": "not found"})
            elif path == "/api/state":
                st = build_state(cfg_holder["cfg"])
                st["tray"] = tray_view()
                st["settings"] = settings_view(cfg_holder["cfg"])
                self._json(200, st)
            elif path == "/api/doctor":
                self._json(200, run_doctor(cfg_holder["cfg"]))
            elif path == "/api/profile/export":
                name = ""
                if "?" in self.path:
                    for kv in self.path.split("?", 1)[1].split("&"):
                        if kv.startswith("name="):
                            name = unquote(kv[5:])
                self._json(200, export_manifest_file(name, cfg_holder["cfg"]))
            elif path == "/api/profile/bundle":
                name, ws = "", False
                if "?" in self.path:
                    for kv in self.path.split("?", 1)[1].split("&"):
                        if kv.startswith("name="):
                            name = unquote(kv[5:])
                        elif kv.startswith("ws="):
                            ws = kv[3:] in ("1", "true", "yes")
                self._json(200, export_bundle(name, cfg_holder["cfg"],
                                              with_workspace=ws))
            elif path == "/api/removed":
                self._json(200, list_removed(cfg_holder["cfg"]))
            elif path == "/api/snapshots/stats":
                self._json(200, snapshot_stats(cfg_holder["cfg"]))
            elif path == "/api/profile/clear-preview":
                self._json(200, preview_clear(_query_arg(self.path, "name"),
                                              cfg_holder["cfg"]))
            elif path == "/api/profile/restore-preview":
                self._json(200, preview_restore(_query_arg(self.path, "name"),
                                                _query_arg(self.path, "id"),
                                                cfg_holder["cfg"]))
            elif path == "/api/profile/delete-preview":
                self._json(200, preview_delete(_query_arg(self.path, "name"),
                                               cfg_holder["cfg"]))
            elif path == "/api/logs":
                n = 60
                if "?" in self.path:
                    for kv in self.path.split("?", 1)[1].split("&"):
                        if kv.startswith("lines="):
                            try:
                                n = int(kv[6:])
                            except Exception:
                                n = 60
                self._json(200, read_log_tail(n))
            elif path == "/api/profile/sessions":
                name = ""
                if "?" in self.path:
                    for kv in self.path.split("?", 1)[1].split("&"):
                        if kv.startswith("name="):
                            name = unquote(kv[5:])
                self._json(200, list_sessions(name, cfg_holder["cfg"]))
            elif path == "/api/ui":
                self._send(200, UI_HTML.replace("{{VER}}", __version__),
                       "text/html; charset=utf-8")
            else:
                self._json(404, {"ok": False, "error": "not found"})

        def _recv_bundle(self, cfg):
            """完整包是二进制上传：不能走 _read_body，否则流被当 json 读掉就没了。"""
            try:
                n = int(self.headers.get("Content-Length", "0") or "0")
            except Exception:
                n = 0
            if n <= 0:
                self._json(400, {"ok": False, "error": "没收到文件"})
                return
            if n > 512 * 1048576:
                self._json(413, {"ok": False,
                                 "error": "档案包超过 512 MB，请在源机器上精简后再传"})
                return
            fd, tmp = tempfile.mkstemp(prefix="dsh-upload-", suffix=".zip")
            try:
                with os.fdopen(fd, "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(1048576, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                r = import_bundle(tmp, cfg)
            except Exception as e:
                r = {"ok": False, "error": "接收上传失败：%s" % e}
            finally:
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            invalidate_state()
            self._json(200, r)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not self._same_site():
                self._json(403, {"ok": False, "error": "只接受面板本体的请求"})
                return
            if path == "/api/profile/import-bundle":
                self._recv_bundle(cfg_holder["cfg"])
                return
            body = self._read_body()
            cfg = cfg_holder["cfg"]
            if path == "/api/mode":
                mode = body.get("mode")
                if mode in ("exclusive", "coexist"):
                    cfg["mode"] = mode
                cfg["rememberMode"] = bool(body.get("remember"))
                save_config(cfg)
                invalidate_state()
                self._json(200, {"ok": True, "mode": cfg["mode"],
                                 "rememberMode": cfg["rememberMode"]})
            elif path == "/api/start":
                name = body.get("name")
                r = start_profile(name, cfg)
                if r.get("ok"):
                    attach_windows(wm, name, r)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/stop":
                name = body.get("name")
                r = stop_profile(name, cfg)
                if r.get("ok") and wm is not None:
                    wm.close(name)   # 进程都停了，窗口别再留着挂空页
                invalidate_state()
                self._json(200, r)
            elif path == "/api/switch":
                name = body.get("name")
                r = switch_to(name, cfg)
                if r.get("ok"):
                    if r.get("mode") == "exclusive" and wm is not None:
                        wm.close_others(name)
                    attach_windows(wm, name, r)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/create":
                r = create_profile(body.get("name"), body.get("label") or "", cfg,
                                   carry=body.get("carry") or "none",
                                   carry_from=body.get("carryFrom") or "")
                if r.get("ok") and body.get("switch"):
                    s = switch_to(r["name"], cfg)
                    r["switch"] = s
                    if s.get("ok"):
                        if s.get("mode") == "exclusive" and wm is not None:
                            wm.close_others(r["name"])
                        attach_windows(wm, r["name"], s)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/label":
                self._json(200, set_label(body.get("name"), body.get("label") or "", cfg))
            elif path == "/api/profile/delete":
                r = delete_profile(body.get("name"), cfg)
                if r.get("ok") and wm is not None:
                    wm.close(r.get("name"))   # 档案都没了，窗口别留着挂空页
                invalidate_state()
                self._json(200, r)
            elif path == "/api/settings":
                r = apply_settings(body, cfg)
                self._json(200, r)
            elif path == "/api/profile/snapshot":
                r = snapshot_profile(body.get("name"), cfg)
                if r.get("ok") and wm is not None:
                    wm.close(r.get("name"))
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/snapshots":
                self._json(200, list_snapshots(body.get("name"), cfg))
            elif path == "/api/profile/restore":
                r = restore_snapshot(body.get("name"), body.get("id"), cfg)
                if r.get("ok") and wm is not None:
                    wm.close(r.get("name"))
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/isolate":
                r = isolate_existing_profile(body.get("name"), cfg,
                                             bool(body.get("freshWorkspace")))
                if r.get("ok") and wm is not None:
                    wm.close(r.get("name"))   # 停过进程，窗口别挂空页
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/adopt":
                r = adopt_into_profile(body.get("name"), body.get("from") or "",
                                       body.get("what") or "all", cfg)
                if r.get("ok") and wm is not None:
                    wm.close(r.get("name"))
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/clear-history":
                r = clear_face_history(body.get("name"), cfg)
                if r.get("ok") and wm is not None:
                    wm.close(r.get("name"))
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/import":
                r = import_manifest(body.get("manifest") or body.get("data") or body, cfg)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/removed/restore":
                self._json(200, restore_removed(body.get("id"), cfg))
            elif path == "/api/removed/purge":
                self._json(200, purge_removed(body.get("id"), cfg))
            elif path == "/api/snapshots/prune":
                r = prune_snapshots(body.get("days"), cfg)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/kill-stray":
                self._json(200, kill_stray(body.get("name"), cfg))
            elif path == "/api/open-folder":
                self._json(200, open_folder(body.get("which") or "", cfg))
            elif path == "/api/profile/sessions/copy":
                r = copy_sessions(body.get("name"), body.get("ids") or [],
                                  body.get("to") or "", cfg)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/profile/sessions/remove":
                r = remove_sessions(body.get("name"), body.get("ids") or [], cfg)
                invalidate_state()
                self._json(200, r)
            elif path == "/api/port":
                name = body.get("name")
                try:
                    port = int(body.get("port"))
                except Exception:
                    self._json(400, {"ok": False, "error": "端口非法"})
                    return
                if name in cfg["profiles"]:
                    cfg["profiles"][name]["port"] = port
                    save_config(cfg)
                    invalidate_state()
                    self._json(200, {"ok": True})
                else:
                    self._json(404, {"ok": False, "error": "档案不存在"})
            elif path == "/api/dsh":
                for k in ("dshHome", "dshExe", "cliJs"):
                    if body.get(k):
                        cfg[k] = body[k]
                save_config(cfg)
                invalidate_state()
                self._json(200, {"ok": True, "dshHome": cfg["dshHome"],
                                 "dshExe": cfg["dshExe"], "cliJs": cfg["cliJs"]})
            elif path == "/api/rescan":
                used = set(v.get("port") for v in cfg["profiles"].values() if v.get("port"))
                used.add(cfg.get("switcherPort", 3400))
                for n in scan_profiles(cfg.get("dshHome", "")):
                    if n not in cfg["profiles"]:
                        p = suggest_port(exclude=used)
                        cfg["profiles"][n] = {"port": p}
                        if p:
                            used.add(p)
                save_config(cfg)
                invalidate_state()
                self._json(200, build_state(cfg))
            else:
                self._json(404, {"ok": False, "error": "not found"})

        def log_message(self, fmt, *args):
            # 精简日志，写文件（GUI 子系统下 stderr 会阻塞，不能写它）
            _log("[req] " + (fmt % args))

    return Handler


# --------------------------------------------------------------------------
# 资源占用（内存 / CPU / 会话数）与一键体检
# 内存和 CPU 全走 ctypes 直接问系统，不 spawn 子进程（面板每几秒刷一次，不能闪框）。
# CPU 百分比靠两次采样的差值：第一次只记基线，太快再采样就沿用上次的值。
# --------------------------------------------------------------------------

class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_CPU_SAMPLES = {}   # {pid: (累计 CPU 秒, 采样时刻)}
_CPU_LAST = {}      # {pid: 上次算出来的百分比}
_SESS_CACHE = {}    # {sessions 根目录: (时刻, 会话数)}


def _open_proc(pid):
    """只查信息的进程句柄，失败返回 None。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        return h or None
    except Exception:
        return None


def _close_proc(h):
    try:
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(ctypes.c_void_p(h))
    except Exception:
        pass


def _proc_mem_mb(pid):
    """进程工作集（MB），失败返回 None。"""
    h = _open_proc(pid)
    if not h:
        return None
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        mc = _PROCESS_MEMORY_COUNTERS()
        mc.cb = ctypes.sizeof(mc)
        if not psapi.GetProcessMemoryInfo(ctypes.c_void_p(h), ctypes.byref(mc), mc.cb):
            return None
        return round(mc.WorkingSetSize / 1048576.0, 1)
    except Exception:
        return None
    finally:
        _close_proc(h)


def _proc_cpu_seconds(pid):
    """进程累计 CPU 秒（内核 + 用户），失败返回 None。"""
    h = _open_proc(pid)
    if not h:
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        created, exited, kern, user = [ctypes.c_ulonglong() for _ in range(4)]
        ok = k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(created),
                                 ctypes.byref(exited), ctypes.byref(kern),
                                 ctypes.byref(user))
        if not ok:
            return None
        return (kern.value + user.value) / 1e7
    except Exception:
        return None
    finally:
        _close_proc(h)


def _proc_cpu_pct(pid):
    """两次采样之间的平均 CPU（%）。间隔不到 1 秒就沿用上次的结果。"""
    now = time.time()
    cur = _proc_cpu_seconds(pid)
    if cur is None:
        _CPU_SAMPLES.pop(pid, None)
        _CPU_LAST.pop(pid, None)
        return None
    prev = _CPU_SAMPLES.get(pid)
    if not prev:
        _CPU_SAMPLES[pid] = (cur, now)
        return None
    span = now - prev[1]
    if span < 1.0:
        return _CPU_LAST.get(pid)
    pct = round(max(0.0, (cur - prev[0]) / span * 100.0), 1)
    _CPU_SAMPLES[pid] = (cur, now)
    _CPU_LAST[pid] = pct
    return pct


def count_sessions(name, cfg):
    """这一面看得到的会话数（sessions/<工作区>/<会话>）。"""
    try:
        if _is_isolated(name, cfg):
            root = os.path.join(faces_root(cfg), name, "sessions")
        else:
            root = os.path.join(cfg.get("dshHome", ""), "sessions")
        if not root or not os.path.isdir(root):
            return 0
        hit = _SESS_CACHE.get(root)
        if hit and (time.time() - hit[0]) < 20:
            return hit[1]
        total = 0
        for ws in os.listdir(root):
            p = os.path.join(root, ws)
            if not os.path.isdir(p):
                continue
            try:
                for sid in os.listdir(p):
                    if os.path.isdir(os.path.join(p, sid)):
                        total += 1
            except OSError:
                pass
        _SESS_CACHE[root] = (time.time(), total)
        return total
    except Exception:
        return None


def _webview2_installed():
    try:
        import winreg
        cv = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        for sub in ("SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\" + cv,
                    "SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\" + cv):
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, sub) as k:
                        v, _ = winreg.QueryValueEx(k, "pv")
                    if v and v != "0.0.0.0":
                        return True
                except OSError:
                    pass
    except Exception:
        pass
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base and os.path.isdir(os.path.join(base, "Microsoft", "EdgeWebView", "Application")):
            return True
    return False


def run_doctor(cfg=None):
    """一键体检：路径 / 运行时 / 端口 / 磁盘，每条都给一句人话 + 修法。"""
    cfg = cfg or load_config()
    checks = []

    def add(ok, title, detail, fix="", optional=False):
        checks.append({"ok": bool(ok), "title": title, "detail": detail,
                       "fix": fix, "optional": optional})

    home = cfg.get("dshHome") or ""
    add(home and os.path.isdir(home), "DSH_HOME",
        home if home and os.path.isdir(home) else ("没找到：%s" % (home or "（没填）")),
        "到「设置 → DSH_HOME」指到 DeepSeek Harness 的数据目录（一般是 用户目录\\.dsh）")

    exe = cfg.get("dshExe") or ""
    add(exe and os.path.isfile(exe), "DSH 主程序",
        exe if exe and os.path.isfile(exe) else ("没找到：%s" % (exe or "（没填）")),
        "把「设置 → DSH 主程序」指到 DeepSeek Harness.exe")

    cli = cfg.get("cliJs") or ""
    # 真机装完后 cli.js 在 app.asar 里，磁盘上没有这个文件，靠主程序解析；
    # 这种路径不能按「文件存不存在」判，按「是不是 asar 内路径 + 主程序在」判。
    cli_ok = bool(cli) and (os.path.isfile(cli) or (".asar" in cli and bool(exe and os.path.isfile(exe))))
    cli_detail = cli + ("（在 app.asar 里，由主程序解析）" if ".asar" in cli else "") if cli_ok \
        else ("没找到：%s" % (cli or "（没填）"))
    add(cli_ok, "cli.js", cli_detail,
        "在 DSH 安装目录里找到 cli.js 填进设置；开通新面、导出配置都要它")

    node = shutil.which("node")
    add(node, "Node.js", node or "PATH 里没有 node",
        "装 Node.js 18+，并确认命令行里 `node -v` 能出版本号（cli.js 靠它跑）")

    wv = _webview2_installed()
    add(wv, "WebView2 运行时", "已安装" if wv else "没检测到",
        "装一次 Microsoft Edge WebView2 Runtime；缺它面板会退回浏览器显示")

    pnpm = shutil.which("pnpm")
    add(pnpm, "pnpm", pnpm or "没装（只在装插件时才要）",
        "npm i -g pnpm", optional=True)

    try:
        base = home if (home and os.path.isdir(home)) else (os.environ.get("SystemDrive", "C:") + "\\")
        free = shutil.disk_usage(base).free / (1024.0 ** 3)
        add(free >= 2.0, "磁盘剩余", "%.1f GB 可用" % free,
            "DSH 的插件和会话都长在盘上，留 2GB 以上比较稳")
    except Exception:
        add(False, "磁盘剩余", "读不到", "检查 DSH_HOME 所在盘是不是掉了")

    table = listen_table()
    ports, dup = {}, []
    for n, e in (cfg.get("profiles") or {}).items():
        p = e.get("port")
        if not p:
            continue
        if p in ports:
            dup.append("%s 和 %s 都配了 %d" % (ports[p], n, p))
        else:
            ports[p] = n
    add(not dup, "端口分配", "；".join(dup) if dup else "%d 个面各自独立" % len(ports),
        "在档案列表里改端口，两个面不能用同一个")

    sp = cfg.get("switcherPort", 3400)
    owner = table.get(sp)
    add((not owner) or owner == os.getpid(), "面板端口 %d" % sp,
        "自己占着，正常" if owner == os.getpid() else
        ("被 PID %s 占着" % owner if owner else "空闲"),
        "面板端口被别的程序占了就把 switcherPort 换一个")

    bad = len([c for c in checks if not c["ok"] and not c["optional"]])
    return {"ok": True, "checks": checks, "bad": bad}


_EXPORT_KIND = "dsh-switcher-profile"


def export_manifest(name, cfg=None):
    """一个面的配置清单（只带配置，不含任何会话/数据）。"""
    cfg = cfg or load_config()
    ent = (cfg.get("profiles") or {}).get(name)
    if not ent:
        return {"ok": False, "error": "档案不存在"}
    app = profile_app(name, cfg)
    man = {
        "kind": _EXPORT_KIND,
        "version": 1,
        "exportedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "profile": {
            "name": name,
            "label": ent.get("label", ""),
            "port": ent.get("port"),
            "isolated": bool(app != "desktop" and _is_isolated(name, cfg)),
        },
        "app": app,
    }
    return {"ok": True, "manifest": man}


def export_manifest_file(name, cfg=None):
    """导出成 json 文件（优先落 Downloads，落不了就落临时目录）。"""
    r = export_manifest(name, cfg)
    if not r.get("ok"):
        return r
    out = os.path.join(os.path.expanduser("~"), "Downloads")
    if not os.path.isdir(out):
        out = os.environ.get("TEMP") or os.getcwd()
    fn = os.path.join(out, "dsh-profile-%s-%s.json" % (name, time.strftime("%Y%m%d-%H%M%S")))
    try:
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(r["manifest"], f, ensure_ascii=False, indent=2)
    except Exception as e:
        return {"ok": False, "error": "写文件失败: %s" % e}
    return {"ok": True, "path": fn, "manifest": r["manifest"]}


def import_manifest(data, cfg=None):
    """按清单在本机重建这一面：只建配置，一个字节的数据都不搬。"""
    cfg = cfg or load_config()
    if not isinstance(data, dict) or data.get("kind") != _EXPORT_KIND:
        return {"ok": False, "error": "这不是切换台导出的档案清单"}
    ent = data.get("profile") or {}
    name = str(ent.get("name") or "").strip().lower()
    if not _PROFILE_NAME_RE.match(name) or name == DESKTOP_PROFILE:
        return {"ok": False, "error": "清单里的档案名不合法"}
    target = os.path.join(cfg.get("dshHome", ""), "profiles", name)
    if name in cfg.get("profiles", {}) or os.path.exists(target):
        return {"ok": False, "error": "本机已经有叫 %s 的面了" % name}
    r = create_profile(name, ent.get("label") or "", cfg, carry="none")
    if not r.get("ok"):
        return r
    r["label"] = ent.get("label") or ""
    want = ent.get("port")
    used = set([cfg.get("switcherPort", 3400)])
    used |= set(v.get("port") for v in cfg["profiles"].values() if v.get("port"))
    if isinstance(want, int) and want > 0 and want not in used and not port_open(want):
        cfg["profiles"][name]["port"] = want
        save_config(cfg)
        r["port"] = want
        r["portNote"] = "沿用了清单里的端口 %d" % want
    else:
        r["portNote"] = "端口用本机分配的 %s" % (cfg["profiles"][name].get("port") or "（没分到）")
    invalidate_state()
    r["ok"] = True
    return r


# --------------------------------------------------------------------------
# 回收站（faces/.removed）/ 快照占用 / 完整包导出 / 残留进程
# 这里所有操作都只碰「这一面自己的目录」和 faces 下的 .removed/.snapshots，
# 共用区（$DSH_HOME/sessions 等）一个字节都不动。
# --------------------------------------------------------------------------

REMOVED_DIRNAME = ".removed"
_BUNDLE_SKIP = {".git", "node_modules", ".cache", ".tmp", "__pycache__"}


def _human_mb(mb):
    if mb is None:
        return "-"
    if mb >= 1024:
        return "%.1f G" % (mb / 1024.0)
    if mb >= 1:
        return "%.0f M" % mb
    return "%.0f K" % max(1, mb * 1024)


def _path_mb(path):
    """目录/文件占多少 MB；读不到的按 0 算，不因为一个坏文件整条失败。"""
    if os.path.isfile(path):
        return _file_size(path) / 1048576.0
    total = 0
    for dirpath, _dirs, fns in os.walk(path):
        for fn in fns:
            total += _file_size(os.path.join(dirpath, fn))
    return total / 1048576.0


def _removed_face_name(fn):
    """从归档名里猜回它原本属于哪一面：<name>-20261223-231500 / <name>-before-restore-..."""
    m = re.match(r"^(.+?)-(?:before-restore-)?\d{8}-\d{6}(?:-\d+)?$", fn)
    return m.group(1) if m else fn


def _removed_root(cfg):
    return os.path.join(faces_root(cfg), REMOVED_DIRNAME)


def list_removed(cfg=None):
    """回收站清单：清历史 / 删面 / 回滚前的数据全在这儿，顺手算总占用。"""
    cfg = cfg or load_config()
    root = _removed_root(cfg)
    items, total = [], 0.0
    if os.path.isdir(root):
        for fn in sorted(os.listdir(root), reverse=True):
            p = os.path.join(root, fn)
            try:
                st = os.stat(p)
            except Exception:
                continue
            mb = _path_mb(p)
            total += mb
            items.append({"id": fn, "dir": os.path.isdir(p),
                          "mb": round(mb, 1), "size": _human_mb(mb),
                          "time": time.strftime("%Y-%m-%d %H:%M:%S",
                                                time.localtime(st.st_mtime)),
                          "face": _removed_face_name(fn)})
    return {"ok": True, "items": items, "totalMb": round(total, 1),
            "total": _human_mb(total), "root": root}


def _safe_removed_path(rid, cfg):
    """只允许操作 faces/.removed 的直接子项，挡住 .. 穿越和空名。"""
    root = os.path.normpath(_removed_root(cfg))
    p = os.path.normpath(os.path.join(root, rid or ""))
    if not p or p == root or not p.startswith(root + os.sep):
        return None
    return p if os.path.exists(p) else None


def restore_removed(rid, cfg=None):
    """把归档项搬回 faces/<原来那一面>。目标面还在用就不动，让人自己决定。"""
    cfg = cfg or load_config()
    p = _safe_removed_path(rid, cfg)
    if not p:
        return {"ok": False, "error": "找不到这条归档（刷新一下）"}
    base = os.path.basename(p)
    if re.search(r"-sessions-\d{8}-\d{6}$", base):
        return {"ok": False,
                "error": "这是「会话清理」的归档，不是整面数据；要找回得手动把里面的会话目录搬回去"}
    name = _removed_face_name(base)
    if not re.match(r"^[A-Za-z0-9_-]{1,40}$", name or ""):
        return {"ok": False, "error": "归档名看不出属于哪一面，直接删或手动搬更稳"}
    dst = os.path.join(faces_root(cfg), name)
    if os.path.exists(dst):
        return {"ok": False,
                "error": "「%s」这个面现在还在用，不能直接盖回去；想找回旧数据请用快照回滚" % name}
    try:
        os.makedirs(faces_root(cfg), exist_ok=True)
        shutil.move(p, dst)
    except Exception as e:
        return {"ok": False, "error": "恢复失败：%s" % e}
    invalidate_state()
    _log("回收站：%s 已恢复到 %s" % (rid, dst))
    return {"ok": True, "name": name, "path": dst}


def purge_removed(rid, cfg=None):
    """彻底删掉一条归档（不可恢复，前端要二次确认）。"""
    cfg = cfg or load_config()
    p = _safe_removed_path(rid, cfg)
    if not p:
        return {"ok": False, "error": "找不到这条归档（刷新一下）"}
    try:
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    except Exception as e:
        return {"ok": False, "error": "删不掉（可能被占用）：%s" % e}
    _log("回收站：已彻底删除 %s" % rid)
    return {"ok": True, "id": rid}


def snapshot_stats(cfg=None):
    """每面快照份数与占用 + 全局合计，免得闷声吃掉几个 G。"""
    cfg = cfg or load_config()
    root = snapshots_root(cfg)
    per, total = {}, 0.0
    if os.path.isdir(root):
        for fn in os.listdir(root):
            if not fn.endswith(".zip"):
                continue
            mb = _file_size(os.path.join(root, fn)) / 1048576.0
            total += mb
            name = _removed_face_name(fn[:-4])
            e = per.setdefault(name, {"name": name, "count": 0, "mb": 0.0})
            e["count"] += 1
            e["mb"] += mb
    rows = [{"name": e["name"], "count": e["count"], "mb": round(e["mb"], 1),
             "size": _human_mb(e["mb"])} for e in (per[k] for k in sorted(per))]
    return {"ok": True, "rows": rows, "totalMb": round(total, 1),
            "total": _human_mb(total), "root": root}


# --------------------------------------------------------------------------
# 第 22 节：动手之前把数字摊开 + 回收站到期提醒 + 每面一个颜色 + DPI 感知
# --------------------------------------------------------------------------

BIN_HINT_MB = 2048.0      # 回收站超过这么多就提醒
BIN_HINT_DAYS = 30        # 或者最老的一项超过这么多天
_BIN_CACHE = {"t": 0.0, "key": "", "data": None}


def _dir_mb_capped(path, cap_mb):
    """算目录占用，到上限就停：回收站可能很大，不必每次都全量走一遍。"""
    if os.path.isfile(path):
        return _file_size(path) / 1048576.0
    total, cap = 0.0, max(1.0, cap_mb) * 1048576.0
    for dirpath, _dirs, fns in os.walk(path):
        for fn in fns:
            total += _file_size(os.path.join(dirpath, fn))
        if total >= cap:
            break
    return total / 1048576.0


def bin_hint(cfg=None):
    """回收站攒得太大或太久了，就在选择页提一句（60 秒内只算一次）。"""
    cfg = cfg or load_config()
    root = _removed_root(cfg)
    if (_BIN_CACHE["data"] is not None and _BIN_CACHE["key"] == root
            and (time.time() - _BIN_CACHE["t"]) < 60):
        return _BIN_CACHE["data"]
    n, total, oldest = 0, 0.0, 0.0
    if os.path.isdir(root):
        for fn in os.listdir(root):
            p = os.path.join(root, fn)
            try:
                st = os.stat(p)
            except Exception:
                continue
            n += 1
            total += _dir_mb_capped(p, BIN_HINT_MB - total)
            if oldest <= 0 or st.st_mtime < oldest:
                oldest = st.st_mtime
    days = int((time.time() - oldest) // 86400) if oldest > 0 else 0
    big, old = (total >= BIN_HINT_MB), (days >= BIN_HINT_DAYS)
    if n and big and old:
        text = "回收站有 %d 项、约 %s，最老一份已经 %d 天 —— 点这里去清理" % (
            n, _human_mb(total), days)
    elif n and big:
        text = "回收站占了约 %s（%d 项）—— 点这里去清理" % (_human_mb(total), n)
    elif n and old:
        text = "回收站最老一份已经 %d 天了（%d 项）—— 点这里去清理" % (days, n)
    else:
        text = ""
    data = {"on": bool(text), "text": text, "count": n,
            "mb": round(total, 1), "size": _human_mb(total), "days": days}
    _BIN_CACHE["t"], _BIN_CACHE["key"], _BIN_CACHE["data"] = time.time(), root, data
    return data


_FACE_COLORS = ["#4aa3ff", "#3fb950", "#d29922", "#a371f7", "#f778ba",
                "#39c5cf", "#ff8c42", "#8b949e", "#79c0ff", "#56d364",
                "#b392f0", "#e3b341"]


def face_color(name):
    """每面一个固定配色：按名字算，改名/重启都不变。"""
    return _FACE_COLORS[sum(ord(c) for c in (name or "")) % len(_FACE_COLORS)]


def _count_session_dirs(root):
    """数会话：按 <工作区>/<会话> 两级目录数，和 list_sessions 一个口径。"""
    n = 0
    if not root or not os.path.isdir(root):
        return 0
    try:
        wss = os.listdir(root)
    except OSError:
        return 0
    for ws in wss:
        wsp = os.path.join(root, ws)
        if not os.path.isdir(wsp):
            continue
        try:
            n += len([x for x in os.listdir(wsp)
                      if os.path.isdir(os.path.join(wsp, x))])
        except OSError:
            pass
    return n


def preview_clear(name, cfg=None):
    """清历史之前先把「会清掉什么」摊开：多少个会话、占多大。"""
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if not _is_isolated(name, cfg):
        return {"ok": False, "error": "这一面还在和别人共用历史；先点「隔离」再来清"}
    base = os.path.join(faces_root(cfg), name)
    sess = os.path.join(base, "sessions")
    mb = _path_mb(sess)
    for sub in (os.path.join("storages", "workspace.json"),
                os.path.join("storages", "session_projcache")):
        p = os.path.join(base, sub)
        if os.path.exists(p):
            mb += _path_mb(p)
    return {"ok": True, "name": name, "sessions": _count_session_dirs(sess),
            "mb": round(mb, 1), "size": _human_mb(mb),
            "snapAuto": bool(cfg.get("snapEnabled", True))}


def _zip_session_ids(path):
    """从快照 zip 里数出它包含哪些会话（sessions/<工作区>/<会话>/…）。"""
    ids = set()
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                parts = n.split("/")
                if len(parts) >= 4 and parts[0] == "sessions":
                    ids.add(parts[2])
    except Exception:
        return None
    return ids


def preview_restore(name, sid, cfg=None):
    """回滚前先算清：存档里有几个会话、当前有几个、哪些会被换下来。

    回滚 = 整份数据换成存档里的，所以「存档之后新开的会话」会离开当前目录，
    但会被完整挪进 faces/.removed，不是删掉。
    """
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if not _is_isolated(name, cfg):
        return {"ok": False, "error": "只有隔离过的面才谈得上回滚"}
    path = os.path.join(snapshots_root(cfg), "%s.zip" % (sid or ""))
    if not (sid or "").startswith(name + "-") or not os.path.isfile(path):
        return {"ok": False, "error": "找不到这个存档"}
    snap_ids = _zip_session_ids(path)
    if snap_ids is None:
        return {"ok": False, "error": "这个存档读不动（zip 可能坏了）"}
    base = os.path.join(faces_root(cfg), name)
    cur_root = os.path.join(base, "sessions")
    cur = []
    if os.path.isdir(cur_root):
        try:
            for ws in os.listdir(cur_root):
                wsp = os.path.join(cur_root, ws)
                if not os.path.isdir(wsp):
                    continue
                for sid_ in os.listdir(wsp):
                    p = os.path.join(wsp, sid_)
                    if os.path.isdir(p):
                        cur.append((sid_, p))
        except OSError:
            pass
    cur_ids = set(x[0] for x in cur)
    lost = [(_session_title(p) or i[:8]) for i, p in cur if i not in snap_ids]
    return {"ok": True, "name": name, "id": sid,
            "at": time.strftime("%Y-%m-%d %H:%M:%S",
                                time.localtime(os.stat(path).st_mtime)),
            "mb": round(os.path.getsize(path) / 1048576.0, 1),
            "curSessions": len(cur_ids), "snapSessions": len(snap_ids),
            "keep": len(cur_ids & snap_ids), "lost": len(lost),
            "back": len(snap_ids - cur_ids),
            "lostTitles": lost[:5]}


def preview_delete(name, cfg=None):
    """删面前摊数字：这一面自己有几个会话、占多大。

    删的是档案目录，这一面的数据整份归档进回收站（不是删掉）；共用区不碰。
    """
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if name == DESKTOP_PROFILE:
        return {"ok": False, "error": "desktop 由 DSH 桌面端自己管，不能在切换台里删"}
    base = os.path.join(faces_root(cfg), name)
    iso = _is_isolated(name, cfg)
    mb = _path_mb(base)
    return {"ok": True, "name": name, "isolated": iso,
            "sessions": (_count_session_dirs(os.path.join(base, "sessions"))
                         if iso else 0),
            "mb": round(mb, 1), "size": _human_mb(mb),
            "hasData": os.path.isdir(base)}


def _enable_dpi_awareness():
    """高分屏文字别发虚：Per-Monitor V2 优先，老系统退回系统级；失败就算了。"""
    if os.name != "nt":
        return False
    try:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        return True
    except Exception:
        return False


def _query_arg(path, key):
    """从 ?a=1&b=2 里取一个值（面板地址可能还带 native=1）。"""
    if "?" not in (path or ""):
        return ""
    for kv in path.split("?", 1)[1].split("&"):
        if kv.startswith(key + "="):
            return unquote(kv[len(key) + 1:])
    return ""


def prune_snapshots(days, cfg=None):
    """按修改时间清掉 N 天前的快照。days<=0 不干活，防手滑一次清空。"""
    cfg = cfg or load_config()
    try:
        days = int(days)
    except Exception:
        return {"ok": False, "error": "天数要填数字"}
    if days <= 0:
        return {"ok": False, "error": "天数要大于 0"}
    root = snapshots_root(cfg)
    if not os.path.isdir(root):
        return {"ok": True, "removed": 0, "freed": "0 K"}
    cutoff = time.time() - days * 86400
    n, freed = 0, 0.0
    for fn in os.listdir(root):
        if not fn.endswith(".zip"):
            continue
        p = os.path.join(root, fn)
        try:
            st = os.stat(p)
        except Exception:
            continue
        if st.st_mtime >= cutoff:
            continue
        mb = st.st_size / 1048576.0
        try:
            os.remove(p)
            n += 1
            freed += mb
        except Exception as e:
            _log("清理快照 %s 失败: %s" % (fn, e))
    if n:
        _log("清理了 %d 份 %d 天前的快照，腾出 %s" % (n, days, _human_mb(freed)))
    return {"ok": True, "removed": n, "freed": _human_mb(freed)}


def export_bundle(name, cfg=None, with_workspace=False):
    """导出一面的完整副本（zip）：档案配置 + 这一面自己的会话/存储，可选连工作区。

    只打包这一面的目录；共用区不动。node_modules/.git 之类默认跳过。
    """
    cfg = cfg or load_config()
    if not name or name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在（先重新扫描）"}
    if profile_app(name, cfg) == "desktop":
        return {"ok": False, "error": "desktop 由 DSH 桌面端自己管，不在切换台里打包"}
    parts = []
    prof = os.path.join(cfg.get("dshHome", ""), "profiles", name)
    if os.path.isdir(prof):
        parts.append((prof, "profile/"))
    data = os.path.join(faces_root(cfg), name)
    if os.path.isdir(data):
        parts.append((data, "face/"))
    ws = face_workspace_dir(name, cfg)
    if with_workspace and os.path.isdir(ws):
        parts.append((ws, "workspace/"))
    if not parts:
        return {"ok": False, "error": "这一面还没有可打包的目录（先启动一次）"}
    out = os.path.join(os.path.expanduser("~"), "Downloads")
    if not os.path.isdir(out):
        out = os.environ.get("TEMP") or os.getcwd()
    fn = os.path.join(out, "dsh-face-%s-%s.zip" % (name, time.strftime("%Y%m%d-%H%M%S")))
    files, mb = 0, 0.0
    ent = cfg["profiles"].get(name) or {}
    try:
        with zipfile.ZipFile(fn, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.writestr("manifest.json", json.dumps({
                "kind": "dsh-switcher-bundle", "version": 1,
                "name": name, "label": ent.get("label", ""),
                "port": ent.get("port"), "isolated": bool(_is_isolated(name, cfg)),
                "withWorkspace": bool(with_workspace),
                "exportedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            }, ensure_ascii=False))
            for src_dir, prefix in parts:
                for dirpath, dirs, fns in os.walk(src_dir):
                    dirs[:] = [d for d in dirs if d not in _BUNDLE_SKIP]
                    for fn_ in fns:
                        fp = os.path.join(dirpath, fn_)
                        rel = os.path.relpath(fp, src_dir).replace("\\", "/")
                        try:
                            z.write(_lp(fp), prefix + rel)
                            files += 1
                            mb += _file_size(fp) / 1048576.0
                        except Exception:
                            continue
    except Exception as e:
        return {"ok": False, "error": "打包失败：%s" % e}
    _log("已导出 %s 完整副本：%d 个文件，约 %s" % (name, files, _human_mb(mb)))
    return {"ok": True, "path": fn, "files": files, "size": _human_mb(mb)}


def _profile_of_cmdline(cl):
    """从命令行里取出 --profile 的值；没有就返回空串。"""
    toks = (cl or "").split()
    for i, tok in enumerate(toks):
        if tok == "--profile" and i + 1 < len(toks):
            return toks[i + 1]
        if tok.startswith("--profile="):
            return tok.split("=", 1)[1]
    return ""


def _stray_map(cfg):
    """一次扫完全部命令行，给每一面算出「进程还活着，但这一面已经算停了」的 PID。

    只认 --profile 精确匹配的主进程；runner.js / subprocess-local 子进程不算。
    网页应用只要端口还在听，就算正常在跑，不当残留。
    """
    out = {}
    if os.name != "nt":
        return out
    try:
        allp = _cmdlines_of("DeepSeek Harness.exe")
    except Exception:
        return out
    by = {}
    for pid, cl in allp.items():
        if "runner.js" in cl or "subprocess-local" in cl:
            continue
        nm = _profile_of_cmdline(cl)
        if nm:
            by.setdefault(nm, []).append(pid)
    for name in cfg.get("profiles", {}):
        pids = by.get(name) or []
        if not pids:
            continue
        app = profile_app(name, cfg)
        if app == "desktop":
            continue
        port = (cfg["profiles"].get(name) or {}).get("port") or 0
        if app == "web" and port and port_open(port):
            continue          # 端口在听，正常在跑
        out[name] = {"stray": True, "pids": sorted(pids)[:5]}
    return out


def kill_stray(name, cfg=None):
    """结束上面探到的残留进程（只认精确匹配 --profile 的那些 PID）。"""
    cfg = cfg or load_config()
    info = _stray_map(cfg).get(name) or {}
    if not info.get("stray"):
        return {"ok": False, "error": "没探到残留进程（可能已经自己退了）"}
    ok, bad = [], []
    for pid in info.get("pids") or []:
        try:
            r = _run_quiet(["taskkill", "/PID", str(pid), "/T", "/F"],
                           encoding="gbk", errors="ignore")
            (ok if r.returncode == 0 else bad).append(pid)
        except Exception:
            bad.append(pid)
    invalidate_state()
    _log("结束 %s 的残留进程：成功 %s%s"
         % (name, ok or "无", ("；失败 " + str(bad)) if bad else ""))
    return {"ok": bool(ok), "killed": ok, "failed": bad,
            "error": "" if ok else "进程结束不掉（可能没权限或已经退出）"}


# --------------------------------------------------------------------------
# 日志 / 目录 / 完整包导入 / 会话可见与搬迁
# 排查用的东西集中在这儿：日志尾部、常用目录、整面包导入、会话清单与搬移。
# 会话搬移只认「已隔离」的面：共用区的会话一挪就会连累别的面，一律不做。
# --------------------------------------------------------------------------

LOG_READ_LIMIT = 400


_RE_TOKEN_IN_LOG = re.compile(r"token=[A-Za-z0-9_\-]{6,}")


def read_log_tail(lines=60, name="switcher"):
    """日志尾部（默认 60 行）：从文件尾倒着读最后 200KB，别把几十兆整个读进来。

    返回给面板/剪贴板的 token 一律打码：开源之后大家会把日志贴到 issue 里，
    本机访问 token 不该跟着跑出去（文件本身不动，面板自己开地址照样能用）。
    """
    p = logpath(name)
    if not os.path.isfile(p):
        return {"ok": True, "lines": [], "path": p, "mb": 0}
    try:
        lines = max(1, min(LOG_READ_LIMIT, int(lines)))
    except Exception:
        lines = 60
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            back = min(size, 200000)
            f.seek(size - back)
            data = f.read().decode("utf-8", "ignore")
        arr = [x for x in data.splitlines() if x.strip()]
        if back < size and arr:
            arr = arr[1:]          # 第一行多半被截断，扔掉
        arr = [_RE_TOKEN_IN_LOG.sub("token=***", x) for x in arr[-lines:]]
        return {"ok": True, "lines": arr, "path": p,
                "mb": round(size / 1048576.0, 1)}
    except Exception as e:
        return {"ok": False, "error": "读日志失败：%s" % e}


def _open_dir(path):
    if not path or not os.path.isdir(path):
        return False
    try:
        os.startfile(path)         # type: ignore[attr-defined]
        return True
    except Exception as e:
        _log("打开目录失败 %s: %s" % (path, e))
        return False


def open_folder(which, cfg=None):
    """面板上常用的几个目录，一把打开（省得记路径）。"""
    cfg = cfg or load_config()
    targets = {
        "logs": os.path.join(CONFIG_DIR, "logs"),
        "faces": faces_root(cfg),
        "removed": _removed_root(cfg),
        "snapshots": snapshots_root(cfg),
        "home": cfg.get("dshHome", ""),
        "downloads": os.path.join(os.path.expanduser("~"), "Downloads"),
    }
    p = targets.get(which) or ""
    if not _open_dir(p):
        return {"ok": False, "error": "这个目录还不存在：%s" % (p or which)}
    return {"ok": True, "path": p}


@_op("导入档案包")
def import_bundle(zip_path, cfg=None):
    """导入完整包（export_bundle 的产物）：整面恢复，不做任何合并。

    先解到临时目录，确认没问题再分别搬到 faces/<面>、profiles/<面>；
    目标已存在就拒绝，绝不覆盖正在用的那一面。
    """
    cfg = cfg or load_config()
    if not zip_path or not os.path.isfile(zip_path):
        return {"ok": False, "error": "没收到文件"}
    if not zipfile.is_zipfile(zip_path):
        return {"ok": False, "error": "这不是一个 zip 包"}
    try:
        with zipfile.ZipFile(zip_path) as z:
            man = json.loads(z.read("manifest.json").decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": "包里没有能读的 manifest.json：%s" % e}
    if man.get("kind") != "dsh-switcher-bundle":
        return {"ok": False, "error": "这不是切换台导出的完整包"}
    name = str(man.get("name") or "").strip().lower()
    if not _PROFILE_NAME_RE.match(name or "") or name == DESKTOP_PROFILE:
        return {"ok": False, "error": "包里的档案名不合法"}
    if name in cfg.get("profiles", {}):
        return {"ok": False, "error": "本机已经有叫 %s 的面了，先删掉或改名再导入" % name}
    faces_dir = os.path.join(faces_root(cfg), name)
    prof_dir = os.path.join(cfg.get("dshHome", ""), "profiles", name)
    if os.path.exists(faces_dir) or os.path.exists(prof_dir):
        return {"ok": False, "error": "磁盘上已经有 %s 的目录，先挪走再导入" % name}
    tmp = os.path.join(os.environ.get("TEMP") or ".",
                       "dsh-bundle-in-" + time.strftime("%Y%m%d-%H%M%S"))
    try:
        os.makedirs(tmp, exist_ok=True)
        with zipfile.ZipFile(zip_path) as z:
            _safe_extract(z, tmp)
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": "解包失败：%s" % e}
    moved = []
    try:
        for sub, dst in (("face", faces_dir), ("profile", prof_dir),
                         ("workspace", face_workspace_dir(name, cfg))):
            s = os.path.join(tmp, sub)
            if not os.path.isdir(s):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(_lp(s), _lp(dst))
            moved.append(sub)
    except Exception as e:
        return {"ok": False,
                "error": "落盘失败（已解出来的部分留在 %s，没删）：%s" % (tmp, e)}
    shutil.rmtree(tmp, ignore_errors=True)
    if not moved:
        return {"ok": False, "error": "包里没有 face/ 或 profile/，不是完整包"}
    cfg["profiles"][name] = {"port": None, "label": man.get("label") or ""}
    used = set([cfg.get("switcherPort", 3400)])
    used |= set(v.get("port") for v in cfg["profiles"].values() if v.get("port"))
    want = man.get("port")
    if isinstance(want, int) and want > 0 and want not in used and not port_open(want):
        cfg["profiles"][name]["port"] = want
        note = "沿用了包里的端口 %d" % want
    else:
        p = suggest_port(exclude=used)
        cfg["profiles"][name]["port"] = p
        note = "端口用本机分配的 %s" % (p or "（没分到）")
    save_config(cfg)
    invalidate_state()
    _log("已导入完整包 %s（%s）：%s" % (name, note, "、".join(moved)))
    return {"ok": True, "name": name, "label": man.get("label") or "",
            "parts": moved, "port": cfg["profiles"][name]["port"], "portNote": note}


def _sessions_root(name, cfg):
    """这一面看得到的会话根：隔离面看 faces/<面>/sessions，没隔离看共用区。"""
    if _is_isolated(name, cfg):
        return os.path.join(faces_root(cfg), name, "sessions")
    return os.path.join(cfg.get("dshHome", ""), "sessions")


def _session_text(obj):
    """从一条会话记录里抠出能当标题的文字（只认用户说的话）。"""
    if not isinstance(obj, dict):
        return ""
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
    role = msg.get("role") or obj.get("role")
    if role and role != "user":
        return ""
    c = msg.get("content")
    if c is None:
        c = msg.get("text")
    if c is None:
        c = obj.get("content") or obj.get("text")
    if isinstance(c, str):
        return c.strip()
    if isinstance(c, list):
        for part in c:
            if isinstance(part, dict):
                t = part.get("text") or part.get("content")
                if isinstance(t, str) and t.strip():
                    return t.strip()
            elif isinstance(part, str) and part.strip():
                return part.strip()
    return ""


_TITLE_CACHE = {}


def _session_title(path):
    """会话标题：优先首条用户消息，读前 12 行就够；读不到就空着。"""
    hit = _TITLE_CACHE.get(path)
    if hit and (time.time() - hit[0]) < 30:
        return hit[1]
    title = ""
    for fn in ("chat.jsonl", "messages.jsonl", "history.jsonl", "session.jsonl"):
        fp = os.path.join(path, fn)
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                for _ in range(12):
                    line = f.readline()
                    if not line:
                        break
                    if not line.strip():
                        continue
                    try:
                        t = _session_text(json.loads(line))
                    except Exception:
                        continue
                    if t:
                        title = t
                        break
        except Exception:
            pass
        if title:
            break
    title = title[:60]
    _TITLE_CACHE[path] = (time.time(), title)
    return title


def list_sessions(name, cfg=None):
    """这一面有哪些会话：目录 + 时间 + 首条用户消息摘要。"""
    cfg = cfg or load_config()
    if name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在"}
    iso = _is_isolated(name, cfg)
    root = _sessions_root(name, cfg)
    out = []
    if root and os.path.isdir(root):
        try:
            wss = os.listdir(root)
        except OSError:
            wss = []
        for ws in wss:
            wsp = os.path.join(root, ws)
            if not os.path.isdir(wsp):
                continue
            try:
                sids = os.listdir(wsp)
            except OSError:
                continue
            for sid in sids:
                sp = os.path.join(wsp, sid)
                if not os.path.isdir(sp):
                    continue
                try:
                    st = os.stat(sp)
                except OSError:
                    continue
                out.append({"id": sid, "ws": ws, "title": _session_title(sp),
                            "ts": int(st.st_mtime),
                            "time": time.strftime("%Y-%m-%d %H:%M",
                                                  time.localtime(st.st_mtime))})
    out.sort(key=lambda x: x["ts"], reverse=True)
    return {"ok": True, "shared": not iso, "root": root,
            "total": len(out), "sessions": out[:150]}


def _find_session(root, sid):
    """在工作区那一层里找到某个会话目录：返回 (工作区名, 会话目录) 或 None。"""
    if not root or not os.path.isdir(root):
        return None
    try:
        wss = os.listdir(root)
    except OSError:
        return None
    for ws in wss:
        p = os.path.join(root, ws, sid)
        if os.path.isdir(p):
            return ws, p
    return None


def copy_sessions(name, ids, to_name, cfg=None):
    """把这一面的某些会话复制到另一面：源面一个字节都不动，目标面已有的跳过。"""
    cfg = cfg or load_config()
    prof = cfg.get("profiles", {})
    if name not in prof or to_name not in prof:
        return {"ok": False, "error": "源或目标档案不存在"}
    if not ids:
        return {"ok": False, "error": "没选中会话"}
    if not _is_isolated(name, cfg):
        return {"ok": False,
                "error": "「%s」没隔离，它的会话在共用区；先给这一面做隔离再搬" % name}
    if not _is_isolated(to_name, cfg):
        return {"ok": False,
                "error": "「%s」没隔离，搬过去会和别的面混在一起；先给目标面做隔离" % to_name}
    src_root = _sessions_root(name, cfg)
    dst_root = _sessions_root(to_name, cfg)
    done, skip = 0, 0
    for sid in ids[:200]:
        found = _find_session(src_root, sid)
        if not found:
            skip += 1
            continue
        ws, sp = found
        dst = os.path.join(dst_root, ws, sid)
        if os.path.exists(dst):
            skip += 1                    # 目标面已有同 id 会话，不覆盖
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copytree(_lp(sp), _lp(dst))
            done += 1
        except Exception as e:
            _log("复制会话 %s 失败: %s" % (sid, e))
            skip += 1
    invalidate_state()
    _log("会话复制 %s → %s：成功 %d，跳过 %d" % (name, to_name, done, skip))
    return {"ok": done > 0, "copied": done, "skipped": skip,
            "error": "" if done else "没有会话被复制（目标面可能已经有了）"}


def remove_sessions(name, ids, cfg=None):
    """把这一面的某些会话挪进回收站（faces/.removed/…），不直接删。

    只对已隔离的面开放：共用区的会话一挪就影响别的面。
    """
    cfg = cfg or load_config()
    if name not in cfg.get("profiles", {}):
        return {"ok": False, "error": "档案不存在"}
    if not ids:
        return {"ok": False, "error": "没选中会话"}
    if not _is_isolated(name, cfg):
        return {"ok": False,
                "error": "「%s」没隔离，会话在共用区里，挪走会连累别的面；先做隔离" % name}
    root = _sessions_root(name, cfg)
    dst_root = os.path.join(_removed_root(cfg),
                            "%s-sessions-%s" % (name, time.strftime("%Y%m%d-%H%M%S")))
    moved = 0
    for sid in ids[:200]:
        found = _find_session(root, sid)
        if not found:
            continue
        ws, sp = found
        try:
            os.makedirs(os.path.join(dst_root, ws), exist_ok=True)
            shutil.move(_lp(sp), _lp(os.path.join(dst_root, ws, sid)))
            moved += 1
        except Exception as e:
            _log("挪走会话 %s 失败: %s" % (sid, e))
    invalidate_state()
    _log("会话清理 %s：挪走 %d 个到 %s" % (name, moved, dst_root))
    return {"ok": moved > 0, "moved": moved, "to": dst_root,
            "error": "" if moved else "一个都没挪动（可能已经被挪走过了）"}


# --------------------------------------------------------------------------
# 控制台 UI
# --------------------------------------------------------------------------

UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DSH 多档案切换台</title>
<style>
  :root {
    --bg:#0f1419; --panel:#1a212b; --panel2:#222b36; --line:#2c3644;
    --text:#dfe6ef; --muted:#8a98a8; --accent:#4aa3ff; --ok:#3fb950;
    --warn:#d29922; --err:#f85149; --radius:10px;
  }
  * { box-sizing:border-box; }
  html, body { height:100%; }
  body { margin:0; font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif;
         background:radial-gradient(1200px 600px at 50% -10%, #1b2634 0%, var(--bg) 60%);
         color:var(--text); min-height:100vh; }
  .wrap { max-width:1000px; margin:0 auto; padding:32px 24px 60px;
          min-height:100vh; display:flex; flex-direction:column; justify-content:center; }
  .head { display:flex; align-items:flex-start; justify-content:space-between;
          gap:16px; flex-wrap:wrap; margin-bottom:16px; }
  h1 { font-size:22px; margin:0 0 6px; }
  .sub { color:var(--muted); font-size:13px; }
  .card { background:var(--panel); border:1px solid var(--line);
          border-radius:var(--radius); padding:22px; margin-bottom:18px;
          box-shadow:0 8px 30px rgba(0,0,0,.25); }
  .row { display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
  .grow { flex:1; }
  button { font-family:inherit; cursor:pointer; border:1px solid var(--line);
           background:var(--panel2); color:var(--text); padding:9px 16px;
           border-radius:8px; font-size:14px; transition:.15s; }
  button:hover:not(:disabled) { border-color:var(--accent); }
  button:disabled { opacity:.45; cursor:default; }
  button.primary { background:var(--accent); color:#fff; border-color:var(--accent); }
  button.primary:hover:not(:disabled) { filter:brightness(1.1); }
  button.danger { background:transparent; color:var(--err); border-color:#5a2a2a; }
  button.danger:hover:not(:disabled) { background:#2a1616; }
  button.ghost { background:transparent; color:var(--muted); font-size:12.5px; padding:7px 11px; }
  input { font-family:inherit; background:var(--bg); color:var(--text);
          border:1px solid var(--line); border-radius:8px; padding:8px 11px;
          font-size:14px; width:100%; }
  .badge { display:inline-block; padding:3px 9px; border-radius:20px;
           font-size:12px; font-weight:600; white-space:nowrap; }
  .badge.run { background:rgba(63,185,80,.15); color:var(--ok); }
  .badge.idle { background:rgba(138,152,168,.15); color:var(--muted); }
  .badge.start { background:rgba(210,153,34,.15); color:var(--warn); }
  .badge.web { background:rgba(74,163,255,.15); color:var(--accent); }
  .badge.head { background:rgba(138,152,168,.15); color:var(--muted); }
  .badge + .badge { margin-left:6px; }
  .profile { display:flex; align-items:center; gap:12px; padding:14px 12px;
             border-bottom:1px solid var(--line); flex-wrap:wrap; border-radius:8px; }
  .profile:last-child { border-bottom:none; }
  .profile.on { background:rgba(74,163,255,.08); box-shadow:inset 2px 0 0 var(--accent); }
  .profile .pname::before { content:""; display:inline-block; width:8px; height:8px;
                             border-radius:50%; margin-right:7px; vertical-align:middle;
                             background:var(--pc, #8b949e); }
  .pname { font-weight:600; min-width:120px; }
  .pname .cur { margin-left:8px; font-size:11px; font-weight:600; color:var(--accent);
                border:1px solid rgba(74,163,255,.4); border-radius:20px; padding:1px 7px; }
  .pstat { min-width:132px; }
  .pport { display:flex; align-items:center; gap:6px; }
  .pport input { width:84px; }
  .pact { display:flex; gap:8px; flex-wrap:wrap; margin-left:auto; }
  .modebtns { display:flex; gap:16px; margin:12px 0 16px; }
  .modebtn { flex:1; text-align:center; padding:28px 20px; border-radius:var(--radius);
             border:1px solid var(--line); background:var(--panel2); cursor:pointer;
             transition:.15s; user-select:none; }
  .modebtn:hover { border-color:var(--accent); transform:translateY(-2px);
                   box-shadow:0 10px 26px rgba(0,0,0,.3); }
  .modebtn .t { font-size:17px; font-weight:700; margin-bottom:8px; }
  .modebtn .d { font-size:12.5px; color:var(--muted); line-height:1.6; }
  /* 模式选择页：整页背景图，卡片按原尺寸（字一个不少）停在下沿——
     图里两个人都在中上部，卡片只占底部一条，谁的脸都挡不着 */
  body.picking { background:#0b0f14 url("/assets/picker-bg.jpg") center top / cover no-repeat fixed; }
  body.picking::before { content:""; position:fixed; inset:0; z-index:1; pointer-events:none;
                         background:linear-gradient(180deg, rgba(8,11,16,.06) 0%,
                                    rgba(8,11,16,.28) 50%, rgba(8,11,16,.90) 100%); }
  body.picking .wrap { position:relative; z-index:2; max-width:1000px; min-height:100vh;
                       padding:0 24px 24px; display:flex; flex-direction:column;
                       justify-content:flex-end; }
  /* 选择页顶部只留右上角的按钮（设置 / 复制地址），标题让给背景图 */
  body.picking .head { position:fixed; top:0; left:0; right:0; z-index:5; margin:0;
                       padding:14px 20px; justify-content:flex-end; }
  body.picking .head > div:first-child { display:none; }
  body.picking .head button { background:rgba(12,17,24,.72); color:#dfe6ef;
                              border-color:rgba(120,160,220,.35);
                              backdrop-filter:blur(8px); }
  body.picking #picker { background:rgba(15,20,27,.94); backdrop-filter:blur(8px) saturate(110%);
                         box-shadow:0 24px 70px rgba(0,0,0,.6); }
  body.picking #picker .modebtn:hover { background:rgba(40,52,68,.75); }
  /* 设置抽屉：右上角齿轮打开，主面板和选择页都能开 */
  .scrim { position:fixed; inset:0; background:rgba(0,0,0,.55); z-index:8; }
  .drawer { position:fixed; top:0; right:0; width:min(600px, 94vw); height:100vh;
            overflow:auto; padding:20px 18px 60px; background:#0c1118;
            border-left:1px solid rgba(120,160,220,.18); z-index:9;
            box-shadow:-24px 0 60px rgba(0,0,0,.55); }
  .drawer .card { margin-bottom:14px; }
  .drawer .card:last-child { margin-bottom:0; }
  .pres { font-size:11.5px; color:var(--muted); white-space:nowrap; }
  .chk { padding:8px 10px; border-radius:8px; margin-bottom:6px;
         background:rgba(255,255,255,.03); border-left:3px solid #2a3542; }
  .chk.ok { border-left-color:#3fb950; }
  .chk.bad { border-left-color:#f85149; }
  .chk.opt { border-left-color:#d29922; }
  .chk-t { font-size:13px; font-weight:600; }
  .chk-d { font-size:12.5px; color:var(--muted); word-break:break-all; }
  .chk-f { font-size:12.5px; color:var(--warn); margin-top:2px; }
  .drawer code { font-size:12px; word-break:break-all; }
  .stray { font-size:11.5px; color:var(--warn); }
  .stray button { margin-left:6px; }
  .binrow { display:flex; align-items:center; gap:8px; padding:7px 0;
            border-bottom:1px solid var(--line); }
  .binrow:last-child { border-bottom:none; }
  .bad-input { border-color:var(--err) !important; box-shadow:0 0 0 1px rgba(248,81,73,.45); }
  .docbar { position:fixed; top:64px; left:50%; transform:translateX(-50%); z-index:6;
            background:rgba(58,42,10,.94); border:1px solid rgba(210,153,34,.55);
            color:#efd699; font-size:12.5px; padding:8px 15px; border-radius:20px;
            cursor:pointer; box-shadow:0 10px 26px rgba(0,0,0,.45); }
  .docbar b { color:#ffd166; }
  .docbar.errbar { background:rgba(64,16,16,.96); border-color:rgba(248,81,73,.55);
                   color:#ffb3ae; top:14px; max-width:min(880px,92vw); }
  .binhint { margin-top:10px; font-size:12px; color:#efd699; cursor:pointer;
             background:rgba(58,42,10,.72); border:1px solid rgba(210,153,34,.45);
             border-radius:8px; padding:8px 12px; }
  .logbox { max-height:230px; overflow:auto; background:#080c11; margin:0;
            border:1px solid var(--line); border-radius:8px; padding:10px;
            font-size:11.5px; line-height:1.55; white-space:pre-wrap;
            word-break:break-all; color:#9fb0c4; }
  .sesslist { max-height:240px; overflow:auto; border:1px solid var(--line);
              border-radius:8px; }
  .sessrow { display:flex; align-items:flex-start; gap:8px; padding:7px 9px;
             border-bottom:1px solid var(--line); cursor:pointer; }
  .sessrow:last-child { border-bottom:none; }
  .sessrow:hover { background:rgba(120,160,220,.06); }
  .sess-t { display:block; font-size:12.5px; }
  .check { display:flex; align-items:center; gap:8px; color:var(--muted);
           font-size:14px; user-select:none; }
  .check input { width:auto; }
  .msg { padding:11px 13px; border-radius:8px; font-size:13px; margin-top:14px;
         min-height:20px; }
  .msg.ok { background:rgba(63,185,80,.12); color:var(--ok); }
  .msg.err { background:rgba(248,81,73,.12); color:var(--err); }
  .msg.warn { background:rgba(210,153,34,.12); color:var(--warn); }
  .msg a { color:inherit; }
  .muted { color:var(--muted); font-size:12px; }
  .toggle { display:inline-flex; border:1px solid var(--line); border-radius:8px; overflow:hidden; }
  .toggle button { border:none; border-radius:0; padding:8px 16px; }
  .toggle button.on { background:var(--accent); color:#fff; }
  .hidden { display:none; }
  .settings details summary { cursor:pointer; color:var(--muted); font-size:13px; }
  .settings .f { margin-top:12px; }
  .settings label { display:block; font-size:12px; color:var(--muted); margin-bottom:4px; }
  label.fl { display:block; font-size:12px; color:var(--muted); margin-bottom:4px; }
</style>
</head>
<body>
<div id="scrim" class="scrim hidden" onclick="toggleDrawer(false)"></div>
<div id="docBar" class="docbar hidden" onclick="openDoctor()">体检发现 <b id="docBarN">0</b> 项问题，点这里看修法</div>
<div id="cfgBar" class="docbar errbar hidden" onclick="this.classList.add('hidden')"><b>配置有问题</b>　<span id="cfgBarT"></span>　（点一下收起）</div>
<div class="wrap">
  <div class="head">
    <div>
      <h1>DSH 多档案切换台<span style="font-size:12px;font-weight:400;color:#8a8f98;margin-left:8px;vertical-align:middle;">v{{VER}}</span></h1>
      <div class="sub">工作 / 养鱼，双系统双空间 · 独占二选一，共存全都要 · 每个档案一个独立窗口</div>
    </div>
    <div class="row" style="gap:8px;">
      <button class="ghost" id="gear" onclick="toggleDrawer(true)">⚙ 设置</button>
      <button class="ghost" id="copyBtn" title="复制本面板地址">复制面板地址</button>
    </div>
  </div>

  <!-- 模式选择页 -->
  <div id="picker" class="card hidden">
    <div style="font-size:15px;font-weight:600;margin-bottom:4px;">先选个模式</div>
    <div class="muted" style="margin-bottom:6px;">两个通道，想清楚你要哪种生活。</div>
    <div class="modebtns">
      <div class="modebtn" data-mode="exclusive">
        <div class="t">独占 · 二选一</div>
        <div class="d">一次只保活一个档案。切换 = 关掉当前档案的窗口 → 起目标 → 换成它的窗口，等效重启换 profile。省资源。</div>
      </div>
      <div class="modebtn" data-mode="coexist">
        <div class="t">共存 · 双开全都要</div>
        <div class="d">多档案同时在跑、各开各的窗口。切换 = 确保目标在跑 → 聚焦它的窗口，其它不动。工作生活全都要。</div>
      </div>
    </div>
    <label class="check"><input type="checkbox" id="remember"> 记住我的选择（下次不再问）</label>
    <div class="muted" style="font-size:11.5px;margin-top:6px;">键盘：按 1 独占 · 按 2 共存</div>
    <div class="msg" id="pickerMsg"></div>
    <div class="muted" id="pickerLast" style="font-size:12px;margin-top:10px;"></div>
    <div class="binhint hidden" id="binHint" onclick="openBinCard()"></div>
  </div>

  <!-- 只有一面时的引导卡 -->
  <div id="onboard" class="card hidden">
    <div style="font-size:16px;font-weight:700;margin-bottom:6px;">你这里只有一面</div>
    <div class="muted" style="margin-bottom:14px;">
      另一面是全新的：空会话、空工作区、空记忆，插件你自己慢慢装 —— 那才是真正属于你开出来的那一面。
      <br>登录与凭据仍和这一面共用（同一个 DSH 账号），其余互不相干。
      <br>官方桌面端（desktop）由 DSH 自己管，不算第二面。
    </div>
    <div class="row" style="align-items:flex-end;">
      <div class="grow"><label class="fl">现在这一面叫什么</label><input id="obOldLabel" placeholder="工作"></div>
      <div class="grow"><label class="fl">新的一面档案名（小写英文/数字/-_）</label><input id="obNewName" placeholder="fish"></div>
      <div class="grow"><label class="fl">新的一面显示名</label><input id="obNewLabel" placeholder="养鱼"></div>
    </div>
    <div class="row" style="margin-top:14px;align-items:center;">
      <label class="fl" style="margin:0 12px 0 0;">新的一面要带过去</label>
      <label class="check"><input type="radio" name="obCarry" value="none" checked> 什么都不带</label>
      <label class="check"><input type="radio" name="obCarry" value="sessions"> 只带会话历史</label>
      <label class="check"><input type="radio" name="obCarry" value="plugins"> 只带插件配置</label>
      <label class="check"><input type="radio" name="obCarry" value="all"> 全带</label>
    </div>
    <div class="muted" style="margin-top:8px;">
      「带」都是复制一份：原来那一面的会话、配置、文件一个都不动。
      带会话会继续用同一个工作区（文件不复制）；带插件的话，新的一面首次启动要装包。
    </div>
    <div class="row" style="margin-top:14px;">
      <button class="primary" onclick="createSide()">开通并切过去</button>
      <button class="ghost" onclick="skipOnboard()">先不折腾，进面板</button>
    </div>
    <div class="msg" id="obMsg"></div>
  </div>

  <!-- 主面板 -->
  <div id="panel" class="hidden">
    <div class="card">
      <div class="row">
        <div class="grow">
          <div style="font-size:13px;color:var(--muted);margin-bottom:6px;">当前通道</div>
          <div class="toggle">
            <button id="mExcl" onclick="setMode('exclusive')">独占</button>
            <button id="mCoex" onclick="setMode('coexist')">共存</button>
          </div>
        </div>
        <label class="check"><input type="checkbox" id="remember2"> 记住选择</label>
      </div>
      <div class="muted" style="margin-top:10px;">
        当前所在：<b id="activeName">（未切换）</b><span id="hint"></span>
        <span id="lastSwitch" style="margin-left:12px;"></span>
      </div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:6px;">
        <div style="font-weight:600;">档案列表</div>
        <button class="ghost" onclick="rescan()">重新扫描</button>
      </div>
      <div class="muted" style="margin-bottom:8px;">状态由端口实探；档案若自己钉死了端口，启动后会自动校正。</div>
      <div id="profiles"></div>
      <div class="msg" id="msg"></div>
    </div>

  </div>

</div>

    <div id="drawer" class="drawer hidden">
      <div class="row" style="justify-content:space-between;margin-bottom:14px;">
        <div style="font-size:16px;font-weight:700;">设置</div>
        <button class="ghost" onclick="toggleDrawer(false)">关闭</button>
      </div>
    <div class="card">
      <div style="font-weight:600;margin-bottom:6px;">从别的面带数据过来</div>
      <div class="muted" style="margin-bottom:8px;">
        复制一份到目标面：源面的会话、配置、文件都不动；目标面已有的内容不覆盖
        （会话按目录跳过、插件按 id 跳过）。带会话要求目标面已经隔离。
      </div>
      <div class="row" style="align-items:flex-end;">
        <div class="grow"><label class="fl">来源</label><select id="adoptFrom"></select></div>
        <div class="grow"><label class="fl">目标</label><select id="adoptTo"></select></div>
        <label class="check"><input type="checkbox" id="adoptSess" checked> 会话</label>
        <label class="check"><input type="checkbox" id="adoptPlug"> 插件配置</label>
        <button class="primary" onclick="doAdopt()">复制过去</button>
      </div>
      <div class="msg" id="adoptMsg"></div>
    </div>

    <div class="card">
      <div style="font-weight:600;margin-bottom:6px;">快照与回滚</div>
      <div class="muted" style="margin-bottom:8px;">
        给这一面拍个存档（只打包它自己的会话与存储，共用区不碰）。不满意一键回到那个时间点，
        回滚前的数据会自动备份到 faces/.removed。每面最多留 10 份。
      </div>
      <div class="row" style="align-items:flex-end;">
        <div class="grow"><label class="fl">档案</label><select id="snapName" onchange="loadSnaps()"></select></div>
        <button class="primary" onclick="doSnap()">打快照</button>
        <div class="grow"><label class="fl">存档</label><select id="snapList"></select></div>
        <button class="ghost" onclick="askRestore(this)">回滚</button>
      </div>
      <div class="row" style="margin-top:8px;align-items:flex-end;">
        <div class="grow"><label class="fl">每面保留份数</label>
          <input id="snapKeep" type="number" min="1" max="50"></div>
        <button class="ghost" onclick="saveSnapKeep(this)">保存份数</button>
        <div class="grow"><label class="fl">清理多少天前的</label>
          <input id="pruneDays" type="number" min="1" value="30"></div>
        <button class="ghost" onclick="askPrune(this)">清理旧快照</button>
      </div>
      <div class="muted" id="snapTotal" style="margin-top:8px;font-size:12px;"></div>
      <div class="msg" id="snapMsg"></div>
    </div>

    <div class="card">
      <div style="font-weight:600;margin-bottom:6px;">热键 · 快照 · 启动</div>
      <div class="row" style="margin-top:6px;">
        <label class="check"><input type="checkbox" id="hkEnabled"> 启用全局热键</label>
        <label class="check"><input type="checkbox" id="hkSlots"> Alt+1~9 直接切第 N 面</label>
        <label class="check"><input type="checkbox" id="snapEnabled"> 启用快照</label>
        <label class="check"><input type="checkbox" id="snapBeforeSwitch"> 切换前自动给离开的面拍一份</label>
        <label class="check"><input type="checkbox" id="autoStart"> 开机自启</label>
        <label class="check"><input type="checkbox" id="rememberLast"> 启动后回到上次那一面</label>
      </div>
      <div class="row" style="margin-top:10px;align-items:flex-end;">
        <div class="grow"><label class="fl">切换热键</label>
          <input id="hkToggle" placeholder="Alt+Q" readonly></div>
        <button class="ghost" onclick="captureHotkey(this)">点我按组合键</button>
        <button class="primary" onclick="savePrefs()">保存</button>
      </div>
      <div class="muted" style="margin-top:6px;">
        写法：必须带修饰键，Alt / Ctrl / Shift / Win 可组合，键可以是字母、数字或 F1~F24，
        比如 <b>Alt+Q</b>、<b>Ctrl+Alt+K</b>、<b>Ctrl+Shift+F2</b>。
        热键是全局的（在别的窗口里也能按）；如果某个键被输入法或别的软件占了，保存后会显示「未注册」，换一个即可。
        托盘图标左键开面板，右键可切面或退出。
      </div>
      <div class="msg" id="prefMsg"></div>
    </div>

    <div class="card settings">
      <details>
        <summary>设置（DSH 路径，一般自动探测，改坏了可还原）</summary>
        <div class="f"><label>DSH_HOME</label><input id="setHome"></div>
        <div class="f"><label>DeepSeek Harness.exe</label><input id="setExe"></div>
        <div class="f"><label>cli.js</label><input id="setCli"></div>
        <div class="row" style="margin-top:10px;">
          <button onclick="saveSettings()">保存设置</button>
          <span class="muted" id="setMsg"></span>
        </div>
      </details>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:6px;">
        <div style="font-weight:600;">这一面有哪些会话</div>
        <button class="ghost" onclick="loadSess(true)">刷新</button>
      </div>
      <div class="row" style="gap:8px;margin-bottom:8px;align-items:flex-end;">
        <div class="grow"><label class="fl">看哪一面</label>
          <select id="sessName" onchange="loadSess(true)"></select></div>
        <button class="ghost" onclick="sessAll(true)">全选</button>
        <button class="ghost" onclick="sessAll(false)">清空</button>
      </div>
      <div class="muted" id="sessInfo" style="font-size:12px;margin-bottom:6px;">-</div>
      <div id="sessList" class="sesslist"></div>
      <div class="row" style="gap:8px;margin-top:8px;align-items:flex-end;">
        <div class="grow"><label class="fl">复制到哪一面</label><select id="sessTo"></select></div>
        <button class="ghost" onclick="sessCopy(this)">复制过去</button>
        <button class="danger" onclick="sessRemove(this)">移进回收站</button>
      </div>
      <div class="msg" id="sessMsg"></div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:6px;">
        <div style="font-weight:600;">最近日志</div>
        <div class="row" style="gap:6px;">
          <button class="ghost" onclick="loadLog(60)">刷新</button>
          <button class="ghost" onclick="copyLog(this)">复制</button>
          <button class="ghost" onclick="openFolder('logs')">打开目录</button>
        </div>
      </div>
      <div class="muted" id="logPath" style="font-size:11.5px;margin-bottom:6px;">-</div>
      <pre id="logBox" class="logbox"></pre>
      <div class="row" style="gap:8px;margin-top:8px;">
        <button class="ghost" onclick="openFolder('faces')">打开 faces</button>
        <button class="ghost" onclick="openFolder('removed')">打开回收站</button>
        <button class="ghost" onclick="openFolder('snapshots')">打开快照</button>
        <button class="ghost" onclick="openFolder('downloads')">打开下载</button>
      </div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:6px;">
        <div style="font-weight:600;">回收站（faces/.removed）</div>
        <button class="ghost" onclick="loadBin()">刷新</button>
      </div>
      <div class="muted" style="font-size:12.5px;margin-bottom:8px;">
        清历史、删面、回滚前的数据都先挪到这里，一个字节都没删。恢复只能搬回「现在没在用」的那一面。
      </div>
      <div class="muted" id="binTotal" style="font-size:12px;margin-bottom:6px;">-</div>
      <div id="binList"></div>
      <div class="msg" id="binMsg"></div>
    </div>

    <div class="card">
      <div style="font-weight:600;margin-bottom:6px;">一键体检</div>
      <div class="muted" style="font-size:12.5px;margin-bottom:10px;">
        CLI 路径、Node、WebView2、pnpm、端口、磁盘一次过一遍；有问题的直接给一句人话和修法。</div>
      <div class="row"><button class="primary" onclick="runDoctor(this)">跑一遍体检</button></div>
      <div id="docList" style="margin-top:10px;"></div>
    </div>

    <div class="card">
      <div style="font-weight:600;margin-bottom:6px;">导出 / 导入档案清单</div>
      <div class="muted" style="font-size:12.5px;margin-bottom:10px;">
        只搬这一面的配置（名字、备注、端口、是否隔离），不含会话和数据；换机器或给别人时用。</div>
      <div class="row" style="gap:8px;">
        <select id="expName" style="min-width:150px;"></select>
        <button onclick="doExport(this)">导出 json</button>
        <label class="ghost" style="padding:8px 12px;border-radius:8px;cursor:pointer;
                                    border:1px solid rgba(120,160,220,.28);">
          导入 json
          <input type="file" accept=".json,application/json" style="display:none" onchange="doImport(this)">
        </label>
      </div>
      <div class="row" style="gap:10px;margin-top:10px;">
        <label class="check"><input type="checkbox" id="bundleWs"> 连工作区文件一起打包</label>
        <button onclick="doBundle(this)">导出完整包 zip</button>
      </div>
      <div class="row" style="gap:10px;margin-top:8px;">
        <label class="ghost" style="padding:8px 12px;border-radius:8px;cursor:pointer;
               border:1px solid rgba(120,160,220,.28);font-size:13px;">
          导入完整包 zip
          <input type="file" accept=".zip,application/zip" style="display:none"
                 onchange="doImportBundle(this)">
        </label>
        <span class="muted" style="font-size:12px;align-self:center;">
          同名面还在的话会被拒绝，不会覆盖</span>
      </div>
      <div class="muted" style="font-size:12px;margin-top:6px;">
        完整包 = 这一面的档案配置 + 会话/存储（勾上连工作区），换机器解压或直接导入都能用；
        node_modules / .git 之类会跳过。</div>
      <div id="expMsg" class="msg hidden"></div>
    </div>
    </div><!-- /drawer -->

<script>
let state = null;
let busy = false;
// 是否跑在原生窗口里（后端 create_window 时带上 native=1）
const NATIVE = /(?:^|[?&])native=1(?:&|$)/.test(location.search);
// 本次打开是否已经选过模式。「记住」只决定下次打开要不要再问，
// 不能拿它当「本次能不能进主面板」的依据，否则不勾记住就永远卡在选择页。
let picked = false;
// 单面引导：用户点过「先不折腾」后本次不再拦着，直接看面板
let onboardSkip = false;
let obFilled = false;

function $(id){ return document.getElementById(id); }
function labelOf(name){
  const p = ((state && state.profiles) || []).find(x=>x.name===name);
  return p ? (p.label || p.name) : name;
}
function labelHtml(p){
  const l = escapeHtml(p.label || p.name);
  return (p.label && p.label !== p.name)
    ? l + ' <span class="muted">(' + escapeHtml(p.name) + ')</span>' : l;
}
function escapeHtml(s){ return String(s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

function show(msg, cls){
  const el = $('msg');
  el.className = 'msg ' + (cls||'');
  el.textContent = msg || '';
}

function isoBadge(p){
  if(p.app==='desktop') return '';
  return p.isolated ? '<span class="badge web">独立</span>'
                    : '<span class="badge head">历史共用</span>';
}

function badge(p){
  if(p.running && p.healthy) return '<span class="badge run">运行中</span>';
  if(p.running) return '<span class="badge start">无响应</span>';
  return '<span class="badge idle">未运行</span>';
}

function appBadge(a){
  if(a==='web') return '<span class="badge web">网页</span>';
  if(a==='headless') return '<span class="badge head">无头</span>';
  return '<span class="badge idle">'+ escapeHtml(a||'未知') +'</span>';
}

function renderProfiles(){
  const box = $('profiles');
  if(!state.profiles.length){ box.innerHTML = '<div class="muted">没有发现任何档案。</div>'; return; }
  box.innerHTML = state.profiles.map(p=>{
    const cur = p.name === state.active;
    const n = escapeHtml(p.name);
    return `
    <div class="profile${cur?' on':''}" style="--pc:${p.color || '#8b949e'}">
      <div class="pname">${labelHtml(p)}${cur?'<span class="cur">当前</span>':''}</div>
      <div class="pstat">${badge(p)} ${appBadge(p.app)} ${isoBadge(p)}</div>
      <div class="pres">${resLine(p)}</div>
      ${(p.strayPids && p.strayPids.length) ? `<div class="stray">
         残留进程 ${p.strayPids.join(', ')}（端口没开但进程还活着）
         <button class="ghost" onclick="killStray('${n}',this)">结束它</button></div>` : ''}
      <div class="pport">
        <input value="${p.port||''}" onchange="setPort('${n}', this.value)" aria-label="端口">
        <span class="muted">端口</span>
      </div>
      <div class="pact">
        ${state.mode==='coexist'?`<button onclick="act('start','${n}',this)">启动</button>`:''}
        <button class="danger" onclick="act('stop','${n}',this)"${p.running?'':' disabled'}>停止</button>
        <button class="primary" onclick="act('switch','${n}',this)">${cur?'聚焦窗口':'切换到此'}</button>
        ${p.app==='desktop'?'':(p.isolated
          ? `<button class="ghost" onclick="askClear('${n}',this)">清历史</button>`
          : `<button class="ghost" onclick="askIsolate('${n}',this)">隔离</button>`)}
        ${p.app==='desktop'?'':`<button class="ghost" onclick="askDelete('${n}',this)">删除</button>`}
      </div>
    </div>`;
  }).join('');
}

function render(){
  const cfg = state;
  // 只有一面（desktop 不算第二面）时，先引导「开通另一面」——对单面用户来说
  // 独占/共存这个二选一毫无意义，先问他有没有第二面。
  const managed = (cfg.profiles || []).filter(p=>p.app!=='desktop');
  const needOnboard = managed.length <= 1 && !onboardSkip;
  // 选择页只在「没勾记住 且 本次还没选过」时出现；选过就必须进主面板。
  const needPicker = !needOnboard && !cfg.rememberMode && !picked;
  $('onboard').classList.toggle('hidden', !needOnboard);
  $('picker').classList.toggle('hidden', !needPicker);
  syncCfgBar(cfg.configState);
  syncBinHint(cfg);
  document.body.classList.toggle('picking', needPicker);   // 选择页才铺背景图
  $('panel').classList.toggle('hidden', needOnboard || needPicker);
  if(needOnboard){ fillOnboard(managed); return; }
  if(needPicker){ $('remember').checked = !!cfg.rememberMode;
                  $('pickerLast').textContent = lastSwitchText(); return; }
  $('mExcl').classList.toggle('on', cfg.mode==='exclusive');
  $('mCoex').classList.toggle('on', cfg.mode==='coexist');
  $('remember2').checked = !!cfg.rememberMode;
  $('activeName').textContent = cfg.active ? labelOf(cfg.active) : '（未切换）';
  $('lastSwitch').textContent = lastSwitchText();
  $('hint').textContent = cfg.mode==='exclusive'
    ? ' · 独占：切换会停掉其它档案' : ' · 共存：切换不动其它档案';
  renderProfiles();
  fillAdopt();
  fillSnap();
  fillPrefs();
  fillExport();
  if(document.activeElement !== $('setHome')) $('setHome').value = cfg.dshHome || '';
  if(document.activeElement !== $('setExe')) $('setExe').value = cfg.dshExe || '';
  if(document.activeElement !== $('setCli')) $('setCli').value = cfg.cliJs || '';
}

async function fetchState(){
  const r = await fetch('/api/state', {cache:'no-store'});
  return await r.json();
}

async function refresh(){
  state = await fetchState();
  render();
}

// 静默轮询：在终端里起停过档案，这里也能跟上。
// 自己在操作、或在改输入框时跳过，免得吞掉焦点、打断操作。
async function poll(){
  if(busy || !state) return;
  if(!$('picker').classList.contains('hidden')) return;
  const ae = document.activeElement;
  if(ae && ae.closest && ae.closest('#profiles, .settings, #drawer')) return;
  try{ state = await fetchState(); render(); }catch(e){}
}

async function api(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body||{})});
  return r.json();
}
async function apiGet(path){
  const r = await fetch(path, {cache:'no-store'});
  return r.json();
}

// 单面引导
function fillOnboard(managed){
  if(obFilled) return;
  obFilled = true;
  const cur = managed[0];
  $('obOldLabel').value = cur ? (cur.label || cur.name) : '工作';
  // 现有那面叫 work 就建议 fish，其余建议 work（只是个能改的默认值）
  const guess = (cur && cur.name === 'work') ? 'fish' : 'work';
  $('obNewName').value = guess;
  $('obNewLabel').value = guess === 'work' ? '工作' : '养鱼';
}

async function createSide(){
  if(busy) return;
  const managed = (state.profiles || []).filter(p=>p.app!=='desktop');
  const oldName = managed.length ? managed[0].name : 'desktop';
  const oldLabel = $('obOldLabel').value.trim();
  const name = $('obNewName').value.trim().toLowerCase();
  const label = $('obNewLabel').value.trim();
  const box = $('obMsg');
  if(!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(name)){
    box.className = 'msg err';
    box.textContent = '档案名只能用小写字母/数字/-_，1~32 位';
    return;
  }
  busy = true;
  box.className = 'msg';
  const t0 = Date.now();
  const paint = ()=>{
    const s = Math.round((Date.now() - t0)/1000);
    box.textContent = '正在开通 ' + name + ' · ' + s + 's · 写档案 → 带数据 → 隔离 → 启动 → 等端口';
  };
  paint();
  const timer = setInterval(paint, 500);
  try{
    if(oldLabel) await api('/api/profile/label', {name: oldName, label: oldLabel});
    const carryEl = document.querySelector('input[name="obCarry"]:checked');
    const carry = carryEl ? carryEl.value : 'none';
    const r = await api('/api/profile/create',
                        {name, label: label || name, switch: true, carry,
                         carryFrom: oldName});
    if(!r.ok){
      box.className = 'msg err';
      box.textContent = '开通失败：' + (r.error || '未知错误');
      return;
    }
    onboardSkip = true;
    picked = true;
    await refresh();
    const s = r.switch || {};
    let txt = s.opened ? ('已开通 ' + labelOf(r.name) + '，新窗口已打开')
                       : ('已开通 ' + labelOf(r.name) + '（点「切换到此」开窗口）');
    txt += r.isolated ? '；这一面有自己的独立会话与存储'
                      : '；注意：隔离没生效，这一面仍和别的面共用历史';
    const c = r.carried || {};
    if(c.sessions) txt += '；已带过去 ' + c.sessions + ' 个会话（复制，原件没动）';
    if(c.plugins) txt += '；插件配置已带过去，首次启动会装包';
    if(r.workspace) txt += '；默认工作区：' + r.workspace;
    else if(c.sessions) txt += '；沿用同一个工作区（文件不复制）';
    show(txt, r.isolated ? 'ok' : 'warn');
  }catch(e){
    box.className = 'msg err';
    box.textContent = '开通失败：' + e;
  }finally{
    clearInterval(timer);
    busy = false;
  }
}

function skipOnboard(){
  onboardSkip = true;
  picked = true;   // 跳过引导 = 认可当前模式，别再拿模式选择页拦一次
  render();
}

// 模式选择
document.querySelectorAll('.modebtn').forEach(el=>{
  el.addEventListener('click', async ()=>{
    const mode = el.dataset.mode;
    const remember = $('remember').checked;
    await api('/api/mode', {mode, remember});
    picked = true;  // 本次已选：无论勾不勾「记住」，都要进主面板
    $('pickerMsg').className = 'msg ok';
    $('pickerMsg').textContent = '已选择：' + (mode==='exclusive'?'独占':'共存') + (remember?'（已记住）':'');
    await refresh();
    show('当前通道：' + (mode==='exclusive'?'独占':'共存'), 'ok');
  });
});

function setMode(mode){
  if(busy) return;
  api('/api/mode', {mode, remember: $('remember2').checked}).then(refresh);
}

// 启动/切换最长要等 20 秒：每秒把当前阶段和已等秒数报出来，别让人干等。
function startProg(verb, name){
  const t0 = Date.now();
  let stop = false;
  const tick = async ()=>{
    if(stop) return;
    const secs = Math.round((Date.now() - t0)/1000);
    let phase = '';
    try{
      const s = await (await fetch('/api/state', {cache:'no-store'})).json();
      const p = (s.profiles||[]).find(x=>x.name===name);
      phase = (p && p.phase) || '';
    }catch(e){}
    if(stop) return;
    show(verb + ' ' + name + ' · ' + secs + 's' + (phase ? ' · ' + phase : ''), '');
    setTimeout(tick, 1000);
  };
  tick();
  return ()=>{ stop = true; };
}

async function act(kind, name, btn){
  if(busy) return;
  busy = true;
  const label = kind==='start'?'启动':kind==='stop'?'停止':'切换';
  if(btn && btn.closest('.profile')){
    btn.closest('.profile').querySelectorAll('button').forEach(b=>b.disabled=true);
  }
  const stopProg = startProg(label, name);
  try{
    const r = await api('/api/'+kind, {name});
    if(!r.ok){
      const box = $('msg');
      if(box){
        box.className = 'msg err';
        box.innerHTML = escapeHtml(label + '失败：' + (r.error || '未知错误')) +
          (r.hint ? '<div class="muted" style="margin-top:4px;">' + escapeHtml(r.hint) + '</div>' : '') +
          (r.altPort ? '<div style="margin-top:6px;"><button class="primary" onclick="useAltPort(\''
             + name + '\', ' + r.altPort + ', \'' + kind + '\', this)">改用端口 '
             + r.altPort + '</button></div>' : '');
        loadLogInto(box, 4);        // 顺手把日志最后几行摊出来，不用再去翻文件
      }else{
        show(label + '失败：' + (r.error || '未知错误'), 'err');
      }
      return;
    }
    if(kind==='switch' && r.app==='desktop'){
      show('已切换到 ' + name + '：已在 DSH 桌面端窗口打开（再点一次可聚焦）', 'ok');
      return;
    }
    if(kind==='switch' && r.opened){
      show('已切换到 ' + name + '，独立窗口已打开', 'ok');
      return;
    }
    if(kind==='switch' && r.url && r.warn){
      // token 拿不到/失效：不静默跳到鉴权页，明确说明并留手动入口
      show(r.warn + ' ', 'warn');
      const a = document.createElement('a');
      a.href = r.url;
      a.textContent = '仍要打开';
      $('msg').appendChild(a);
      return;
    }
    if(kind==='switch' && r.url){
      // 只有没开成原生窗口（--browser / WebView2 不可用）才退回浏览器跳转
      show('已切换到 ' + name + (NATIVE ? '，窗口没开出来，用浏览器打开…' : '，正在跳转…'),
           NATIVE ? 'warn' : 'ok');
      setTimeout(()=>{ window.location.href = r.url; }, 500);
      return;
    }
    if(kind==='switch'){
      show('已切换到 ' + name + '（非网页应用，无页面可打开，仅保活进程）', 'ok');
      return;
    }
    if(r.opened){ show('已' + label + ' ' + name + '，窗口已打开', 'ok'); return; }
    show('已' + label + ' ' + name, 'ok');
  }catch(e){
    show(label + '失败：' + e, 'err');
  }finally{
    stopProg();
    busy = false;
    try{ await refresh(); }catch(e){}
  }
}

// 隔离 / 清历史：同删除一样走「4 秒内二次点击」，不弹系统对话框。
let isoArm = {}, clearArm = {};

async function askIsolate(name, btn){
  if(busy) return;
  if(!isoArm[name]){
    isoArm[name] = true;
    btn.textContent = '确认隔离？';
    setTimeout(()=>{ isoArm[name] = false; btn.textContent = '隔离'; }, 4000);
    show('再点一次「确认隔离」：这一面从此只看自己的历史。原来那些会话一个都不动，仍在原处，别的面照旧能看到', 'warn');
    return;
  }
  isoArm[name] = false;
  await doIsolate(name);
}

async function doIsolate(name){
  if(busy) return;
  busy = true;
  show('正在隔离 ' + name + ' …');
  try{
    const r = await api('/api/profile/isolate', {name});
    if(!r.ok){ show('隔离失败：' + (r.error||'未知错误'), 'err'); return; }
    show(r.already ? (name + ' 已经隔离过了')
                   : ('已隔离 ' + name + '：这一面从自己的空历史开始，原有会话没动'), 'ok');
  }catch(e){
    show('隔离失败：' + e, 'err');
  }finally{
    busy = false;
    try{ await refresh(); }catch(e){}
  }
}

async function askClear(name, btn){
  if(busy) return;
  if(!clearArm[name]){
    clearArm[name] = true;
    btn.textContent = '确认清空？';
    setTimeout(()=>{ clearArm[name] = false; btn.textContent = '清历史'; }, 6000);
    let t = '再点一次「确认清空」：只清 ' + name + ' 自己的历史，先归档到 faces/.removed（可回滚），不影响别的面';
    try{
      const r = await apiGet('/api/profile/clear-preview?name=' + encodeURIComponent(name));
      if(r.ok){
        t = '再点一次「确认清空」：这一面有 ' + r.sessions + ' 个会话' +
            (r.mb ? ('、约 ' + r.size) : '') + '。' +
            (r.snapAuto ? '会先自动打一份快照再清'
                        : '快照功能关着，这次不打包备份（可在设置里打开）') +
            '；清掉的东西归档进 faces/.removed，能找回，不影响别的面';
      }else if(r.error){ t = '清不了：' + r.error; }
    }catch(e){}
    show(t, 'warn');
    return;
  }
  clearArm[name] = false;
  await doClear(name);
}

async function doClear(name){
  if(busy) return;
  busy = true;
  show('正在清空 ' + name + ' 自己的历史 …');
  try{
    const r = await api('/api/profile/clear-history', {name});
    if(!r.ok){ show('清空失败：' + (r.error||'未知错误'), 'err'); return; }
    let t = '已清空 ' + name + ' 自己的历史';
    if(r.sessions) t += '（' + r.sessions + ' 个会话' + (r.size ? ' / ' + r.size : '') + '）';
    if(r.snapshot) t += '；清之前的快照 ' + r.snapshot + '（可在设置里回滚）';
    if(r.moved && r.moved.length) t += '；归档在 ' + r.moved[0];
    show(t, 'ok');
  }catch(e){
    show('清空失败：' + e, 'err');
  }finally{
    busy = false;
    try{ await refresh(); }catch(e){}
  }
}

// 快照与回滚：只对隔离过的面开放（它们才有自己的数据）。
function fillSnap(){
  loadSnapStats(false);        // 8 秒内只取一次，别跟着 4 秒轮询刷
  const s = $('snapName');
  if(!s) return;
  const list = (state.profiles || []).filter(p=>p.isolated);
  const want = list.map(p=>p.name).join(',');
  if(s.dataset.k === want) return;
  s.dataset.k = want;
  s.innerHTML = list.map(p=>'<option value="'+p.name+'">'+
                    escapeHtml(p.label || p.name)+'</option>').join('');
  loadSnaps();
}

async function loadSnaps(){
  const s = $('snapName'), l = $('snapList');
  if(!s || !l) return;
  if(!s.value){ l.innerHTML = '<option value="">（先隔离一面）</option>'; return; }
  try{
    const r = await api('/api/profile/snapshots', {name: s.value});
    const items = r.snapshots || [];
    l.innerHTML = items.length
      ? items.map(x=>'<option value="'+x.id+'">'+x.time+' · '+x.mb+'MB</option>').join('')
      : '<option value="">（还没有存档）</option>';
  }catch(e){}
}

async function doSnap(){
  if(busy) return;
  const name = $('snapName').value, box = $('snapMsg');
  if(!name){ box.className='msg err'; box.textContent='先隔离一面，才有自己的数据可存'; return; }
  busy = true;
  box.className = 'msg';
  box.textContent = '正在给 ' + name + ' 打包 …';
  try{
    const r = await api('/api/profile/snapshot', {name});
    if(!r.ok){ box.className='msg err'; box.textContent='打快照失败：'+(r.error||'未知错误'); return; }
    box.className = 'msg ok';
    box.textContent = '已存档 ' + r.id + '（' + r.files + ' 个文件，' + r.mb + 'MB）';
  }catch(e){ box.className='msg err'; box.textContent='打快照失败：'+e; }
  finally{ busy=false; try{ await loadSnaps(); await refresh(); }catch(e){} }
}

let restoreArm = false;
async function askRestore(btn){
  if(busy) return;
  const name = $('snapName').value, id = $('snapList').value, box = $('snapMsg');
  if(!name || !id){ box.className='msg err'; box.textContent='先选档案和存档'; return; }
  if(!restoreArm){
    restoreArm = true;
    btn.textContent = '确认回滚？';
    setTimeout(()=>{ restoreArm=false; btn.textContent='回滚'; }, 6000);
    box.className = 'msg warn';
    box.textContent = '再点一次「确认回滚」：' + name + ' 会回到 ' + id +
                      '；当前数据先备份到 faces/.removed';
    try{
      const r = await apiGet('/api/profile/restore-preview?name=' +
                             encodeURIComponent(name) + '&id=' + encodeURIComponent(id));
      if(r.ok){
        let t = '再点一次「确认回滚」：存档 ' + r.at + ' 里有 ' + r.snapSessions +
                ' 个会话；当前 ' + r.curSessions + ' 个，其中 ' + r.keep + ' 个存档里也有';
        if(r.lost) t += '。存档之后新开的 ' + r.lost + ' 个会被换下来（先备份进回收站）' +
                        (r.lostTitles.length ? ('：' + r.lostTitles.join('、')) : '');
        if(r.back) t += '。存档里有 ' + r.back + ' 个现在已不在，会随回滚找回来';
        box.textContent = t + '。';
      }else if(r.error){ box.textContent = '回滚不了：' + r.error; }
    }catch(e){}
    return;
  }
  restoreArm = false;
  busy = true;
  box.className = 'msg';
  box.textContent = '正在回滚 ' + name + ' → ' + id + ' …';
  try{
    const r = await api('/api/profile/restore', {name, id});
    if(!r.ok){ box.className='msg err'; box.textContent='回滚失败：'+(r.error||'未知错误'); return; }
    box.className = 'msg ok';
    box.textContent = '已回滚到 ' + id + '；回滚前的数据在 ' + r.backup;
  }catch(e){ box.className='msg err'; box.textContent='回滚失败：'+e; }
  finally{ busy=false; try{ await refresh(); }catch(e){} }
}

// 从别的面带数据过来：下拉填档案，勾会话/插件，复制（合并，不覆盖）。
function fillAdopt(){
  const f = $('adoptFrom'), t = $('adoptTo');
  if(!f || !t) return;
  const list = (state.profiles || []).filter(p=>p.app!=='desktop');
  const want = list.map(p=>p.name).join(',');
  if(f.dataset.k === want) return;
  f.dataset.k = want; t.dataset.k = want;
  const html = list.map(p=>'<option value="'+p.name+'">'+
                     escapeHtml(p.label || p.name)+'</option>').join('');
  f.innerHTML = html; t.innerHTML = html;
  if(state.active) f.value = state.active;
  t.value = state.active ? state.active : (list[0] ? list[0].name : '');
}

async function doAdopt(){
  if(busy) return;
  const from = $('adoptFrom').value, to = $('adoptTo').value;
  const sess = $('adoptSess').checked, plug = $('adoptPlug').checked;
  const what = (sess && plug) ? 'all' : sess ? 'sessions' : plug ? 'plugins' : '';
  const box = $('adoptMsg');
  if(!what){ box.className = 'msg err'; box.textContent = '至少勾一项（会话 / 插件配置）'; return; }
  if(from === to){ box.className = 'msg err'; box.textContent = '来源和目标不能是同一个面'; return; }
  busy = true;
  box.className = 'msg';
  box.textContent = '正在把 ' + from + ' 的数据复制到 ' + to + ' …';
  try{
    const r = await api('/api/profile/adopt', {name: to, from, what});
    if(!r.ok){ box.className = 'msg err'; box.textContent = '复制失败：' + (r.error||'未知错误'); return; }
    const bits = [];
    if(r.sessions) bits.push(r.sessions + ' 个会话');
    if(r.plugins && r.plugins.length) bits.push('插件 ' + r.plugins.join('、'));
    box.className = 'msg ok';
    box.textContent = '已复制' + (bits.length ? ('：' + bits.join('，')) : '（没有新内容，目标面已是最全）');
  }catch(e){
    box.className = 'msg err';
    box.textContent = '复制失败：' + e;
  }finally{
    busy = false;
    try{ await refresh(); }catch(e){}
  }
}

// 删除档案：第一次点击变成「确认删除？」，4 秒内再点才真删（不弹系统对话框，
// 原生窗口里 confirm 不一定出来）。
let delArm = {};
async function askDelete(name, btn){
  if(busy) return;
  if(!delArm[name]){
    delArm[name] = true;
    btn.textContent = '确认删除？';
    btn.classList.add('danger');
    btn.classList.remove('ghost');
    setTimeout(()=>{
      delArm[name] = false;
      btn.textContent = '删除';
      btn.classList.remove('danger');
      btn.classList.add('ghost');
    }, 4000);
    let t = '再点一次「确认删除」就删掉 ' + name + '（档案目录会删，这一面的数据会归档保留）';
    try{
      const r = await apiGet('/api/profile/delete-preview?name=' + encodeURIComponent(name));
      if(r.ok){
        t = '再点一次「确认删除」：' + name;
        if(r.sessions) t += ' 有自己的 ' + r.sessions + ' 个会话';
        if(r.size && r.size !== '0 K') t += (r.sessions ? '、' : ' 占 ') + r.size;
        t += '。档案目录会删掉，这一面的数据整份归档进 faces/.removed（能找回），' +
             '共用区和别的面一个字节都不动';
      }else if(r.error){ t = '删不了：' + r.error; }
    }catch(e){}
    show(t, 'warn');
    return;
  }
  delArm[name] = false;
  delProfile(name);
}

async function delProfile(name){
  if(busy) return;
  busy = true;
  show('正在删除 ' + name + ' …');
  try{
    const r = await api('/api/profile/delete', {name});
    if(!r.ok){ show('删除失败：' + (r.error||'未知错误'), 'err'); return; }
    show('已删除 ' + name + (r.archived ? ('；这一面的数据已归档到 ' + r.archived) : ''), 'ok');
  }catch(e){
    show('删除失败：' + e, 'err');
  }finally{
    busy = false;
    try{ await refresh(); }catch(e){}
  }
}

async function setPort(name, val){
  const port = parseInt(val,10);
  if(!port || port<1 || port>65535){ show('端口非法', 'err'); return; }
  const r = await api('/api/port', {name, port});
  show(r.ok ? ('已保存 ' + name + ' 端口 ' + port) : ('保存失败：' + (r.error||'')), r.ok?'ok':'err');
  await refresh();
}

async function rescan(){
  if(busy) return;
  busy = true;
  show('扫描中…');
  try{
    state = await (await fetch('/api/rescan', {method:'POST'})).json();
    render();
    show('扫描完成', 'ok');
  }catch(e){
    show('扫描失败：' + e, 'err');
  }finally{
    busy = false;
  }
}

// 设置抽屉：默认收起，主面板只留通道 + 档案列表
function toggleDrawer(open){
  $('drawer').classList.toggle('hidden', !open);
  $('scrim').classList.toggle('hidden', !open);
  if(open){ loadBin(); loadSnapStats(true); loadLog(60); loadSess(true); }
}
document.addEventListener('keydown', e=>{ if(e.key === 'Escape') toggleDrawer(false); });

// 每面的资源占用：内存 / CPU / 会话数 / 端口
function resLine(p){
  const r = p.res || {};
  const bits = [];
  if(r.mem != null) bits.push('内存 ' + (r.mem >= 1024 ? (r.mem/1024).toFixed(1) + 'G' : Math.round(r.mem) + 'M'));
  if(r.cpu != null) bits.push('CPU ' + Math.round(r.cpu) + '%');
  if(r.sessions != null) bits.push('会话 ' + r.sessions + (p.isolated ? '' : '(共用)'));
  if(!p.running) bits.push('未运行');
  return bits.join(' · ');
}

// 一键体检
async function runDoctor(btn){
  const box = $('docList');
  if(btn) btn.disabled = true;
  box.innerHTML = '<div class="muted">正在体检…</div>';
  try{
    const r = await (await fetch('/api/doctor', {cache:'no-store'})).json();
    const list = r.checks || [];
    const bad = list.filter(c=>!c.ok && !c.optional).length;
    box.innerHTML = list.map(c=>{
      const cls = c.ok ? 'ok' : (c.optional ? 'opt' : 'bad');
      const mark = c.ok ? '✓' : (c.optional ? '—' : '✕');
      return `<div class="chk ${cls}">
        <div class="chk-t">${mark} ${escapeHtml(c.title)}</div>
        <div class="chk-d">${escapeHtml(c.detail || '')}</div>
        ${(!c.ok && c.fix) ? `<div class="chk-f">建议：${escapeHtml(c.fix)}</div>` : ''}
      </div>`;
    }).join('') + `<div class="muted" style="font-size:12px;">${bad ? bad + ' 项要处理' : '全部正常'}</div>`;
    syncDocBar(bad);
  }catch(e){
    box.innerHTML = '<div class="msg err">体检请求失败</div>';
  }
  if(btn) btn.disabled = false;
}

// 导出 / 导入档案清单
function fillExport(){
  const sel = $('expName');
  if(!sel) return;
  const keep = sel.value;
  sel.innerHTML = (state.profiles || []).filter(p=>p.app !== 'desktop')
    .map(p=>`<option value="${escapeHtml(p.name)}">${escapeHtml(p.label || p.name)}</option>`).join('');
  if(keep) sel.value = keep;
}

async function doExport(btn){
  const name = $('expName').value, box = $('expMsg');
  if(!name){ box.className = 'msg err'; box.textContent = '没有可导出的面'; return; }
  btn.disabled = true;
  try{
    const r = await (await fetch('/api/profile/export?name=' + encodeURIComponent(name),
                                 {cache:'no-store'})).json();
    if(r.ok){
      box.className = 'msg ok';
      box.innerHTML = '已导出到：<code>' + escapeHtml(r.path) + '</code>';
    }else{
      box.className = 'msg err'; box.textContent = r.error || '导出失败';
    }
  }catch(e){ box.className = 'msg err'; box.textContent = '导出请求失败'; }
  btn.disabled = false;
}

async function doImport(input){
  const file = input.files && input.files[0];
  const box = $('expMsg');
  if(!file) return;
  input.value = '';
  let data = null;
  try{ data = JSON.parse(await file.text()); }
  catch(e){ box.className = 'msg err'; box.textContent = '这个文件不是合法的 json'; return; }
  box.className = 'msg'; box.textContent = '正在导入 ' + file.name + ' …';
  try{
    const r = await api('/api/profile/import', {manifest: data});
    if(r.ok){
      box.className = 'msg ok';
      box.textContent = '已导入：' + (r.label || r.name) + (r.portNote ? ' · ' + r.portNote : '');
      await refresh();
    }else{
      box.className = 'msg err';
      box.textContent = r.error || '导入失败';
    }
  }catch(e){ box.className = 'msg err'; box.textContent = '导入请求失败'; }
}

// 上次切换：一眼知道刚刚从哪面切到了哪面
function ago(ts){
  if(!ts) return '';
  const s = Math.max(0, Math.round(Date.now()/1000 - ts));
  if(s < 60) return s + ' 秒前';
  if(s < 3600) return Math.round(s/60) + ' 分钟前';
  if(s < 86400) return (s/3600).toFixed(1) + ' 小时前';
  return Math.round(s/86400) + ' 天前';
}
function lastSwitchText(){
  const l = (state && state.lastSwitch) || null;
  if(!l || !l.to) return '';
  return '上次切换：' + (l.from ? labelOf(l.from) + ' → ' : '') +
         labelOf(l.to) + '（' + ago(l.at) + '）';
}

// 体检黄条：只在真有问题时冒头，别的什么都不打扰
let doctorTried = false;
function syncDocBar(n){
  const bar = $('docBar');
  if(!bar) return;
  $('docBarN').textContent = n;
  bar.classList.toggle('hidden', !n);
}
async function autoDoctor(){
  if(doctorTried) return;
  doctorTried = true;
  try{
    const r = await (await fetch('/api/doctor', {cache:'no-store'})).json();
    syncDocBar(r.bad || 0);
  }catch(e){}
}
function openDoctor(){
  toggleDrawer(true);
  runDoctor(null);
}

// 回收站攒太大/太久了，选择页给一句提醒，点一下直达回收站卡
function syncBinHint(cfg){
  const el = $('binHint');
  if(!el) return;
  const b = cfg && cfg.bin;
  el.textContent = (b && b.on) ? (b.text || '') : '';
  el.classList.toggle('hidden', !(b && b.on));
}
function openBinCard(){
  toggleDrawer(true);
  const t = $('binTotal');
  const card = t && t.closest ? t.closest('.card') : null;
  if(card) card.scrollIntoView({behavior:'smooth', block:'center'});
  loadBin();
}

// 回收站：清历史 / 删面 / 回滚前的数据都在这儿，恢复或彻底删
let binRows = [];
async function loadBin(){
  const box = $('binList'), tot = $('binTotal');
  if(!box) return;
  box.innerHTML = '<div class="muted" style="font-size:12px;">读取中…</div>';
  try{
    const r = await (await fetch('/api/removed', {cache:'no-store'})).json();
    binRows = r.items || [];
    tot.textContent = binRows.length ? ('共 ' + binRows.length + ' 项 · ' + r.total)
                                     : '回收站是空的';
    box.innerHTML = binRows.length ? binRows.map((it, i)=>`
      <div class="binrow">
        <div class="grow">
          <div style="font-size:12.5px;">${escapeHtml(it.face)}${it.dir ? '' : '（单文件）'}</div>
          <div class="muted" style="font-size:11.5px;">${escapeHtml(it.time)} · ${escapeHtml(it.size)}</div>
        </div>
        <button class="ghost" onclick="restoreBin(${i}, this)">恢复</button>
        <button class="danger" onclick="purgeBin(${i}, this)">彻底删</button>
      </div>`).join('')
      : '<div class="muted" style="font-size:12px;">空的。清历史、删面、回滚前的数据都会先挪到这里。</div>';
  }catch(e){ box.innerHTML = '<div class="msg err">回收站读取失败</div>'; }
}
async function restoreBin(i, btn){
  const it = binRows[i]; if(!it) return;
  btn.disabled = true;
  const r = await api('/api/removed/restore', {id: it.id});
  btn.disabled = false;
  const m = $('binMsg');
  if(r.ok){ m.className = 'msg ok'; m.textContent = '已恢复到 faces/' + r.name + '（档案重开时能接上）'; }
  else{ m.className = 'msg err'; m.textContent = r.error || '恢复失败'; }
  await loadBin(); await refresh();
}
function purgeBin(i, btn){
  const it = binRows[i]; if(!it) return;
  if(btn.dataset.armed !== '1'){
    btn.dataset.armed = '1'; btn.textContent = '再点确认';
    setTimeout(()=>{ btn.dataset.armed = ''; btn.textContent = '彻底删'; }, 4000);
    return;
  }
  (async()=>{
    btn.disabled = true;
    const r = await api('/api/removed/purge', {id: it.id});
    const m = $('binMsg');
    if(r.ok){ m.className = 'msg ok'; m.textContent = '已彻底删除 ' + it.id; }
    else{ m.className = 'msg err'; m.textContent = r.error || '删除失败'; }
    await loadBin();
  })();
}

// 快照占用：闷声吃掉几个 G 的事，得摊在台面上
let snapStatAt = 0;
async function loadSnapStats(force){
  if(!$('snapTotal')) return;
  if(!force && Date.now() - snapStatAt < 8000) return;
  snapStatAt = Date.now();
  try{
    const r = await (await fetch('/api/snapshots/stats', {cache:'no-store'})).json();
    const rows = r.rows || [];
    $('snapTotal').textContent = rows.length
      ? ('快照合计 ' + r.total + '：' +
         rows.map(x=>x.name + ' ' + x.count + ' 份/' + x.size).join(' · '))
      : '还没有任何快照';
  }catch(e){}
}
async function saveSnapKeep(btn){
  const n = parseInt($('snapKeep').value, 10);
  const box = $('snapMsg');
  if(!(n >= 1 && n <= 50)){
    box.className = 'msg err'; box.textContent = '每面保留份数要填 1~50'; return;
  }
  btn.disabled = true;
  const r = await api('/api/settings', {snapKeep: n});
  btn.disabled = false;
  if(r.ok){ box.className = 'msg ok'; box.textContent = '以后每面最多留 ' + n + ' 份快照'; }
  else{ box.className = 'msg err'; box.textContent = r.error || '保存失败'; }
  await refresh();
}
async function askPrune(btn){
  const days = parseInt($('pruneDays').value, 10) || 0;
  const box = $('snapMsg');
  if(days <= 0){ box.className = 'msg err'; box.textContent = '填个大于 0 的天数'; return; }
  if(btn.dataset.armed !== '1'){
    btn.dataset.armed = '1'; btn.textContent = '再点确认';
    setTimeout(()=>{ btn.dataset.armed = ''; btn.textContent = '清理旧快照'; }, 4000);
    box.className = 'msg warn';
    box.textContent = '再点一次：删掉 ' + days + ' 天前的快照（不可恢复，删前想清楚）';
    return;
  }
  btn.dataset.armed = ''; btn.textContent = '清理旧快照'; btn.disabled = true;
  const r = await api('/api/snapshots/prune', {days});
  btn.disabled = false;
  if(r.ok){
    box.className = 'msg ok';
    box.textContent = r.removed ? ('清掉 ' + r.removed + ' 份，腾出 ' + r.freed)
                               : '没有更早的快照，什么都没删';
  }else{ box.className = 'msg err'; box.textContent = r.error || '清理失败'; }
  await loadSnapStats(true); await loadSnaps();
}

// 完整包：档案配置 + 这一面自己的会话/存储（可连工作区）
async function doBundle(btn){
  const name = $('expName').value, box = $('expMsg');
  if(!name){ box.className = 'msg err'; box.textContent = '没有可导出的面'; return; }
  const ws = ($('bundleWs') && $('bundleWs').checked) ? '1' : '0';
  btn.disabled = true;
  box.className = 'msg'; box.hidden = false;
  box.textContent = '正在打包 ' + name + (ws === '1' ? '（连工作区）' : '') + ' …大的要等一会儿';
  try{
    const r = await (await fetch('/api/profile/bundle?name=' + encodeURIComponent(name) +
                                 '&ws=' + ws, {cache:'no-store'})).json();
    if(r.ok){
      box.className = 'msg ok';
      box.innerHTML = '完整包已导出：<code>' + escapeHtml(r.path) + '</code>（' +
                      r.files + ' 个文件，约 ' + escapeHtml(r.size) + '）';
    }else{ box.className = 'msg err'; box.textContent = r.error || '导出失败'; }
  }catch(e){ box.className = 'msg err'; box.textContent = '导出请求失败'; }
  btn.disabled = false;
}

// 残留进程：端口没开但进程还活着，一键结束
async function killStray(name, btn){
  btn.disabled = true;
  const r = await api('/api/profile/kill-stray', {name});
  btn.disabled = false;
  if(r.ok){ show('已结束 ' + name + ' 的残留进程：' + (r.killed || []).join('、'), 'ok'); }
  else{ show(r.error || '没探到残留进程（可能已经退了）', 'warn'); }
  await refresh();
}

// 配置红条：配置读坏/用备份恢过时明说一句，别让人以为档案凭空消失
function syncCfgBar(cs){
  const bar = $('cfgBar');
  if(!bar) return;
  const bad = cs && cs.state && cs.state !== 'ok';
  if(bad){
    bar.className = 'docbar errbar';
    $('cfgBarT').textContent = cs.detail || '配置文件有问题';
  }else{
    bar.className = 'docbar errbar hidden';
  }
}

// 端口撞车时一键换成建议端口，然后接着做原来那件事
async function useAltPort(name, port, kind, btn){
  btn.disabled = true;
  const r = await api('/api/port', {name, port});
  if(!r.ok){ show('改端口失败：' + (r.error || '未知错误'), 'err'); btn.disabled = false; return; }
  await refresh();
  act(kind, name, null);
}

// 日志：尾部几十行，复制走剪贴板；失败的提示里也直接摊几行
async function loadLog(n){
  const box = $('logBox');
  if(!box) return;
  try{
    const r = await (await fetch('/api/logs?lines=' + (n || 60), {cache:'no-store'})).json();
    $('logPath').textContent = (r.path || '') + (r.mb ? ('　' + r.mb + ' M') : '');
    box.textContent = (r.lines || []).join('\n') || '(还没有日志)';
    box.scrollTop = box.scrollHeight;
  }catch(e){ box.textContent = '读日志失败'; }
}
async function loadLogInto(box, n){
  try{
    const r = await (await fetch('/api/logs?lines=' + n, {cache:'no-store'})).json();
    const lines = r.lines || [];
    if(!lines.length || !box) return;
    const pre = document.createElement('pre');
    pre.className = 'logbox';
    pre.style.marginTop = '8px';
    pre.textContent = '日志最后 ' + lines.length + ' 行：\n' + lines.join('\n');
    box.appendChild(pre);
  }catch(e){}
}
async function copyLog(btn){
  const txt = ($('logBox') && $('logBox').textContent) || '';
  try{
    await navigator.clipboard.writeText(txt);
    btn.textContent = '已复制';
  }catch(e){ btn.textContent = '复制失败'; }
  setTimeout(()=>{ btn.textContent = '复制'; }, 1500);
}
async function openFolder(which){
  const r = await api('/api/open-folder', {which});
  if(!r.ok) show(r.error || '打不开这个目录', 'warn');
}

// 完整包导入：整个面恢复，同名会被后端拒绝
async function doImportBundle(input){
  const f = input.files && input.files[0];
  const box = $('expMsg');
  if(!f || !box) return;
  input.value = '';
  box.className = 'msg';
  box.hidden = false;
  box.textContent = '正在导入 ' + f.name + ' …（大包要等一会儿）';
  try{
    const r = await new Promise((resolve, reject)=>{
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/api/profile/import-bundle');
      xhr.setRequestHeader('Content-Type', 'application/zip');
      xhr.upload.onprogress = (e)=>{
        if(!e.lengthComputable) return;
        const pct = Math.round(e.loaded * 100 / e.total);
        box.textContent = '正在上传 ' + f.name + '：' + pct + '%（' +
          (e.loaded/1048576).toFixed(1) + ' / ' + (e.total/1048576).toFixed(1) + ' MB）';
      };
      xhr.upload.onload = ()=>{ box.textContent = '上传完成，正在安装到 faces/ …（大包要等一会儿）'; };
      xhr.onload = ()=>{
        try{ resolve(JSON.parse(xhr.responseText)); }
        catch(err){ reject(new Error('服务器回的内容读不懂')); }
      };
      xhr.onerror = ()=> reject(new Error('上传断了'));
      xhr.send(f);
    });
    if(r.ok){
      box.className = 'msg ok';
      box.innerHTML = '已导入「' + escapeHtml(r.name) + '」：' +
        escapeHtml((r.parts || []).join('、')) + '；' + escapeHtml(r.portNote || '');
    }else{
      box.className = 'msg err';
      box.textContent = r.error || '导入失败';
    }
  }catch(e){ box.className = 'msg err'; box.textContent = '导入失败：' + (e.message || e); }
  await refresh();
}

// 会话：这一面有哪些、能复制到另一面、能挪进回收站
let sessRows = [], sessSel = {};
function fillSessSelects(){
  const names = (state.profiles || []).map(p => p.name);
  const a = $('sessName'), b = $('sessTo');
  if(!a || !b) return;
  const keepA = a.value, keepB = b.value;
  const opts = names.map(n => '<option value="' + escapeHtml(n) + '">' +
                              escapeHtml(labelOf(n)) + '</option>').join('');
  a.innerHTML = opts;
  b.innerHTML = opts;
  if(keepA && names.indexOf(keepA) >= 0) a.value = keepA;
  if(keepB && names.indexOf(keepB) >= 0) b.value = keepB;
}
async function loadSess(force){
  const sel = $('sessName'), box = $('sessList');
  if(!sel || !box) return;
  fillSessSelects();
  const name = sel.value;
  if(!name){ box.innerHTML = ''; return; }
  if(!force && box.dataset.for === name) return;
  box.dataset.for = name;
  box.innerHTML = '<div class="muted" style="font-size:12px;padding:8px;">读取中…</div>';
  try{
    const r = await (await fetch('/api/profile/sessions?name=' + encodeURIComponent(name),
                                 {cache:'no-store'})).json();
    if(!r.ok){
      box.innerHTML = '<div class="msg err">' + escapeHtml(r.error || '读取失败') + '</div>';
      return;
    }
    sessRows = r.sessions || [];
    sessSel = {};
    $('sessInfo').textContent = r.shared
      ? ('这一面没隔离：看到的是共用区的 ' + r.total + ' 个会话。共用区不能搬（会连累别的面），先给它做隔离。')
      : ('隔离面 · ' + r.total + ' 个会话 · ' + r.root);
    box.innerHTML = sessRows.length ? sessRows.map((s, i) =>
      '<label class="sessrow"><input type="checkbox" onchange="sessPick(' + i + ', this.checked)">' +
      '<span class="grow"><span class="sess-t">' + escapeHtml(s.title || '(没有用户消息)') + '</span>' +
      '<span class="muted" style="font-size:11px;">' + escapeHtml(s.time) + ' · ' +
      escapeHtml((s.id || '').slice(0, 8)) + '</span></span></label>').join('')
      : '<div class="muted" style="font-size:12px;padding:8px;">这一面没有会话。</div>';
  }catch(e){ box.innerHTML = '<div class="msg err">读取失败</div>'; }
}
function sessPick(i, on){ sessSel[i] = on; }
function sessAll(on){
  const list = $('sessList');
  if(!list) return;
  list.querySelectorAll('input[type=checkbox]').forEach((b, i)=>{
    b.checked = on;
    sessSel[i] = on;
  });
}
function sessIds(){
  return Object.keys(sessSel).filter(k => sessSel[k])
         .map(k => sessRows[k] && sessRows[k].id).filter(Boolean);
}
async function sessCopy(btn){
  const name = $('sessName').value, to = $('sessTo').value, ids = sessIds();
  const box = $('sessMsg');
  if(!ids.length){ box.className = 'msg err'; box.textContent = '先勾几个会话'; return; }
  if(name === to){ box.className = 'msg err'; box.textContent = '源和目标不能是同一面'; return; }
  btn.disabled = true;
  const r = await api('/api/profile/sessions/copy', {name, ids, to});
  btn.disabled = false;
  if(r.ok){
    box.className = 'msg ok';
    box.textContent = '复制了 ' + r.copied + ' 个会话到 ' + labelOf(to) +
                      '（跳过 ' + r.skipped + ' 个），原面一个字节没动';
  }else{ box.className = 'msg err'; box.textContent = r.error || '复制失败'; }
  loadSess(true);
}
async function sessRemove(btn){
  const name = $('sessName').value, ids = sessIds();
  const box = $('sessMsg');
  if(!ids.length){ box.className = 'msg err'; box.textContent = '先勾几个会话'; return; }
  if(btn.dataset.armed !== '1'){
    btn.dataset.armed = '1'; btn.textContent = '再点确认';
    setTimeout(()=>{ btn.dataset.armed = ''; btn.textContent = '移进回收站'; }, 4000);
    box.className = 'msg warn';
    box.textContent = '再点一次：把 ' + ids.length + ' 个会话挪进回收站（不删，能从回收站找回）';
    return;
  }
  btn.dataset.armed = ''; btn.textContent = '移进回收站'; btn.disabled = true;
  const r = await api('/api/profile/sessions/remove', {name, ids});
  btn.disabled = false;
  if(r.ok){ box.className = 'msg ok'; box.textContent = '挪走 ' + r.moved + ' 个，放在 ' + r.to; }
  else{ box.className = 'msg err'; box.textContent = r.error || '一个都没挪动'; }
  loadSess(true); loadBin(); await refresh();
}

// 键盘：选择页按 1/2 直接选模式
document.addEventListener('keydown', e=>{
  if(capturing) return;
  const t = e.target;
  if(t && t.tagName && /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) return;
  const picker = $('picker');
  if(!picker || picker.classList.contains('hidden')) return;
  if(e.key === '1' || e.key === '2'){
    const mode = e.key === '1' ? 'exclusive' : 'coexist';
    const el = picker.querySelector('.modebtn[data-mode="' + mode + '"]');
    if(el) el.click();
  }
});

// 热键 / 快照 / 启动：读 state.settings，写 /api/settings
function fillPrefs(){
  const s = state.settings || {};
  const map = {hkEnabled:'hkEnabled', hkSlots:'hkSlots', snapEnabled:'snapEnabled',
               snapBeforeSwitch:'snapBeforeSwitch', autoStart:'autoStart', rememberLast:'rememberLast'};
  for(const id in map){ if($(id)) $(id).checked = !!s[map[id]]; }
  if($('hkToggle') && document.activeElement !== $('hkToggle')){
    $('hkToggle').value = s.hkToggle || 'Alt+Q';
  }
  if($('snapKeep') && document.activeElement !== $('snapKeep')){
    $('snapKeep').value = (s.snapKeep || 10);
  }
  const tray = state.tray || {};
  const curHk = ($('hkToggle') ? $('hkToggle').value : '').trim().toLowerCase();
  const hkErr = tray.hotkeyError || '';
  // 注册失败且失败的就是当前这个组合键：把输入框标红，别让它悄悄没生效
  const conflict = !!curHk && hkErr.toLowerCase().indexOf(curHk) >= 0;
  if($('hkToggle')) $('hkToggle').classList.toggle('bad-input', conflict);
  const p = $('prefMsg');
  if(p && !(p.textContent || '').startsWith('已保存')){
    p.className = 'msg';
    if(!tray.running){
      p.className = 'msg warn';
      p.textContent = '托盘没跑起来，热键和托盘都用不了' +
                      (tray.error ? ('：' + tray.error) : '');
    }else if(conflict){
      p.className = 'msg err';
      p.textContent = '热键 ' + $('hkToggle').value + ' 没注册上：' + hkErr +
                      '。换一个组合键，或先关掉占用它的软件再保存。';
    }else{
      let t = '生效热键：' + ((tray.hotkeys || []).join('、') || '无');
      if(hkErr) t += '；未注册：' + hkErr;
      p.textContent = t;
    }
  }
}

let capturing = false;
function captureHotkey(btn){
  capturing = true;
  const old = btn.textContent;
  btn.textContent = '按下组合键…';
  $('hkToggle').value = '';
  $('hkToggle').focus();
  setTimeout(()=>{ if(capturing){ capturing = false; btn.textContent = old; fillPrefs(); } }, 8000);
}

document.addEventListener('keydown', e=>{
  if(!capturing) return;
  e.preventDefault();
  const key = e.key;
  if(key === 'Escape'){ capturing = false; fillPrefs(); return; }
  if(['Control','Alt','Shift','Meta'].includes(key)) return;   // 等真正的键
  const mods = [];
  if(e.ctrlKey) mods.push('Ctrl');
  if(e.altKey) mods.push('Alt');
  if(e.shiftKey) mods.push('Shift');
  if(e.metaKey) mods.push('Win');
  let k = key;
  if(/^[a-z]$/i.test(k)) k = k.toUpperCase();
  else if(/^F\d{1,2}$/i.test(k)) k = k.toUpperCase();
  else if(!/^[0-9]$/.test(k)) return;
  $('hkToggle').value = mods.concat([k]).join('+');
  capturing = false;
});

async function savePrefs(){
  const box = $('prefMsg');
  const r = await api('/api/settings', {
    hkEnabled: $('hkEnabled').checked, hkSlots: $('hkSlots').checked,
    hkToggle: $('hkToggle').value,
    snapEnabled: $('snapEnabled').checked, snapBeforeSwitch: $('snapBeforeSwitch').checked,
    autoStart: $('autoStart').checked, rememberLast: $('rememberLast').checked,
  });
  if(!r.ok){ box.className = 'msg err'; box.textContent = '保存失败：' + (r.error || ''); return; }
  const t = r.tray || {};
  box.className = 'msg ok';
  box.textContent = '已保存' +
    (t.hotkeys && t.hotkeys.length ? ('；生效热键：' + t.hotkeys.join('、')) : '') +
    (t.hotkeyError ? ('；未注册：' + t.hotkeyError) : '');
  await refresh();
}

async function saveSettings(){
  const r = await api('/api/dsh', {
    dshHome: $('setHome').value, dshExe: $('setExe').value, cliJs: $('setCli').value,
  });
  $('setMsg').textContent = r.ok ? '已保存' : ('失败：' + (r.error||''));
  if(r.ok) await refresh();
}

$('remember2').addEventListener('change', e=>{
  api('/api/mode', {mode: state.mode, remember: e.target.checked}).then(refresh);
});

if(NATIVE){ $('copyBtn').classList.add('hidden'); }  // 原生窗口里没有「面板地址」这回事
$('copyBtn').addEventListener('click', async ()=>{
  const url = location.origin + '/';
  try{
    await navigator.clipboard.writeText(url);
    show('已复制面板地址：' + url, 'ok');
  }catch(e){
    show('复制失败，请手动复制：' + url, 'err');
  }
});

refresh();
setInterval(poll, 4000);
setTimeout(autoDoctor, 1200);   // 启动静默体检一次，有问题才冒黄条
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def open_browser(url):
    try:
        if sys.platform.startswith("win"):
            os.startfile(url)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            _run_quiet(["open", url], capture_output=False)
        else:
            _run_quiet(["xdg-open", url], capture_output=False)
    except Exception:
        pass


def _probe_switcher(port):
    """端口上是不是已经有一个切换台在跑：是的话别再起第二个服务器。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/state" % port, timeout=1.2) as r:
            data = json.loads(r.read().decode("utf-8"))
        return isinstance(data, dict) and "profiles" in data
    except Exception:
        return False


def _serve(server):
    """HTTP 服务跑在后台线程，主线程留给 GUI 消息循环。"""
    try:
        server.serve_forever()
    except Exception as e:
        _log("HTTP 服务异常退出: %s" % e)


def main():
    _enable_dpi_awareness()      # 高分屏文字别发虚；失败就算了
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=None, help="切换台自身端口，默认取配置/3400")
    ap.add_argument("--browser", action="store_true", help="退回系统浏览器模式（不开原生窗口）")
    ap.add_argument("--no-open", action="store_true", help="不自动打开界面（只跑服务）")
    ap.add_argument("--version", action="version",
                    version="dsh-profile-switcher " + __version__)
    args = ap.parse_args()

    cfg = load_config()
    if args.port:
        cfg["switcherPort"] = args.port
    ensure_dirs()

    port = cfg.get("switcherPort", 3400)

    # 已经有一个切换台在这个端口上跑：不重复起服务，只补一个管理窗口
    if port_open(port) and _probe_switcher(port):
        url = "http://127.0.0.1:%d/" % port
        wv = None if (args.browser or args.no_open) else load_webview()
        if wv is not None:
            create_panel(wv, url + "?native=1", cfg)
            wv.start()
        elif not args.no_open:
            open_browser(url)
        return

    # 端口被别的程序占着则顺延
    if port_open(port):
        new = suggest_port()
        if new:
            cfg["switcherPort"] = new
            port = new
            save_config(cfg)

    cfg_holder = {"cfg": cfg}
    wv = None if (args.browser or args.no_open) else load_webview()
    wm = WindowManager(wv)
    handler = make_handler(cfg_holder, wm)
    server = _QuietServer(("127.0.0.1", port), handler)
    url = "http://127.0.0.1:%d/" % port
    _log("DSH 多档案切换台 v%s 已启动: %s（%s）"
         % (__version__, url, "原生窗口" if wm.enabled else "浏览器"))
    _log("DSH_HOME=%s" % cfg.get("dshHome", ""))

    if wm.enabled:
        # 管理面板自己也是一个窗口；GUI 循环必须在主线程，HTTP 服务交给它拉起的线程
        win = create_panel(wm.wv, url + "?native=1", cfg_holder["cfg"], cfg_holder)
        if win is not None:
            wm.panel = win
            start_tray(wm, cfg_holder)
            if cfg_holder["cfg"].get("rememberLast") and cfg_holder["cfg"].get("active"):
                def _reopen(name=cfg_holder["cfg"]["active"]):
                    time.sleep(5)          # 等 GUI 循环起来
                    try:
                        r = switch_to(name, cfg_holder["cfg"])
                        if r.get("ok"):
                            attach_windows(wm, name, r)
                        _log("启动后回到上次那一面 %s：%s"
                             % (name, "ok" if r.get("ok") else r.get("error")))
                    except Exception as e:
                        _log("回到上次那一面失败: %s" % e)
                threading.Thread(target=_reopen, daemon=True).start()
            wm.wv.start(func=_serve, args=(server,))
            _log("所有窗口已关闭，退出")
            return
        _log("管理窗口创建失败，退回浏览器")
        wm.wv = None

    if not args.no_open:
        open_browser(url)
    try:
        _serve(server)
    except KeyboardInterrupt:
        _log("已停止")


if __name__ == "__main__":
    main()
