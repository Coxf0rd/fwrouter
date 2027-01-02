"""Expose the standalone service modules to the monorepo pytest runner."""
from pathlib import Path
import sys

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project), str(project.parents[1] / "backend")]
