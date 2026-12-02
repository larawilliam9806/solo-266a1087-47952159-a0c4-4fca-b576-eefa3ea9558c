"""CI 构建缓存 API.

数据模型:
  artifacts      一件制品: 编号、缓存键、内容、是否有效
  artifact_deps  制品实际用到的依赖制品编号 (artifact_id 依赖 dep_id)

失效传播:
  撤回制品 X 时, 用递归 CTE 找出所有直接或间接依赖 X 的制品, 同事务一并置为无效.
  上传时若引用的依赖已失效(或不存在), 拒绝入库并返回 409 与失效编号.

成套取用:
  给定 SDK 缓存键和一组组件缓存键, 为每个组件沿直接/间接依赖求出它用到的
  SDK 键下制品编号; 只有"恰好用一个 SDK 制品"的组件候选才可用. 在所有能凑齐
  全部组件的 SDK 中取编号最大者, 再为每个组件键取该套中编号最大的可用制品.
  任何组件凑不齐都返回整组未命中, 不返回部分结果.
  候选与依赖追溯都在同一个 WAL 读事务(同一份已提交快照)内完成, 内容也在该
  事务内读取; 期间其他连接的上传/撤回照常提交(WAL 读不阻塞写).

并发:
  SQLite WAL 模式: 读不阻塞写, 写不阻塞读, 撤回期间无关缓存键的查询照常完成.
  上传与撤回都用 BEGIN IMMEDIATE 包住"检查/计算 + 写入", 二者串行化,
  不会出现"检查时依赖有效、入库后依赖已被撤回"的漏网制品:
  要么撤回先提交(上传看到失效, 拒绝), 要么上传先提交(撤回的递归闭包把它一并失效).
"""

import base64
import binascii
import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated, Dict, List

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("CACHE_DB_PATH", "/data/cache.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key  TEXT    NOT NULL,
    content    BLOB    NOT NULL,
    valid      INTEGER NOT NULL DEFAULT 1,
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
-- 按键取缓存只走该索引, 无需扫描无关制品
CREATE INDEX IF NOT EXISTS idx_artifacts_key_valid_id
    ON artifacts (cache_key, valid, id DESC);

CREATE TABLE IF NOT EXISTS artifact_deps (
    artifact_id INTEGER NOT NULL REFERENCES artifacts (id),
    dep_id      INTEGER NOT NULL,
    PRIMARY KEY (artifact_id, dep_id)
);
-- 撤回时按"谁依赖了我"反查
CREATE INDEX IF NOT EXISTS idx_deps_dep_id ON artifact_deps (dep_id);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@asynccontextmanager
async def lifespan(_: FastAPI):
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    yield


app = FastAPI(title="CI Build Cache API", lifespan=lifespan)


class UploadRequest(BaseModel):
    cache_key: str = Field(min_length=1)
    content_b64: str  # 制品内容, base64 编码
    dependencies: List[int] = []  # 实际用到的依赖制品编号


class UploadResponse(BaseModel):
    id: int
    cache_key: str
    dependencies: List[int]


class SuiteRequest(BaseModel):
    sdk_key: Annotated[str, Field(min_length=1)]  # 共享 SDK 的缓存键
    # 需要成套取用的组件缓存键(非空; 重复键按一次处理, 顺序保留)
    component_keys: Annotated[
        List[Annotated[str, Field(min_length=1)]], Field(min_length=1)
    ]


@app.post("/artifacts", response_model=UploadResponse, status_code=201)
def upload_artifact(req: UploadRequest):
    """流水线上传缓存: 键 + 内容 + 实际用到的依赖制品编号, 返回新编号."""
    try:
        content = base64.b64decode(req.content_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "content_b64 is not valid base64")

    deps = sorted(set(req.dependencies))
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        unknown, invalid = [], []
        for dep in deps:
            row = conn.execute(
                "SELECT valid FROM artifacts WHERE id = ?", (dep,)
            ).fetchone()
            if row is None:
                unknown.append(dep)
            elif row["valid"] == 0:
                invalid.append(dep)
        if unknown or invalid:
            conn.execute("ROLLBACK")
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "dependencies_unusable",
                    "invalid_dependencies": invalid,
                    "unknown_dependencies": unknown,
                },
            )
        cur = conn.execute(
            "INSERT INTO artifacts (cache_key, content, valid) VALUES (?, ?, 1)",
            (req.cache_key, content),
        )
        artifact_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO artifact_deps (artifact_id, dep_id) VALUES (?, ?)",
            [(artifact_id, d) for d in deps],
        )
        conn.execute("COMMIT")
        return UploadResponse(id=artifact_id, cache_key=req.cache_key, dependencies=deps)
    except HTTPException:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@app.post("/artifacts/{artifact_id}/revoke")
