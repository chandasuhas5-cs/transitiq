"""Start TRANSITIQ (API + Python/NiceGUI frontend) on one server.

    python run.py                 # http://localhost:8080
    python run.py --port 9000
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]

if __name__ == "__main__":
    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--reload", action="store_true")
    a = ap.parse_args()
    uvicorn.run("app.main:app", host=a.host, port=a.port, reload=a.reload, app_dir=str(ROOT / "backend"),
                proxy_headers=False, log_level="info")
