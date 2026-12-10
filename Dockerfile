# syntax=docker/dockerfile:1
# 第一阶段：编译采集/验片两个 Linux ELF 样例
FROM gcc:13 AS build
WORKDIR /src
COPY Makefile ./
COPY elf/ ./elf/
RUN make

# 第二阶段：试扫服务（仅 Python 标准库，无 pip 依赖）
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PORT=8080 \
    GSB_BIN_DIR=/app/bin
WORKDIR /app
COPY --from=build /src/bin/ /app/bin/
COPY service/app.py /app/service/app.py
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')" || exit 1
CMD ["python", "/app/service/app.py"]
