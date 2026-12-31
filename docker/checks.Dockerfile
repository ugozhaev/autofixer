FROM python:3.13-bookworm

RUN pip install --no-cache-dir ruff==0.9.9 mypy==1.15.0
