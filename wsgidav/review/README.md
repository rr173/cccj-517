# 审阅稿（Review Drafts）——WsgiDAV 可选的封存快照功能

本包为**单实例** WsgiDAV 文件共享增加“审阅稿”能力：编辑继续用原来的
WebDAV 地址读写、删除普通文件；管理员把当前整组文件在某一时刻封存为一个
不可变稿号；审稿人用稿号对应的**只读 WebDAV 地址**按路径取文件，访问仍
经过共享的同一套认证；稿号可撤下、历史空间可后台回收，并且在进程被
`SIGKILL` 等突发退出后，已确认的修改/删除/封存/撤下仍然有效。

## 要解决的问题

同一 WebDAV 路径被反复覆盖后，新 `GET` 永远只读到最新内容，审稿人无法
取回之前送审的那一版整组文件。本功能在不改变编辑平面 URL 与用法的前提下，
为每次封存保留一份独立、不可变、可并发读取的整组快照。

## 快速开始

```bash
# 依赖（本仓库 requirements.txt / requirements-dev.txt 已包含所需组件）
pip install -r requirements.txt

# 启动（样例配置：端口 8080；持久化目录 /workspace/review-data；
# 另有 127.0.0.1:9091 的独立管理端口）
/workspace/start_review.sh /workspace/review_wsgidav.yaml
# 或：
python -m wsgidav.review.cli serve review_wsgidav.yaml --host 0.0.0.0 --port 8080
# 安装过本包后也可：wsgidav-review serve review_wsgidav.yaml
```

样例账号（见 `review_wsgidav.yaml`，生产请改密码/token）：

| 角色 | 账号 | 密码 | 用途 |
| --- | --- | --- | --- |
| 管理员 | `admin` | `admin-pass` | 封存/撤下/回收（或用 bearer token `review-admin-token`） |
| 编辑 | `editor` | `editor-pass` | 原地址 `/` 的 WebDAV 上传/读取/删除 |
| 审稿人 | `reviewer` | `review-pass` | 只读访问 `/drafts/<稿号>/...` |

## URL 与 HTTP 契约

### 编辑平面（不变）

```
http://<host>:8080/                         # 原 WebDAV 共享根
http://<host>:8080/<预先存在的目录>/<文件>   # PUT/GET/DELETE/MKCOL/PROPFIND ...
```

编辑上传采用“同目录临时文件 + fsync + 原子 rename”，提交点与封存走同一把
进程内事务锁，因此与封存交叠的上传只会让稿子收录**提交前的完整状态**或
**提交后的完整状态**，绝不会包含写到一半的字节。

### 审稿平面（只读 WebDAV）

规范地址：

```
http://<host>:8080/drafts/<稿号>/<文件相对路径>
```

例如 `http://127.0.0.1:8080/drafts/D000001/layout/master.bin`。

等价别名前缀（同一棵只读虚拟树，便于不同客户端/验证脚本使用）：

```
/review/<稿号>/<path>   /reviews/<稿号>/<path>   /draft/<稿号>/<path>
/review-drafts/<稿号>/<path>   /snapshots/<稿号>/<path>   /versions/<稿号>/<path>
```

支持 `GET`/`HEAD`/`PROPFIND`/`OPTIONS`；任何写方法返回 `403`。稿号撤下后
新请求得到 `404`；已经开始返回正文的下载持有打开的 blob 文件描述符，即使
回收把目录项删除，Linux 也会保留 inode 直到流结束，原稿字节完整。

### 管理 JSON API（与主端口同端口，前缀 `/__review`）

同样挂载在 `/review-admin`、`/admin/review`、`/api/review` 前缀下；
也可在 YAML 的 `review.management` 配置一个独立 loopback 管理端口（路径
不带前缀，直接是 `/seal` 等）。

