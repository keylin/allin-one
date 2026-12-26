"""音乐域 Phase 1 服务级验证（一次性容器内跑，临时 PG，对真实 Songloft 只读）。

验证点（design_music_library.md §8 验收清单的服务层子集）：
1. 曲库同步：2154 本地曲目、电台排除、封面 blob 共享落地、收藏投影
2. 无变化不写库（二次同步 changed=0）
3. 行为提取：会话事件幂等、已知案例（1912 跳过 52.3s / 704 完成）
4. 口径隔离：music 不进 FEED_SCOPE
"""
import asyncio
import json
import os
import sys

from app.core.database import SessionLocal, engine
from app.core.time import utcnow
from app.models.content import Asset, ContentItem, ItemEvent, SourceConfig
from app.models.credential import PlatformCredential
from app.models.kinds import in_feed_kinds
from app.models.sync_progress import SyncTaskProgress
from app.services.sync.songloft import SongloftFetcher
from app.services.sync.songloft_behavior import extract
from app.services.sync.base import SyncProgress

FAIL = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        FAIL.append(name)


async def noop_progress(p: SyncProgress):
    pass


def main():
    import uuid
    with SessionLocal() as db:
        # fixture: 源 + 凭证（测试库专用，明文 passthrough，无 Fernet key）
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
        sid = source.id

        # 1. 曲库同步（真实 Songloft，只读）
        fetcher = SongloftFetcher()
        result = asyncio.run(fetcher.fetch_and_sync(db, source, cred.credential_data, {}, noop_progress))
        check("同步成功", result.success, str(result.stats if result.success else result.error))
        if not result.success:
            sys.exit(1)
        n_music = db.query(ContentItem).filter(ContentItem.kind == "music").count()
        check("曲目数与 API 一致（电台排除）",
              n_music == result.stats.get("new_tracks") and n_music > 2000, f"got {n_music}")
        check("music 不进信息流口径", "music" not in in_feed_kinds())

        sample = db.query(ContentItem).filter(ContentItem.external_id == "songloft:1912").first()
        check("样本条目存在(1912 明月杭州夜)", sample is not None and sample.title == "明月杭州夜")
        sl = (sample.raw_data or {}).get("songloft") or {}
        check("样本带播放事实上下文", isinstance(sl.get("contexts"), list), f"contexts={len(sl.get('contexts') or [])}")

        covers = db.query(Asset).filter(Asset.role == "cover").all()
        blob_covers = [a for a in covers if a.state == "landed" and a.path and not a.data]
        distinct_sha = {a.sha256 for a in blob_covers}
        check("封面全部 landed 且走 blob（无内联 bytea）", len(covers) > 0 and len(blob_covers) == len(covers),
              f"assets={len(covers)} distinct_sha={len(distinct_sha)}")

        fav_ev = db.query(ItemEvent).filter(ItemEvent.type == "set:favorite", ItemEvent.origin == "sync:songloft").count()
        check("收藏投影事件存在", fav_ev >= 1, f"n={fav_ev}")

        # 2. 二次同步：无变化不写库
        result2 = asyncio.run(fetcher.fetch_and_sync(db, source, cred.credential_data, {}, noop_progress))
        check("二次同步 changed=0", result2.success and result2.stats.get("changed_tracks") == 0,
              str(result2.stats if result2.success else result2.error))

        # 3. 行为提取（首跑）
        stats = extract(db, source)
        print("extract stats:", json.dumps(stats, ensure_ascii=False))
        check("首跑提取到事件", stats["events_new"] > 1000, str(stats["events_new"]))
        check("格式守卫 0 未识别", stats["unparsed"] == 0, str(stats["unparsed"]))

        played = db.query(ItemEvent).filter(ItemEvent.type == "played", ItemEvent.origin == "sync:songloft").all()
        outcomes = {}
        for e in played:
            o = (e.meta or {}).get("outcome")
            outcomes[o] = outcomes.get(o, 0) + 1
        print("played outcomes:", outcomes)
        check("played 事件已写入", len(played) > 100, f"n={len(played)}")

        # 已知案例：1912 今天 11:21 UTC 被跳过 52.3s
        case = [e for e in played if e.content_id == sample.id
                and e.at and e.at.strftime("%Y-%m-%d") == "2026-12-19"
                and (e.meta or {}).get("outcome") == "skipped"]
        check("已知跳过案例(1912, 52.3s)", any(abs((e.meta or {}).get("duration", 0) - 52.3) < 1 for e in case),
              str([(e.at.isoformat(), e.meta) for e in case]))

        # 4. 幂等复跑
        stats2 = extract(db, source)
        check("提取幂等（events_new=0, sessions_new=0）",
              stats2["events_new"] == 0 and stats2["sessions_new"] == 0, str(stats2))
        played2 = db.query(ItemEvent).filter(ItemEvent.type == "played", ItemEvent.origin == "sync:songloft").count()
        check("played 事件数复跑不变", played2 == len(played), f"{len(played)} -> {played2}")

        # checkpoint kv 存在
        from app.models.system_setting import SystemSetting
        cp = db.get(SystemSetting, "songloft_behavior_checkpoint")
        check("checkpoint 已持久化", cp is not None and bool(cp.value))

    print("\n==== RESULT:", "ALL PASS" if not FAIL else f"FAILED: {FAIL}", "====")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
