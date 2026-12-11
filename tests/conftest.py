"""Tests always use the sample sizes, never anyone's real ones."""
import os
from pathlib import Path

os.environ["SIZES_YAML"] = (Path(__file__).resolve().parent.parent / "config" / "sizes.example.yaml").read_text()
