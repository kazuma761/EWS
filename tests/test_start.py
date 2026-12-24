"""Starting the service."""
import os
import subprocess
import sys
from pathlib import Path


def test_the_service_does_not_start_without_a_key():
    root = Path(__file__).resolve().parent.parent
    ran = subprocess.run([sys.executable, "-m", "app"], cwd=root, capture_output=True, text=True, timeout=60,
                         env={**os.environ, "INVOICE_API_KEY": "", "INVOICE_PORT": "9"})  # never reaches a port
    assert ran.returncode == 1 and "needs a key" in ran.stderr
