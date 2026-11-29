# 定格动画补拍台（Flask + SQLite）

定格动画剪辑/补拍协作小站。剪辑员维护镜头帧条（上传 PNG、插帧、删帧、调序），
摄影师基于中间帧开补拍单并交回新图；系统按开单时冻结的三张原图自动核对，
通过才替换目标帧，否则新图留单复看、帧条不动。
交付配音时在镜头页一键打 ZIP：可整包，也可选同镜头已发的包作底版只补差量，
清单写明底版包号并逐帧列出 SHA-256。

## 业务规则与实现对照

| 规则 | 实现 |
| --- | --- |
| 一个镜头最多 24 帧 | 上传/插帧在事务内计数，超限拒绝（`app/shots.py` `add_frame`） |
| 单张图片限 2 MiB、仅 PNG | `MAX_CONTENT_LENGTH=3MiB` 硬拦截（413 页）+ `validate_png` 校验签名/IHDR/IEND 与 2 MiB 业务上限 |
| 开单选中间帧，冻结该帧与前后紧邻两帧原图 | `orders.open_order` 把三帧 **BLOB 复制** 进 `order_snapshot`，与帧条后续改动完全解耦；首尾帧不可开单 |
| 交回时三帧仍按原次序相邻、仍是开单三张原图才替换 | `orders.submit` 在 `BEGIN IMMEDIATE` 事务内按开单 `frame_id` 找三帧，校验存在性、position 连续、sha256 一致 |
| 镜头别处改动不影响替换 | 判定只认三帧自身的 id 相邻关系与内容，不依赖固定位置；末尾插帧、删头帧、整体调序均仍可通过 |
| 对不上：新图留单复看，帧条照旧 | mismatch 分支只更新单据（含新图 BLOB），不写 `frame` 表 |
| 交件结果与帧条替换一起生效 | 两者在同一个 `BEGIN IMMEDIATE` 事务内提交，不可能出现半生效 |
| 每单只收第一张有效 PNG，重送照报原结果 | 单据状态离开 `open` 后任何交件直接回原结论（JSON 带 `replayed: true`）；无效文件不消费单据 |
| 传图期间照常剪辑 | 网页操作互不阻塞；所有写操作走短事务 + SQLite WAL + `busy_timeout=5000` |
| 重启后可核对原图、新图、结论 | 图片全部以 BLOB 存 SQLite（命名卷 `/data`），无外部文件依赖 |
| 交付包帧序与图片取自受理时的同一份帧条 | `packages.create_package` 在同一个 `BEGIN IMMEDIATE` 事务内读帧条快照、判底版、生成 ZIP 并落库；打包期间其他窗口照常剪辑 |
| 清单写明底版包号、逐帧列 SHA-256 | ZIP 内 `manifest.txt`：头部字段 + “帧序”段每行一帧；同一张图出现几次列几次 |
| 底版清单已有的图不装包，相同内容只放一份 | 以底版包 ZIP 里的清单为准做差集，其余 PNG 按 `<sha256>.png` 命名去重；不选底版则带齐全部用图 |
| 只有成功的包才列出、可作底版、可重下 | 任何校验失败在落库前返回，事务整体回滚；镜头页只查 `delivery_package` 已提交行 |
| 镜头再改或服务重启，重下与发出时相同 | ZIP 整体以 BLOB 落库（`delivery_package.zip_blob`），重下直接发还原字节 |

并发模型：gunicorn 单 worker + 8 线程；SQLite `BEGIN IMMEDIATE` 把写事务串行化，
20 个并发交件实测仅 1 个定论、其余 19 个幂等回报。

## 目录结构

