import sys
from pathlib import Path

# Make remediation_bot / webhook_server importable the same way the container runs them.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
