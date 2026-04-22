# MemPalace 使用 pgvector 指南（替代 Chroma）

本文档用于说明如何在本项目中使用 `pgvector` 作为存储后端，而不是默认的 `Chroma`。

适用场景：

- 你希望把记忆数据统一放到 PostgreSQL
- 你希望通过数据库账号权限管理存储访问
- 你希望通过 `.env` 一键切换后端

---

## 1. 核心结论

- 默认后端仍是 `chroma`
- 你可以通过环境变量或 `.env` 设置 `MEMPALACE_BACKEND=pgvector` 来切换
- 切换后，`mine/search/status/dedup` 等主流程可走 PostgreSQL + pgvector

---

## 2. 前置准备

你需要一个可用的 PostgreSQL（带 pgvector 扩展）。

示例（Docker）：

```bash
docker run --name pgvector-test \
  -e POSTGRES_USER=test \
  -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=test \
  -p 5432:5432 -d pgvector/pgvector:pg16
```

进入数据库并启用扩展：

```sql
CREATE EXTENSION vector;
```

---

## 3. 安装与依赖

在项目根目录执行（建议在虚拟环境中）：

```bash
pip install -e ".[dev]"
```

当前项目已包含 pgvector 所需依赖（如 `psycopg`、`pgvector`、`python-dotenv`）。

---

## 4. 通过 `.env` 切换后端

在项目根目录创建 `.env`（可复制 `.env.example`）：

```env
MEMPALACE_BACKEND=pgvector
MEMPALACE_PG_DSN=postgresql://test:test@127.0.0.1:5432/test
MEMPALACE_PG_SCHEMA=public
```

如果你想切回 Chroma：

```env
MEMPALACE_BACKEND=chroma
MEMPALACE_PALACE_PATH=C:/Users/<you>/.mempalace/palace
```

说明：

- `.env` 会在配置层自动加载
- 环境变量优先级高于 `~/.mempalace/config.json`

---

## 5. 使用方式（与原命令保持一致）

切换到 pgvector 后，命令行用法不变：

```bash
mempalace --palace ./.test_palace_demo/.palace mine .test_palace_demo --wing baseline
mempalace --palace ./.test_palace_demo/.palace search "陈志远" --wing baseline
mempalace --palace ./.test_palace_demo/.palace status
python -m mempalace.dedup --palace ./.test_palace_demo/.palace --stats
```

`--palace` 在 pgvector 模式下可理解为逻辑隔离标识（palace_id），不要求必须是实际 Chroma 目录。

---

## 6. 如何确认当前确实在用 pgvector

你可以用以下方式确认：

1. `.env` 中 `MEMPALACE_BACKEND=pgvector`
2. 命令可正常执行并返回结果
3. PostgreSQL 中能看到 `mempalace_embeddings` 表数据增长

例如在数据库里查看：

```sql
SELECT COUNT(*) FROM public.mempalace_embeddings;
SELECT DISTINCT palace_id, collection_name FROM public.mempalace_embeddings;
```

---

## 7. 注意事项（非常重要）

## 7.1 不要提交敏感配置

- `.env` 不应提交到仓库（已在 `.gitignore` 中忽略）
- 仓库只提交 `.env.example`

## 7.2 Chroma 本地数据与 pgvector 数据是两套存储

- 你切到 pgvector 后，不会自动读取旧 Chroma 本地数据
- 本阶段不包含历史数据迁移（新数据直接写入 pgvector）

## 7.3 兼容性说明

- `mine/search/status/dedup` 已支持走统一后端入口
- `repair` 命令当前仍偏向 Chroma 语义；在 pgvector 模式下会提示不支持

## 7.4 建议固定一个测试 palace 标识

开发期建议使用固定 `--palace`，避免不同实验数据混在一起：

```bash
--palace ./.test_palace_demo/.palace
```

---

## 8. 存储边界说明：pgvector / Chroma / SQLite 各自负责什么

很多用户会关心：切到 `pgvector` 后是不是“所有数据都不再落本地文件”。  
这里给你当前版本的准确说明。

### 8.1 在 `MEMPALACE_BACKEND=pgvector` 时

主记忆数据（drawers/closets 的文本、metadata、向量）会写入 PostgreSQL 表（当前实现为 `mempalace_embeddings`），这部分不依赖 Chroma 本地库文件。

### 8.2 哪些内容仍可能使用 Chroma

1. 你主动切回 `MEMPALACE_BACKEND=chroma`
2. 你运行了当前仅支持 Chroma 语义的命令（例如 `repair`）
3. 你目录里本来就有历史 Chroma 数据（不会自动删除）

对应本地文件通常是：

- `<palace_path>/chroma.sqlite3`
- `<palace_path>/<uuid>/data_level0.bin`
- `<palace_path>/<uuid>/header.bin`
- `<palace_path>/<uuid>/length.bin`
- `<palace_path>/<uuid>/link_lists.bin`

### 8.3 哪些内容仍会使用 SQLite

当前最主要的是知识图谱（Knowledge Graph）模块，仍为 SQLite 存储。

默认路径：

- `~/.mempalace/knowledge_graph.sqlite3`

在 MCP Server 且显式传 `--palace` 时：

- `<palace_path>/knowledge_graph.sqlite3`

所以可以理解为：

- 向量/记忆主数据：pgvector（当 backend=pgvector）
- 知识图谱关系数据：SQLite（当前版本）

### 8.4 一句话总结

在 pgvector 模式下，你已经实现“主要记忆数据入 PostgreSQL”；  
但知识图谱仍是 SQLite，且 Chroma 文件可能因历史数据或 Chroma 专属命令而存在。

---

## 9. 常见问题（FAQ）

### Q1: 切到 pgvector 后还需要 Chroma 吗？

不需要用于主存储。但项目依赖中仍有 Chroma 相关模块，属于兼容与过渡期保留。

### Q2: 为什么 `mine` 显示 `Files skipped (already filed)`？

说明该文件已入库，属于正常去重行为，不是错误。

### Q3: 我只想临时切换，不改 `.env` 行不行？

可以，直接在终端设置环境变量即可；但 `.env` 更适合长期稳定开发。

---

## 10. 推荐的团队实践

1. 每个环境使用独立数据库（dev/staging/prod）
2. 为 MemPalace 建立专用数据库用户，最小权限
3. 用 `.env.example` 作为模板，不共享真实密码
4. 在 CI 中至少跑一轮 `mine/search/status` 冒烟测试

---

如果你要进一步接入新项目（FastAPI 等），建议在业务层封装一个 `MemoryService`，由它统一调用 MemPalace，避免业务代码直接耦合底层后端细节。
