FROM python:3.11-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv
COPY server.py ./

EXPOSE 8000

CMD ["python", "server.py"]
