FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN addgroup --system app && adduser --system --ingroup app app
# Dependencies first, so this layer is reused until pyproject.toml changes.
COPY pyproject.toml constraints.txt ./
RUN pip install --upgrade pip \
 && python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install -c constraints.txt -r /tmp/requirements.txt
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
RUN pip install --no-deps . \
 && mkdir -p /data/sessions \
 && chown -R app:app /app /data
USER app
CMD ["python", "-m", "app.bot.main"]
