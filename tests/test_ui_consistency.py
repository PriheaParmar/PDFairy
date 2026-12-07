#!/usr/bin/env python3
"""Regression contracts for the refined command and File Portal controls."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "styles.css").read_text(encoding="utf-8")


def check(name, condition):
    if not condition:
        raise AssertionError(name)
    print("PASS", name)


def main():
    checks = [
        ("command results use the designed row component", "b.className='command-item'" in APP),
        ("command names and categories have separate hierarchy", 'class="command-copy"' in APP and "<strong>${x[1]}</strong><small>${x[2]}</small>" in APP),
        ("keyboard selection updates the active descendant", "aria-activedescendant" in APP),
        ("empty command searches have an explicit state", "No matching actions." in APP),
        ("command search identifies its results", 'aria-controls="commandList"' in HTML),
        ("Replace file uses the shared SVG icon system", 'href="#i-refresh"' in HTML),
        ("File Portal actions preserve minimum touch height", ".file-actions button{position:relative;min-height:54px" in CSS),
        ("reduced motion disables new component transitions", "prefers-reduced-motion:reduce" in CSS and ".command-arrow{transition:none!important}" in CSS),
        ("all six tools have bespoke inline SVG artwork", all(f"{name}:'<path" in APP for name in ("convert", "compress", "merge", "split", "sign", "editor"))),
        ("homepage and command palette share the tool icon system", 'class="tool-icon tool-icon-${tool}"' in APP and 'class="tool-icon tool-icon-${x[0]}"' in APP),
        ("command palette uses a desktop grid and mobile list", ".command-list{max-height:min(440px" in CSS and "grid-template-columns:repeat(2,minmax(0,1fr))" in CSS and "@media(max-width:600px)" in CSS),
        ("primary actions use designed chevrons", 'class="tool-action-chevron">${svg(\'chevron\')}' in APP and 'class="command-arrow">${svg(\'chevron\')}' in APP),
        ("native-looking form controls are replaced", "input[type=checkbox]{appearance:none" in CSS and ".compression-range{appearance:none" in CSS and "select{appearance:none" in CSS),
        ("Merge rows expose order and drag affordances", "order.className='order-number'" in APP and "grip.className='drag-grip'" in APP),
        ("results render structured safe metrics", "function renderResultSummary" in APP and "detail.textContent=value" in APP),
        ("processing and success states use dedicated emblems", 'class="state-emblem processing-emblem"' in HTML and 'class="state-emblem success-emblem"' in HTML),
        ("Editor tools use the shared SVG control language", all(f'href="#i-{name}"' in HTML for name in ("undo", "redo", "zoom-out", "zoom-in", "select", "text", "pen", "redact"))),
        ("dialogs and footer share the elevated surface system", "dialog:not(.command-dialog)" in CSS and "footer .shell{min-height:58px}" in CSS),
    ]
    for name, condition in checks:
        check(name, condition)
    print(f"\n{len(checks)}/{len(checks)} UI consistency regression checks passed")


if __name__ == "__main__":
    main()
