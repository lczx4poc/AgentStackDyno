# offline/ 离线打包资产

公网无法稳定下载、随源码包一并分发的运行时资产：

| 文件 | 用途 | 来源 |
|---|---|---|
| `llama-server-cpu-v0.3.0` | 知识库/技能检索的嵌入服务后端（llama.cpp 0.3.0-dev CPU build，c6b34e45 对应模型的载体） | llama.cpp 源码自编译 |
| `bge-small-zh-v1.5-q8_0.gguf` | BGE 中文嵌入模型（q8_0 量化，md5 c6b34e45617a615d177723986a7c12f7） | BAAI bge-small-zh-v1.5 量化版 |

`prepare_components.sh` 会优先从本目录就位这两件资产；缺失时对应服务降级（嵌入/知识库不可用，其余功能不受影响）。