def revoke_artifact(artifact_id: int):
    """按编号撤回制品: 它和直接或间接依赖它的制品一并失效."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT valid FROM artifacts WHERE id = ?", (artifact_id,)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise HTTPException(404, f"artifact {artifact_id} not found")
        conn.execute(
            """
            WITH RECURSIVE doomed(id) AS (
                SELECT ?
                UNION
                SELECT d.artifact_id
                FROM artifact_deps d
                JOIN doomed x ON d.dep_id = x.id
            )
            UPDATE artifacts SET valid = 0
            WHERE valid = 1 AND id IN (SELECT id FROM doomed)
            """,
            (artifact_id,),
        )
        # CTE 前缀的 UPDATE 在 sqlite3 里 rowcount 不可靠, 用 changes() 取实际失效数
        invalidated = conn.execute("SELECT changes()").fetchone()[0]
        conn.execute("COMMIT")
        return {"revoked": artifact_id, "invalidated": invalidated}
    except HTTPException:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@app.get("/cache/{cache_key:path}")
def get_cache(cache_key: str):
    """按键取缓存: 返回最新可用制品的编号和内容; 没有则未命中, 供流水线重建."""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT id, content FROM artifacts "
            "WHERE cache_key = ? AND valid = 1 ORDER BY id DESC LIMIT 1",
            (cache_key,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"hit": False, "cache_key": cache_key}
    return {
        "hit": True,
        "cache_key": cache_key,
        "artifact_id": row["id"],
        "content_b64": base64.b64encode(row["content"]).decode("ascii"),
    }


def _suites_in_snapshot(
    conn: sqlite3.Connection, sdk_key: str, component_keys: List[str]
) -> Dict[int, Dict[str, List[int]]]:
    """在同一份读快照里算出每个 SDK 制品编号可用的组件.

    返回 {sdk_id: {component_key: [候选制品编号]}}.
    候选是该组件键下全部仍有效的制品: 一套里每个键可以取较早的制品
    (同键更新的制品若属于别的 SDK, 不应让旧套失效), 最终取该套中编号最大者.
    """
    keys = [sdk_key, *component_keys]
    placeholders = ",".join("?" * len(keys))

    # 只读这些组件键的有效制品; 一条语句拿到 id -> (键, 内容).
    rows = conn.execute(
        f"SELECT id, cache_key, content FROM artifacts "
        f"WHERE cache_key IN ({placeholders}) AND valid = 1",
        keys,
    ).fetchall()
    if not rows:
        return {}
    # 只有这些键下的制品本身才是候选; 追溯到的同键旧制品只用于判断依赖归属.
    candidates = {r["id"] for r in rows}
    content = {r["id"]: r["content"] for r in rows}
    key_of = {r["id"]: r["cache_key"] for r in rows}

    # 沿直接/间接依赖追溯: 从全部候选出发, 只在本事务快照内展开依赖闭包.
    reachable: Dict[int, set] = {}
    expanded: set = set()
    frontier = sorted(candidates)
    while frontier:
        ph = ",".join("?" * len(frontier))
        edges = conn.execute(
            f"SELECT DISTINCT artifact_id, dep_id FROM artifact_deps "
            f"WHERE artifact_id IN ({ph})",
            frontier,
        ).fetchall()
        expanded.update(frontier)
        next_ids = set()
        for e in edges:
            reachable.setdefault(e["artifact_id"], set()).add(e["dep_id"])
            if e["dep_id"] not in expanded:
                next_ids.add(e["dep_id"])
        # 依赖的键按需补齐: 只有 SDK 键的依赖才可能影响成套选择
        missing = [i for i in next_ids if i not in key_of]
        if missing:
            ph2 = ",".join("?" * len(missing))
            for r in conn.execute(
                f"SELECT id, cache_key FROM artifacts WHERE id IN ({ph2})",
                missing,
            ).fetchall():
                key_of[r["id"]] = r["cache_key"]
        frontier = sorted(next_ids)

    # 每个组件候选用到的 SDK 制品编号: 沿依赖闭包收集 SDK 键下的制品.
    # 上传时已校验依赖有效, 撤回会级联失效整条链, 因此正常数据下闭包无环;
    # 这里仍用 visited 集合兜底, 不依赖数据形状.
    def sdk_usage(root: int) -> set:
        seen, stack, used = set(), [root], set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if key_of.get(node) == sdk_key:
                used.add(node)
                if len(used) > 1:  # 已可断定不是"恰好一个", 提前结束
                    return used
            stack.extend(reachable.get(node, ()))
        return used

    # 候选 -> 实际追溯到的 SDK 编号集合. 一次算好, 供各套复用.
    sdk_usage_cache = {art_id: sdk_usage(art_id) for art_id in candidates}
    suites: Dict[int, Dict[str, List[int]]] = {}
    for sdk_id in (i for i in candidates if key_of[i] == sdk_key):
        per_key: Dict[str, List[int]] = {k: [] for k in component_keys}
        for art_id, used in sdk_usage_cache.items():
            ck = key_of[art_id]
            if ck in per_key and used == {sdk_id}:
                per_key[ck].append(art_id)
        if all(per_key[k] for k in component_keys):
            suites[sdk_id] = per_key
    return suites


@app.post("/cache/suite")
def get_suite(req: SuiteRequest):
    """成套取用: 同一份 SDK 下凑齐全部组件的最大编号制品, 凑不齐整组未命中."""
    component_keys = list(dict.fromkeys(req.component_keys))
    if req.sdk_key in component_keys:
        raise HTTPException(422, "sdk_key must not also be a component key")
    conn = connect()
    try:
        # 显式读事务: 候选、依赖追溯、选套、读内容都用同一个已提交快照.
        # WAL 下读事务不阻塞写, 期间的撤回/上传照常提交, 只是不进入本次快照.
        conn.execute("BEGIN")
        suites = _suites_in_snapshot(conn, req.sdk_key, component_keys)
        if not suites:
            return {"hit": False, "sdk_key": req.sdk_key,
                    "component_keys": component_keys}
        sdk_id = max(suites)
        chosen = {k: max(suites[sdk_id][k]) for k in component_keys}
        ids = sorted({sdk_id, *chosen.values()})
        ph = ",".join("?" * len(ids))
        content = {
            r["id"]: r["content"]
            for r in conn.execute(
                f"SELECT id, content FROM artifacts WHERE id IN ({ph})", ids
            ).fetchall()
        }
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    def payload(art_id: int):
        return {
            "artifact_id": art_id,
            "content_b64": base64.b64encode(content[art_id]).decode("ascii"),
        }

    return {
        "hit": True,
        "sdk_key": req.sdk_key,
        "sdk_artifact_id": sdk_id,
        "sdk": payload(sdk_id),
        "components": {k: payload(chosen[k]) for k in component_keys},
    }


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
