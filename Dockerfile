FROM condaforge/miniforge3:26.9.4-2

WORKDIR /app

COPY environment.yml /app/environment.yml

RUN conda env create -f /app/environment.yml && \
    conda clean --all --yes

SHELL ["conda", "run", "-n", "wapor2", "/bin/bash", "-c"]

COPY . /app

# Create non-root user and ensure writable runtime dirs for SQLite/cache/logs
RUN groupadd --system --gid 10001 wapor && \
    useradd --system --uid 10001 --gid 10001 --create-home --home-dir /home/wapor wapor && \
    mkdir -p /app/cache /app/logs && \
    chown -R wapor:wapor /app && \
    python -c "import api, db, exports, suggestions, equations_catalog, geometry_tools, wapor_core; print('Web Assistant imports OK')"

ENV PATH="/opt/conda/envs/wapor2/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    HOME=/home/wapor

USER wapor

EXPOSE 8000

CMD ["sh", "-c", "alembic upgrade head && exec python api.py --host 0.0.0.0 --port 8000"]
