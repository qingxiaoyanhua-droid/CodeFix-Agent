#!/usr/bin/env python3
"""
A/B Experiment Framework for CodeFix-Agent
========================================
轻量、可扩展的流量分割与对照实验框架。

核心能力：
  - 流量分割：基于 request_id hash 的确定性分流，支持配置百分比
  - 实验配置：YAML/JSON 定义实验，支持多 variant、指标追踪、时间窗口
  - 指标收集：实验期间记录各 variant 的评测结果到 SQLite 持久化
  - 统计检验：支持 t-test / chi-squared，输出 p-value 和置信区间
  - 注入式集成：不破坏现有评测流程

使用方式：

    # 1. 初始化实验管理器
    from ab_framework import ABFramework, ABConfig
    ab = ABFramework(experiments_dir="configs/ab_experiments")

    # 2. 在评测循环中注入 A/B 路由
    for case in benchmark_cases:
        variant = ab.get_variant(case["task_id"], experiment_id="cot_prompt_variants")
        if variant is None:
            continue  # 实验未激活

        # 用 variant.params 中的配置执行评测
        system_prompt = variant.params.get("system_prompt_suffix", "")
        ...

        # 3. 记录结果
        ab.record(
            experiment_id="cot_prompt_variants",
            variant_id=variant.variant_id,
            task_id=case["task_id"],
            metrics={
                "pass_at_1": 1.0 if passed else 0.0,
                "latency_ms": elapsed_ms,
                "tokens": token_count,
                "quality_score": 0.85,
            }
        )

    # 4. 实验结束后分析
    from ab_analyzer import ABAnalyzer
    analyzer = ABAnalyzer(db_path="data/ab_results.db")
    report = analyzer.analyze("cot_prompt_variants")
    print(report.to_markdown())
"""

from __future__ import annotations

import os
import re
import json
import time
import hashlib
import sqlite3
import logging
import platform
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Optional, Any, Tuple
from enum import Enum
import threading

import yaml

logger = logging.getLogger(__name__)


# ==================== 数据结构 ====================

class ExperimentStatus(Enum):
    """实验生命周期状态"""
    DRAFT = "draft"          # 草稿，未激活
    RUNNING = "running"       # 运行中
    PAUSED = "paused"         # 暂停
    COMPLETED = "completed"   # 已结束
    ARCHIVED = "archived"     # 归档


class TrafficSplitMode(Enum):
    """流量分割模式"""
    HASH = "hash"             # 基于 request_id hash
    USER_ID = "user_id"       # 基于 user_id 百分比
    ROUND_ROBIN = "round_robin"  # 轮询（仅测试用）


@dataclass
class Variant:
    """实验分组"""
    variant_id: str           # 唯一标识，如 "control", "treatment_a"
    description: str          # 分组描述
    traffic_ratio: float     # 流量占比 (0.0 ~ 1.0)
    is_control: bool = False  # 是否为对照组

    # 注入到 Agent 的参数
    params: Dict[str, Any] = field(default_factory=dict)

    # Prompt 策略（会被注入到 SolverAgent / CoTReActAgent）
    prompt_suffix: str = ""  # 追加到 system prompt
    prompt_prefix: str = ""  # 插入到 user prompt 开头

    # 模型路由（用于 model_routing 实验）
    model_strategy: str = "default"  # default | aggressive | conservative

    # 记忆召回策略（用于 memory_recall 实验）
    memory_strategy: str = "default"  # default | l2_only | l2_plus_rag

    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class Experiment:
    """实验定义"""
    experiment_id: str           # 唯一标识（文件名去掉 .yaml）
    name: str                    # 实验名称
    description: str              # 实验目的
    status: ExperimentStatus = ExperimentStatus.DRAFT

    # 流量配置
    traffic_split_mode: TrafficSplitMode = TrafficSplitMode.HASH
    traffic_ratio: float = 1.0  # 全局流量比例（1.0 = 100% 流量参与实验）

    # 分组列表
    variants: List[Variant] = field(default_factory=list)

    # 要追踪的指标
    metrics_to_track: List[str] = field(default_factory=lambda: [
        "pass_at_1", "latency_ms", "tokens", "quality_score"
    ])

    # 时间窗口
    start_time: Optional[str] = None  # ISO format, None = 立即开始
    end_time: Optional[str] = None    # ISO format, None = 不结束

    # 标签（用于分类筛选）
    tags: List[str] = field(default_factory=list)

    # 最小样本量（用于判断是否达到统计显著性所需的最小数据量）
    min_sample_size: int = 30

    def is_active(self) -> bool:
        """判断实验是否在活跃期"""
        if self.status not in (ExperimentStatus.RUNNING,):
            return False
        now = datetime.now()
        if self.start_time:
            start = datetime.fromisoformat(self.start_time)
            if now < start:
                return False
        if self.end_time:
            end = datetime.fromisoformat(self.end_time)
            if now > end:
                return False
        return True

    def get_control_variant(self) -> Optional[Variant]:
        for v in self.variants:
            if v.is_control:
                return v
        return self.variants[0] if self.variants else None

    def to_dict(self) -> Dict:
        return {
            "experiment_id": self.experiment_id,
            "name": self.name,
            "description": self.description,
            "status": self.status.value,
            "traffic_split_mode": self.traffic_split_mode.value,
            "traffic_ratio": self.traffic_ratio,
            "variants": [v.to_dict() for v in self.variants],
            "metrics_to_track": self.metrics_to_track,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "tags": self.tags,
            "min_sample_size": self.min_sample_size,
        }


