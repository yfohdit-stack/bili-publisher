"""v131.1 回归：通知设置保存后不再被清空。

v131 里 `/api/config` 对 notify 段写的是 `notify.normalize(body["notify"])`，
但 `notify.normalize()` 读的是整份 config 的 notify 段（`cfg["notify"]`），
传子字典进去等于传了个没有 notify 键的配置 —— 归一化结果全是默认值，
于是「保存设置」会把 Webhook 地址清空、事件开关全部重置回勾选。

运行：python3 tests/verify_v1311.py（纯离线，用 flask test_client）
"""
import importlib
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"   [{extra}]" if extra and not cond else ""))


server = importlib.import_module("app.server")
store = importlib.import_module("app.store")
notify = importlib.import_module("app.notify")

# 真实配置里可能开着 Token 鉴权（UI 测试会打开它），这里只测保存链路，先放开鉴权
server._web_auth = lambda cfg=None: {"enabled": False, "mode": "token",
                                     "token": "", "username": "", "password": ""}

client = server.app.test_client()

print("\n[1] 保存通知设置：地址与事件开关都要落库")
body = {"notify": {"enabled": True, "url": "http://127.0.0.1:1/hook",
                   "kind": "auto", "chat_id": "chat-1", "timeout": 6.0,
                   "events": {"task": True, "rate": True, "quota": True,
                              "resume": False, "message": True}}}
r = client.post("/api/config", json=body)
check("POST /api/config 200", r.status_code == 200, str(r.status_code))
saved = store.load_config().get("notify") or {}
check("地址保存成功", saved.get("url") == "http://127.0.0.1:1/hook", str(saved.get("url")))
check("chat_id 保存成功", saved.get("chat_id") == "chat-1", str(saved.get("chat_id")))
check("事件开关保存成功（resume 关掉）",
      (saved.get("events") or {}).get("resume") is False, str(saved.get("events")))
check("其它事件仍为开",
      all((saved.get("events") or {}).get(k) is True for k in ("task", "rate", "quota", "message")),
      str(saved.get("events")))

print("\n[2] 下发与回显一致")
boot = client.get("/api/bootstrap").get_json() or {}
nt = (boot.get("config") or {}).get("notify") or {}
check("/api/bootstrap 下发保存后的地址（config.notify）", nt.get("url") == "http://127.0.0.1:1/hook", str(nt.get("url")))
check("/api/bootstrap 下发事件开关", (nt.get("events") or {}).get("resume") is False,
      str(nt.get("events")))

print("\n[3] 归一化口径没被改坏")
check("notify.normalize 仍按整份 config 取值",
      notify.normalize({"notify": {"url": "http://a/b"}}).get("url") == "http://a/b")
check("空段落回默认（enabled=True、事件全开）",
      notify.normalize({}).get("enabled") is True
      and all(notify.normalize({})["events"].values()))

print("\n[4] 版本")
check("APP_VERSION >= v131.1",
      tuple(int(x) for x in server.APP_VERSION.lstrip("v").split(".")) >= (131, 1),
      server.APP_VERSION)
html = open(os.path.join(BASE, "web", "index.html"), encoding="utf-8").read()
tag = server.APP_VERSION.lstrip("v").replace(".", "")
check("静态资源 ?v= 同步", f"app.js?v={tag}" in html and f"style.css?v={tag}" in html, tag)

# 收尾：把地址还原为空，避免测试值留在真实配置里
RESET = {"enabled": True, "url": "", "kind": "auto", "chat_id": "", "timeout": 6.0,
         "events": {"task": True, "rate": True, "quota": True, "resume": True, "message": True}}
store.patch_config({"notify": notify.normalize({"notify": RESET})})

print("\n" + "=" * 56)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败：" + "、".join(FAIL))
    sys.exit(1)
