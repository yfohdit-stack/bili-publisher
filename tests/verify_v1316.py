#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v131.6 校验：全站内容列统一向工作台看齐。

口径（用户定）：内容宽度一律按工作台那条栅格 —— 默认 880，≥1400 视口 1180，≥1800 视口 1400；
横幅、面包屑保持 shell 整宽，不再跟随内容列收窄。

此前：队列/日志/模板整宽 1604，消息中心 1040，自动投稿卡片 880（且标题整宽），
六个视图切来切去左边缘在 276 / 378 / 415 / 558 / 638 之间跳。

静态断言 CSS 规则；本地 5277 + playwright 可用时实测六视图同左同宽。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
HTML = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
SRV = open(os.path.join(ROOT, "app", "server.py"), encoding="utf-8").read()

VIEWS = ["view-head", "stat-strip", "wb-grid", "view-templates",
         "view-autopost", "view-messages", "view-logs"]

fails = []
def check(cond, msg):
    print(("  ok  " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

def rules_with(text):
    return [(m.group(1).strip(), m.group(2).strip())
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", CSS) if text in m.group(1)]

print("[1] 通用栅格：七个内容容器同一份宽度")
base = [c for s, c in rules_with(".shell > .view-logs")]
check(bool(base), "存在 .shell > .view-logs 规则（通用栅格锚点）")
for v in VIEWS:
    sel_ok = any((".shell > .%s" % v) in s for s, _ in rules_with(".shell > .view-logs"))
    check(sel_ok, "通用规则包含 .shell > .%s" % v)
check(any("max-width: 880px" in c for c in base), "默认宽度 880px")

print("[2] 旧的三处独立收窄已撤掉")
check("max-width: 1040px" not in CSS, "消息中心不再单独 1040")
check(".view-autopost { display: block; }" in CSS, "自动投稿卡片不再自带 880（宽度交给通用栅格）")
check('body[data-view="workbench"] .shell > .view-head' not in CSS.replace(
      '.shell > .view-head,\n  .shell > .view-head', ''), "工作台不再独占限宽选择器")

print("[3] 两个宽屏断点同步")
m1400 = re.search(r"@media \(min-width: 1400px\)\s*\{(.*?)\n\}", CSS, re.S)
seg = m1400.group(1) if m1400 else ""
check("max-width: 1180px" in seg and ".shell > .view-messages" in seg and ".shell > .view-logs" in seg,
      "≥1400px 断点：所有视图 1180px")
m1800 = re.search(r"@media \(min-width: 1800px\)\s*\{(.*?)\n\}", CSS, re.S)
seg2 = m1800.group(1) if m1800 else ""
check("max-width: 1400px" in seg2 and ".shell > .view-messages" in seg2 and ".shell > .view-logs" in seg2,
      "≥1800px 断点：所有视图 1400px")

print("[4] 横幅不走单视图专属规则")
check('data-view="workbench"] .shell > .rate-banner' not in CSS,
      "横幅没有「只有工作台收窄」这种单视图规则（v131.7 起并入通用栅格）")

print("[5] 版本号")
ver = re.search(r'APP_VERSION = "v([\d.]+)"', SRV).group(1)
check(float(ver) >= 131.6, "APP_VERSION ≥ v131.6（实际 v%s）" % ver)
check(min(int(x) for x in re.findall(r"\?v=(\d+)", HTML)) >= 1316, "静态资源 ?v ≥ 1316")

print("[6] 动态实测（可选）")
try:
    from playwright.sync_api import sync_playwright
except Exception:
    print("  skip  未安装 playwright")
else:
    import urllib.request
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5277"
    try:
        with urllib.request.urlopen(base_url + "/api/bootstrap", timeout=3) as r:
            alive = r.status == 200
    except Exception:
        alive = False
    if not alive:
        print("  skip  %s 不可访问" % base_url)
    else:
        expect = {1920: 1400, 1600: 1180, 1474: 1180, 1100: None, 900: None}
        bad = []
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path="/usr/local/bin/chromium", args=["--no-sandbox"])
            for w, want in expect.items():
                pg = br.new_page(viewport={"width": w, "height": 900})
                pg.goto(base_url + "/"); pg.wait_for_timeout(1200)
                ref = None
                for view in ("workbench", "queue", "autopost", "messages", "logs", "templates"):
                    pg.evaluate("(v)=>document.querySelector('button[data-view=\"'+v+'\"]').click()", view)
                    pg.wait_for_timeout(380)
                    r = pg.evaluate("""()=>{const g=s=>{const e=document.querySelector(s);if(!e)return null;
                        const b=e.getBoundingClientRect();return (b.width>3&&b.height>3)?[Math.round(b.left),Math.round(b.width)]:null;};
                        return {head:g('.view-head'),
                                content:g('#viewAutopost')||g('#viewMessages')||g('#viewLogs')||g('#viewTemplates')||g('.wb-grid')};}""")
                    if ref is None:
                        ref = r["head"]
                    ok = r["head"] and abs(r["head"][0]-ref[0]) <= 2 and abs(r["head"][1]-ref[1]) <= 2 \
                         and r["content"] and abs(r["content"][0]-ref[0]) <= 2 and abs(r["content"][1]-ref[1]) <= 2
                    if want and abs(ref[1] - min(want, ref[1])) > 2 and abs(ref[1]-want) > 2:
                        ok = False
                    if not ok:
                        bad.append((w, view, r["head"], r["content"], ref))
                print("  %s 基准 %s" % (w, ref))
                pg.close()
            br.close()
        check(not bad, "六视图标题/正文同左同宽（异常：%s）" % bad)

print()
if fails:
    print("FAILED %d 项：" % len(fails))
    for f in fails:
        print(" - " + f)
    sys.exit(1)
print("v131.6 OK")