@dataclass
class ExperimentRecord:
    """单条实验记录"""
    record_id: str
    experiment_id: str
    variant_id: str
    task_id: str

    # 指标值（数值型）
    metrics: Dict[str, float]

    # 元信息
    timestamp: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

    # 原始评测结果
    raw_result: Optional[Dict] = None

    def to_dict(self) -> Dict:
        return {
            "record_id": self.record_id,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "task_id": self.task_id,
            "metrics": self.metrics,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
            "raw_result": self.raw_result,
        }


# ==================== 配置解析 ====================

def _parse_variants(variants_data: List[Dict]) -> List[Variant]:
    """从 dict 列表解析 Variant 对象"""
    variants = []
    for v in variants_data:
        variant = Variant(
            variant_id=v["variant_id"],
            description=v.get("description", ""),
            traffic_ratio=v.get("traffic_ratio", 0.0),
            is_control=v.get("is_control", False),
            params=v.get("params", {}),
            prompt_suffix=v.get("prompt_suffix", ""),
            prompt_prefix=v.get("prompt_prefix", ""),
            model_strategy=v.get("model_strategy", "default"),
            memory_strategy=v.get("memory_strategy", "default"),
        )
        variants.append(variant)
    return variants


def _parse_experiment(experiment_id: str, data: Dict) -> Experiment:
    """从 dict 解析 Experiment 对象"""
    split_mode_str = data.get("traffic_split_mode", "hash")
    try:
        split_mode = TrafficSplitMode(split_mode_str.lower())
    except ValueError:
        split_mode = TrafficSplitMode.HASH

    status_str = data.get("status", "draft")
    try:
        status = ExperimentStatus(status_str.lower())
    except ValueError:
        status = ExperimentStatus.DRAFT

    variants = _parse_variants(data.get("variants", []))

    return Experiment(
        experiment_id=experiment_id,
        name=data.get("name", experiment_id),
        description=data.get("description", ""),
        status=status,
        traffic_split_mode=split_mode,
        traffic_ratio=data.get("traffic_ratio", 1.0),
        variants=variants,
        metrics_to_track=data.get("metrics_to_track", ["pass_at_1"]),
        start_time=data.get("start_time"),
        end_time=data.get("end_time"),
        tags=data.get("tags", []),
        min_sample_size=data.get("min_sample_size", 30),
    )


# ==================== SQLite 持久化 ====================

