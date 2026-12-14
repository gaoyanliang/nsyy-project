# 内联签名服务流程说明

`gylapi/api/signing/` 是替代已下线签名服务器 `192.168.3.45:8087` 的内联实现，源码来自 `main_yc.py` + `sign.py`，并按新架构做了优化。本文梳理**两类签名（医生数字签名、患者手写签名）的完整流程**、路由契约、配置项、已知问题与上线要点。

迁移背景、优化点、上线步骤清单见 [`gylapi/README.md`](../../README.md)。

---

## 1. 两类签名的本质区别

| 对比项 | 医生签名 | 患者签名 |
|---|---|---|
| 业务入口 | 交接班保存 `POST /scs/sign` | 手写签名页（浏览器） |
| 外部系统 | 云医签 MKey + 时间戳/验签 SOAP | 手写数字签名系统 |
| 签名形态 | 数字签名值 + 时间戳结构体（存数据库字段） | 合成后的签章 PDF（落盘） |
| 可信时间戳 | 有（`generateTimestampByInData`） | 无 |
| 异步回调 | 有（云医签回调验签） | 有（PDF 回传落盘） |
| 核心操作 | `sign_push`、`ts_sign_gene` | `hand_sign` 系列 |

**关键认知**：医生签名是"给一段业务文字打数字签名"，产出是可存库的字符串；患者签名是"在 PDF 上画手写签字"，产出是文件。两者只是共用 gylapi 内联签名服务这一个进程入口，链路完全不同。

---

## 2. 系统全景

```mermaid
flowchart LR
    subgraph 业务入口
        A1["交接班 /scs/sign<br/>医生"]
        A2["手写签名页<br/>患者"]
    end
    subgraph gylapi 内联签名服务
        B1["云签推送 + 时间戳<br/>sign_push / ts_gene"]
        B2["手写签名服务<br/>hand_sign 系列"]
    end
    subgraph 外部 CA 系统
        C1["云医签 MKey<br/>192.168.3.181:8080"]
        C2["时间戳 / 验签 SOAP<br/>192.168.3.44 / .46"]
        C3["手写签名系统<br/>192.168.3.182"]
    end
    A1 --> B1
    A2 --> B2
    B1 --> C1
    B1 --> C2
    B2 --> C3
```

三个外部系统的职责：

- **云医签 MKey（`192.168.3.181:8080/openapi`）**：APP 推送签名、二维码、签名图片、用户信息。
- **时间戳服务（`192.168.3.44`）与验签服务（`192.168.3.46`）**：SOAP 接口，签发/验证/解析时间戳、SM2 签名与验签、摘要。
- **手写签名系统（`192.168.3.182`）**：V2 签名页、手写板采集、PDF 合成与验签。

---

## 3. 医生签名流程

### 3.1 同步主链路

```mermaid
flowchart TD
    D1["① 提交签名<br/>POST /scs/sign → save_shift_info<br/>校验患者信息、取签名图"]
    D2["② 生成签名原文<br/>sign_msg = 科室-日期 班次 交班<br/>bizSn = uuid 唯一流水"]
    D3["③ 云签推送<br/>sign_push → /openapi/v1/push/sign<br/>摘要=SHA256(原文)，原文存 Redis"]
    D4["④ 时间戳签发<br/>ts_sign_gene → SOAP<br/>generateTimestampByInData"]
    D5["⑤ 落库<br/>scs_shift_info 保存<br/>sign_ret + ts_sign_ret"]
    D1 --> D2 --> D3 --> D4 --> D5
```

**逐步说明**

1. **提交与校验**：`router.sign` → `server.save_shift_info`。先校验患者信息完整性（信息不全拒绝签名），再取医生签名图 `get_doctor_sign_img`——先查 `scs_doc_sign_img` 表，没有就调 `fetch_yun_sign_img` 拉取后上传并入库。
2. **生成原文**：`bizSn = uuid4()`，`sign_msg = f"{dept_name} - {shift_date} {shift_classes} 交班"`。这是一段有举证意义的业务文字。
3. **云签推送**：`call_yangcheng_sign_serve(sign_param)` → `sign_push` → `ysign_push`。原文先做 `gene_summary`（`base64(SHA256(utf-8 原文))`），POST `{yun_base_url}/v1/push/sign`，同时把**原文**按 bizSn 写入 Redis（`gyl:signing:sign_org:{bizSn}`，TTL 3600s）供回调验签。
4. **时间戳签发**：`call_yangcheng_sign_serve(ts_sign_param, ts_sign=True)` → `ts_sign_gene` → `ts_gene`。原文 base64 后走 SOAP `generateTimestampByInData`（`HashAlg=SHA256`），返回时间戳结构体。
5. **落库**：`sign_ret` + `ts_sign_ret` 组装进 `sign_list`，写入 `scs_shift_info` 的 outgoinger/incominger 字段。

