# deebot-client 18.x requires Python >= 3.14, so the base image is 3.14.
FROM python:3.14-slim
LABEL org.opencontainers.image.source="https://github.com/matthewaasi/LabLoom"
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY static ./static
COPY assets/labloom-icon.png ./assets/labloom-icon.png
RUN mkdir /data && chown 1000:1000 /data
USER 1000:1000
EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8080') + '/healthz', timeout=3)"
CMD ["python", "server.py"]
