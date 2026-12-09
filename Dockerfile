FROM python:3.12-slim

WORKDIR /app
COPY app/ /app/

ENV PORT=8000
EXPOSE 8000

# 纯标准库实现，无需安装依赖
CMD ["python", "app.py"]
