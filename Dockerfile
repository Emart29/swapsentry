FROM python:3.12-slim
RUN useradd -m -u 1000 user
WORKDIR /home/user/app
COPY --chown=user pyproject.toml README.md LICENSE ./
COPY --chown=user swapsentry ./swapsentry
RUN pip install --no-cache-dir .
USER user
ENV SWAPSENTRY_MEMO_DIR=/home/user/app/memos PORT=7860
EXPOSE 7860
CMD ["sh", "-c", "uvicorn swapsentry.app:app --host 0.0.0.0 --port ${PORT}"]
