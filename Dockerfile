FROM python:3.12-slim

RUN useradd -m -u 1000 user
WORKDIR /app

COPY --chown=user:user requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user:user src/ ./src/
RUN mkdir -p /app/data && chown -R user:user /app/data

USER user

ENV HOME=/home/user \
    PYTHONUNBUFFERED=1 \
    WEBAPP_HOST=0.0.0.0 \
    PORT=8080 \
    WEBAPP_ENABLE_TUNNEL=false

EXPOSE 8080

CMD ["python", "-u", "-m", "src.main", "run"]
