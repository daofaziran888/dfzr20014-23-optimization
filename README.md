# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 退换货一致性（可换货余量回执）

退货经办与收货仓共用同一份「可换货余量回执」处理同一批回货，所有补发与补签在同一写事务内串行扣减余量，每件回货只生效一次：

- `POST /api/exchange/ledgers`：处理退货时按「原票数量/换货件数」建立余量台账（也可由退货记录携带这两个字段在「处理退货」时自动建立）。
- `POST /api/exchange/reissues`：补发替代货，占用可换货余量；已出库的补发运单不会被改回未出库。
- `POST /api/exchange/resigns`：仓库补签原货，与补发竞争同一份余量；余量被补发占满时，冲突的替代货转为待回收/复核并移交退货经办。
- `POST /api/exchange/recalls`：回收或复核已出库替代货，核销待回收件数并释放余量。
- `GET /api/exchange/receipts/{原运单号}`：查询可换货余量回执（含原票数量、换货额度、净收件数、待回收件数等）。
- `GET /api/exchange/receipts/{原运单号}/closure`：以余量回执核验来货能否结案，并列出需退回或取消补发的移交事项。
- `GET /api/exchange/receipts/{原运单号}/next-capacity`：下一次换货最多还能发几件。
- `GET /api/exchange/requests?waybill_id=...`：查询请求流水，区分已生效、已驳回与幂等回放。

写请求均携带「请求号」实现幂等：重复提交同一补签、补发或退货处理只回放原办理结果，不会多扣一次余量，原始记录仍可查。已经确认的净收件数最多为原票数量，原货与替代货不会同时占用同一件有效签收。

