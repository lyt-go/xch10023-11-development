# 流转 · 投递中心

接收投递请求，分配可过期的执行租约并核对完成回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 独立回执核对（争议受理）

完成回执出现争议后，由独立核对岗出具核对凭证，回执结案以凭证为办理依据。核对数据单独保存在 `REVIEW_DB`（默认 `backend/runtime/review.sqlite3`）。

| 用途 | 接口 |
| --- | --- |
| 身份与岗位/别名映射 | `GET /api/review/operators` |
| 申请方回查（生效意见、逐份材料、可处理异议） | `GET /api/review/results/{回执或异议编号}` |
| 旧签收 / 迟到补交分别查看 | `GET /api/review/receipts/{编号}/evidence` |
| 登记补交材料 | `POST /api/review/receipts/{编号}/evidence` |
| 登记 / 查看异议 | `POST /api/review/receipts/{编号}/disputes`、`GET` 同名 |
| 处分（并案后保留） | `POST /api/review/disputes/{id}/sanctions` |
| 并案 | `POST /api/review/cases/{id}/consolidate` |
| 独立核对员开始确认（材料快照） | `POST /api/review/cases/{id}/confirmations` |
| 核对入口提交意见 | `POST /api/review/entries`（`reviewer` / `post` / `conclusion` / `confirmation`） |
| 凭证核验 | `GET /api/review/credentials/{token}/verify` |
| 凭凭证结案 | `POST /api/review/receipts/{编号}/close` |

规则：

- 核对入口校验经办人身份；岗位不属于本人、无核对权限、非独立核对岗一律 403。同一自然人用别名或副岗/另一岗位标签复核自己的提交同样 403，且不会留下生效意见。
- 只有独立核对岗生效的“通过”意见会签发凭证；申请方视图只展示这类意见。
- 确认开始后如有迟到补交，材料快照变化，确认返回 409 并提示重新核对；已签发凭证会立即失效，回执退回“争议中”。
- 并案保留全部异议、材料与已作出的处分，不会抹掉已办过的一次处分。
- 回执签收（`POST /api/receipt/{id}/actions` 的 `签收回执`）与投递完成（`POST /api/dispatch/jobs/{id}/ack`）在回执有未结清争议时，需在 `X-Review-Credential` 头或 `credential` 字段携带有效凭证，否则返回 409，争议未清楚时不能自行推进结案。

