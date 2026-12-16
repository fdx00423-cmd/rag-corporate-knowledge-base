ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY backend/requirements.txt /app/backend/requirements.txt
COPY deploy/uv /usr/local/bin/uv
RUN uv pip install --system --no-cache --index-url https://mirrors.aliyun.com/pypi/simple/ \
       -r /app/backend/requirements.txt
COPY backend /app/backend
COPY eval/eval_cases.json eval/judgement.py /app/eval/
COPY scripts /app/scripts
COPY deploy/create_admin.py /app/deploy/create_admin.py
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "main:app", "--app-dir", "/app/backend", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
