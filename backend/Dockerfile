FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# util-linux: prlimit, which caps the memory of each ffmpeg/ffprobe run over
# an upload (video_ops._run_raw); named so it stays installed.
# fonts-crosextra-caladea: the words on a story's cover (story_cover.py),
# under an open font licence; DejaVu has the letters it lacks.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ffmpeg fonts-dejavu-core fonts-crosextra-caladea curl util-linux \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml /app/pyproject.toml
RUN pip install --upgrade pip && pip install -e ".[dev]"

COPY . /app

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
