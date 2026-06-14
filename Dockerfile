# ─────────────────────────────────────────────────────────────────────────────
# Job Application Tracker — Docker image
# Runs Streamlit dashboard on :8501 + background pipeline scheduler
#
# Build:  docker build -t job-tracker .
# Run:    docker compose up -d          (see docker-compose.yml)
# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.11-slim

# System deps: LaTeX (for PDF compilation) + curl (health checks)
RUN apt-get update && apt-get install -y --no-install-recommends \
        texlive-latex-base \
        texlive-fonts-recommended \
        texlive-fonts-extra \
        texlive-latex-extra \
        curl \
        && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (layer-cache friendly)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY . .

# Create data directories (will be volume-mounted in production)
RUN mkdir -p database tailored_resumes logs .streamlit

# Copy Streamlit config
RUN printf '[server]\nheadless = true\nport = 8501\nenableCORS = false\nenableXsrfProtection = false\n\n[browser]\ngatherUsageStats = false\n' \
    > .streamlit/config.toml

# Expose dashboard port
EXPOSE 8501

# Entrypoint: run dashboard (scheduler runs inside pipeline_app1/2 when called from UI)
CMD ["python", "-m", "streamlit", "run", "dashboard.py", \
     "--server.port=8501", "--server.address=0.0.0.0", "--server.headless=true"]