class ABStorage:
    """
    SQLite 持久化层：存储实验记录和实验元信息。

    表设计：
      ab_experiments:   experiment_id, name, config_json, status, ...
      ab_records:       record_id, experiment_id, variant_id, task_id,
                        metrics_json, timestamp, metadata_json, raw_result_json
    """

    _create_tables_sql = """
    CREATE TABLE IF NOT EXISTS ab_experiments (
        experiment_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL,
        traffic_split_mode TEXT NOT NULL,
        traffic_ratio REAL NOT NULL,
        variants_json TEXT NOT NULL,
        metrics_to_track_json TEXT NOT NULL,
        start_time TEXT,
        end_time TEXT,
        tags_json TEXT,
        min_sample_size INTEGER NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS ab_records (
        record_id TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL,
        variant_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        timestamp REAL NOT NULL,
        metadata_json TEXT,
        raw_result_json TEXT,
        FOREIGN KEY (experiment_id) REFERENCES ab_experiments(experiment_id)
    );

    CREATE INDEX IF NOT EXISTS idx_records_experiment
        ON ab_records(experiment_id);

    CREATE INDEX IF NOT EXISTS idx_records_variant
        ON ab_records(experiment_id, variant_id);
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()

        # 确保目录存在
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        self._init_db()

    def _init_db(self):
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            conn.executescript(self._create_tables_sql)
            conn.commit()
            conn.close()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, check_same_thread=False)

    # ---- 实验元信息 ----

    def upsert_experiment(self, exp: Experiment):
        with self._lock:
            conn = self._conn()
            try:
                import json as _json
                now = time.time()
                conn.execute("""
                    INSERT INTO ab_experiments
                    (experiment_id, name, description, status, traffic_split_mode,
                     traffic_ratio, variants_json, metrics_to_track_json,
                     start_time, end_time, tags_json, min_sample_size,
                     created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(experiment_id) DO UPDATE SET
                        name=excluded.name, description=excluded.description,
                        status=excluded.status, updated_at=excluded.updated_at,
                        traffic_ratio=excluded.traffic_ratio,
                        variants_json=excluded.variants_json,
                        metrics_to_track_json=excluded.metrics_to_track_json,
                        start_time=excluded.start_time, end_time=excluded.end_time,
                        tags_json=excluded.tags_json, min_sample_size=excluded.min_sample_size
                """, (
                    exp.experiment_id,
                    exp.name,
                    exp.description,
                    exp.status.value,
                    exp.traffic_split_mode.value,
                    exp.traffic_ratio,
                    json.dumps([v.to_dict() for v in exp.variants]),
                    json.dumps(exp.metrics_to_track),
                    exp.start_time,
                    exp.end_time,
                    json.dumps(exp.tags),
                    exp.min_sample_size,
                    now, now,
                ))
                conn.commit()
            finally:
                conn.close()

    def get_experiment(self, experiment_id: str) -> Optional[Experiment]:
        with self._lock:
            conn = self._conn()
            try:
                cur = conn.execute(
                    "SELECT * FROM ab_experiments WHERE experiment_id=?",
                    (experiment_id,)
                )
                row = cur.fetchone()
                if not row:
                    return None
                return self._row_to_experiment(row)
            finally:
                conn.close()

    def get_all_experiments(self) -> List[Experiment]:
        with self._lock:
            conn = self._conn()
            try:
                cur = conn.execute("SELECT * FROM ab_experiments ORDER BY created_at DESC")
                rows = cur.fetchall()
                return [self._row_to_experiment(row) for row in rows]
            finally:
                conn.close()

    def _row_to_experiment(self, row: tuple) -> Experiment:
        cols = [
            "experiment_id", "name", "description", "status",
            "traffic_split_mode", "traffic_ratio", "variants_json",
            "metrics_to_track_json", "start_time", "end_time",
            "tags_json", "min_sample_size", "created_at", "updated_at"
        ]
        d = dict(zip(cols, row))
        variants_data = json.loads(d["variants_json"])
        variants = _parse_variants(variants_data)

        return Experiment(
            experiment_id=d["experiment_id"],
            name=d["name"],
            description=d["description"] or "",
            status=ExperimentStatus(d["status"]),
            traffic_split_mode=TrafficSplitMode(d["traffic_split_mode"]),
            traffic_ratio=d["traffic_ratio"],
            variants=variants,
            metrics_to_track=json.loads(d["metrics_to_track_json"]),
            start_time=d["start_time"],
            end_time=d["end_time"],
            tags=json.loads(d["tags_json"] or "[]"),
            min_sample_size=d["min_sample_size"],
        )

    # ---- 实验记录 ----

    def insert_record(self, record: ExperimentRecord):
        with self._lock:
            conn = self._conn()
            try:
                conn.execute("""
                    INSERT INTO ab_records
                    (record_id, experiment_id, variant_id, task_id,
                     metrics_json, timestamp, metadata_json, raw_result_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    record.record_id,
                    record.experiment_id,
                    record.variant_id,
                    record.task_id,
                    json.dumps(record.metrics),
                    record.timestamp,
                    json.dumps(record.metadata),
                    json.dumps(record.raw_result) if record.raw_result else None,
                ))
                conn.commit()
            finally:
                conn.close()

    def get_records(
        self,
        experiment_id: str,
        variant_id: Optional[str] = None,
    ) -> List[ExperimentRecord]:
        with self._lock:
            conn = self._conn()
            try:
                if variant_id:
                    cur = conn.execute("""
                        SELECT * FROM ab_records
                        WHERE experiment_id=? AND variant_id=?
                        ORDER BY timestamp ASC
                    """, (experiment_id, variant_id))
                else:
                    cur = conn.execute("""
                        SELECT * FROM ab_records
                        WHERE experiment_id=?
                        ORDER BY timestamp ASC
                    """, (experiment_id,))

                return [self._row_to_record(row) for row in cur.fetchall()]
            finally:
                conn.close()

    def _row_to_record(self, row: tuple) -> ExperimentRecord:
        cols = [
            "record_id", "experiment_id", "variant_id", "task_id",
            "metrics_json", "timestamp", "metadata_json", "raw_result_json"
        ]
        d = dict(zip(cols, row))
        return ExperimentRecord(
            record_id=d["record_id"],
            experiment_id=d["experiment_id"],
            variant_id=d["variant_id"],
            task_id=d["task_id"],
            metrics=json.loads(d["metrics_json"]),
            timestamp=d["timestamp"],
            metadata=json.loads(d["metadata_json"] or "{}"),
            raw_result=json.loads(d["raw_result_json"]) if d["raw_result_json"] else None,
        )

    def get_variant_counts(self, experiment_id: str) -> Dict[str, int]:
        """获取每个 variant 的记录数"""
        with self._lock:
            conn = self._conn()
            try:
                cur = conn.execute("""
                    SELECT variant_id, COUNT(*) as cnt
                    FROM ab_records
                    WHERE experiment_id=?
                    GROUP BY variant_id
                """, (experiment_id,))
                return {row[0]: row[1] for row in cur.fetchall()}
            finally:
                conn.close()


