"""Cross-service links: where code exposes or calls HTTP routes, produces or consumes topics,
and reads or writes databases (detect.py), corrected by a curated overlay (overlay.py)."""

from rca.code.links.detect import detect_links
from rca.code.links.overlay import Overlay, apply_overlay, load_overlay

__all__ = ["Overlay", "apply_overlay", "detect_links", "load_overlay"]
