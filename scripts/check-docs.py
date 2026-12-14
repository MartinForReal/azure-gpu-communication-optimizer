"""Check repository-local inline Markdown links without network access."""

from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

root = Path(__file__).resolve().parents[1]
errors = []
checked = 0
for doc in [*root.glob("*.md"), *(root / "docs").rglob("*.md")]:
    for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        for link in re.findall(r"\]\(([^)\s]+)\)", line):
            url = urlsplit(link)
            if url.scheme or not url.path:
                continue
            target = (doc.parent / unquote(url.path)).resolve()
            checked += 1
            if not target.is_relative_to(root) or not target.exists():
                errors.append(f"{doc.relative_to(root)}:{number}: missing target {link}")
if errors:
    sys.exit("\n".join(errors))
print(f"Checked {checked} local Markdown targets")
