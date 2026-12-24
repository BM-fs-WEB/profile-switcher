# -*- coding: utf-8 -*-
"""切换台长期回归网（第 22 节固化）。

把此前手工跑过的「数据生命周期」串成一条可重复的全链路自测：
建面（模拟）→ 隔离 → 种子会话 → 预览数字 → 快照 → 清历史（含自动快照）
→ 校验回收站 → 回滚预览 → 回滚 → 导出完整包 → 导入到另一个 DSH_HOME → 校验。

全程只碰临时目录：DSH_HOME 与切换台配置都指到 %TEMP% 下的独立目录，
跑完自动删；真实档案、真实配置一个字节都不动。

用法：python test_e2e.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

TMP = tempfile.mkdtemp(prefix="dsh-e2e-")
# 配置必须在 import switcher 之前指走：CONFIG_PATH 是模块级常量
os.environ["DSH_SWITCHER_CONFIG"] = os.path.join(TMP, "cfg", "config.json")

import switcher as sw  # noqa: E402

FAILED = []


def check(cond, msg):
    if cond:
        print("  PASS", msg)
    else:
        print("  FAIL", msg)
        FAILED.append(msg)


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def seed_sessions(home, name, n=3):
    """造 n 个会话 + 一份工作区登记，模拟 DSH 跑过之后的样子。"""
    root = os.path.join(home, "faces", name, "sessions", "ws-demo")
    for i in range(1, n + 1):
        write(os.path.join(root, "sess%d" % i, "chat.jsonl"),
              json.dumps({"role": "user", "content": "第 %d 个会话" % i},
                         ensure_ascii=False) + "\n")
    write(os.path.join(home, "faces", name, "storages", "workspace.json"),
          '{"workspaces":[]}\n')


def main():
    home = os.path.join(TMP, "home")
    os.makedirs(home, exist_ok=True)
    cfg = sw.load_config()
    cfg["dshHome"] = home
    cfg["profiles"] = {"work": {"port": 3411, "label": "工作"}}
    cfg["snapEnabled"] = True
    cfg["snapKeep"] = 5
    sw.save_config(cfg)

    print("\n[1] 隔离：给 work 写配置补丁（不动原数据）")
    write(os.path.join(home, "profiles", "work", "cordis.patch.yml"), "[]\n")
    r = sw._isolate_profile("work", cfg, fresh_workspace=False)
    check(r.get("ok") and sw._is_isolated("work", cfg), "隔离标记写入成功")
    check(sw._is_isolated("desktop", cfg) is False, "desktop 不算独立面")

    print("\n[2] 未隔离的面：清历史/预览都该被拒")
    cfg["profiles"]["raw"] = {"port": 3412}
    write(os.path.join(home, "profiles", "raw", "cordis.patch.yml"), "[]\n")
    check(sw.preview_clear("raw", cfg).get("ok") is False, "未隔离面 clear 预览被拒")
    check(sw.clear_face_history("raw", cfg).get("ok") is False, "未隔离面清历史被拒")

    print("\n[3] 种子数据 + 清历史预览")
    seed_sessions(home, "work", 3)
    pv = sw.preview_clear("work", cfg)
    check(pv.get("ok") and pv["sessions"] == 3, "预览数到 3 个会话（实际 %s）" % pv.get("sessions"))
    check(bool(pv["size"]) and pv["size"] != "-", "预览算出了占用（%s）" % pv.get("size"))
    check(pv["snapAuto"] is True, "预览知道会自动快照")

    print("\n[4] 清历史：自动快照 + 归档到 .removed")
    rc = sw.clear_face_history("work", cfg)
    check(rc.get("ok") is True, "清历史成功")
    check(rc.get("sessions") == 3, "结果里带会话数 3")
    check(bool(rc.get("snapshot")), "清之前自动打了快照：%s" % rc.get("snapshot"))
    check(len(rc.get("moved") or []) >= 1, "数据挪进回收站（%d 份）" % len(rc.get("moved") or []))
    check(sw._count_session_dirs(os.path.join(home, "faces", "work", "sessions")) == 0,
          "清完之后这一面会话为 0")
    binr = sw.list_removed(cfg)
    check(bool(binr["items"]) and binr["total"] != "0 K", "回收站能看到归档（%s）" % binr["total"])

    print("\n[5] 回滚预览：会告诉我换下几个、找回几个")
    sid = rc["snapshot"]
    rp = sw.preview_restore("work", sid, cfg)
    check(rp.get("ok") is True, "回滚预览成功")
    check(rp["snapSessions"] == 3 and rp["curSessions"] == 0, "存档 3 / 当前 0")
    check(rp["back"] == 3 and rp["lost"] == 0, "会找回 3 个，不会换下任何会话")

    print("\n[6] 回滚：当前数据先进 .removed，再解包")
    rr = sw.restore_snapshot("work", sid, cfg)
    check(rr.get("ok") is True and rr.get("backup"), "回滚成功且报告了备份位置")
    check(sw._count_session_dirs(os.path.join(home, "faces", "work", "sessions")) == 3,
          "回滚后 3 个会话都回来了")
    titles = [s["title"] for s in sw.list_sessions("work", cfg)["sessions"]]
    check("第 1 个会话" in titles, "会话标题能读出来：%s" % titles)

    print("\n[7] 快照占用与保留策略")
    st = sw.snapshot_stats(cfg)
    check(st["rows"] and st["rows"][0]["name"] == "work", "快照占用按面统计（%s）" % st["total"])
    for _ in range(2):
        sw.snapshot_profile("work", cfg, stop=False)
    st = sw.snapshot_stats(cfg)
    check(st["rows"][0]["count"] == min(3, cfg["snapKeep"]), "份数受 snapKeep 约束（%d）"
          % st["rows"][0]["count"])

    print("\n[8] 导出完整包 → 导入到另一个 DSH_HOME")
    home2 = os.path.join(TMP, "home2")
    os.makedirs(home2, exist_ok=True)
    pk = sw.export_bundle("work", cfg, with_workspace=False)
    check(pk.get("ok") is True and os.path.isfile(pk.get("path") or ""), "导出 zip：%s" % pk.get("size"))
    cfg2 = sw.load_config()
    cfg2["dshHome"] = home2
    cfg2["profiles"] = {}
    sw.save_config(cfg2)
    ib = sw.import_bundle(pk["path"], cfg2)
    check(ib.get("ok") is True, "导入成功：%s" % (ib.get("parts") or ""))
    cfg2 = sw.load_config()
    check(sw._count_session_dirs(os.path.join(home2, "faces", "work", "sessions")) == 3,
          "新 home 里 3 个会话都在")
    check(sw._count_session_dirs(os.path.join(home, "faces", "work", "sessions")) == 3,
          "源 home 一个字节没动")
    try:
        os.remove(pk["path"])
    except Exception:
        pass

    print("\n[9] 回收站到期提醒（阈值可调）")
    sw._BIN_CACHE["data"] = None
    old_mb, old_days = sw.BIN_HINT_MB, sw.BIN_HINT_DAYS
    try:
        sw.BIN_HINT_MB, sw.BIN_HINT_DAYS = 1e9, 9999
        check(sw.bin_hint(cfg)["on"] is False, "量小又不老时不打扰")
        sw.BIN_HINT_MB, sw.BIN_HINT_DAYS = 0.0001, 9999
        sw._BIN_CACHE["data"] = None
        h = sw.bin_hint(cfg)
        check(h["on"] is True and "回收站" in h["text"], "超过容量阈值就提醒：%s" % h["text"])
        sw.BIN_HINT_MB, sw.BIN_HINT_DAYS = 1e9, 0
        sw._BIN_CACHE["data"] = None
        check(sw.bin_hint(cfg)["on"] is True, "超过天数阈值也提醒")
    finally:
        sw.BIN_HINT_MB, sw.BIN_HINT_DAYS = old_mb, old_days
        sw._BIN_CACHE["data"] = None

    print("\n[10] 每面一个固定颜色 / DPI 感知")
    check(sw.face_color("work") == sw.face_color("work"), "同名颜色稳定")
    check(sw.face_color("work") in sw._FACE_COLORS, "颜色来自固定色板")
    check(sw.face_color("work") != sw.face_color("raw"), "不同面颜色不同")
    if os.name == "nt":
        check(sw._enable_dpi_awareness() is True, "DPI 感知开启成功（重复调用无副作用）")

    print("\n[11] 状态接口带上颜色与回收站提醒")
    sw.invalidate_state()
    state = sw.build_state(cfg)
    colors = {p["name"]: p.get("color") for p in state["profiles"]}
    check(colors.get("work") == sw.face_color("work"), "档案状态里有颜色")
    check("bin" in state and "on" in state["bin"], "状态里有回收站提醒字段")

    print("\n[12] 删面预览：摊出会话数与占用，desktop 拒删")
    pd = sw.preview_delete("work", cfg)
    check(pd.get("ok") and pd["sessions"] == 3,
          "删面预览：%s 个会话 / %s" % (pd.get("sessions"), pd.get("size")))
    check(sw.preview_delete(sw.DESKTOP_PROFILE, cfg).get("ok") is False, "desktop 拒删")


if __name__ == "__main__":
    t0 = time.time()
    try:
        main()
    except Exception:
        traceback.print_exc()
        FAILED.append("异常中断")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("\n%s（%.1fs）" % ("全部通过" if not FAILED else "失败 %d 项：%s"
                            % (len(FAILED), FAILED), time.time() - t0))
    sys.exit(1 if FAILED else 0)
