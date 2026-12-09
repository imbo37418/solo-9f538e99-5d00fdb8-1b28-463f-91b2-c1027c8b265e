#==============================================================================
# Dockerfile for the threshold-controller verification FastAPI service.
#
# The image installs Icarus Verilog (iverilog/vvp) and Yosys from the Debian
# bookworm repositories -- the same versions used for the local verification
# (Icarus 11.0, Yosys 0.23 + berkeley-abc).  The FastAPI app shells out to
# these tools per /api/sim/run and /api/synth/run.
#
# Build & run:
#   docker compose up --build
# then open http://localhost:8000/docs
#==============================================================================
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    THRESH_PROJECT_ROOT=/app \
    PIP_NO_CACHE_DIR=1

# EDA toolchain + minimal runtime helpers.  yosys pulls berkeley-abc and its
# other Depends automatically; --no-install-recommends keeps the image small.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        iverilog \
        yosys \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python dependencies first (better layer caching).
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

# Sources and verification assets.
COPY app/    /app/app/
COPY rtl/    /app/rtl/
COPY sim/    /app/sim/
COPY synth/  /app/synth/

RUN mkdir -p /app/results/runs

# The service invokes iverilog/vvp/yosys from PATH (installed under /usr/bin).
EXPOSE 8000

# Same command used for the native local verification:
#   python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
