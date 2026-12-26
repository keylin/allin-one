"""Periodic 任务注册表 —— 关于「有哪些低频定时任务、多久该跑一次、健康怎么判」的知识只在这里定义一次（D47）

叶子模块：**不 import proc_app / ORM**。system_health / API / MCP 可安全导入
（import app.tasks.procrastinate_app 会执行 setup_logging("worker")，让非 worker 进程写 worker.log）。

规矩:
  - 新 periodic 任务在此登记一条，即获得新鲜度健康覆盖（仪表盘与 MCP 同口径）。
  - health_class:
      heartbeat  高频调度心跳（*/1、*/10 分钟）：单次失败下一轮自愈，按现有失败判定，不做新鲜度报警
      standard   低频任务（每日/每周）：按「该跑没跑」判——超过 3×interval 未成功或从未成功 → problem
  - 任务成功时必须写 SystemSetting `periodic_last_success:<task_name>`（naive UTC ISO）。
    用 durable kv 而非 procrastinate_jobs 查最近成功：已结束作业 7 天被 cleanup_job_queue 清掉，
    周级任务的成功记录会被抹掉。
  - 基建契约：前置条件不满足（缺挂载/缺凭证/源未初始化）必须 failed，**禁止静默 skip**。
    漏跑对每日归档类任务 = 永久丢数据，失败必须可见。
  - 现有 7 个 periodic 的 retrofit 是双向门（D47），已被心跳/自动同步判定覆盖，暂不登记。

与 scheduled_tasks.py 的关系：那边是执行定义（@proc_app.periodic），这里是健康声明。
新增 standard 任务时两处同步改；task_name 必须与 Procrastinate 注册的全限定名一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class PeriodicSpec:
    task_name: str            # Procrastinate 全限定任务名
    cron: str                 # 声明用（执行定义在 scheduled_tasks.py，两处须一致）
    interval: timedelta       # 预期间隔，新鲜度判定按 3×interval 容忍
    health_class: str         # heartbeat | standard
    description: str
    source_type: str | None = None  # 挂哪个数据源（运行记录写 sync_task_progress 时）


PERIODIC_TASKS: dict[str, PeriodicSpec] = {
    s.task_name: s
    for s in [
        PeriodicSpec(
            task_name="app.tasks.scheduled_tasks.extract_songloft_behavior",
            cron="10 20 * * *",  # 20:10 UTC = 04:10 CST
            interval=timedelta(days=1),
            health_class="standard",
            description="Songloft 行为证据提取（文件日志 + stats 插件双源，D45/D47）",
            source_type="sync.songloft",
        ),
    ]
}

# 成功时刻 kv 键前缀（SystemSetting）
LAST_SUCCESS_KEY_PREFIX = "periodic_last_success:"


def last_success_key(task_name: str) -> str:
    return f"{LAST_SUCCESS_KEY_PREFIX}{task_name}"


def standard_specs() -> list[PeriodicSpec]:
    return [s for s in PERIODIC_TASKS.values() if s.health_class == "standard"]


def get_spec(task_name: str) -> PeriodicSpec | None:
    return PERIODIC_TASKS.get(task_name)
