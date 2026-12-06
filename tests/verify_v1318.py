"""v131.8 回归：B站定时发布不能超过 15 天。

B站接口对「定时发布」的硬上限是 15 天，本地定时（schedule_mode=local）是程序
自己候到点再上传，不受这条限制。此前只有 worker._schedule_action 兜底判 fail：
用户能把 20 天后的 B站定时任务入队，等到 worker 跑到才失败，且前端输入框根本
不提示。本版把限制前移到「前端输入 + 入队接口 + 修改定时」三处。

运行：python3 tests/verify_v1318.py（python 部分纯离线；node 部分需要 node）
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

APP_JS = os.path.join(BASE, "web", "app.js")
SERVER_PY = os.path.join(BASE, "app", "server.py")
WORKER_PY = os.path.join(BASE, "app", "worker.py")

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"   [{extra}]" if extra and not cond else ""))


SRV = open(SERVER_PY, encoding="utf-8").read()
WK = open(WORKER_PY, encoding="utf-8").read()
JS = open(APP_JS, encoding="utf-8").read()

print("\n[1] 后端：常量 + 统一校验函数")
check("server 定义 BILI_SCHEDULE_MAX_DAYS = 15", "BILI_SCHEDULE_MAX_DAYS = 15" in SRV)
check("server 提供 publish_at_error()", "def publish_at_error(" in SRV)
# 入队处调用
i = SRV.index("定时发布时间不是合法的秒级时间戳")
check("入队校验调用 publish_at_error", "publish_at_error(" in SRV[i - 400:i + 600], SRV[i - 200:i + 400])
# 修改定时处调用
j = SRV.index('与投稿入口同一条规则')
check("修改定时校验调用 publish_at_error", "publish_at_error(" in SRV[j:j + 1200])
check("worker 用 SCHEDULE_MAX_DAYS 兜底", "SCHEDULE_MAX_DAYS = 15" in WK and
      "delta > SCHEDULE_MAX_DAYS * 86400" in WK)
check("worker 不再硬编 15 * 86400", "delta > 15 * 86400" not in WK)

print("\n[2] 前端：常量 / 上限 / 输入框 max / 切模式复检")
check("app.js 定义 15 天上限常量", "BILI_SCHEDULE_MAX_DAYS = 15" in JS)
check("publishAtError 校验 15 天", "at > biliScheduleMaxTs()" in JS)
check("syncPublishAtMin 设置 max", "el.max = scheduleModeValue()" in JS)
check("切定时方式时重算并复检", '"scheduleMode").addEventListener("change"' in JS
      or '$("scheduleMode").addEventListener("change"' in JS)
check("提示里带最晚可选", "最晚可选" in JS)

print("\n[3] 后端规则实测（publish_at_error）")
import importlib
server = importlib.import_module("app.server")
NOW = 1_800_000_000.0
D = 86400
cases = [
    ("过去 1 小时", NOW - 3600, "bili", True),
    ("B站定时 20 天", NOW + 20 * D, "bili", True),
    ("B站定时 15 天整", NOW + 15 * D, "bili", False),
    ("B站定时 14 天", NOW + 14 * D, "bili", False),
    ("B站定时 15 天 +1 秒", NOW + 15 * D + 1, "bili", True),
    ("本地定时 40 天", NOW + 40 * D, "local", False),
    ("旧任务无 mode（按 B站）40 天", NOW + 40 * D, "", True),
]
for name, ts, mode, should_fail in cases:
    err = server.publish_at_error(ts, mode, now=NOW)
    check(name + (" → 拦下" if should_fail else " → 放行"),
          bool(err) == should_fail, err or "(空)")

print("\n[4] 前端规则实测（node 跑 publishAtError / syncPublishAtMin）")
start = JS.index("  function toLocalInputValue(ts) {")
end = JS.index("  const PAGE_SIZE")
SEG = JS[start:end]

HARNESS = r"""
const els = {};
function $(id) { if (!els[id]) els[id] = {value: "", min: "", max: ""}; return els[id]; }
Date.now = () => 1700000000000;
__SEG__
function fmt(ts) {
  const d = new Date(ts), p = (n) => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
    "T" + p(d.getHours()) + ":" + p(d.getMinutes());
}
const D = 86400000, NOW = 1700000000000;
const out = {};
function run(name, mode, offsetMs) {
  $("scheduleMode").value = mode;
  $("publishAt").value = fmt(NOW + offsetMs);
  out[name] = publishAtError();
}
run("local20", "local", 20 * D);
run("bili20", "bili", 20 * D);
run("bili15", "bili", 15 * D);
run("bili14", "bili", 14 * D);
run("bili14_9", "bili", 14 * D + 21 * 3600000);
run("past", "bili", -3600000);
$("publishAt").value = "";
out["empty"] = publishAtError();
// max 跟随模式
$("scheduleMode").value = "local"; $("publishAt").value = fmt(NOW + D);
syncPublishAtMin();
out["max_local"] = $("publishAt").max || "";
$("scheduleMode").value = "bili"; syncPublishAtMin();
out["max_bili"] = $("publishAt").max || "";
console.log(JSON.stringify(out));
"""

if not shutil.which("node"):
    print("  skip  未安装 node")
else:
    tmp = os.path.join(tempfile.mkdtemp(prefix="sched1318-"), "s.js")
    open(tmp, "w", encoding="utf-8").write(HARNESS.replace("__SEG__", SEG))
    r = subprocess.run(["node", tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print(r.stdout, r.stderr)
        check("node 跑前端定时校验", False, (r.stderr or "").strip().splitlines()[-1:] or "")
    else:
        o = json.loads(r.stdout)
        check("本地定时 20 天 → 放行", o["local20"] == "", o.get("local20"))
        check("B站定时 20 天 → 报 15 天", "15 天" in o["bili20"], o.get("bili20"))
        check("B站定时 15 天整 → 留余量拦下", "15 天" in o["bili15"], o.get("bili15"))
        check("B站定时 14 天 → 放行", o["bili14"] == "", o.get("bili14"))
        check("B站定时 14 天 21 时 → 放行", o["bili14_9"] == "", o.get("bili14_9"))
        check("过去时刻 → 提示晚于当前", "晚于当前时间" in o["past"], o.get("past"))
        check("空值不报错", o["empty"] == "", o.get("empty"))
        check("本地定时清空 max", o["max_local"] == "", o.get("max_local"))
        check("B站定时 max 非空（≈15 天 - 5 分钟）", o["max_bili"] != "", o.get("max_bili"))

print("\n[5] 版本号")
ver = re.search(r'APP_VERSION = "v([\d.]+)"', SRV).group(1)
check("APP_VERSION ≥ v131.8", float(ver) >= 131.8, ver)
HTML = open(os.path.join(BASE, "web", "index.html"), encoding="utf-8").read()
check("静态资源 ?v ≥ 1318", min(int(x) for x in re.findall(r"\?v=(\d+)", HTML)) >= 1318)

print()
if FAIL:
    print("FAILED %d / %d" % (len(FAIL), len(FAIL) + len(PASS)))
    for f in FAIL:
        print(" - " + f)
    sys.exit(1)
print("v131.8 OK (%d 项)" % len(PASS))
