FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[postgres]"
ENV VID_INSIGHTS_DATA_DIR=/data
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "vid_insights.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
