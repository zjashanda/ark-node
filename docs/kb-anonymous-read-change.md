# 8091 匿名访问迁移记录（已关闭）

本文件保留 2026-11-18 匿名只读迁移的最终状态与历史验收口径，不再描述待批准改动。

## 当前状态

| 能力 | 状态 | 说明 |
|---|---|---|
| `auth.anonymous_read` | `verified` | 只读查询匿名开放；只返回已审核 active 知识 |
| `auth.anonymous_proposal` | `retired` | 匿名 proposal 已退役，descriptor 不得再声明；发现即拒绝构建 |

唯一知识写入入口是 `ark-node knowledge upload`：先与 8090 `/storage/v1/capabilities`、
8091 `/v1/capabilities` 握手，确认 `knowledge_upload_protocol=2.0.0`，再走
knowledge-group、blob、batch、seal，并回读 extraction job。

## 匿名只读边界

匿名可读：

- `GET /healthz`
- `GET /v1/capabilities`
- `GET /v1/search`
- `GET /v1/entries/{entry_id}`
- `GET /v1/documents/{doc_id}`
- `GET /v1/sync/status`
- `GET /v1/services`

仍需鉴权：

- `GET /v1/proposals`、`POST /v1/proposals/{id}/close`
- `POST /v1/sync/pull`、`POST /v1/hooks/ark-kb`、`POST /v1/webhook/github`
- `GET /v1/health`

旧 `POST /v1/proposals` 仅保留历史只读兼容，返回 410 `proposal_deprecated`；不得新写入。
公开响应不得包含 token、凭据、服务端绝对路径、个人敏感信息或未审核正文。

## 历史验收（2026-11-18）

- 匿名 search、entry detail、document detail、sync status 均返回 200。
- 匿名查询只返回 active 条目；pending、stale、superseded 不匿名返回。
- 匿名 `GET /v1/proposals`、`GET /v1/health`、`POST /v1/sync/pull`、
  `POST /v1/hooks/ark-kb` 均返回 401。
- 带合法 write token 的审核与管理接口行为未回归。
- 索引满足 `source_commit == indexed_commit`、`freshness=fresh`、`degraded=[]`。

## 回滚

匿名只读仍由 `auth.public_read` 控制。需要回滚时关闭该开关并重启服务，随后把 descriptor 的
`anonymous_read.status` 改为 `pending_service_change` 并重新构建索引。回滚不涉及数据迁移。

匿名 proposal 不再提供回滚到可写状态的路径；如需新的写能力，必须新建需求并经过审核，
不能再恢复旧 proposal 通道。
