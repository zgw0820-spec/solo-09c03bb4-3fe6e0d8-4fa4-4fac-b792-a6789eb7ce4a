# RoCE PFC 队列互锁检测与清空预算规划服务 —— 常用命令
# 用法：make install && make test && make run   （或 make docker-up）

PYTHON ?= python3

.PHONY: help install test run demo demo-py docker-build docker-up docker-down logs clean

help:
	@echo "make install      创建 .venv 并安装依赖"
	@echo "make test         运行 pytest 测试套件（33 个用例）"
	@echo "make run          本地启动 uvicorn（0.0.0.0:8000）"
	@echo "make demo         运行 curl+jq 演示脚本（需先 make run 或 docker-up）"
	@echo "make demo-py      运行 Python 标准库断言版演示"
	@echo "make docker-up    docker compose 构建并启动"
	@echo "make docker-down  停止并移除容器"
	@echo "make logs         查看 compose 日志"
	@echo "make clean        删除 .venv 与缓存"

install:
	$(PYTHON) -m venv .venv
	.venv/bin/pip install --upgrade pip
	.venv/bin/pip install -r requirements.txt

test:
	.venv/bin/python -m pytest tests/

run:
	.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000

demo:
	bash demos/demo_requests.sh

demo-py:
	.venv/bin/python demos/demo_flow.py

docker-build:
	docker compose build

docker-up:
	docker compose up --build

docker-down:
	docker compose down

logs:
	docker compose logs -f pfc-deadlock-api

clean:
	rm -rf .venv .pytest_cache __pycache__ app/__pycache__ tests/__pycache__
