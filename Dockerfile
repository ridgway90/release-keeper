# --- stage 1: work out which commit this build is made from (tiny, throwaway)
FROM python:3.12-slim AS stamp
ARG APP_COMMIT=unknown
COPY . /src
RUN if [ -n "$APP_COMMIT" ] && [ "$APP_COMMIT" != "unknown" ]; then echo "$APP_COMMIT" > /COMMIT; \
    else python /src/stamp_commit.py /src/.git > /COMMIT 2>/dev/null || echo unknown > /COMMIT; fi

# --- stage 2: the app
FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY --from=stamp /COMMIT app/COMMIT
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
