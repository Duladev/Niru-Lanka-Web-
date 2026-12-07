#!/usr/bin/env python3
"""
localize_site.py - make a downloaded copy of the NIRU WordPress site run fully offline.

What it does (on a COPY of your folder, originals are untouched):
  1. Rewrites "../nirugroup.com/xxx.html" page links to correct local relative links
  2. Removes Google Tag Manager (script + noscript iframe)
  3. Replaces the broken / duplicated `var NIRU = {...}` blocks with one clean local block
  4. Gives lazy <source data-src="..."> videos a real src so they play even before JS runs
  5. Reports every referenced file that is MISSING (HTML, CSS url(), JS imports)
  6. Reports JS files that still point at the live site, /wp-content/ paths or a cookie-consent tool
  7. Optionally serves the result with correct MIME types (needed for <script type="module">)

Usage:
    python localize_site.py <downloaded_site_folder>
    python localize_site.py <downloaded_site_folder> --out site_local --force --serve --port 8080
"""
import argparse
import http.server
import functools
import os
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

# ---------------------------------------------------------------- patterns
PAGE_LINK_RE = re.compile(r'(?:\.\./)+nirugroup\.com/', re.I)
GTM_SCRIPT_RE = re.compile(r'<script>\s*\(function\(w,d,s,l,i\).*?googletagmanager.*?</script>\s*', re.S)
GTM_NOSCRIPT_RE = re.compile(r'<noscript>\s*<iframe[^>]*googletagmanager[^>]*>\s*</iframe>\s*</noscript>\s*', re.S | re.I)
NIRU_BLOCK_RE = re.compile(r'<script id="niru-main-js-extra">.*?</script>\s*', re.S)
SOURCE_DATASRC_RE = re.compile(r'<source(?![^>]*\ssrc=)([^>]*?)\sdata-src="([^"]+)"', re.I)
VIDEO_PRELOAD_RE = re.compile(r'(<video\b[^>]*?)preload="none"', re.I)