**调用封装**：`global_tools.call_yangcheng_sign_serve()` 直接调内联 signing service（不再 HTTP 自环），失败**重试 3 次**（退避 1s/2s），末次抛 `SignError` 并把业务原因（如 `20002 用户暂未登录`）透出前端；不返回 `{}` 伪装成功。

### 3.2 异步回调验签

```mermaid
sequenceDiagram
    participant DR as 医生云医签 APP
    participant YS as 云医签服务器
    participant GW as /gyl 入口 + gyl_forward
    participant SV as gylapi /receive
    participant RD as Redis
    DR->>YS: 用户确认签名
    YS->>GW: 回调 /gyl/receive (cert, signValue, bizSn)
    GW->>SV: 转发 /receive
    SV->>RD: 按 bizSn 取签名摘要
    RD-->>SV: summary = SHA256(sign_msg)
    SV->>SV: verify_sign 验签（用摘要）
    SV-->>YS: OK, Received
```

回调负载按形态分流：带 `pdf` 走 PDF 落盘；带 `cert`/`signValue`/`bizSn` 走 `verify_sign_callback` 验签。`/receive`、`/receiver`、`/receiver/yunsign/verifySignData` 三条路径已收敛到同一处理函数。

**原文问题已修复**：推送时 `sign_push` 用 `build_sign_context()` 同时缓存**原始 sign_msg**（举证用）和**送签摘要 summary = SHA256(sign_msg)**（验签用）；回调优先用摘要验签，摘要不通时回退原始原文兼容老缓存，两者都不通过则抛 `SigningError`、返回 `code=50000`，不再静默返回成功。自测脚本同样改用摘要验签。

---

## 4. 患者签名流程

患者签名走手写数字签名系统 V2 接口，经 `/hand_signer/opera_sign` 的 `type` 字段分发，独立于云医签 APP，也没有时间戳 SOAP。

```mermaid
flowchart TD
    P1["① 取签名页 URL<br/>get_signurl → /v2/seal/hBoardSign<br/>带 PDF、位置、return_url"]
    P2["② 打开签名页采集<br/>浏览器访问 sign_url<br/>手写板签字 / 指纹 / 拍照"]
    P3["③ 上传采集数据<br/>upload_hand / upload_face<br/>→ /ajax/uploadHandWrite.action"]
    P4["④ 合成签章 PDF<br/>confirm_sign<br/>→ /seal/hBoardSignFinish.action"]
    P5["⑤ 回调落盘<br/>return_url(/receive) 回传 PDF<br/>store_pdf 落盘 → vertify_pdf 验签"]
    P1 --> P2 --> P3 --> P4 --> P5
```

**逐步说明**

1. **取签名页 URL**：`get_signurl` → `hand_sign_gene_url`，POST `{hand_base_url}/v2/seal/hBoardSign`，body 带 `api_key`/`api_secret`/`data{pdf, document_no, position, return_url, user_info}`，返回 `sign_url`，再 GET 该 URL 拿 cookie。
2. **采集**：浏览器打开 `sign_url`，患者在手写板上签字、录指纹、拍照。
3. **上传**：`upload_hand` / `upload_face` → `/ajax/uploadHandWrite.action` 上传采集数据。
4. **合成**：`confirm_sign` → `/seal/hBoardSignFinish.action`，合成带签名的 PDF。
5. **回调落盘**：签名系统通过 `return_url`（即配置的 `/receive`）回传 PDF → `store_pdf` 落盘到 `GYL_SIGNING_PDF_CACHE_DIR`；另有 `vertify_pdf` → `/pdf/verify` 做验签。

---

## 5. 路由与契约

服务始终注册，无 feature flag；HTTP 恒 200，`code=20000` 成功，失败按老契约用 `data`/`res`（仅 `20003` 用 `res`）。

| 路由 | `type` 操作 | 说明 |
|---|---|---|
| `POST /signer/opera_sign` | `ts_gene` / `ts_vertify` / `ts_parse` / `sign_p1` / `sign_vertify` | 时间戳与签名验签 |
| `POST /yun_signer/opera_sign` | `sign_push` / `sign_qrcode` / `get_signimg` / `get_userinfo` | 云医签（二维码返回 PNG 图片） |
| `POST /hand_signer/opera_sign` | `get_signurl` / `gene_qrcode` / `upload_face` / `upload_hand` / `confirm_sign` / `vertify_pdf` | 手写签名（二维码返回 PNG 图片） |
| `POST /signer/store_pdf` | — | 保存签章 PDF |
| `POST /receive` | — | 云医签统一回调（PDF 落盘 / 验签分流） |
| `POST /receiver` | — | 老路径别名，处理同 `/receive` |
| `POST /receiver/yunsign/verifySignData` | — | 云签验签回调（老路径兼容） |

`gyl_forward` 以 `SIGNING` 域白名单放行上述 7 条路径（前缀 `/gyl`），配 `GYL_FORWARD_SIGNING=true`。

---

## 6. 已知问题

