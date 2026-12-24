# -*- coding: utf-8 -*-
"""打桩验证 switch_to 独占模式的「先停其它」逻辑，不碰真实进程。"""
import importlib.util
import os
import sys
import tempfile

# 先把自己指到临时目录再导入被测模块：直接 import 会让 load_config() 在
# 真的 %APPDATA% 下建目录写 config.json，把用户的配置搅了。
_TMP_HOME = tempfile.mkdtemp(prefix="dsh-switch-test-")
os.environ["DSH_SWITCHER_CONFIG"] = os.path.join(_TMP_HOME, "config.json")

spec = importlib.util.spec_from_file_location(
    "switcher",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "switcher.py"),
)
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)

# 场景0：GUI 子系统里 spawn 子进程必须屏蔽控制台窗口，否则面板轮询会「命令框频闪」。
# 这条扫源码而不是扫进程：以后谁再随手加一个 subprocess.run/Popen 就会被这里拦住。
def check_quiet_spawns():
    import io as _io
    import re as _re
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "switcher.py")
    src = _io.open(path, encoding="utf-8").read()

    def call_text(open_paren):
        depth = 0
        for i in range(open_paren, min(len(src), open_paren + 2000)):
            if src[i] == "(":
                depth += 1
            elif src[i] == ")":
                depth -= 1
                if depth == 0:
                    return src[open_paren:i + 1]
        return src[open_paren:open_paren + 400]

    bad = []
    for m in _re.finditer(r"subprocess\.(?:run|Popen|call|check_output)\(", src):
        text = call_text(m.end() - 1)
        if "creationflags=" not in text or (
                "CREATE_NO_WINDOW" not in text and "DETACHED_PROCESS" not in text):
            bad.append(src[:m.start()].count("\n") + 1)
    assert not bad, "这些行 spawn 子进程没屏蔽控制台窗口（会命令框频闪）: %s" % bad


check_quiet_spawns()
print("PASS spawn 自检：所有子进程都屏蔽了控制台窗口")

cfg = sw.load_config()
cfg["mode"] = "exclusive"
cfg["profiles"] = {"A": {"port": 4001}, "B": {"port": 4002}, "C": {"port": 4003}}

stopped = []
real_stop = sw.stop_profile
real_start = sw.start_profile


def fake_stop(name, c=None):
    stopped.append(name)
    return {"ok": True, "already": True}


def fake_start(name, c=None):
    return {"ok": True, "port": 4003, "app": "web"}


sw.stop_profile = fake_stop
sw.start_profile = fake_start
sw.save_config = lambda c: None  # 打桩，不写真实配置

# 场景1：独占切到 C，应先停 A、B
r = sw.switch_to("C", cfg)
assert stopped == ["A", "B"], "独占切 C 应先停 A、B，实际: %s" % stopped
assert r["ok"] and r["mode"] == "exclusive"
assert cfg["active"] == "C"
print("PASS 独占切 C：先停 A、B =", stopped, "，active=C")

# 场景2：共存模式，切 C 不应停任何其它
stopped.clear()
cfg["mode"] = "coexist"
r = sw.switch_to("C", cfg)
assert stopped == [], "共存切 C 不应停其它，实际: %s" % stopped
print("PASS 共存切 C：未停任何其它 =", stopped)

# 场景3：独占切到已在跑的目标，也应先停其它（保证一次只活一个）
stopped.clear()
cfg["mode"] = "exclusive"
r = sw.switch_to("A", cfg)
assert set(stopped) == {"B", "C"}, "独占切 A 应停 B、C，实际: %s" % stopped
print("PASS 独占切 A：先停 B、C =", stopped)

sw.stop_profile = real_stop
sw.start_profile = real_start
print("全部打桩验证通过")
