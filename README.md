# 订制变更 · 在制处置 · 结清 后端

配料厂接受客户订制包装/混配规格时，销售需要一条持续办理的主线：受理客户
变更、确定能取消哪些量、把已取消的在制品改作他用或报废、再用回收冲抵客户
费用。本项目把这条主线做成纯标准库的 Python 服务，输入即仓库里的三份合成
交换材料。

```
inputs/orders.json       客户签认的规格、明细、期限与计费条款
inputs/work.json         工厂报的实物部分、状态节点、已发生成本
inputs/disposition.json  新订单报价、实际处置回执、财务签认凭证
```

完整口径见[《订制处置和结清记录》](交换记录.md)。

## 设计要点

**答复由受理时的事实冻结。** 受理核对提交方权限、客户确认的规格版本、
约定期限与工厂凭证；核对通过后按"受理时可证实"的节点（`at` 与 `sent_at`
都不晚于受理时刻）确定可取消数量与可主张成本。之后到达的迟到凭证——状态
时点早于申请、但受理后才提交——只生成**待确认差异决定**，不改写已给客户的
答复。

**数量以可辨认实物为界。** 同一 `portion` 的实物只能进入一处处置：已被
某一新订单成交占用的数量，不能再次用于另一笔处置的退款。新订单撤回时，
货还在就能再次安排，但已发生的改制支出只登记一次。

**整批通用料按客户分得的部分计。** `batch_units` 是整批数量；只分出一
部分给本客户时按比例分摊，不把整批成本附给单一客户。

**回收只在其归属的取消单冲抵一次。** 报价的 `expected_net` 只是 pipeline，
不冲减客户费用；实际收到的净款扣掉本次改制费后，才以同一批可辨认损失为界
冲抵。超出部分不转给其他取消单。

**报表分层。** 财务先确认已发生且客户签认的成本（`accounts`），未定部分
留待处置结束。客户视图分别显示仍要交的货、已确认费用、后续回收抵扣和正在
等待的凭证；厂方视图按实际订单追溯剩余用料影响哪些取消单。

## 目录

```
backend/
  models.py     交换材料的解析与只读数据结构（金额 Decimal、时间带时区）
  money.py      金额与比例运算（分为单位，ROUND_HALF_UP）
  engine.py     受理、处置推进、结清与客户/厂方视图
  service.py    持久化（只存事实与决定，读取时重算）与 HTTP/CLI 适配
  api.py        标准库 http.server JSON API
  serialize.py  导出回与输入同构的文档
  __main__.py   命令行入口
inputs/         三份合成交换材料
tests/          规则、边界、不变量与 API 测试
```

## 运行

```sh
python3 -m unittest discover -s tests -v
```

启动 API（状态默认写到 `.state/exchange.json`，只记录受理时刻、处置选择等
决定，不保存推导结果）：

```sh
python3 -m backend serve --port 8080
```

命令行也可以直接办理：

```sh
python3 -m backend show                       # 订单与全部申请状态
python3 -m backend accept C-27                # 受理核对并冻结答复
python3 -m backend show C-27 settlement       # 结清：费用、抵扣与待办
python3 -m backend show C-27 customer         # 客户视图
python3 -m backend factory                    # 厂方视图
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/order` | 订单与全部申请状态 |
| GET | `/api/summary` | 已受理取消单与结清状态 |
| POST | `/api/cases/{case}/accept` | 受理核对，可带 `accepted_at`、`revision` |
| GET | `/api/cases/{case}/acceptance` | 冻结的受理答复 |
| GET | `/api/cases/{case}/plan` | 处置计划与竞争提示 |
| GET | `/api/cases/{case}/settlement` | 结清：费用、抵扣、待办凭证 |
| GET | `/api/cases/{case}/customer` | 客户视图 |
| POST | `/api/cases/{case}/choose` | 明确处置选择（`offer`、`units`、`by`） |
| POST | `/api/cases/{case}/reuse` | 回用（`units`、`at`、`portions`） |
| POST | `/api/cases/{case}/scrap` | 报废（`units`、`authorized_by`、`cost`） |
| POST | `/api/cases/{case}/disposal-cost` | 实际处置支出 |
| POST | `/api/cases/{case}/confirm-variance` | 客户确认差异决定（`work`、`amount`） |
| POST | `/api/requests` | 登记客户新变更申请 |
| POST | `/api/portions/{portion}/state` | 厂方指定一组半成品是否专用 |
| POST | `/api/work` | 追加工厂凭证 |
| POST | `/api/offers` | 登记新订单报价（pipeline） |
| POST | `/api/receipts` | 追加处置回执 |
| POST | `/api/accounts` | 登记财务签认凭证 |
| GET | `/api/customer` | 所有已受理取消单的客户视图 |
| GET | `/api/factory` | 厂方视图 |
| GET | `/api/export` | 导出交换文档 |

错误统一返回 `{"code", "message", "details"?}`：权限 403、未知对象 404、
状态冲突 409、格式问题 400/422。

## 样例数据的办理结果

`inputs/` 里的 C-27：明细 A 申请取消 60 件，受理时 `H12` 的 60 件处于
`custom_committed`（可取消），`H13` 的 40 件仍要交原客户。

* 受理时可主张成本为 0：`P-512` 的 `standard` 不在约定计费范围，`P-519`
  在受理后才提交（虽然状态时点更早），只形成 85.00 的待确认差异决定。
* 财务凭证 `INV-5` 已签认 `P-519` 的 85.00，进入已确认费用。
* RE-1 改制 38 件花费 11.00 后被新买家撤回，实物回到池中；RE-2 成交
  38 件，净款 66.00。净回收 `66.00 − 11.00 = 55.00`。
* 以可辨认损失 85.00 为界抵扣 55.00，尚欠 30.00；`H12` 还剩 22 件待
  回用、改制或报废。

因此结清状态是 `awaiting_confirmation`（差异待客户确认）与处置待办的组合，
客户视图会同时列出仍要交付的 40 件、已确认的 85.00、已抵扣的 55.00 和
正在等待的凭证。
