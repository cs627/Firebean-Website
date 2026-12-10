#!/usr/bin/env python3
"""Regenerate sitemap.xml from data/projects.json + the real pages on disk.

Why this exists: the hand-maintained sitemap drifted — 107 of the 113 project pages were
listed, so six live, indexable, self-canonical project pages (fb2024003, fb2026079-083)
had never been submitted to Google.

Guarantees:
  · every <loc> maps to a real file (case-insensitive lookup) → no 404s in the sitemap
  · 404.html / profile.html?id= can never appear (exact path comparison, not substring)
  · EDM pages are listed only when the HTML really parses as published output
    (a <script type="application/ld+json"> AND a <link rel="canonical">), judged by an
    HTML parser that stops at <body>
  · lastmod comes from data (full ISO 8601 with timezone → UTC date), else file mtime
  · generated XML is validated with ElementTree before it is written

Input schema — data/projects.json is either a top-level array or {"projects": [...]},
each entry being:
    {
      "id":        "fb2024003",            # preferred key; "projectId" is also accepted
      "projectId": "FB2024003",            # fallback key, any case
      "sortDate":  "2024-03-15T00:00:00+08:00"   # optional ISO 8601; else page mtime
    }
Only "id"/"projectId" is required. A project whose page is missing from projects/ is
reported and skipped — it never becomes a 404 in the sitemap.

Layout contract: ROOT is the repo root (the parent of scripts/). Pass --root to override
when the script is moved, symlinked, or driven from another working directory; the script
verifies projects/, data/projects.json and edm/ exist under ROOT before doing any work.

Usage:  python3 scripts/regenerate_sitemap.py [--check] [--root /path/to/repo]\n        [--allow-missing-core]   tolerate a deliberately unpublished core page\n        [--selftest]             run the built-in tests
"""
from __future__ import annotations

import glob
import json
import os
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urlparse
from xml.etree import ElementTree

def _root() -> str:
    """Repo root: explicit --root wins, else the parent of this script's directory."""
    argv = sys.argv[1:]
    if '--root' in argv:
        i = argv.index('--root')
        if i + 1 >= len(argv):
            raise SystemExit('--root needs a path')
        return os.path.abspath(argv[i + 1])
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


ROOT = _root()
BASE = 'https://firebean.net'
NS = 'http://www.sitemaps.org/schemas/sitemap/0.9'
OUT = os.path.join(ROOT, 'sitemap.xml')

PROJECTS_DIR = os.path.join(ROOT, 'projects')
# EDM naming convention: the EDM pipeline writes one archive page per issue as
#     edm/edm_EDM_<NNN>.html        (001, 002, … zero-padded, uppercase EDM)
# and, for some issues, a Gmail-specific export alongside it:
#     edm/edm_EDM_<NNN>_gmail.html
# Only the canonical archive page belongs in the sitemap; the *_gmail export is a
# rendering variant for email clients, so listing it would submit a duplicate page.
EDM_GLOB = os.path.join(ROOT, 'edm', 'edm_EDM_*.html')
EDM_SKIP_MARKER = '_gmail'

# (path, priority, changefreq, file that must exist on disk)
CORE = [
    ('', 1.0, 'weekly', 'index.html'),
    ('work.html', 0.9, 'weekly', 'work.html'),
    ('gov-engagement/', 0.9, 'monthly', 'gov-engagement/index.html'),
    ('roving-exhibitions/', 0.9, 'monthly', 'roving-exhibitions/index.html'),
    ('pr-agency/', 0.9, 'monthly', 'pr-agency/index.html'),
    ('insights/', 0.8, 'weekly', 'insights/index.html'),
    # /projects/ and /edm/ are the directory forms the live pages use; the index.html
    # twins are never listed, so the sitemap can never disagree with a page canonical.
    ('projects/', 0.8, 'weekly', 'projects/index.html'),
    ('edm/', 0.7, 'monthly', 'edm/index.html'),
    ('enneagram/', 0.7, 'monthly', 'enneagram/index.html'),
]

# exact paths that must never be submitted
FORBIDDEN_PATHS = {'/404.html'}