# ==================== 流量路由 ====================

class ABRouter:
    """
    基于 hash 的确定性流量路由。

    路由算法：
      1. 检查实验是否激活（时间窗口、状态）
      2. 对 request_id + experiment_id 做 SHA256，取前 8 位 hex
      3. 将 [0, 65535] 范围的 hash 值映射到 [0, 1) 范围
      4. 累积各 variant 的 traffic_ratio，找到第一个满足条件的 variant

    特性：
      - 确定性：同一 request_id 永远路由到同一 variant
      - 均匀性：hash 的均匀分布保证流量按比例分配
      - 可重现：只需 request_id 和 experiment_id 即可复现路由结果
    """

    def __init__(self, storage: ABStorage):
        self.storage = storage

    def route(
        self,
        request_id: str,
        experiment: Experiment,
    ) -> Optional[Variant]:
        """
        将 request_id 路由到对应的 variant。

        Returns:
            Variant 对象，如果实验未激活则返回 None
        """
        if not experiment.is_active():
            return None

        if experiment.traffic_ratio < 1.0:
            # 全局流量抽样：只有 traffic_ratio 比例的请求参与实验
            hash_val = self._hash_to_01(f"{request_id}:{experiment.experiment_id}:global")
            if hash_val >= experiment.traffic_ratio:
                return None

        # Variant 级别路由
        if not experiment.variants:
            return None

        hash_val = self._hash_to_01(f"{request_id}:{experiment.experiment_id}")

        cumulative = 0.0
        for variant in experiment.variants:
            cumulative += variant.traffic_ratio
            if hash_val < cumulative:
                return variant

        # 兜底：返回最后一个 variant（通常为控制组）
        return experiment.variants[-1]

    @staticmethod
    def _hash_to_01(key: str) -> float:
        """
        将字符串映射到 [0, 1) 范围的浮点数。

        用 SHA256 取前 8 个 hex 字符（32-bit unsigned int），
        除以 2^32 = 4294967296 得到 [0, 1) 范围。
        """
        h = hashlib.sha256(key.encode()).hexdigest()[:8]
        return int(h, 16) / 4294967296.0  # 2^32


# ==================== A/B 实验管理器 ====================

