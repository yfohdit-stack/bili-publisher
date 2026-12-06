"""v131.2 回归：封禁/满额/冷却提示必须点名是哪个账号。

v130 起这些状态按账号隔离，但横幅与顶栏额度胶囊还写着「当前账号」，
多账号时看不出是谁被封 —— 这里把 renderRateBanner 真跑一遍，断言标题带账号名。

运行：python3 tests/verify_v1312.py（需要 node，纯离线）
"""
import json
import os
import re
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_JS = os.path.join(BASE, "web", "app.js")

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"   [{extra}]" if extra and not cond else ""))


def extract_fn(src, marker="  function renderRateBanner() {"):
    i = src.index(marker)
    j = src.index("{", i)
    depth = 0
    while True:
        ch = src[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    return src[i:j + 1]


def extract_helper(src):
    i = src.index("  function activeAccountLabel() {")
    j = src.index("{", i)
    depth = 0
    while True:
        ch = src[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    return src[i:j + 1]


HARNESS = r"""
let els = {};
function $(id) {
  if (!els[id]) els[id] = {hidden: true, textContent: "", style: {width: ""}, dataset: {}};
  return els[id];
}
function humanWait(s) { const n = Math.max(1, Math.round(s)); return n + " 分钟"; }
let state = {
  tasks: [{status: "queued"}],
  accounts: [{id: "acc_a", uname: "26craft", mid: 698095213, active: true},
             {id: "acc_b", uname: "备用号", mid: 123, active: false}],
  activeAccount: "acc_a",
  rateUntil: 0, rateWait: 60, coverResumeAt: 0, quotaResumeAt: 0, quotaBanUntil: 0,
};
__HELPER__
__FN__
const NOW = 1000;
const cases = __SC__;
const out = [];
for (const sc of cases) {
  els = {};
  state.accountPauseReason = "";
  state.accountPauseError = "";
  state.accountRateUntil = 0;
  state.paused = false;
  state.pauseReason = "";
  state.coverResumeAt = 0;
  state.quotaResumeAt = 0;
  state.quotaBanUntil = 0;
  Object.assign(state, sc.state);
  const realNow = Date.now;
  Date.now = () => NOW * 1000;
  const box = $("rateBanner");
  renderRateBanner();
  Date.now = realNow;
  out.push({name: sc.name, hidden: !!box.hidden, mode: box.dataset.mode || "",
            title: (els["rateTitle"] || {}).textContent || "",
            text: (els["rateText"] || {}).textContent || ""});
}
console.log(JSON.stringify(out));
"""

CASES = [
    {"name": "137022 封禁", "state": {"accountPauseReason": "quota",
                                    "accountPauseError": "137022 投稿过于频繁",
                                    "quotaBanUntil": 1300}},
    {"name": "普通 24h 封禁", "state": {"accountPauseReason": "quota",
                                      "quotaBanUntil": 1300}},
    {"name": "额度满", "state": {"accountPauseReason": "quota", "quotaResumeAt": 1300}},
    {"name": "封面冷却", "state": {"accountPauseReason": "cover", "coverResumeAt": 1300}},
    {"name": "账号限流", "state": {"accountRateUntil": 1120}},
]

src = open(APP_JS, encoding="utf-8").read()
js = (HARNESS.replace("__HELPER__", extract_helper(src))
             .replace("__FN__", extract_fn(src))
             .replace("__SC__", json.dumps(CASES, ensure_ascii=False)))
tmp = os.path.join(tempfile.mkdtemp(prefix="banner132-"), "b.js")
open(tmp, "w", encoding="utf-8").write(js)
r = subprocess.run(["node", tmp], capture_output=True, text=True, timeout=60)
if r.returncode != 0:
    print(r.stdout, r.stderr)
    sys.exit("node 跑横幅逻辑失败")
out = {o["name"]: o for o in json.loads(r.stdout)}

print("\n[1] 横幅标题点名账号（26craft）")
for name in [c["name"] for c in CASES]:
    o = out[name]
    check(f"{name} 横幅可见", not o["hidden"], str(o))
    check(f"{name} 标题含账号名", "26craft" in o["title"], o["title"])
    check(f"{name} 正文也含账号名", "26craft" in o["text"], o["text"])

print("\n[2] 不同账号显示各自名字")
src2 = js.replace('"26craft"', '"备用号"').replace('activeAccount: "acc_a"', 'activeAccount: "acc_b"')
tmp2 = tmp.replace(".js", "-b.js")
open(tmp2, "w", encoding="utf-8").write(src2)
r2 = subprocess.run(["node", tmp2], capture_output=True, text=True, timeout=60)
out2 = {o["name"]: o for o in json.loads(r2.stdout or "[]")}
check("切到备用号后横幅跟着换名",
      "备用号" in out2["137022 封禁"]["title"], out2["137022 封禁"]["title"])

print("\n[3] 顶栏额度胶囊 / 入队提示也点名")
check("renderQuota 拼接账号名", 'qWho = "账号「" + activeAccountLabel() + "」"' in src)
check("额度满/封禁 toast 带账号名", src.count('activeAccountLabel() + "」处于 24h 投稿封禁') == 1
      and src.count('activeAccountLabel() + "」24h 额度已满') == 1)

print("\n[4] 没账号信息时不崩、退回中性说法")
check("helper 有兜底", '"当前账号"' in extract_helper(src))

print("\n[5] 版本与静态资源")
srv = open(os.path.join(BASE, "app", "server.py"), encoding="utf-8").read()
ver = re.search(r'APP_VERSION = "v([0-9.]+)"', srv).group(1)
check("版本 >= v131.2", tuple(int(x) for x in ver.split(".")) >= (131, 2), ver)
html = open(os.path.join(BASE, "web", "index.html"), encoding="utf-8").read()
tag = ver.replace(".", "")
check("?v= 与版本同步", f"app.js?v={tag}" in html and f"style.css?v={tag}" in html, tag)

print("\n" + "=" * 56)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败：" + "、".join(FAIL))
    sys.exit(1)
