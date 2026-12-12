#!/usr/bin/env python3
"""Source-level regression contracts for the retained File Portal flow."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "index.html").read_text(encoding="utf-8")


def check(name, condition):
    if not condition:
        raise AssertionError(name)
    print("PASS", name)


def main():
    checks = [
        ("File Portal retains an array of original File objects", "homeFiles=[]" in APP),
        ("tool handoff retains the requested tool and files", "transferState={tool,files:[...homeFiles]}" in APP),
        ("workspace adopts transferred files synchronously", "if(transferred?.length)adoptWorkspaceFiles(transferred)" in APP),
        ("editor adopts its transferred PDF without a timer", "if(transferred?.[0])" in APP and "setTimeout(()=>loadEditor" not in APP),
        ("startup routing cannot reset a completed handoff", "route();loadCapabilities();" in APP and "loadCapabilities().finally(route)" not in APP),
        ("one-PDF Merge keeps the first item", "currentTool==='merge'&&files.length<2" in APP),
        ("multiple homepage PDFs are accepted for Merge", "files.length>1&&!(files.every(pdf)||files.every(image))" in APP),
        ("homepage file picker supports multi-file Merge", 'id="heroInput" type="file" hidden multiple' in HTML),
        ("direct tool entry retains the normal empty state", "resetWorkspace();if(transferred?.length)" in APP),
        ("replacement and removal update shared File Portal state", "setHomeFiles(files);adoptWorkspaceFiles(files)" in APP and "setHomeFiles(selectedFiles)" in APP),
        ("editor failure preserves the file and offers recovery", "Your selected PDF is preserved; retry or choose a replacement." in APP),
        ("legacy one-shot transfer is removed", "pendingTransfer" not in APP),
    ]
    for name, condition in checks:
        check(name, condition)
    print(f"\n{len(checks)}/{len(checks)} retained-document regression checks passed")


if __name__ == "__main__":
    main()
