"""v120 回归：队列超过 200 条不再被截断。

v120 之前 store.list_tasks() 默认 LIMIT 200：队列页只显示最近 200 条，更早的
任务在界面里消失。同一上限还连累 bootstrap、一键清理已完成、稿件按 bvid
匹配、自动投稿的「源文件已变化」复核和清理体积统计。

运行：python3 tests/verify_v120.py（需要 node，纯离线）
"""

import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.chdir(BASE)

# 数据目录指到临时位置：会建几百条任务，不能碰真实 data/
pkg = types.ModuleType("app")
pkg.__path__ = [os.path.join(BASE, "app")]
sys.modules["app"] = pkg
TMP = tempfile.mkdtemp(prefix="bili-v120-")
store = importlib.import_module("app.store")
store.DATA_DIR = TMP
store.DB_PATH = os.path.join(TMP, "publish.db")
store.CONFIG_PATH = os.path.join(TMP, "config.json")
store.init_db()
worker = importlib.import_module("app.worker")
worker.HISTORY_FILE = os.path.join(TMP, "upload_history.json")
worker._notify = lambda *a, **k: None
autopost = importlib.import_module("app.autopost")

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"   [{extra}]" if extra and not cond else ""))


def read(rel):
    return open(os.path.join(BASE, rel), encoding="utf-8").read()


def extract_fn(src, marker):
    """按大括号配对取出函数源码（含缩进，直接可执行）。"""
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


TOTAL = 250            # 刻意跨过旧的 200 上限
DONE = 10              # 其中已结束的任务数

# ---------------------------------------------------------------- 1. 版本号
print("\n[1] 版本号与静态资源")
server = importlib.import_module("app.server")
tag = server.APP_VERSION.lstrip("v").replace(".", "")
html = read("web/index.html")
check("APP_VERSION 不低于 v120", int(server.APP_VERSION.lstrip("v").split(".")[0]) >= 120, server.APP_VERSION)
check("index.html 静态资源 ?v= 与 APP_VERSION 一致",
      f"style.css?v={tag}" in html and f"app.js?v={tag}" in html, tag)
check("index.html 没有残留旧版本号", not re.search(r"\?v=\d+", html.replace(f"?v={tag}", "")))


# ------------------------------------------------------------ 2. 存储层
print("\n[2] 存储层：默认不截断")
store_py = read("app/store.py")
i = store_py.index("def list_tasks(")
fn = store_py[i:store_py.index("\ndef ", i)]      # Python 函数没有大括号，切到下一条 def
check("list_tasks 默认 limit=None", "limit: Optional[int] = None" in fn, fn.splitlines()[0])
fn_code = fn.split('"""', 2)[2]                  # 去掉 docstring，只查代码
check("list_tasks 代码里没有写死的 LIMIT 数字", not re.search(r"LIMIT\s+\d", fn_code) and "limit: int = 200" not in fn)

# 最老的一条：queued + 「源文件已变化」，用来验证 autopost 复核能越过 200 条看到它
OLDEST_PATH = os.path.join(TMP, "oldest.flv")
open(OLDEST_PATH, "wb").close()
oldest = store.create_task({"title": "最老的一条", "status": "queued",
                            "autopost_meta": json.dumps({"rule_id": "r1"}),
                            "files": [{"path": OLDEST_PATH, "name": "oldest.flv"}]})
store.update_task(oldest["id"], status="queued", message="源文件已变化，等待录制完成")
time.sleep(0.01)

ids = [oldest["id"]]
done_ids = []
for i in range(TOTAL - 1):
    tid = store.create_task({"title": f"任务 {i:03d}", "desc": "简介" * 40,
                             "tags": ["录播", "直播回放"], "files": [{"path": f"/nonexistent/{i}.mp4",
                                                                     "name": f"{i}.mp4", "size": 1000}]})["id"]
    ids.append(tid)
    # 已结束的任务放在中间偏早的位置：从最新往回数第 205–214 条，旧上限看不到
    if 36 <= i < 36 + DONE:
        store.update_task(tid, status="success", bvid=f"BV1old{i:04d}")
        done_ids.append(tid)
newest = ids[-1]

tasks = store.list_tasks()
check(f"list_tasks() 返回全部 {TOTAL} 条", len(tasks) == TOTAL, len(tasks))
check("最新的一条排第一", tasks[0]["id"] == newest, tasks[0]["id"])
check("最老的一条排最后（旧版被 LIMIT 200 截掉）", tasks[-1]["id"] == oldest["id"], tasks[-1]["id"])
check("list_tasks(limit=None) 同样返回全部", len(store.list_tasks(limit=None)) == TOTAL)
check("显式 limit 仍然生效", len(store.list_tasks(limit=5)) == 5)
check("显式 limit 取的是最新的 N 条", [t["id"] for t in store.list_tasks(limit=3)] == ids[-1:-4:-1])
check("顺序为 created_at 倒序", [t["id"] for t in tasks] == ids[::-1])