class HeadScan(HTMLParser):
    """Detects ld+json and canonical in the HEAD only (stops at <body>)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_ld_json = False
        self.has_canonical = False
        self.finished_head = False

    def handle_starttag(self, tag, attrs):
        if self.finished_head:
            return
        if tag == 'body':
            self.finished_head = True
            return
        a = {k.lower(): (v or '') for k, v in attrs}
        if tag == 'script' and a.get('type', '').lower().startswith('application/ld+json'):
            self.has_ld_json = True
        if tag == 'link' and 'canonical' in a.get('rel', '').lower().split():
            self.has_canonical = True


def scan_head(path: str) -> HeadScan:
    s = HeadScan()
    try:
        with open(path, encoding='utf-8', errors='ignore') as fh:
            s.feed(fh.read())
    except OSError:
        pass
    return s


def file_date(path: str) -> str:
    return datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc).strftime('%Y-%m-%d')


def parse_date(value, page_path: str) -> str:
    """ISO 8601 → UTC yyyy-mm-dd.

    Tries the WHOLE string first so a real offset (+08:00) is honoured; only then falls
    back to the date part, then to the file's mtime. Never slices the middle out of a
    timestamp, because that silently drops the offset and can shift the date by a day.
    """
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        candidates = [raw]
        if raw.endswith('Z'):
            candidates.insert(0, raw[:-1] + '+00:00')
        if len(raw) >= 10:
            candidates.append(raw[:10])
        for cand in candidates:
            try:
                dt = datetime.fromisoformat(cand)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime('%Y-%m-%d')
    return file_date(page_path)


def project_files() -> dict:
    """lower-case file name → real file name, so a case mismatch cannot hide a page."""
    out = {}
    try:
        for name in os.listdir(PROJECTS_DIR):
            if name.lower().endswith('.html'):
                out[name.lower()] = name
    except OSError as exc:
        raise ValueError(f'cannot list {PROJECTS_DIR}: {exc}') from exc
    return out


def load_projects():
    path = os.path.join(ROOT, 'data/projects.json')
    data = json.load(open(path, encoding='utf-8'))
    rows = data if isinstance(data, list) else data.get('projects', data)
    if not isinstance(rows, list):
        raise ValueError('projects.json did not contain a list of projects')

    files = project_files()
    out, skipped = [], []
    for r in rows:
        if not isinstance(r, dict):
            continue
        pid = str(r.get('id') or r.get('projectId') or '').strip()
        if not pid:
            continue
        real = files.get((pid.lower() + '.html'))
        if not real:
            skipped.append(pid)
            continue
        page = os.path.join(PROJECTS_DIR, real)
        out.append({
            'pid': real[:-5],                      # URL must match the real file name
            'lastmod': parse_date(r.get('sortDate'), page),
        })
    if skipped:
        # loud, not silent: a missing page means a project Google will never see
        print(f'  WARNING: {len(skipped)} project(s) have no page on disk: {skipped}')
    # newest first, so a human reading the file sees recent work at the top
    out.sort(key=lambda x: (x['lastmod'], x['pid']), reverse=True)
    return out


def load_edms():
    out = []
    for path in sorted(glob.glob(EDM_GLOB)):
        name = os.path.basename(path)
        if EDM_SKIP_MARKER in name:
            continue
        head = scan_head(path)
        if not (head.has_ld_json and head.has_canonical):
            continue
        out.append((name, file_date(path)))
    print(f'  EDM pages scanned: {len(glob.glob(EDM_GLOB))}, published: {len(out)}')
    return out


def build():
    urls = []
    for path, prio, freq, exists in CORE:
        abs_path = os.path.join(ROOT, exists)
        if not os.path.exists(abs_path):
            print(f'  SKIP core (no file): {path or "/"}')
            continue
        if os.path.getsize(abs_path) < 500:
            print(f'  SKIP core (suspiciously small): {path or "/"}')
            continue
        urls.append((f'{BASE}/{path}', file_date(abs_path), freq, prio))

    projects = load_projects()
    urls += [(f'{BASE}/projects/{p["pid"]}.html', p['lastmod'], 'monthly', 0.8) for p in projects]

    edms = load_edms()
    urls += [(f'{BASE}/edm/{name}', lm, 'monthly', 0.7) for name, lm in edms]

    for loc, *_ in urls:
        path = urlparse(loc).path
        if path in FORBIDDEN_PATHS:
            raise ValueError(f'forbidden URL in sitemap: {loc}')
        if 'profile.html' in path:
            raise ValueError(f'profile URL must never be listed: {loc}')
        if not loc.startswith(BASE + '/'):
            raise ValueError(f'URL outside {BASE}: {loc}')

    locs = [u[0] for u in urls]
    if len(locs) != len(set(locs)):
        dupes = sorted({u for u in locs if locs.count(u) > 1})
        raise ValueError(f'duplicate URLs: {dupes}')

    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             f'<urlset xmlns="{NS}"',
             '        xmlns:xhtml="http://www.w3.org/1999/xhtml">', '']
    for loc, lastmod, freq, prio in urls:
        lines += ['  <url>',
                  f'    <loc>{loc}</loc>',
                  f'    <lastmod>{lastmod}</lastmod>',
                  f'    <changefreq>{freq}</changefreq>',
                  f'    <priority>{prio}</priority>',
                  '  </url>', '']
    lines.append('</urlset>')
    xml = '\n'.join(lines) + '\n'

    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise ValueError(f'generated XML does not parse: {exc}') from exc
    if len(root) != len(urls):
        raise ValueError('generated XML url count mismatch')

    return {'xml': xml, 'urls': urls, 'projects': projects, 'edms': edms}


def existing_locs(path: str) -> set:
    if not os.path.exists(path):
        return set()
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError:
        print('  WARNING: current sitemap.xml does not parse; treating as empty')
        return set()
    return {(el.text or '').strip() for el in root.iter(f'{{{NS}}}loc') if (el.text or '').strip()}


def require_layout(allow_missing_core: bool = False) -> None:
    """Fail loudly and early if ROOT is not the repo we think it is.

    Checks the three structural inputs, then every CORE page. A missing core page would
    otherwise be skipped with a log line and the sitemap would quietly lose a whole
    section of the site, so it is an error by default; --allow-missing-core downgrades it
    to a loud warning for a deliberately unpublished page.
    """
    for path, label in ((PROJECTS_DIR, 'projects/'),
                        (os.path.join(ROOT, 'data', 'projects.json'), 'data/projects.json'),
                        (os.path.join(ROOT, 'edm'), 'edm/')):
        if not os.path.exists(path):
            raise ValueError(f'ROOT={ROOT!r} does not look like the site repo: {label} missing '
                             f'(pass --root <repo>)')

    missing = [f'{path or "/"} ({exists})' for path, _p, _f, exists in CORE
               if not os.path.exists(os.path.join(ROOT, exists))]
    if missing:
        msg = 'CORE page(s) missing from the repo: ' + '; '.join(missing)
        if allow_missing_core:
            print('  WARNING: ' + msg + '  (--allow-missing-core)')
        else:
            raise ValueError(msg + '  — pass --allow-missing-core if intentional')



# --------------------------------------------------------------------------- selftest
def _selftest() -> int:
    """Dependency-free self-test (no pytest in this image): exercises the parts that
    break silently — date normalisation, head parsing, case-insensitive page lookup,
    missing pages, and duplicate rejection. Run: --selftest"""
    import shutil
    import tempfile

    failures = []

    def check(name, fn):
        try:
            fn()
            print(f'  PASS  {name}')
        except Exception as exc:                      # noqa: BLE001
            failures.append(f'{name}: {type(exc).__name__}: {exc}')
            print(f'  FAIL  {name} -> {type(exc).__name__}: {exc}')

    tmp = tempfile.mkdtemp(prefix='rs-selftest-')
    try:
        root = os.path.join(tmp, 'repo')
        os.makedirs(os.path.join(root, 'projects'))
        os.makedirs(os.path.join(root, 'data'))
        os.makedirs(os.path.join(root, 'edm'))
        for rel in ('index.html', 'work.html', 'insights/index.html',
                    'projects/index.html', 'edm/index.html'):
            full = os.path.join(root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            open(full, 'w').write('<html><body>' + 'x ' * 400 + '</body></html>')
        # mixed-case page + a project with NO page
        open(os.path.join(root, 'projects', 'FB2024003.html'), 'w').write('<html><body>x</body></html>')
        json.dump([{'id': 'fb2024003', 'sortDate': '2024-03-15T00:00:00+08:00'},
                   {'id': 'fb9999999', 'sortDate': '2024-01-01'}],
                  open(os.path.join(root, 'data', 'projects.json'), 'w'))
        open(os.path.join(root, 'edm', 'edm_EDM_001.html'), 'w').write(
            '<html><head><script type="application/ld+json">{}</script>'
            '<link rel="canonical" href="/e"></head><body>x</body></html>')
        open(os.path.join(root, 'edm', 'edm_EDM_002.html'), 'w').write('<html><body>no schema</body></html>')

        saved = (ROOT, PROJECTS_DIR, EDM_GLOB, OUT)
        globals().update(ROOT=root, PROJECTS_DIR=os.path.join(root, 'projects'),
                         EDM_GLOB=os.path.join(root, 'edm', 'edm_EDM_*.html'),
                         OUT=os.path.join(root, 'sitemap.xml'))
        try:
            def t_tz():
                # 00:30 +08:00 is the previous day in UTC — the bug this guards against
                assert parse_date('2024-12-31T00:30:00+08:00', '/nope') == '2024-12-30',                     parse_date('2024-12-31T00:30:00+08:00', '/nope')
                assert parse_date('2024-03-15', '/nope') == '2024-03-15'

            def t_head():
                a = os.path.join(root, 'h.html')
                open(a, 'w').write('<html><head><script type="application/ld+json">{}</script>'
                                   '<link rel="canonical" href="/x"></head><body></body></html>')
                s1 = scan_head(a)
                assert s1.has_ld_json and s1.has_canonical
                b = os.path.join(root, 'h2.html')
                open(b, 'w').write('<html><head></head><body>'
                                   '<script type="application/ld+json">{}</script></body></html>')
                s2 = scan_head(b)
                assert not s2.has_ld_json, 'body ld+json must not count as published'

            def t_case():
                ps = load_projects()
                assert len(ps) == 1, ps
                assert ps[0]['pid'] == 'FB2024003', ps[0]['pid']

            def t_build():
                res = build()
                xml = res['xml']
                assert '404.html' not in xml and 'profile.html?id=' not in xml
                assert len(res['edms']) == 1, res['edms']
                from xml.etree import ElementTree as ET
                assert len(ET.fromstring(xml)) == len(res['urls'])

            def t_dupes():
                real = load_projects
                globals()['load_projects'] = lambda: real() + real()
                try:
                    try:
                        build()
                    except ValueError as exc:
                        assert 'duplicate' in str(exc), exc
                    else:
                        raise AssertionError('duplicate URLs were accepted')
                finally:
                    globals()['load_projects'] = real

            check('date normalisation keeps the +08:00 offset', t_tz)
            check('head scan ignores body-level ld+json', t_head)
            check('case-insensitive page lookup keeps the real file name', t_case)
            check('build emits valid XML, no 404/profile, published EDMs only', t_build)
            check('duplicate URLs are rejected', t_dupes)
        finally:
            globals().update(zip(('ROOT', 'PROJECTS_DIR', 'EDM_GLOB', 'OUT'), saved))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print(f'SELFTEST FAILED ({len(failures)})')
        for f in failures:
            print('  - ' + f)
        return 1
    print('SELFTEST OK — 5/5')
    return 0


def main() -> int:
    require_layout(allow_missing_core='--allow-missing-core' in sys.argv)
    res = build()
    xml, urls = res['xml'], res['urls']
    check = '--check' in sys.argv

    old = existing_locs(OUT)
    new = [u[0] for u in urls]
    added = [u for u in new if u not in old]
    removed = sorted(u for u in old if u not in new)

    print(f'URLs {len(new)}  (projects {len(res["projects"])}, edm {len(res["edms"])})')
    print(f'added {len(added)} / removed {len(removed)} vs current sitemap.xml')
    for u in added[:20]:
        print('  + ' + u)
    for u in removed[:20]:
        print('  - ' + u)

    if check:
        print('check mode — nothing written')
        return 0

    tmp = OUT + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(xml)
    os.replace(tmp, OUT)
    written = existing_locs(OUT)
    if len(written) != len(new):
        raise ValueError(f'post-write verification failed: {len(written)} != {len(new)}')
    print(f'wrote {OUT} ({len(xml)} bytes, {len(written)} URLs verified)')
    return 0


if __name__ == '__main__':
    if '--selftest' in sys.argv:
        sys.exit(_selftest())
    sys.exit(main())
