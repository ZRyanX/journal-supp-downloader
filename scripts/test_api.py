#!/usr/bin/env python3
"""Explore Elsevier API 'objects' field or verify Springer Nature TDM API connectivity.

Usage:
  python scripts/test_api.py                          # Elsevier API check (requires ELSEVIER_API_KEY)
  python scripts/test_api.py --springer [10.1007/...] # Springer TDM API check (requires SPRINGER_API_KEY)
"""
import os
import sys
import requests
import json

if "--springer" in sys.argv[1:]:
    _scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    from springer_tdm import _main as _springer_main

    _rest = [a for a in sys.argv[1:] if a != "--springer"]
    if not _rest:
        _rest = ["--check"]
    sys.exit(_springer_main(_rest))

api_key = os.environ.get("ELSEVIER_API_KEY", "").strip()
if not api_key:
    print("Error: ELSEVIER_API_KEY environment variable is not set.")
    print("Please set your Elsevier API key before running this script:")
    print("  Linux/macOS: export ELSEVIER_API_KEY=\"your_key_here\"")
    print("  Windows:     $env:ELSEVIER_API_KEY=\"your_key_here\"")
    sys.exit(1)

doi = "10.1016/j.oregeorev.2026.107349"

r = requests.get(
    f"https://api.elsevier.com/content/article/doi/{doi}",
    headers={"X-ELS-APIKey": api_key, "Accept": "application/json"},
    timeout=30,
)

data = r.json()
article = data["full-text-retrieval-response"]

# Check 'objects' field
objects = article.get("objects", {})
print(f"=== Objects ===")
print(f"Type: {type(objects)}")
if isinstance(objects, dict):
    print(json.dumps(objects, indent=2, ensure_ascii=False)[:3000])
elif isinstance(objects, list):
    for obj in objects[:10]:
        print(json.dumps(obj, indent=2, ensure_ascii=False)[:500])
        print("---")

# Also check coredata links
print("\n=== Coredata Links ===")
core = article.get("coredata", {})
links = core.get("link", [])
for link in links:
    print(f"  {link.get('@rel', 'N/A')}: {link.get('@href', 'N/A')[:120]}")

# Check if originalText has embedded object references
import re
orig = article.get("originalText", "")
# Find e-component references
ecomp = re.findall(r'e-component[^"]*"[^"]*"', orig[:5000])
if ecomp:
    print(f"\n=== e-component refs ===")
    for e in ecomp[:10]:
        print(f"  {e}")

# Find mmc attachment patterns
att_pattern = re.findall(r'<ce:e-component[^>]*>.*?</ce:e-component>', orig, re.DOTALL)
if att_pattern:
    print(f"\n=== ce:e-component elements ({len(att_pattern)}) ===")
    for a in att_pattern[:10]:
        print(f"  {a[:200]}")
        print()
