"""v131.3 回归：一个号被封，绝不能把封禁算到另一个号头上。

v131.2 之前 `set_account_ban()` 会把当前账号的封禁同时写进顶层 `quota_ban_until`，
`get_account_ban()` 的旧配置兼容分支又会在 `quota_bans` 为空时回退读顶层值 ——
A 号被封、桶被清空后切到从未触发的 B 号，B 也会读到同一个截止时刻，横幅照样显示封禁。

本测试全程用临时配置文件，不碰 data/config.json。

运行：python3 tests/verify_v1313.py
"""
import importlib
import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"   [{extra}]" if extra and not cond else ""))


store = importlib.import_module("app.store")

# 临时配置文件：拷一份真实配置当底子，只改测试需要的字段
tmpdir = tempfile.mkdtemp(prefix="cfg1313-")
TMP_CFG = os.path.join(tmpdir, "config.json")
with open(store.CONFIG_PATH, "r", encoding="utf-8") as f:
    base = json.load(f)
store.CONFIG_PATH = TMP_CFG

A, B = "acc_698095213", "acc_323733627"
FUTURE = time.time() + 3600


def write_cfg(**kw):
    cfg = json.loads(json.dumps(base))
    cfg.update({
        "active_account": A,
        "accounts": [
            {"id": A, "mid": 698095213, "uname": "26craft", "cookie": {}, "added_at": 1},
            {"id": B, "mid": 323733627, "uname": "25craft", "cookie": {}, "added_at": 2},
        ],
        "quota_bans": {},
        "quota_ban_until": 0.0,
        "quota_paused": {},
    })
    cfg.update(kw)
    with open(TMP_CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    store.invalidate_config_cache()


print("\n[1] 多账号：顶层残留不再套给别的账号")
write_cfg(quota_ban_until=FUTURE)          # 旧版留下的顶层残留（无 quota_paused 线索）
# v131.4：无线索时归当前激活账号 A，但只写 A 的桶，绝不套给 B
check("落回当前激活账号 A 的桶", abs(store.get_account_ban(A) - FUTURE) < 1,
      str(store.get_account_ban(A)))
check("未触发的 B 号读不到封禁", store.get_account_ban(B) == 0.0,
      str(store.get_account_ban(B)))

print("\n[2] 迁移：顶层残留被清掉，不再参与判定")
cfg = store.load_config()
check("加载后顶层 quota_ban_until 清零", float(cfg.get("quota_ban_until") or 0) == 0.0,
      str(cfg.get("quota_ban_until")))
check("只塞给当前激活账号，不塞给别的号",
      abs(float((cfg.get("quota_bans") or {}).get(A) or 0) - FUTURE) < 1
      and float((cfg.get("quota_bans") or {}).get(B) or 0) == 0.0,
      str(cfg.get("quota_bans")))

print("\n[3] 只封 A：A 有、B 没有")
write_cfg()
store.set_account_ban(A, FUTURE)
cfg = store.load_config()
check("A 写进自己的桶", float((cfg.get("quota_bans") or {}).get(A) or 0) > time.time(),
      str(cfg.get("quota_bans")))
check("多账号不再同步写顶层", float(cfg.get("quota_ban_until") or 0) == 0.0,
      str(cfg.get("quota_ban_until")))
check("A 读到封禁", store.get_account_ban(A) > time.time())
check("B 读到 0", store.get_account_ban(B) == 0.0, str(store.get_account_ban(B)))

print("\n[4] 清掉 A 的封禁后，两个号都干净")
store.set_account_ban(A, 0)
check("A 解封", store.get_account_ban(A) == 0.0)
check("B 仍为 0", store.get_account_ban(B) == 0.0)

print("\n[5] 单账号旧配置仍然兼容顶层字段")
write_cfg(active_account=A, accounts=[{"id": A, "mid": 698095213, "uname": "26craft",
                                      "cookie": {}, "added_at": 1}],
          quota_ban_until=FUTURE)
store.invalidate_config_cache()
check("单账号读顶层值", store.get_account_ban(A) == FUTURE, str(store.get_account_ban(A)))
cfg = store.load_config()
check("单账号迁移时搬进桶", float((cfg.get("quota_bans") or {}).get(A) or 0) == FUTURE,
      str(cfg.get("quota_bans")))
check("单账号迁移后顶层清零", float(cfg.get("quota_ban_until") or 0) == 0.0)

print("\n[6] 队列下发：切到 B 时横幅数据为空")
write_cfg()
store.set_account_ban(A, FUTURE)
store.set_active_account(B)
store.invalidate_config_cache()
server = importlib.import_module("app.server")
qp = server._queue_payload()
check("当前账号是 B", store.active_account_id() == B, store.active_account_id())
check("account_pause_reason 为空", qp["account_pause_reason"] == "", str(qp["account_pause_reason"]))
check("quota_ban_until 为 0", qp["quota_ban_until"] == 0.0, str(qp["quota_ban_until"]))
check("quota_resume_at 为 0", qp["quota_resume_at"] == 0.0, str(qp["quota_resume_at"]))
check("前端不会因此显示封禁 banner",
      qp["account_pause_reason"] != "quota" and qp["quota_ban_until"] <= time.time())
check("A 的封禁仍在快照里（列表可标注）", A in (qp["blocked_accounts"] or {}),
      str(list((qp["blocked_accounts"] or {}).keys())))

print("\n[7] 切回 A：A 自己的封禁照常显示")
store.set_active_account(A)
store.invalidate_config_cache()
qp = server._queue_payload()
check("A 的 reason = quota", qp["account_pause_reason"] == "quota", str(qp["account_pause_reason"]))
check("A 的 ban_until 正确", qp["quota_ban_until"] > time.time(), str(qp["quota_ban_until"]))

print("\n[8] 版本")
srv = open(os.path.join(BASE, "app", "server.py"), encoding="utf-8").read()
ver = [ln.split('"')[1] for ln in srv.splitlines() if "APP_VERSION =" in ln][0]
check("版本 >= v131.3", tuple(int(x) for x in ver.lstrip("v").split(".")) >= (131, 3), ver)

print("\n" + "=" * 56)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败：" + "、".join(FAIL))
    sys.exit(1)
