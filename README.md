# CI 构建缓存 API

共用的 SDK 编错了, 值班员撤回一件制品后, 它和直接或间接依赖它的制品都不能再命中,
流水线取缓存未命中时自行重建, 撤回后迟到的上传若仍引用失效依赖会被拒收。

FastAPI + SQLite(WAL), Docker Compose 一键启动。

## 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000, 数据在 named volume cache-data 中
```

本地不起 Docker 也可以跑:

```bash
pip install -r requirements.txt
CACHE_DB_PATH=./cache.db uvicorn app.main:app --port 8000
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/artifacts` | 上传缓存: `{cache_key, content_b64, dependencies:[编号...]}` → `201 {id}`；依赖已失效/不存在 → `409` 并列出 `invalid_dependencies` / `unknown_dependencies` |
| POST | `/artifacts/{id}/revoke` | 按编号撤回: 该制品及所有直接、间接依赖它的制品一并失效 |
| GET | `/cache/{cache_key}` | 按键取缓存: 命中返回最新可用制品 `{hit:true, artifact_id, content_b64}`；否则 `{hit:false}` 未命中, 流水线重建 |
| POST | `/cache/suite` | 成套取用: `{sdk_key, component_keys:[...]}`，见下 |
| GET | `/healthz` | 健康检查 |

制品内容一律 base64 编码传输, 服务端按 BLOB 存储。

### 成套取用 `POST /cache/suite`

CI 跑集成测试时, 需要一组"由同一份 SDK 构建"的组件缓存。请求:

```json
{"sdk_key": "sdk-linux-x64", "component_keys": ["ui-linux-x64", "e2e-tests"]}
```

规则:

- 只考虑仍有效(`valid=1`)的制品。
- 对每个组件候选, 沿**直接或间接**依赖追溯, 统计它用到的 `sdk_key` 下制品:
  必须**恰好一个**, 用零个或两个以上的候选都不能进套。
- 在能凑齐**全部**组件键的 SDK 制品中, 选**编号最大**者;
  再对该套里每个组件键取**编号最大**的可用制品(允许是较早的同键制品)。
- 任一组件凑不齐 → 整组 `{hit:false}`, 不返回部分结果, 由流水线重建。

命中响应:

```json
{
  "hit": true,
  "sdk_key": "sdk-linux-x64",
  "sdk_artifact_id": 4,
  "sdk": {"artifact_id": 4, "content_b64": "..."},
  "components": {
    "ui-linux-x64": {"artifact_id": 8, "content_b64": "..."},
    "e2e-tests":    {"artifact_id": 9, "content_b64": "..."}
  }
}
```

`component_keys` 为空、含空串或包含 `sdk_key` 本身时返回 `422`; 重复键按一次处理。

## 演示与自测

```bash
./demo.sh                # 演示请求: 上传 → 取用 → 撤回级联失效 → 迟到上传被拒 → 恢复 → 成套取用
python3 selftest.py      # 断言式自测(含并发与成套场景), 针对全新空库运行
```

## 设计要点

- **失效传播**: 撤回时用递归 CTE 沿 `artifact_deps` 求出所有下游制品, 同一事务内置为无效;
  重复撤回幂等(`invalidated` 为本次新失效的数量)。
- **并发正确性**: 上传与撤回都在 `BEGIN IMMEDIATE` 事务里完成"校验/计算 + 写入",
  SQLite 同一时刻只有一个写事务, 因此不存在"校验时依赖有效、入库后依赖刚被撤回"的窗口:
  要么撤回先提交(上传看到失效, 409), 要么上传先提交(撤回的递归闭包把它一并失效)。
- **读写互不阻塞**: WAL 模式下读不阻塞写、写不阻塞读, 撤回期间无关缓存键的查询照常完成。
- **取缓存不扫描无关制品**: `(cache_key, valid, id DESC)` 索引直接定位该键最新一条有效记录;
  撤回反查走 `artifact_deps(dep_id)` 索引。
- **成套取用的一致性**: 候选收集、依赖追溯、选套和内容读取都在同一个显式读事务
  (`BEGIN` … `COMMIT`) 内完成, 即同一个已提交状态快照, 不会出现"选中的组件内容
  被并发撤回/替换"的撕裂。WAL 下读事务不阻塞写, 查询期间上传和撤回照常提交,
  只是不进入本次快照; 下次查询自然看到新状态。
- **成套只碰相关数据**: 目录只按请求中的 `sdk_key` / `component_keys` 取有效制品,
  依赖追溯从这些候选出发逐层只查其闭包, 不扫描无关制品。

## 未完成 / 说明

- 本环境无 Docker(无 `docker` 命令), `Dockerfile` / `docker-compose.yml` 未实际构建过;
  已用本地 uvicorn 跑通同一套代码, 见下方自测结果。
- 无认证鉴权、无容量清理策略(制品只增不删), 生产化时需补充。
- 成套取用单次请求会读出整套内容, 大制品/多组件时响应体较大, 暂未提供分件下载。