class ABFramework:
    """
    A/B 实验主管理器。

    功能：
      - 加载 / 注册实验配置
      - 流量路由（get_variant）
      - 记录评测结果（record）
      - 查询实验状态（get_experiment）

    使用方式（注入到现有评测流程）：

        ab = ABFramework(experiments_dir="configs/ab_experiments")

        for case in benchmark:
            # 路由
            variant = ab.get_variant(case["task_id"], "cot_prompt_variants")
            if variant is None:
                # 无活跃实验，正常执行
                result = run_normal(case)
            else:
                # A/B 实验分支
                result = run_with_variant(case, variant)

            # 记录
            ab.record(
                experiment_id="cot_prompt_variants",
                variant_id=variant.variant_id if variant else "baseline",
                task_id=case["task_id"],
                metrics=extract_metrics(result),
            )
    """

    def __init__(
        self,
        experiments_dir: str = "configs/ab_experiments",
        db_path: str = "data/ab_results.db",
        auto_load: bool = True,
    ):
        self.experiments_dir = Path(experiments_dir)
        self.db_path = db_path

        self.storage = ABStorage(db_path)
        self.router = ABRouter(self.storage)

        # 内存缓存已加载的实验配置（避免重复解析）
        self._experiments: Dict[str, Experiment] = {}
        self._lock = threading.Lock()

        if auto_load:
            self.load_experiments()

    def load_experiments(self) -> int:
        """
        从 experiments_dir 加载所有 YAML 配置文件。

        Returns:
            加载的实验数量
        """
        if not self.experiments_dir.exists():
            self.experiments_dir.mkdir(parents=True, exist_ok=True)
            logger.warning(
                f"[AB] experiments_dir not found, created: {self.experiments_dir}"
            )
            return 0

        loaded = 0
        for yaml_path in self.experiments_dir.glob("*.yaml"):
            try:
                exp = self.load_experiment_from_file(str(yaml_path))
                self.storage.upsert_experiment(exp)
                with self._lock:
                    self._experiments[exp.experiment_id] = exp
                loaded += 1
                logger.info(f"[AB] Loaded experiment: {exp.experiment_id}")
            except Exception as e:
                logger.error(f"[AB] Failed to load {yaml_path}: {e}")

        for yaml_path in self.experiments_dir.glob("*.yml"):
            try:
                exp = self.load_experiment_from_file(str(yaml_path))
                self.storage.upsert_experiment(exp)
                with self._lock:
                    self._experiments[exp.experiment_id] = exp
                loaded += 1
            except Exception as e:
                logger.error(f"[AB] Failed to load {yaml_path}: {e}")

        return loaded

    def load_experiment_from_file(self, path: str) -> Experiment:
        """从 YAML 文件加载实验配置"""
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        experiment_id = Path(path).stem  # 文件名去掉扩展名
        exp = _parse_experiment(experiment_id, data)

        # 验证 traffic_ratio 总和
        total_ratio = sum(v.traffic_ratio for v in exp.variants)
        if abs(total_ratio - 1.0) > 0.001:
            logger.warning(
                f"[AB] experiment {experiment_id}: variants ratio sum={total_ratio:.3f}, "
                f"expected 1.0"
            )

        return exp

    def register_experiment(self, exp: Experiment) -> None:
        """动态注册新实验（不依赖 YAML 文件）"""
        self.storage.upsert_experiment(exp)
        with self._lock:
            self._experiments[exp.experiment_id] = exp

    def get_variant(
        self,
        request_id: str,
        experiment_id: str,
    ) -> Optional[Variant]:
        """
        核心接口：根据 request_id 和 experiment_id 获取对应的实验分组。

        Args:
            request_id: 请求唯一标识（task_id / session_id / user_id）
            experiment_id: 实验 ID

        Returns:
            Variant 对象，或 None（实验未激活 / 未找到）
        """
        # 先从缓存取
        with self._lock:
            exp = self._experiments.get(experiment_id)

        # 缓存未命中，从 storage 查
        if exp is None:
            exp = self.storage.get_experiment(experiment_id)
            if exp:
                with self._lock:
                    self._experiments[experiment_id] = exp

        if exp is None:
            logger.debug(f"[AB] experiment not found: {experiment_id}")
            return None

        return self.router.route(request_id, exp)

    def record(
        self,
        experiment_id: str,
        variant_id: str,
        task_id: str,
        metrics: Dict[str, float],
        metadata: Optional[Dict[str, Any]] = None,
        raw_result: Optional[Dict] = None,
    ) -> str:
        """
        记录一条实验结果。

        Args:
            experiment_id: 实验 ID
            variant_id: 分组 ID
            task_id: 测试 case ID
            metrics: 指标字典，如 {"pass_at_1": 1.0, "latency_ms": 234.5}
            metadata: 额外元信息
            raw_result: 原始评测结果（完整字典）

        Returns:
            record_id
        """
        import uuid
        record_id = uuid.uuid4().hex[:16]

        record = ExperimentRecord(
            record_id=record_id,
            experiment_id=experiment_id,
            variant_id=variant_id,
            task_id=task_id,
            metrics=metrics,
            metadata=metadata or {},
            raw_result=raw_result,
        )

        self.storage.insert_record(record)
        return record_id

    def get_experiment(self, experiment_id: str) -> Optional[Experiment]:
        """获取实验元信息"""
        with self._lock:
            return self._experiments.get(experiment_id)

    def get_all_experiments(self) -> List[Experiment]:
        """获取所有实验（含 storage 中的）"""
        return self.storage.get_all_experiments()

    def list_active_experiments(self) -> List[Experiment]:
        """列出所有当前活跃的实验"""
        all_exp = self.get_all_experiments()
        return [e for e in all_exp if e.is_active()]

    def get_variant_counts(self, experiment_id: str) -> Dict[str, int]:
        """获取各 variant 的累计记录数"""
        return self.storage.get_variant_counts(experiment_id)

    def get_records(
        self,
        experiment_id: str,
        variant_id: Optional[str] = None,
    ) -> List[ExperimentRecord]:
        """获取实验记录"""
        return self.storage.get_records(experiment_id, variant_id)

    def refresh_experiment(self, experiment_id: str) -> bool:
        """
        从 storage 重新加载实验配置到缓存。

        用于配置文件热更新。
        """
        exp = self.storage.get_experiment(experiment_id)
        if exp:
            with self._lock:
                self._experiments[experiment_id] = exp
            return True
        return False

    def update_experiment_status(
        self,
        experiment_id: str,
        status: ExperimentStatus,
    ) -> bool:
        """更新实验状态"""
        with self._lock:
            exp = self._experiments.get(experiment_id)
        if exp is None:
            exp = self.storage.get_experiment(experiment_id)

        if exp is None:
            return False

        exp.status = status
        self.storage.upsert_experiment(exp)
        with self._lock:
            self._experiments[experiment_id] = exp
        return True

    def summary(self) -> str:
        """返回当前框架状态的摘要"""
        all_exp = self.get_all_experiments()
        active = [e for e in all_exp if e.is_active()]

        lines = [
            f"[AB Framework] experiments_dir={self.experiments_dir}",
            f"  Total experiments: {len(all_exp)}",
            f"  Active experiments: {len(active)}",
        ]

        for exp in all_exp:
            status_icon = "[ON]" if exp.is_active() else "[OFF]"
            lines.append(
                f"  {status_icon} {exp.experiment_id}: {exp.name} "
                f"({exp.status.value}, {len(exp.variants)} variants)"
            )

            if exp.is_active():
                counts = self.get_variant_counts(exp.experiment_id)
                for v in exp.variants:
                    cnt = counts.get(v.variant_id, 0)
                    ctrl = "(control)" if v.is_control else ""
                    lines.append(
                        f"    - {v.variant_id} {ctrl}: {cnt} records "
                        f"({v.traffic_ratio:.0%})"
                    )

        return "\n".join(lines)


