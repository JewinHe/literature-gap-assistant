"""启动脚本：python run_app.py（默认监听 8000 端口）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402


if __name__ == "__main__":
    host = os.environ.get("LITGAP_HOST", "0.0.0.0")
    port = int(os.environ.get("LITGAP_PORT", "8000"))
    uvicorn.run("app.main:app", host=host, port=port, reload=False, log_level="info")
