"""D45 完整链路验证：曲库同步 → 宿主归档回填 → 集成版续接提取 → 幂等。"""
import asyncio
import json
import os
import subprocess
import sys
import uuid

from app.core.database import SessionLocal
from app.core.time import utcnow
from app.models.content import ContentItem, ItemEvent, SourceConfig
from app.models.credential import PlatformCredential
from app.models.system_setting import SystemSetting
from app.services.sync.songloft import SongloftFetcher
from app.services.sync.songloft_behavior import extract, CHECKPOINT_KEY

FAIL = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        FAIL.append(name)


async def noop(p):
    pass


def main():
    with SessionLocal() as db:
        cred = PlatformCredential(
            id=uuid.uuid4().hex, platform="songloft", credential_type="password",
            credential_data=json.dumps({"username": os.environ["SL_USER"], "password": os.environ["SL_PASS"]}),
            display_name="Songloft 验证", status="active",
            extra_info={"base_url": "http://192.168.1.103:58091"},
        )
        db.add(cred)
        db.flush()
        source = SourceConfig(
            id=uuid.uuid4().hex, name="Songloft", source_type="sync.songloft",
            is_active=True, schedule_enabled=False, credential_id=cred.id,
        )
        db.add(source)
        db.commit()

        # 1. 曲库同步
        r = asyncio.run(SongloftFetcher().fetch_and_sync(db, source, cred.credential_data, {}, noop))
        check("曲库同步", r.success, str(r.stats if r.success else r.error))

        # 2. 回填（宿主归档）
        p = subprocess.run([sys.executable, "/import.py", "/archive"], capture_output=True, text=True)
        print(p.stdout[-800:])
        check("回填脚本退出码 0", p.returncode == 0, p.stderr[-300:] if p.returncode else "")
        n1 = db.query(ItemEvent).filter(ItemEvent.type == "played", ItemEvent.origin == "sync:songloft").count()
        check("回填产生 played 事件（>=190，电台无条目跳过）", n1 >= 190, f"n={n1}")
        cp = json.loads(db.get(SystemSetting, CHECKPOINT_KEY).value)
        check("checkpoint 推进到归档末端", cp.get("last_log_ts", "") >= "2026-12-19", str(cp))
        migrated = db.query(ItemEvent).filter(
            ItemEvent.type == "played", ItemEvent.meta["migrated"].astext == "true").count()
        check("回填事件带 migrated 标记", migrated == n1, f"{migrated}/{n1}")

        # 3. 集成版续接提取（只处理归档末端之后）
        stats = extract(db, source)
        print("续接 extract:", json.dumps(stats, ensure_ascii=False))
        check("续接只处理归档末端之后（远小于归档 10882）", 0 <= stats["events_new"] < 5000 and stats["unparsed"] == 0, str(stats["events_new"]))
        n2 = db.query(ItemEvent).filter(ItemEvent.type == "played", ItemEvent.origin == "sync:songloft").count()
        check("续接后事件数 >= 回填数", n2 >= n1, f"{n1} -> {n2}")

        # 4. 幂等：extract 复跑 + 回填复跑
        stats2 = extract(db, source)
        check("extract 复跑幂等", stats2["events_new"] == 0 and stats2["sessions_new"] == 0, str(stats2))
        p2 = subprocess.run([sys.executable, "/import.py", "/archive"], capture_output=True, text=True)
        check("回填复跑幂等（新写 0）", p2.returncode == 0 and "本次新写 0" in p2.stdout, p2.stdout[-200:])
        n3 = db.query(ItemEvent).filter(ItemEvent.type == "played", ItemEvent.origin == "sync:songloft").count()
        check("事件总数复跑不变", n3 == n2, f"{n2} -> {n3}")

        # 5. 已知案例仍在（回填覆盖 12-19 白天的跳过）
        item = db.query(ContentItem).filter(ContentItem.external_id == "songloft:1912").first()
        case = db.query(ItemEvent).filter(
            ItemEvent.content_id == item.id, ItemEvent.type == "played",
            ItemEvent.meta["outcome"].astext == "skipped").all()
        check("明月杭州夜跳过事件存在", any(abs((e.meta or {}).get("duration", 0) - 52.3) < 1 for e in case),
              str([(e.at.isoformat(), (e.meta or {}).get("duration")) for e in case]))

    print("\n==== RESULT:", "ALL PASS" if not FAIL else f"FAILED: {FAIL}", "====")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