# ------------------------------------------------------------ 3. 接口
print("\n[3] 接口：/api/tasks 与 bootstrap 下发全量")
server._account = lambda force=False: {"logged_in": False, "mid": 0, "uname": ""}
server.warm_account_faces_async = lambda: None
partitions = importlib.import_module("app.partitions")
partitions.load = lambda cfg: [(21, "日常/日常")]
client = server.app.test_client()

r = client.get("/api/tasks")
body = r.get_json() or {}
check("/api/tasks 返回 200", r.status_code == 200, r.status_code)
check(f"/api/tasks 下发全部 {TOTAL} 条", len(body.get("tasks") or []) == TOTAL, len(body.get("tasks") or []))
check("/api/tasks 末尾是最老的一条", (body.get("tasks") or [{}])[-1].get("id") == oldest["id"])
check("/api/tasks 条目字段完整（source/files/desc 仍在）",
      all(k in (body.get("tasks") or [{}])[0] for k in ("source", "files", "desc", "bvid", "status")))
r = client.get("/api/bootstrap")
body = r.get_json() or {}
check(f"/api/bootstrap tasks 下发全部 {TOTAL} 条", len(body.get("tasks") or []) == TOTAL, len(body.get("tasks") or []))
check("/api/bootstrap 版本不低于 v120",
      int(str(body.get("version") or "v0").lstrip("v").split(".")[0]) >= 120, str(body.get("version")))


# ------------------------------------------------------ 4. 被上限连累的逻辑
print("\n[4] 同走 list_tasks() 的逻辑现在能看到全部任务")

# 自动投稿：「源文件已变化」复核会访问到最老的那条（alive 里出现它的文件路径）
alive = set()
autopost._recheck_queued({"rules": [{"id": "r1", "stable_secs": 120}]}, time.time(), alive)
check("autopost 复核越过 200 条访问到最老的 queued 任务", OLDEST_PATH in alive, str(len(alive)))

# 稿件列表按 bvid 匹配本站任务：第 205–214 条已投稿件以前匹配不到（丢「自动」标记和编辑入口）
mine = {t.get("bvid"): t for t in store.list_tasks() if t.get("bvid")}
check(f"按 bvid 建索引包含全部 {DONE} 条旧已投稿务", len(mine) == DONE and all(
    mine.get(f"BV1old{i:04d}") for i in range(36, 36 + DONE)), str(sorted(mine)))

# 一键清理已完成：旧版只能清掉最近 200 条里的，第 205–214 条清不到
r = client.post("/api/tasks/clear_done")
body = r.get_json() or {}
check("clear_done 返回 200", r.status_code == 200, r.status_code)
check(f"clear_done 清掉全部 {DONE} 条已结束任务", body.get("removed") == DONE, str(body))
left = store.list_tasks()
check(f"清理后剩 {TOTAL - DONE} 条", len(left) == TOTAL - DONE, len(left))
check("清理后最老的一条仍在", left[-1]["id"] == oldest["id"])

# worker 清理体积统计：对全部任务求和
files_total = sum(len(t.get("files") or []) for t in store.list_tasks())
check("体积统计遍历全部任务", files_total == TOTAL - DONE, files_total)

# 源码护栏：所有调用方都不再传小的 limit（worker 的 5000 是显式上限，保留）
callers = []
for rel in ("app/server.py", "app/autopost.py", "app/worker.py"):
    for m in re.finditer(r"store\.list_tasks\(([^)]*)\)", read(rel)):
        callers.append((rel, m.group(1).strip()))
check("没有调用方传 ≤200 的 limit", all(a in ("", "limit=5000") for _, a in callers), str(callers))


# ------------------------------------------------------------ 5. 前端
print("\n[5] 前端：分页承载 >200 条")
js = read("web/app.js")
check("分页渲染仍是「上一页/下一页 + 页码 + 跳页」",
      'data-page="prev"' in js and 'data-page="next"' in js and 'id="queueJump"' in js)
check("跳页输入框有处理逻辑", "queueJump" in js.split("function renderPager")[1])

# 用 node 跑真实的 renderPager：第 25 页 / 共 250 条
pager_fn = extract_fn(js, "function renderPager(")
script = f"""
let html = "";
const $ = (id) => (id === "queuePager" ? {{ set innerHTML(v) {{ html = v; }} }} : null);
const PAGE_SIZE = 10;
const state = {{ page: 25 }};
{pager_fn}
renderPager(250, 25);
console.log(html);
"""
tmp_js = os.path.join(tempfile.mkdtemp(prefix="v120-"), "pager.js")
open(tmp_js, "w", encoding="utf-8").write(script)
out = subprocess.run(["node", tmp_js], capture_output=True, text=True).stdout
check("第 25 页显示 241–250 / 共 250 条", "241–250 / 共 250 条" in out, out.strip()[:120])
check("页码显示 25 / 25", "25 / 25" in out, out.strip()[:120])
check("最后一页「下一页」禁用", "data-page=\"next\" disabled" in out)
check("跳页输入框上限 25", 'max="25"' in out)


# ------------------------------------------------------------ 结果
print("\n" + "=" * 56)
if FAIL:
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    for n in FAIL:
        print("  ✗ " + n)
    sys.exit(1)
print(f"通过 {len(PASS)} 项，失败 0 项")
print("v120 回归全部通过")
