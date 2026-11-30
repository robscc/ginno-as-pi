# Multica oracle — 用 daemon 自己的解析器当 shim 的测试裁判

不是复用 Multica 的测试数据，而是把 `pkg/agent` 的 pi backend 当黑盒跑 shim，
断言 daemon 解析出的 Message 序列。

## 构建（依赖 multica/server module）
    cd ~/workspace/lab/multica/server
    mkdir -p cmd/ginno-pi-oracle && cp <repo>/oracle/main.go cmd/ginno-pi-oracle/
    HTTPS_PROXY=http://127.0.0.1:7890 GOPROXY=https://goproxy.cn,direct \\
      go build -o <repo>/oracle/oracle ./cmd/ginno-pi-oracle && rm -rf cmd/ginno-pi-oracle

## 运行 shim 走 daemon 真实 Execute
    ORACLE_MODEL=custom/glm-5.3-flash oracle/oracle ~/.local/bin/ginno-pi sess.jsonl . json prompt.txt

## decodePiResult 契约测试（放 multica/server/pkg/agent/ 跑）
    sed 's/^package main/package agent_test/' oracle/decode_test.go > pkg/agent/ginno_pi_oracle_test.go
    go test -run TestShimToolEnd ./pkg/agent/

## 已由 oracle 证实的事实
- shim 事件流可被上游 daemon 完整解析（status/text/turn_end/usage）
- decodePiResult 对字符串原样返回；对象形态整体 JSON 转义（换行变 \\n）
- SF daemon 传 Model 可能是占位（"m"）——shim 的 resolve_model 需容忍
