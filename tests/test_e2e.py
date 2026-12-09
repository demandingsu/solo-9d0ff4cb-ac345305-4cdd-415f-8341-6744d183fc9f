#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端测试：生成样本 → 启动服务 → 校验解析/裁剪/拒绝逻辑。"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import make_samples  # noqa: E402

spec = importlib.util.spec_from_file_location("apng_app", os.path.join(ROOT, "app", "app.py"))
apng_app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apng_app)

PORT = 8123
BASE = "http://127.0.0.1:%d" % PORT

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("  PASS %s" % name)
    else:
        failed += 1
        print("  FAIL %s  %s" % (name, detail))


def post(path, body):
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})


def inspect(sample):
    code, body, _ = post("/api/inspect", sample)
    return code, json.loads(body.decode("utf-8"))


def export(sample, first, last):
    code, body, headers = post("/api/export?first=%d&last=%d" % (first, last), sample)
    if code == 200:
        return code, body, headers
    return code, json.loads(body.decode("utf-8")), headers


def main():
    tmp = tempfile.mkdtemp(prefix="apng_test_")
    samples = make_samples.build_samples(tmp)

    env = dict(os.environ, PORT=str(PORT))
    srv = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "app.py")],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/", timeout=1)
                break
            except Exception:
                time.sleep(0.2)
        else:
            print("服务未能启动")
            return 1

        print("== 页面 ==")
        with urllib.request.urlopen(BASE + "/") as r:
            html = r.read().decode("utf-8")
        check("首页可访问", r.status == 200 and "APNG" in html)

        print("== 完好样本 ==")
        code, info = inspect(samples["valid.apng"])
        check("解析成功", code == 200, info)
        check("帧数正确", info.get("frame_count") == 4, info.get("frame_count"))
        check("无坏帧", info.get("bad_frames") == [], info.get("bad_frames"))
        check("无受影响帧", not any(f["tainted"] for f in info["frames"]))
        delays = [(f["delay_num"], f["delay_den"]) for f in info["frames"]]
        check("停留时长读取正确",
              delays == [(1, 2), (1, 4), (1, 10), (2, 50)], delays)

        code, out, headers = export(samples["valid.apng"], 2, 3)
        check("选段导出成功", code == 200, out if code != 200 else "")
        ihdr, actl, frames, _ = apng_app.parse_apng(out)
        check("导出为 APNG 且帧数正确", actl[0] == 2 and len(frames) == 2)
        check("导出帧整幅画面",
              all(f["x"] == 0 and f["y"] == 0 and f["w"] == 64 and f["h"] == 48
                  for f in frames))
        check("导出保留停留时长",
              [(f["delay_num"], f["delay_den"]) for f in frames] == [(1, 4), (1, 10)])
        check("默认图即选段首帧", frames[0]["is_default"])
        states, shots = apng_app.simulate(ihdr, frames, keep_pixels=True,
                                          sel_first=1, sel_last=2)
        check("导出帧本身完好", not any(s["bad"] or s["tainted"] for s in states))
        f1, f2 = shots[1], shots[2]
        # 画布 64x48：帧2=红底+绿A(10,10,20x20)；帧3 再加蓝B(30,20,20x20)
        def px(buf, x, y):
            o = (y * 64 + x) * 4
            return tuple(buf[o:o + 4])
        check("导出帧1 角落为红", px(f1, 0, 0) == (200, 30, 30, 255), px(f1, 0, 0))
        check("导出帧1 区域A为绿", px(f1, 15, 15) == (30, 200, 30, 255), px(f1, 15, 15))
        check("导出帧1 区域B仍为红", px(f1, 35, 25) == (200, 30, 30, 255), px(f1, 35, 25))
        check("导出帧2 区域B变蓝", px(f2, 35, 25) == (30, 30, 200, 255), px(f2, 35, 25))
        check("导出帧2 区域A仍为绿", px(f2, 15, 15) == (30, 200, 30, 255), px(f2, 15, 15))
        check("Content-Length 与成品一致",
              int(headers.get("Content-Length", -1)) == len(out))
        check("X-Output-Size 与成品一致",
              int(headers.get("X-Output-Size", -1)) == len(out))

        print("== 坏帧 + dispose=清背景（后续恢复） ==")
        code, info = inspect(samples["bad_dispose_bg.apng"])
        check("解析成功", code == 200, info)
        check("坏帧为第2帧", info.get("bad_frames") == [2], info.get("bad_frames"))
        st = {f["index"]: f for f in info["frames"]}
        check("第2帧显示期间画布被污染", st[2]["tainted"])
        check("第3帧起画布恢复", not st[3]["tainted"] and not st[4]["tainted"])

        code, res, _ = export(samples["bad_dispose_bg.apng"], 1, 4)
        check("选段含坏帧被拒绝", code == 400 and res.get("bad_frames") == [2], res)
        check("拒绝原因标出坏帧号", "第 2 帧" in res.get("error", ""), res.get("error"))
        code, res, _ = export(samples["bad_dispose_bg.apng"], 2, 2)
        check("单选坏帧被拒绝", code == 400 and res.get("bad_frames") == [2], res)
        code, out, _ = export(samples["bad_dispose_bg.apng"], 3, 4)
        check("恢复后的选段可导出", code == 200, out if code != 200 else "")
        if code == 200:
            _, _, fr, _ = apng_app.parse_apng(out)
            check("恢复选段保留停留时长",
                  [(f["delay_num"], f["delay_den"]) for f in fr] == [(1, 10), (2, 50)])

        print("== 坏帧 + 污染残留（不可导出） ==")
        code, info = inspect(samples["bad_taint_lingers.apng"])
        check("坏帧为第2帧", info.get("bad_frames") == [2], info.get("bad_frames"))
        st = {f["index"]: f for f in info["frames"]}
        check("第3、4帧画面仍受污染",
              st[3]["tainted"] and st[4]["tainted"] and st[3]["sources"] == [2])
        code, res, _ = export(samples["bad_taint_lingers.apng"], 3, 4)
        check("受污染选段被拒绝", code == 400, res)
        check("拒绝原因标出坏帧号", res.get("bad_frames") == [2], res)
        check("受影响帧号一并标出", res.get("tainted_frames") == [3, 4], res)
        code, out, _ = export(samples["bad_taint_lingers.apng"], 1, 1)
        check("坏帧之前的完好选段可导出", code == 200, out if code != 200 else "")

        print("== 坏帧 + 整幅好帧覆盖恢复 ==")
        code, info = inspect(samples["bad_recover_cover.apng"])
        st = {f["index"]: f for f in info["frames"]}
        check("第3帧整幅覆盖后恢复", not st[3]["tainted"] and not st[4]["tainted"])
        code, out, _ = export(samples["bad_recover_cover.apng"], 3, 4)
        check("覆盖恢复后的选段可导出", code == 200, out if code != 200 else "")

        print("== 坏帧 + dispose=恢复上一帧 ==")
        code, info = inspect(samples["bad_dispose_prev.apng"])
        st = {f["index"]: f for f in info["frames"]}
        check("第3帧起画布恢复", not st[3]["tainted"] and not st[4]["tainted"])
        code, out, _ = export(samples["bad_dispose_prev.apng"], 3, 4)
        check("恢复上一帧后的选段可导出", code == 200, out if code != 200 else "")

        print("== 文件级错误 ==")
        code, res = inspect(samples["not_png.bin"])
        check("魔数错误被说明", code == 400 and "魔数错误" in res.get("error", ""), res)
        code, res = inspect(samples["truncated_tail.apng"])
        check("尾部截断被说明", code == 400 and "截断" in res.get("error", ""), res)
        code, res = inspect(samples["truncated_mid.apng"])
        check("块长越界/截断被说明",
              code == 400 and ("块长越界" in res.get("error", "")
                               or "截断" in res.get("error", "")), res)
        code, res = inspect(samples["plain.png"])
        check("非 APNG 被说明", code == 400 and "不是 APNG" in res.get("error", ""), res)
        code, res = inspect(samples["rgb.png"])
        check("非 RGBA 被说明", code == 400 and "8 位 RGBA" in res.get("error", ""), res)
        code, res = inspect(samples["interlaced.png"])
        check("隔行扫描被说明", code == 400 and "非隔行" in res.get("error", ""), res)
        code, res = inspect(samples["bad_fctl.apng"])
        check("控制信息损坏被说明",
              code == 400 and "控制信息损坏" in res.get("error", ""), res)

        print("== 重置点跳过（选段前的帧不解码） ==")
        code, out, _ = export(samples["valid.apng"], 4, 4)
        check("整幅帧单帧导出成功", code == 200, out if code != 200 else "")
        if code == 200:
            ih2, _, fr2, _ = apng_app.parse_apng(out)
            _, sh2 = apng_app.simulate(ih2, fr2, keep_pixels=True,
                                       sel_first=1, sel_last=1)
            check("重置点导出像素全黄",
                  all(b == 230 for b in sh2[1][0::4])
                  and all(b == 210 for b in sh2[1][1::4])
                  and all(b == 40 for b in sh2[1][2::4]))
        # 坏帧位于重置点之前：导出不受其影响
        code, out, _ = export(samples["bad_recover_cover.apng"], 3, 4)
        check("坏帧在重置点前仍可导出", code == 200, out if code != 200 else "")
        if code == 200:
            ih2, _, fr2, _ = apng_app.parse_apng(out)
            _, sh2 = apng_app.simulate(ih2, fr2, keep_pixels=True,
                                       sel_first=1, sel_last=2)
            check("重置点导出首帧全蓝",
                  all(b == 200 for b in sh2[1][2::4])
                  and all(b == 30 for b in sh2[1][0::4]))

        print("== 选段参数 ==")
        code, res, _ = export(samples["valid.apng"], 0, 2)
        check("首帧越界被拒绝", code == 400 and "选段越界" in res.get("error", ""), res)
        code, res, _ = export(samples["valid.apng"], 3, 2)
        check("首末倒置被拒绝", code == 400, res)
        code, res, _ = export(samples["valid.apng"], 1, 99)
        check("末帧越界被拒绝", code == 400, res)

        print("\n通过 %d 项，失败 %d 项" % (passed, failed))
        return 0 if failed == 0 else 1
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()


if __name__ == "__main__":
    sys.exit(main())
