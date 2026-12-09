# 在线工作区迁移（Online Workspace Migration）

本目录为 WsgiDAV 增加了**不停机的工作区在线迁移能力**：在两组编辑器持续
通过各自原有 URL、账号和 WebDAV 接口读写的同时，把一个工作区的文件与
**活动写锁**整体迁移到另一套存储，并在某一原子时刻完成接管。迁移完成后
即使关停源实例，已确认的写入、删除和锁会话仍可通过原地址正确访问。

## 要解决的问题

两个 WsgiDAV 实例各自有独立的文件存储和锁表。它们可以在同一相对路径上
保存不同内容，也可以各自为该路径颁发写锁。用源实例颁发的令牌向**另一台**
实例续期会得到 `HTTP 412 Precondition Failed`——即使文件内容被完整复制，
令牌在另一个锁存储中也不存在，编辑器无法在新存储上延续原来的锁定会话。

## 核心抽象

| 模块 | 职责 |
| --- | --- |
| `workspace.py` `Workspace` | 自包含工作区：文件根目录、DAV provider、**独立锁管理器/锁表**、独立账号表，以及在途请求计数。 |
| `router.py` `WorkspaceRouter` | WSGI 路由层：按虚拟主机/URL 前缀/请求头把请求映射到当前工作区；路由切换是单次原子赋值，并提供每路由的“排空闸门”。 |
| `mw_resolver.py` | 在认证**之前**完成路由解析，使账号和域按工作区隔离；未匹配路由直接返回 404。 |
| `dc.py` `WorkspaceDomainController` | 用被路由到的工作区自己的账号表做认证；两个工作区可以有同名账号而互不影响。 |
| `sync.py` | 普通文件树的可重复收敛复制（含删除传播、原子改名、对并发删除容错）。 |
| `manager.py` `MigrationManager` | 迁移状态机 `idle → prepared → syncing → cutover → active → detached`。 |
| `gateway.py` `MigrationGateway` | 组装标准 WsgiDAV 中间件栈（CORS、错误处理、认证、目录浏览），内层终止于 `WorkspaceRouter`。 |
| `management.py` / `cli.py` | 运维 HTTP 管理 API 与 `wsgidav-migrate` 命令行。 |
| `config.py` | 从 YAML/字典配置构建网关。 |

锁存储侧（`lock_man/lock_storage.py`）新增 `export_locks()` /
`import_locks()`，可连同**原始令牌和绝对过期时间**快照并恢复锁；已释放或
已过期的锁不会被复活。

## 正确性如何保证

### 1. 数据：最后一次确认的写/删不丢

接管在源工作区写请求全部排空后，再执行一次**最终权威同步**：

1. 关闭该路由的闸门：新的写请求在路由层**等待而非失败**，读请求不阻塞；
2. 等待源工作区在途请求归零，并等待锁管理器里所有写事务
   （正在传输请求体的 PUT）结束；
3. 最终文件树收敛（复制新/改动文件，删除源端已不存在的文件）；
4. 快照源端仍有效的锁并以原令牌导入目标；
5. 原子地把路由指向目标工作区；
6. 打开闸门——等待中的写请求**重新解析路由**后落到目标工作区。

因此同名文件各自保留各自内容；未被后续成功操作替代的写入完整可读；已删除
文件不会重现。

### 2. 锁：令牌跨接管保持有效

- 迁移的是锁的完整字典（含 `token`、绝对 `expire`、`root`、`depth`、
  `principal` 等），目标锁表用相同令牌重建，URL2TOKEN 索引一并重建。
- 切换前颁发的有效令牌，切换后可在原工作区**续期、授权原范围内写入、解锁**。
- 迁移期间成功的续期/解锁反映在最终快照中；已释放/到期的锁不在快照里，
  不会重新生效。
- 目录的 `Depth: infinity` 子树锁继续约束后代；另一个工作区的同名文件/目录
  不受影响，因为锁表按工作区隔离。

### 3. 交叠的 PUT 与 LOCK：单一一致顺序

复用 WsgiDAV 既有的写事务机制（`LockManager.write_transaction`，CWE-367
防护）：PUT 在权限检查通过后、请求体写完前占用写事务标记，期间冲突的
LOCK 请求按 WebDAV 规则收到 `423 Locked`。接管的最终同步会等待所有写事务
结束，因此与某个慢 PUT 交叠的锁请求和最终文件内容遵循该工作区原有锁规则
和一个确定的先后顺序。真实锁冲突仍按 WebDAV 规则应答。

### 4. 零失败切换

写请求在路由闸门处等待，永远不会因为切换被拒绝；唤醒后重新解析到新后端。
压力测试（见 `tests/test_migration.py`）在持续两路并发写（PUT/GET/DELETE/
LOCK/续期/UNLOCK）期间执行接管与路由热重载，符合权限和锁条件的请求失败数
为零。

## 运维用法

```bash
# 启动网关（WebDAV 端口 + 独立的本地管理端口）
wsgidav-migrate serve sample_migration_gateway.yaml

# 发起并推进迁移
wsgidav-migrate migrate status  --url http://127.0.0.1:9090
wsgidav-migrate migrate start   --route a.example.com:/ \
    --source plate-a --target plate-b
wsgidav-migrate migrate prepare --route a.example.com:/
wsgidav-migrate migrate sync    --route a.example.com:/
wsgidav-migrate migrate cutover --route a.example.com:/   # 原子接管
wsgidav-migrate migrate detach  --route a.example.com:/
# 输出 state=detached 即表示可以关停源实例
```

### 编程方式

```python
from wsgidav.migration import build_gateway

gateway = build_gateway(
    "/var/lib/wsgidav",
    workspaces_spec={
        "plate-a": {"path": "/var/lib/wsgidav/a",
                    "users": {"editor": {"password": "secret"}}},
        "plate-b": {"path": "/var/lib/wsgidav/b",
                    "users": {"editor": {"password": "secret"}}},
    },
    routes={("a.example.com", "/"): "plate-a",
            ("b.example.com", "/"): "plate-b"},
    route_header="X-Workspace",
)

mgr = gateway.migrate(("a.example.com", "/"), "plate-a", "plate-b")
mgr.prepare()
mgr.sync()
mgr.cutover()   # 编辑器无感知；原锁令牌继续有效
mgr.detach()    # 现在可以关停源实例
```

## 范围

- 已有目录下普通文件的 `GET`、`PUT`、`DELETE`；
- 普通文件的独占写锁（depth 0）与目录的独占子树写锁（depth infinity），
  含续期（空体 LOCK + `If`）与 `UNLOCK`；
- 两个工作区相对路径与账号名可以相同，读写和锁均以各自工作区为界。

## 测试

```bash
python -m pytest tests/test_migration.py tests/test_migration_management.py -q
```

- `TestLockStorageSnapshot`：锁快照/恢复、过期不复活、索引重建；
- `TestTreeSync`：复制、删除传播、并发删除容错；
- `TestWorkspaceIsolation`：文件、账号、锁表隔离；
- `TestMigrationLifecycle`：状态机守卫与内容收敛；
- `TestLockMigration`：412 场景复现与修复、令牌续期/写/解锁、子树锁范围；
- `TestWriteLockOrdering`：PUT/LOCK 交叠顺序、接管等待在途写；
- `TestConcurrentCutover` / `TestTwoGroupHandover`：真实线程服务器下持续
  并发写期间零失败接管。