```
app/
  __init__.py      应用工厂、限制常量、413 处理
  db.py            SQLite 连接、建表、WAL、立即事务上下文
  images.py        PNG 校验与 sha256
  shots.py         帧条蓝图（镜头/帧 CRUD、调序、取图、JSON）
  orders.py        补拍单蓝图（开单、交件判定、留档取图、JSON）
  packages.py      配音交付包蓝图（打 ZIP、底版差量、按包号重下）
  templates/       base/index/shot/order/error 五个页面（3 秒轮询自动刷新）
  static/style.css
tests/test_app.py  28 个 unittest 端到端用例
scripts/live_walkthrough.py  对真实 HTTP 服务的两窗口冲突 + 交付包走查（仅用标准库）
wsgi.py            gunicorn 入口
Dockerfile / docker-compose.yml / entrypoint.sh
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库在命名卷 `reshoot-data`（容器内 `/data/reshot.db`），`docker compose down`
不会删数据；`docker compose down -v` 才会清空。生产环境请改 `docker-compose.yml`
里的 `SECRET_KEY`。

## 本地不使用 Docker 运行

```bash
python3 -m virtualenv .venv
.venv/bin/pip install -r requirements.txt
RESHOOT_DB=./data/reshot.db .venv/bin/gunicorn \
  --bind 127.0.0.1:8000 --workers 1 --threads 8 wsgi:app
# 开发调试也可用：.venv/bin/flask --app app run --debug
```

## 测试与走查

```bash
# 1) 单元/端到端测试（Flask 测试客户端，临时库，28 项）
.venv/bin/python -m unittest tests.test_app -v

# 2) 两窗口冲突 + 交付包走查（先起好网站）
.venv/bin/python -I scripts/live_walkthrough.py http://127.0.0.1:8000
```

走查覆盖：开单留档 → 上传期间插帧/删帧/调序 → 交件通过并替换 → 重送幂等 →
三帧中插帧导致 mismatch 且帧条不动 → 调序拆散三帧 mismatch → 无效文件不消费单据 →
镜头页发首包（整包）→ 调序换图后以首包为底版发增量包 → 按包号重下逐字节一致 →
坏底版/空帧条的包不落库。

## 主要 HTTP 接口

- `POST /shots` 建镜头；`GET /shots/<id>` 剪辑台；`GET /shots/<id>.json` 轮询数据
- `POST /shots/<id>/frames`（multipart，可选 `position` 插入，缺省追加）
- `POST /frames/<id>/delete`；`POST /shots/<id>/reorder`（重复字段 `order`）
- `POST /shots/<id>/orders`（`target_position`）开单
- `GET /orders/<id>` 单据页；`GET /orders/<id>.json` 单据数据
- `POST /orders/<id>/submit`（multipart；`Accept: application/json` 时返回 JSON 判定）
- `POST /shots/<id>/packages`（`base_package_id` 可空）生成交付包 ZIP
- `GET /packages/<id>/download` 按包号重下（与发出时逐字节相同）
- `GET /frames/<id>/raw`、`/snapshots/<id>/raw`、`/orders/<id>/new-raw` 取图

## 交付包 ZIP 格式

```
manifest.txt                 清单：底版包号 + 帧序（每行一帧 PNG 的 SHA-256）
<sha256>.png                 本包携带的图，按内容 SHA-256 命名，相同内容只一份
```

清单示例（增量包）：

```
配音交付包清单
包号: 2
镜头: #1 雨巷
底版包号: 1
生成时间: 2026-11-29 03:10:27
帧数: 7
随包图片: 1
帧序（每行一帧 PNG 的 SHA-256，同一张图出现几次列几次）:
436373d0…
…
```

配音组拿到包后：按“帧序”段的 SHA-256 逐帧对齐旧版图，缺哪张从 ZIP 里取哪张；
底版清单已有的图包里不再重复携带。

## 待办 / 已知边界

- 本沙箱无 Docker 守护进程，Compose 文件只做了 YAML 校验与同参数 gunicorn 实测，
  未实际 `docker compose up`；需在有 Docker 的环境验收一次。
- 无账号/权限体系，剪辑员与摄影师共享同一界面（按角色分工而非登录隔离）。
- 图片与交付包 ZIP 都以 BLOB 入库，超大流量场景可换对象存储；
  当前 24 帧 × 2 MiB 的体量下 SQLite 足够。
- 没有删除镜头/补拍单/交付包的界面（外键按 RESTRICT 防护误删）。
- 底版差量只看所选底版一个包的清单；跨多包的历史图若配音组缺漏，
  选更早的包作底版或用整包即可补齐。