| 方法与路径 | 说明 |
| --- | --- |
| `GET  /__review/status` | 服务状态、稿号计数、在途下载数、GC 状态 |
| `POST /__review/seal` | 封存当前整组文件；返回 `201` 与稿号。也接受 `POST /__review/drafts`、`/snapshot` |
| `GET  /__review/drafts` | 稿号列表（默认含已撤下；`?include_withdrawn=0` 只看有效稿） |
| `GET  /__review/drafts/<ref>` | 单个稿号详情与全部路径；`<ref>` 可为 `D000001`、`1`、`000001`、`d1` |
| `POST /__review/withdraw` | 撤下，body `{"draft_id":"D000001"}`；也接受 `POST /revoke`、`POST /drafts/<id>/withdraw|revoke`、`DELETE /drafts/<id>` |
| `POST /__review/gc` | 发起后台历史空间回收，返回 `202` 与 job 状态；别名 `/gc/start`、`/reclaim` |
| `GET  /__review/gc` | 查询回收是否完成：`state = idle\|running\|done\|failed\|interrupted`，含 `removed_blobs/removed_bytes` |
| `GET  /__review/gc/status` | 同上别名 |

鉴权：配置了 `review.admin_token` 时接受
`Authorization: Bearer <token>`；也接受 HTTP Basic 中 `roles` 含
`admin` 或名字在 `review.admin_users` 内的账号。若 token 与用户都未配置，
管理 API 开放（适合临时 loopback/测试，与 migration 管理应用默认一致）。

调用示例：

```bash
# 封存
curl -u admin:admin-pass -X POST http://127.0.0.1:8080/__review/seal \
  -H 'Content-Type: application/json' -d '{"note":"送审第 1 版"}'
# -> {"ok": true, "draft_id": "D000001", "seq": 1, "draft": {...}}

# 审稿人取文件
curl -u reviewer:review-pass -o master.bin \
  http://127.0.0.1:8080/drafts/D000001/layout/master.bin

# 撤下 + 回收并等待完成
curl -H "Authorization: Bearer review-admin-token" -X POST \
  http://127.0.0.1:8080/__review/withdraw -d '{"draft_id":"D000003"}' -H 'Content-Type: application/json'
curl -H "Authorization: Bearer review-admin-token" -X POST http://127.0.0.1:8080/__review/gc
curl -H "Authorization: Bearer review-admin-token" http://127.0.0.1:8080/__review/gc
```

命令行客户端：

```bash
python -m wsgidav.review.cli seal     --url http://127.0.0.1:8080/__review --token TOKEN
python -m wsgidav.review.cli list     --url http://127.0.0.1:8080/__review -u admin -p admin-pass
python -m wsgidav.review.cli withdraw D000003 --url ... --token TOKEN
python -m wsgidav.review.cli gc --wait --url ... --token TOKEN
```

## 持久化目录与磁盘占用

`review.state_root` 是“专用于该共享的持久化目录”，布局：

```
<state_root>/
  live/                     # 编辑 WebDAV 根（普通文件与既有目录）
  review/
    review.sqlite3          # 稿号、清单(manifest)、blob 索引、GC 作业（WAL, synchronous=FULL）
    review.sqlite3-wal/-shm
    blobs/<aa>/<blob_id>    # 封存字节：优先与 live 文件硬链接（不额外占块），
                            # 不支持硬链接时写临时文件+fsync+原子改名的副本
    tmp/                    # 副本导入暂存
```

每次封存为清单中的每个文件创建独立 blob 目录项（随机 id），因此连续封存
64 份同一路径的 1 MiB 独立随机内容会产生 64 个互不相同的 inode；撤下中间
62 个稿号并 GC 后，只有最早（`D000001`）与最新（`D000064`，同时仍被
`live/` 当前文件硬链接）两个稿号保留，实际释放约 62 MiB 磁盘块
（测试断言 `du` 差值 ≥ 48 MiB，实测约 61 MiB）。GC 结束会
`wal_checkpoint(TRUNCATE)`，计量干净。

## 正确性与崩溃一致性

1. **单一一致时刻**：`ReviewManager._txn`（可重入线程锁）串行化封存树遍历、
   编辑提交（rename/unlink/mkdir/rename）、撤下状态提交与 GC 批次。PUT 正文
   只写目标同目录的隐藏临时文件（`.review-tmp-*`），写完 flush+fsync 后才在
   锁内 `os.replace` 发布并 fsync 父目录；封存遍历时跳过临时文件。
2. **不可变快照**：blob 数据只写一次、从不修改；稿号清单在单个 SQLite
   事务内与 blob 索引一起提交。之后 live 的覆盖（临时文件+rename）或删除
   只改变 `live/` 目录项，旧 inode 仍被稿号 blob 引用。
