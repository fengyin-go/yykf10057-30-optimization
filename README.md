# 数据校验规则引擎

接收各数据源提交的校验任务，按规则集分配可过期的校验租约，核对校验报告与异常记录。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 隔离交接文件导出

班务人员可凭留存策略为指定范围（如 `Q41`）导出**隔离交接文件**。与按模块输出列表不同，交接文件把同一范围的留存策略、隔离依据、来源报告、有效异常（仅限本范围来源报告的已确认异常）和每份依据的当前接受资格打包成一份可受理文件：

```sh
# 1. 受理打包请求：签发交接查验回执，并固化第一版证据快照（旧证据）。request_ref 重发幂等
curl -X POST http://127.0.0.1:8000/api/handoff-packages -H 'Content-Type: application/json' \
  -d '{"scope":"Q41","worker":"班务甲","request_ref":"REQ-Q41-001"}'
# 2. 领取前复核：后登记的隔离依据（如 R12）只追加为新版本，受理时承诺的旧包不变
curl -X POST http://127.0.0.1:8000/api/handoff-packages/{id}/refresh
# 3. 接班人领取：accepted 领取旧证据（默认），current 领取追加后的一轮正式证据
curl -X POST http://127.0.0.1:8000/api/handoff-packages/{id}/pickup \
  -H 'Content-Type: application/json' -d '{"worker":"接班人乙","evidence":"accepted"}'
# 4. 导出同一份交接文件（内容严格等于领取时交付的证据版本）
curl http://127.0.0.1:8000/api/handoff-packages/{id}/document
# 5. 接班人提交核对：签发唯一一份接手资格，关联原回执与来源报告；重发不增发
curl -X POST http://127.0.0.1:8000/api/handoff-packages/{id}/acceptance \
  -H 'Content-Type: application/json' -d '{"worker":"接班人乙"}'
# 6. 正式接班后凭原回执办理一轮指定补审（例如补入 R12）
curl -X POST http://127.0.0.1:8000/api/handoff-claims/{claim_id}/supplements \
  -H 'Content-Type: application/json' -d '{"bases":["R12"],"supplement_ref":"SUP-1"}'
```

可靠性约束：受理快照落盘后，补登记的依据不会混入已承诺交付的旧包；不属于该范围的异常（含范围外报告下的异常与未确认异常）不会进入文件；每个交接包最多一份接手资格，重发核对只回原资格并注明接手的是「旧证据」还是「追加后一轮正式证据」。