# ==================== 便捷工具函数 ====================

def create_cot_prompt_variant(
    base_prompt: str,
    suffix: str,
) -> str:
    """将 A/B variant 的 prompt_suffix 注入到 base prompt 中"""
    if suffix:
        return f"{base_prompt}\n\n{suffix}"
    return base_prompt


def extract_standard_metrics(
    result: Dict[str, Any],
    variant: Optional[Variant] = None,
) -> Dict[str, float]:
    """
    从评测结果中提取标准指标。

    兼容多种评测入口的返回格式：
      - eval_benchmark.py 返回格式
      - eval_local.py 返回格式
      - evaluate_on_benchmark.py 返回格式
      - MultiAgentOrchestrator 返回格式
    """
    metrics = {}

    # pass@1
    if "success" in result:
        metrics["pass_at_1"] = 1.0 if result["success"] else 0.0
    if "test_passed" in result:
        metrics["pass_at_1"] = 1.0 if result["test_passed"] else 0.0
    if "passed" in result:
        metrics["pass_at_1"] = 1.0 if result["passed"] else 0.0

    # pass@k
    for k in [5, 10]:
        key = f"pass_at_{k}"
        if key in result:
            metrics[key] = result[key]

    # latency
    if "time_ms" in result:
        metrics["latency_ms"] = float(result["time_ms"])
    elif "total_time_ms" in result:
        metrics["latency_ms"] = float(result["total_time_ms"])
    elif "elapsed_ms" in result:
        metrics["latency_ms"] = float(result["elapsed_ms"])

    # tokens
    if "token_count" in result:
        metrics["tokens"] = float(result["token_count"])
    if "prompt_tokens" in result:
        metrics["prompt_tokens"] = float(result["prompt_tokens"])
    if "completion_tokens" in result:
        metrics["completion_tokens"] = float(result["completion_tokens"])

    # quality score
    if "quality_score" in result:
        metrics["quality_score"] = float(result["quality_score"])
    elif "score" in result:
        metrics["quality_score"] = float(result["score"])

    # rounds / iterations
    if "total_rounds" in result:
        metrics["total_rounds"] = float(result["total_rounds"])
    if "iterations" in result:
        metrics["iterations"] = float(result["iterations"])

    # model calls
    if "small_model_calls" in result:
        metrics["small_model_calls"] = float(result["small_model_calls"])
    if "large_model_calls" in result:
        metrics["large_model_calls"] = float(result["large_model_calls"])

    # compile / test
    if "compile_success" in result:
        metrics["compile_success"] = 1.0 if result["compile_success"] else 0.0
    if "test_passed" in result:
        metrics["test_passed"] = 1.0 if result["test_passed"] else 0.0

    # large model takeover
    if "large_model_took_over" in result:
        metrics["large_model_takeover"] = 1.0 if result["large_model_took_over"] else 0.0

    # variant 特有指标
    if variant:
        for k, v in variant.params.items():
            if isinstance(v, (int, float)):
                metrics[f"variant_{k}"] = float(v)

    return metrics