ATTR_RE = re.compile(r'\s(?:src|href|poster|data-src)="([^"]+)"', re.I)
SRCSET_RE = re.compile(r'\s(?:srcset|data-srcset)="([^"]+)"', re.I)
CSS_URL_RE = re.compile(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', re.I)
JS_IMPORT_RE = re.compile(r'(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)["\']([^"\']+)["\']')
JS_REL_STRING_RE = re.compile(r'["\'](\.{1,2}/[^"\'\s]+\.(?:js|mjs|css|mp4|webp|jpg|jpeg|png|svg|woff2?|json))["\']')
LIVE_HOST_RE = re.compile(r'https?:(?:\\?/){2}(?:www\.)?nirugroup\.com', re.I)
CONSENT_RE = re.compile(r'iubenda|cookiebot|cookieyes|onetrust|complianz|_iub', re.I)

SKIP_PREFIXES = ("http:", "https:", "//", "#", "mailto:", "tel:", "data:", "javascript:", "blob:")


def rel_prefix(root: Path, file_dir: Path) -> str:
    """'' for files in the root, '../' for one level down, etc."""
    rel = os.path.relpath(root, file_dir).replace("\\", "/")
    return "" if rel == "." else rel + "/"


def clean_niru_block(original: str, prefix: str) -> str:
    locale = re.search(r'"locale"\s*:\s*"([^"]*)"', original)
    i18n = re.search(r'"i18n"\s*:\s*(\{[^{}]*\})', original)
    locale = locale.group(1) if locale else "en-US"
    i18n = i18n.group(1) if i18n else '{"openMenu":"Open menu","closeMenu":"Close menu"}'
    theme_uri = prefix.rstrip("/") or "."
    return (
        '<script id="niru-main-js-extra">\n'
        f'var NIRU = {{"themeUri":"{theme_uri}","homeUrl":"{prefix}index.html",'
        f'"ajaxUrl":"","restUrl":"","locale":"{locale}","i18n":{i18n}}};\n'
        '</script>\n'
    )


def resolve(ref: str, base_dir: Path, root: Path):
    """Return the local Path a reference points at, or None if it is external / not a file."""
    ref = ref.strip()
    if not ref or ref.lower().startswith(SKIP_PREFIXES):
        return None
    path = unquote(urlsplit(ref).path)
    if not path:
        return None
    target = (root / path.lstrip("/")) if path.startswith("/") else (base_dir / path)
    return target.resolve()


def check_refs(refs, base_dir: Path, root: Path, source: Path, missing: dict):
    for ref in refs:
        target = resolve(ref, base_dir, root)
        if target is None:
            continue
        if target.is_dir():
            target = target / "index.html"
        if not target.exists():
            missing.setdefault(str(target.relative_to(root)) if target.is_relative_to(root) else str(target), set()).add(
                str(source.relative_to(root)))


def process_html(file: Path, root: Path, missing: dict) -> list:
    text = file.read_text(encoding="utf-8", errors="replace")
    orig = text
    prefix = rel_prefix(root, file.parent)
    changes = []

    text, n = PAGE_LINK_RE.subn(prefix, text)
    if n: changes.append(f"{n} page links")

    text, a = GTM_SCRIPT_RE.subn("", text)
    text, b = GTM_NOSCRIPT_RE.subn("", text)
    if a or b: changes.append("GTM removed")

    blocks = NIRU_BLOCK_RE.findall(text)
    if blocks:
        replacement = clean_niru_block(" ".join(blocks), prefix)
        state = {"done": False}

        def _sub(_m):
            if state["done"]:
                return ""
            state["done"] = True
            return replacement
        text = NIRU_BLOCK_RE.sub(_sub, text)
        changes.append(f"NIRU config ({len(blocks)} block(s) -> 1)")

    text, n = SOURCE_DATASRC_RE.subn(r'<source\1 src="\2" data-src="\2"', text)
    if n: changes.append(f"{n} lazy video source(s)")
    text, n = VIDEO_PRELOAD_RE.subn(r'\1preload="auto"', text)

    if text != orig:
        file.write_text(text, encoding="utf-8")

    # missing-file check
    refs = ATTR_RE.findall(text)
    for srcset in SRCSET_RE.findall(text):
        refs += [part.strip().split(" ")[0] for part in srcset.split(",") if part.strip()]
    check_refs(refs, file.parent, root, file, missing)
    return changes


def scan_css(file: Path, root: Path, missing: dict):
    text = file.read_text(encoding="utf-8", errors="replace")
    check_refs(CSS_URL_RE.findall(text), file.parent, root, file, missing)


def scan_js(file: Path, root: Path, missing: dict, warnings: list):
    text = file.read_text(encoding="utf-8", errors="replace")
    refs = [r for r in JS_IMPORT_RE.findall(text) if r.startswith((".", "/"))]
    refs += JS_REL_STRING_RE.findall(text)
    check_refs(refs, file.parent, root, file, missing)
    rel = file.relative_to(root)
    if LIVE_HOST_RE.search(text):
        warnings.append(f"{rel}: references the live nirugroup.com site")
    if "/wp-content/" in text or "/wp-json/" in text:
        warnings.append(f"{rel}: contains /wp-content/ or /wp-json/ paths")
    if CONSENT_RE.search(text):
        warnings.append(f"{rel}: looks like a cookie-consent script (may block videos/scripts) - try removing its <script> tag")


class Handler(http.server.SimpleHTTPRequestHandler):
    # Explicit MIME types: on Windows, Python may read .js as text/plain from the registry,
    # and browsers refuse to run <script type="module"> served with the wrong type.
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html", ".js": "text/javascript", ".mjs": "text/javascript",
        ".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml",
        ".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".mp4": "video/mp4", ".webm": "video/webm", ".pdf": "application/pdf",
        ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
    }

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def main():
    ap = argparse.ArgumentParser(description="Make a downloaded NIRU site run fully offline.")
    ap.add_argument("site", help="folder that contains index.html")
    ap.add_argument("--out", default=None, help="output folder (default: <site>_local)")
    ap.add_argument("--force", action="store_true", help="overwrite the output folder if it exists")
    ap.add_argument("--serve", action="store_true", help="start a local web server when done")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()

    src = Path(args.site).resolve()
    if not (src / "index.html").exists():
        sys.exit(f"index.html not found in {src}")
    out = Path(args.out).resolve() if args.out else src.with_name(src.name + "_local")

    if out.exists():
        if not args.force:
            sys.exit(f"{out} already exists - use --force to overwrite it")
        shutil.rmtree(out)
    shutil.copytree(src, out)
    print(f"Copied site to {out}\n")

    missing, warnings = {}, []
    html_files = sorted(p for p in out.rglob("*") if p.suffix.lower() in (".html", ".htm"))
    for f in html_files:
        changes = process_html(f, out, missing)
        print(f"  {f.relative_to(out)}: {', '.join(changes) if changes else 'no changes'}")
    for f in out.rglob("*.css"):
        scan_css(f, out, missing)
    for f in list(out.rglob("*.js")) + list(out.rglob("*.mjs")):
        scan_js(f, out, missing, warnings)

    print(f"\nProcessed {len(html_files)} HTML page(s).")
    if missing:
        print(f"\nMISSING FILES ({len(missing)}) - download these from the live site:")
        for path, users in sorted(missing.items()):
            print(f"  - {path}   (used by {', '.join(sorted(users)[:3])}{' ...' if len(users) > 3 else ''})")
    else:
        print("\nNo missing local files found.")
    if warnings:
        print("\nJS WARNINGS:")
        for w in warnings:
            print(f"  - {w}")

    if args.serve:
        handler = functools.partial(Handler, directory=str(out))
        with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler) as httpd:
            print(f"\nServing {out}\nOpen http://localhost:{args.port}/  (Ctrl+C to stop)")
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                print("\nStopped.")
    else:
        print(f"\nTo run it: python {Path(__file__).name} \"{src}\" --force --serve")


if __name__ == "__main__":
    main()