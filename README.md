# PDF 最后可用稿恢复服务

印前增量保存写坏时，按文件名从**只读目录**读取 PDF，校验并返回截至最后一份
仍可送印修订（稿）结尾的原始字节。纯 Python 标准库实现，无第三方依赖。

## 可送印稿的判定条件

候选修订必须**同时**满足：

1. 文件头为 `%PDF-`，且任一 trailer 不含 `/Encrypt`（未加密）；
2. `startxref` 指向的是**传统交叉引用表**（`xref` 关键字），xref 流与
   `/XRefStm` 混合引用一律拒绝；
3. 交叉引用链完整：沿 `/Prev` 可一直追溯到首稿，无环、无越界链接；
4. 交叉引用中每个在用（`n`）条目都能在其所声明偏移上读到匹配的
   `对象号 代号 obj` 头，且对象完整落在该修订的字节范围内；
5. 被引用但处于释放（`f`）状态的对象按**缺失**处理；
6. 页树完整、无环、`/Count` 自洽，且文档**恰好一页**；
7. 页内容流是单个间接对象，无任何 `/Filter`（即未压缩），具备完整的
   `stream … endstream`，`/Length` 为非负整数且不越界。

内容流内部出现的 `%%EOF`、`startxref` 等字节按**普通字节**处理：修订边界
只能由文件顶层的 `startxref <偏移> EOL %%EOF` 信封定位，且偏移处必须能
真正解析出 xref 表。

## 返回内容

`GET /recover?filename=<文件名>` 成功（200）时：

- 响应体：截至最后可用稿 `%%EOF` 结尾的**原始字节**（`application/pdf`）；
- `X-End-Offset`：该稿结尾的字节偏移（响应体长度）；
- `X-Bytes-Read`：**判定阶段**读取源文件的字节数，重读同一区间同样累计
  （seek 不计）；最终输出前缀的读取不计入此值。

没有任何可用稿时返回 422，JSON 中给出：

- `corrupt_offset`：各候选稿损坏字节位置中最早的一个；
- `bytes_read`：判定阶段读取量；
- `attempts`：每个候选稿的偏移、结尾与具体损坏原因。

文件名只允许普通文件名（禁止 `/`、`\`、`..`），且被限制在只读目录内。

## 启动

```bash
docker compose up --build
```

数据目录以只读方式挂载到容器（`./samples:/data/readonly:ro`），容器根文件
系统也以只读方式运行。

```bash
curl -i "http://localhost:8080/recover?filename=job.pdf"
curl -s "http://localhost:8080/healthz"
```

## 本地开发与测试

```bash
python3 -I tests/test_recovery.py          # 22 个用例，全部使用临时目录
PDF_READONLY_DIR=./samples python3 -m app.server
```

生成一份演示用的三稿增量 PDF（含一稿写坏的场景）：

```bash
python3 -I scripts/make_demo.py samples/demo.pdf
```
