# AgentStackDyno 沙箱镜像（与 runner.py 默认 IMAGE=agent-sandbox:py311-v25 对齐）
# 构建：docker build -t agent-sandbox:py311-v25 .
# 预装：numpy（数据类题）+ openpyxl python-pptx/python-docx/pypdf/matplotlib（office/heavy 类题）
ARG MIRROR=docker.1ms.run
FROM ${MIRROR}/library/python:3.11-slim
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
RUN useradd -m -u 1000 sandbox \
 && pip install --no-cache-dir \
      numpy openpyxl python-pptx python-docx pypdf matplotlib \
      -i ${PIP_INDEX}
USER sandbox
WORKDIR /workspace
CMD ["sleep", "infinity"]