1. ~~**回调验签原文不一致**~~（已修复）：老实现把原始 `msg` 缓存、用原文验签，而 APP 签的是 SHA256 摘要，验签恒失败且失败被吞。现改为缓存摘要并优先用它验签，失败抛 `SigningError`（`code=50000`）；兼容老缓存回退原始原文。详见[第 3.2 节](#32-异步回调验签)。
2. **`__GYL_BASE_URL__` 占位符（上线阻塞）**：两份配置中 `GYL_SIGNING_RECEIVE_URL` 仍含占位符，`require()` 会拒绝未替换的值——替换前医生、患者两条链路都发不出去。
3. **回调地址不能配 `127.0.0.1`**：回调由云医签/手写系统主动发起，必须填它们能访问到的对外入口（经老 Flask `/gyl` → gyl_forward → gylapi）。`127.0.0.1:6099` 只用于 gyl_forward 内部转发目标。
4. **摘要算法 SHA256 vs SM3**：文档 4.3.1.1 建议时间戳用 SM3，但《可信时间戳服务器 WebService 接口规范》明确 `HashAlg` 支持 SHA256/SM3，老实现默认 SHA256 且线上签发成功，无需改。
5. **时间戳原文与签名原文不一致**：文档 4.2 要求两者一致；当前云签签摘要、时间戳签原文，举证链对不上。属老系统遗留，非新引入。

---

## 7. 配置项

所有地址/凭据/回调外置到 `GYL_SIGNING_*`，源码不含私钥；私钥沿用 `GYL_SIGN_PRIVATE_KEY`。完整清单见 `config/gyl.env.local` / `gyl.env.prod` 的签名区块。核心项：

| 配置项 | 用途 |
|---|---|
| `GYL_SIGN_ENABLED` | 签名总开关，false 时任何签名操作明确失败 |
| `GYL_SIGN_PRIVATE_KEY` | 应用私钥（云签推送签名） |
| `GYL_SIGN_APP_ID` | 云医签分配的应用 id |
| `GYL_SIGNING_TS_WSDL` / `CIPHER_WSDL` | 时间戳 / 验签 SOAP 地址 |
| `GYL_SIGNING_YUN_BASE_URL` | 云医签基础地址（含 `/openapi`） |
| `GYL_SIGNING_HAND_BASE_URL` | 手写签名系统基础地址 |
| `GYL_SIGNING_RECEIVE_URL` | **唯一回调地址**，云签推送/二维码/手写签章共用 |
| `GYL_SIGNING_PDF_CACHE_DIR` | 签章 PDF 落盘目录 |
| `GYL_SIGNING_VERIFY_SSL` / `TIMEOUT` | SSL 校验开关（默认开）/ 超时 |
| `GYL_FORWARD_SIGNING` | gyl_forward 转发开关（热重载） |

多 worker 安全：`SigningConfig` 为 frozen dataclass，每次调用从 Settings 新建；签名原文缓存走 Redis（替代老 `flask_cache` 进程内缓存）；zeep client 用 `lru_cache` 按 WSDL URL 缓存（键为不可变字符串）。

---

## 8. 自测脚本

医生签名直连自测：改 `verify_doctor_sign.py` 顶部的 `DOCTOR_*` / `SHIFT_*` 常量，然后执行：

```bash
GYL_CONFIG_FILE=config/gyl.env.local python -m gylapi.api.signing.verify_doctor_sign
# 或
GYL_CONFIG_FILE=config/gyl.env.local python gylapi/api/signing/verify_doctor_sign.py
```

脚本依次做云签推送、时间戳签发、本地验签（返回证书时），不写业务库；配置仍含 `__GYL_BASE_URL__` 时直接拒绝运行。若返回 `code=20002 用户暂未登录`，需医生在云医签 APP 重新登录后重试——内联代码不会消除这个后端登录态问题。

> 脚本第 3 步用送签摘要 `SHA256(sign_org)` 验签，与云医签 APP 的签名对象及回调验签保持一致。

---

## 9. 上线要点（核对清单）

- [ ] 服务器安装依赖 `zeep==4.3.3`（`requirements_gyl.in/lock` 已含）。
- [ ] 把两份配置里的 `__GYL_BASE_URL__` 替换为云医签后端可访问的对外入口完整前缀（含 scheme/host/port，末尾不带 `/`）。
- [ ] 确认该入口能把 7 条 `/gyl/...` 签名路径转到老 Flask（再由 gyl_forward 转 gylapi），且 `GYL_FORWARD_SIGNING=true`。
- [ ] 对外调用方把签名地址从 `192.168.3.45:8087` 改指 gylapi，确认所有调用方切换后再彻底下线旧服务器。
- [ ] 同步代码/配置，重启 gylapi（feature flag 与 DB/凭据变更需重启）。
- [ ] 跑自测脚本验证医生签名链路；患者签名需在签名板上实测。
- [x] 回调验签原文问题已修复（缓存摘要 + 优先摘要验签 + 失败抛错），本地回归通过。
