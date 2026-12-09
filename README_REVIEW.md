# 审阅稿功能（Review Drafts）——快速入口

本目录在 WsgiDAV 4.4/5.0 源码树中新增了**可选的审阅稿（封存快照）**功能，
完整设计与 HTTP 契约见 [`wsgidav/review/README.md`](wsgidav/review/README.md)，
可执行规格见 [`tests/test_review_drafts.py`](tests/test_review_drafts.py)。

## 一键启动（样例配置）

```bash
bash /workspace/start_review.sh /workspace/review_wsgidav.yaml
# 服务监听 0.0.0.0:8080；独立管理端口 127.0.0.1:9091
# 持久化目录：/workspace/review-data（live/ 为编辑共享根，review/ 为元数据与 blob）
```

样例账号：`admin/admin-pass`（管理员）、`editor/editor-pass`（编辑）、
`reviewer/review-pass`（审稿人）；管理 API bearer token：
`review-admin-token`。生产使用请修改 `review_wsgidav.yaml`。

## 最小调用流

```bash
# 编辑仍用原 WebDAV 地址（目录需预先存在）
curl -u editor:editor-pass -X MKCOL http://127.0.0.1:8080/layout
curl -u editor:editor-pass -T ./master.bin http://127.0.0.1:8080/layout/master.bin

# 管理员封存 -> 稿号 D000001
curl -H "Authorization: Bearer review-admin-token" -X POST \
  http://127.0.0.1:8080/__review/seal

# 审稿人用稿号对应的只读 WebDAV 地址按路径取文件
curl -u reviewer:review-pass -o master.draft.bin \
  http://127.0.0.1:8080/drafts/D000001/layout/master.bin

# 撤下稿号并回收历史空间，轮询直到 done
curl -H "Authorization: Bearer review-admin-token" -X POST \
  http://127.0.0.1:8080/__review/withdraw -H 'Content-Type: application/json' \
  -d '{"draft_id":"D000001"}'
curl -H "Authorization: Bearer review-admin-token" -X POST \
  http://127.0.0.1:8080/__review/gc
curl -H "Authorization: Bearer review-admin-token" \
  http://127.0.0.1:8080/__review/gc
```

## 验证

```bash
bash /workspace/verify_review.sh          # 25 个用例，含 64×1MiB 磁盘回收、
                                          # 在途下载完整性、SIGKILL 恢复
```

也可用根目录便捷启动器：`/workspace/review_server.py`（无参数时使用样例配置）。

## 主要交付物

- `wsgidav/review/`：功能包（store / manager / live_provider / draft_provider /
  admin / app / cli + 中文 README），并在 `setup.cfg` 注册 `wsgidav-review` 命令。
- `review_wsgidav.yaml`：样例配置（认证、token、持久化目录、独立管理端口）。
- `start_review.sh`：启动脚本（优先使用 `/workspace/.venv`）。
- `verify_review.sh`、`review_server.py`：验证与便捷入口。
- `tests/test_review_drafts.py`：契约/并发/磁盘/在途/崩溃测试。
- `/workspace/.venv/`：已安装好运行与测试依赖的虚拟环境（位于持久化盘上）。
