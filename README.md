# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 采集缺口与补采

采集计划保存时生成不可变版本，缺口核对只认当时的采集间隔、起止时段与停采时段：

```sh
curl 'http://127.0.0.1:8000/api/backfill/gaps?plan_id=1'          # 按传感器排列的缺口看板
curl -X POST http://127.0.0.1:8000/api/backfill/orders -H 'Content-Type: application/json' \
  -d '{"selections":[{"传感器编号":"SENS-0001","应采时段":"2026-09-01T08:00:00"}],"申请人":"值班员"}'
curl -X POST http://127.0.0.1:8000/api/backfill/dispatch -H 'Content-Type: application/json' \
  -d '{"selections":[{"传感器编号":"SENS-0001","应采时段":"2026-09-01T08:00:00"}],"领取方":"node-01"}'
```

- 停采时段（计划字段 `停采时段` 或备注中的“停采时段：…”）不会出现在缺口里；计划改短采集间隔时，修改时刻之前的采样位仍按旧版本核对，不会凭空多出漏报。
- 工单按“传感器编号 + 应采时段”唯一；建单与网关写读数在同一写事务内核对，同一位置只保留一份归集读数，另一份仍保留实际 `到达时刻`。
- 采集端回传：`POST /api/backfill/orders/{工单编号}/result`（或按工单核对的 `POST /api/backfill/readings`）。重复提交返回首次的 `结案编号` 与 `实采值`，不会被迟到的网关读数覆盖。
- 重开核对：`GET /api/backfill/orders/{工单编号}/resolution` 查看 `办理结果`（`已满足` / `仍需采集`），`POST .../reopen` 仅在仍需采集时重开原工单，已满足时不会生成第二张派单。

