FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PDF_READONLY_DIR=/data/readonly \
    HTTP_HOST=0.0.0.0 \
    HTTP_PORT=8080

WORKDIR /srv/app

# 纯标准库实现，无第三方依赖；只拷贝应用代码
COPY app/ /srv/app/app/

# 只读数据目录：运行时以只读方式挂载，目录本身不写任何内容
RUN mkdir -p /data/readonly && chmod 555 /data/readonly

EXPOSE 8080

USER nobody

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status == 200 else 1)"

CMD ["python", "-m", "app.server"]