3. **撤下与在途下载**：撤下是一次持久状态翻转（`active -> withdrawn`），
   之后解析稿号一律 404；下载在 `get_content()` 处持锁复查状态并打开 blob，
   返回带租约计数的文件包装器，关闭时释放。GC 只 unlink 未被任何**有效**
   稿号引用的 blob 目录项；已打开的 fd 使正文完整返回。
4. **可继续的后台回收**：GC 在守护线程中按批次（默认 64）在短临界区内
   “计算有效引用集合 → unlink → 删索引行”，批次间释放锁，编辑上传/删除与
   其他有效稿号下载不受阻；作业状态持久化，重启时遗留的 `running` 作业
   标记为 `interrupted`，且若存在已撤下稿号会自动 resume 一次幂等清扫；
   `POST /__review/gc` 也可随时再次发起。
5. **突发退出恢复**：所有状态迁移都是原子事务或原子改名；崩溃至多留下
   孤儿 blob 文件、上传临时文件或未完成的 GC。打开时 `ReviewStore.recover()`
   清理这些残留并把中断的 GC 置为 interrupted；SQLite WAL 自动回滚未提交
   事务。因此：
   - 客户端已收到成功响应的修改/删除/封存/撤下（提交点已 fsync/事务已提交）
     重开后必然有效；
   - 只写了一部分的操作没有提交记录或只留下会被清理的临时/孤儿文件，不会生效；
   - 已完整落盘但响应未送达的操作可能在重开后整体出现（允许）。

## 配置项（`review:` 段）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `state_root` | `$CWD/review-data` 或环境 `REVIEW_STATE_ROOT` | 专用持久化目录（绝对路径） |
| `users` | `{}`（为空则共享平面匿名） | `{name: {password, roles:[...]}}`，同时喂给 WsgiDAV `SimpleDomainController` 与管理 API 的 Basic 鉴权 |
| `admin_token` | 环境 `REVIEW_ADMIN_TOKEN` | 管理 API bearer token |
| `admin_users` | `[]` | 额外允许调用管理 API 的 Basic 用户名 |
| `gc_auto_resume` | `true` | 启动时若有已撤下稿号则自动恢复 GC |
| `gc_batch_size` | `64` | GC 每批处理的 blob 数 |
| `management.host/port/token` | 无 | 可选的独立 loopback 管理 WSGI 端口 |
| `live_readonly` | `false` | 编辑根是否只读 |

其余顶层键（`host/port/http_authenticator/dir_browser/logging/...`）按标准
WsgiDAV 配置传递；本工厂强制 `provider_mapping` 为 `/`（原子写入 provider）
与 `/drafts`（只读稿号 provider），并默认 Basic 认证。

## 模块

| 模块 | 职责 |
| --- | --- |
| `store.py` | 持久目录布局、SQLite schema/事务、崩溃恢复、blob/稿号/GC 作业读写、`du` 无关的路径辅助 |
| `manager.py` | 生命周期协调：封存、列表/详情、撤下、GC 后台 worker 与状态、读者租约、稿号虚拟树解析 |
| `live_provider.py` | 编辑根 `ReviewLiveProvider`：临时文件+原子 rename 的 `AtomicUploadFile/AtomicFileResource/AtomicFolderResource` |
| `draft_provider.py` | `/drafts` 只读 `DraftShareProvider` 与虚拟集合/文件资源（PROPFIND/GET/HEAD） |
| `admin.py` | `ReviewAdminApp` JSON 管理 API（多前缀别名、token/Basic 鉴权） |
| `app.py` | `build_review_app()` 工厂与 `ReviewServerApp` 顶层分发（管理 API、稿号别名、标准 WsgiDAV 栈） |
| `cli.py` | `wsgidav-review serve` 与 seal/list/withdraw/gc/status 客户端 |

## 测试

```bash
# 全部 25 个用例（约 20 秒，含真实子进程服务器、64×1MiB 磁盘计量、
# 慢客户端在途下载、SIGKILL 重启、GC 交叠并发）
/workspace/verify_review.sh
# 或：
/workspace/.venv/bin/python -m pytest tests/test_review_drafts.py -q

# 仅快速进程内契约测试
/workspace/.venv/bin/python -m pytest tests/test_review_drafts.py -q \
  -k 'not DiskReclamation and not InFlight and not CrashRecovery and not ShippedLauncher and not GcOverlap'
```

`tests/test_review_drafts.py` 同时是本特性的可执行规格说明。