# ==================== 入口 ====================

if __name__ == "__main__":
    # 演示用法
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        ab = ABFramework(
            experiments_dir=tmpdir,
            db_path=str(Path(tmpdir) / "test.db"),
        )

        # 注册一个测试实验
        exp = Experiment(
            experiment_id="test_experiment",
            name="Test A/B Experiment",
            description="Smoke test",
            status=ExperimentStatus.RUNNING,
            variants=[
                Variant(
                    variant_id="control",
                    description="Baseline",
                    traffic_ratio=0.5,
                    is_control=True,
                    params={"temperature": 0.7},
                ),
                Variant(
                    variant_id="treatment",
                    description="New prompt strategy",
                    traffic_ratio=0.5,
                    is_control=False,
                    params={"temperature": 0.9},
                    prompt_suffix="Think more carefully about edge cases.",
                ),
            ],
            metrics_to_track=["pass_at_1", "latency_ms"],
        )
        ab.register_experiment(exp)

        # 模拟 100 个请求的路由
        variant_counts: Dict[str, int] = {}
        for i in range(100):
            v = ab.get_variant(f"task_{i}", "test_experiment")
            if v:
                vid = v.variant_id
                variant_counts[vid] = variant_counts.get(vid, 0) + 1

        print(f"Routing distribution: {variant_counts}")
        # 期望 ~50/50

        # 记录几条结果
        for i in range(10):
            v = ab.get_variant(f"task_{i}", "test_experiment")
            if v:
                ab.record(
                    experiment_id="test_experiment",
                    variant_id=v.variant_id,
                    task_id=f"task_{i}",
                    metrics={
                        "pass_at_1": 1.0 if i % 3 == 0 else 0.0,
                        "latency_ms": 100.0 + i * 5.0,
                    },
                )

        counts = ab.get_variant_counts("test_experiment")
        print(f"Recorded counts: {counts}")
        print("\n" + ab.summary())
