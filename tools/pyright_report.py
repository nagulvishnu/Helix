"""Print pyright diagnostics compactly: python tools/pyright_report.py [out.json]"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "pyright_out.json")
    data = json.loads(path.read_text(encoding="utf-16" if path.read_bytes()[:2] in
                                     (b"\xff\xfe", b"<\x00") else "utf-8"))
    diags = data.get("generalDiagnostics", [])
    print(f"TOTAL: {len(diags)}\n")
    for d in diags:
        rel = d["file"].split("helix\\")[-1]
        msg = d["message"].split("\n")[0][:160]
        print(f'{rel}:{d["range"]["start"]["line"] + 1}  [{d.get("rule", "")}]  {msg}')
    print("\nSUMMARY:", json.dumps(data.get("summary", {})))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
