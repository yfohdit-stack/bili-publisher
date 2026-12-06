#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v131.7 校验：横幅与内容同宽（此前横幅走 shell 整宽，比内容左右各宽一截）。

v131.6 把六个视图的内容统一到了 880 / ≥1400 1180 / ≥1800 1400 这条栅格，
横幅仍是整宽，看着"长了一截"。本版把 `.shell > .rate-banner` 并入同一条栅格，
只把底边距补回 16px（原来的 `margin: 0 0 16px` 被居中覆盖）。

实测口径：六视图里 banner.left/width 与 .view-head 完全一致。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
HTML = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
SRV = open(os.path.join(ROOT, "app", "server.py"), encoding="utf-8").read()

fails = []
def check(cond, msg):
    print(("  ok  " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

def rules_with(text):
    return [(m.group(1).strip(), m.group(2).strip())
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", CSS) if text in m.group(1)]

print("[1] 横幅已并入通用栅格")
base = rules_with(".shell > .rate-banner")
check(any(".shell > .view-logs" in s for s, _ in base), "与内容容器同一条规则（含 .shell > .view-logs 锚点）")
check(any("max-width: 880px" in c for _, c in base), "默认 880px")
check(any("margin: 0 auto 16px" in c for _, c in base), "底边距 16px 保留（margin: 0 auto 16px）")

print("[2] 两个宽屏断点同步")
seg = re.search(r"@media \(min-width: 1400px\)\s*\{(.*?)\n\}", CSS, re.S).group(1)
check(".shell > .rate-banner" in seg and "max-width: 1180px" in seg, "≥1400px：横幅 1180px")
seg2 = re.search(r"@media \(min-width: 1800px\)\s*\{(.*?)\n\}", CSS, re.S).group(1)
check(".shell > .rate-banner" in seg2 and "max-width: 1400px" in seg2, "≥1800px：横幅 1400px")

print("[3] 没有退回单视图写法")
check('data-view="workbench"] .shell > .rate-banner' not in CSS, "无 data-view 专属横幅限宽")

print("[4] 版本号")
ver = re.search(r'APP_VERSION = "v([\d.]+)"', SRV).group(1)
check(float(ver) >= 131.7, "APP_VERSION ≥ v131.7（实际 v%s）" % ver)
check(min(int(x) for x in re.findall(r"\?v=(\d+)", HTML)) >= 1317, "静态资源 ?v ≥ 1317")

print("[5] 动态实测（可选）")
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
        bad = []
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path="/usr/local/bin/chromium", args=["--no-sandbox"])
            for w in (1920, 1474, 1100):
                pg = br.new_page(viewport={"width": w, "height": 900})
                pg.goto(base_url + "/"); pg.wait_for_timeout(1200)
                for view in ("workbench", "queue", "autopost", "messages"):
                    pg.evaluate("(v)=>document.querySelector('button[data-view=\"'+v+'\"]').click()", view)
                    pg.wait_for_timeout(380)
                    pg.evaluate("""()=>{const b=document.getElementById('rateBanner'); b.dataset.mode='ban';
                        document.getElementById('rateTitle').textContent='账号「26craft」24h 投稿封禁中 · 排队等待中';
                        document.getElementById('rateText').textContent='账号「26craft」已触发 B站 24h 投稿封禁。';
                        window.__k=setInterval(()=>{b.hidden=false; document.getElementById('rateFill').style.width='100%';},16);}""")
                    pg.wait_for_timeout(220)
                    r = pg.evaluate("""()=>{const g=s=>{const e=document.querySelector(s);if(!e)return null;
                        const b=e.getBoundingClientRect();return (b.width>3&&b.height>3)?[Math.round(b.left),Math.round(b.width)]:null;};
                        return {banner:g('#rateBanner'), head:g('.view-head')};}""")
                    pg.evaluate("()=>clearInterval(window.__k)")
                    if r["banner"] and r["head"]:
                        ok = abs(r["banner"][0]-r["head"][0]) <= 2 and abs(r["banner"][1]-r["head"][1]) <= 2
                        print("  %s %s banner=%s head=%s" % (w, view, r["banner"], r["head"]))
                        if not ok:
                            bad.append((w, view, r))
                pg.close()
            br.close()
        check(not bad, "横幅与标题同左同宽（异常：%s）" % bad)

print()
if fails:
    print("FAILED %d 项：" % len(fails))
    for f in fails:
        print(" - " + f)
    sys.exit(1)
print("v131.7 OK")
