#!/usr/bin/env python3
"""Keep the homepage's hidden GEO portfolio index in step with data/projects.json.

Why: the <div data-geo="portfolio-index"> block in index.html is what non-JS AI crawlers
read as Firebean's portfolio. It had drifted — 107 of 113 projects were listed, so six
live pages (fb2024003, fb2026079-083) were invisible to ChatGPT / Perplexity / Gemini.

Business rules, each one written down because it encodes a real failure mode:
  1. Only projects with a page on disk are listed. A project that is signed but not yet
     published, PDF-only, or client-embargoed must not crash the build: it is reported as
     a WARNING and skipped.
  2. sortDate is normalised to a UTC date. Accepted shapes (in order): full ISO 8601
     (offset honoured), "Z" suffix, bare yyyy-mm-dd. Anything else is reported as a
     WARNING and the page's mtime is used, so a bad value can never silently reorder the
     list without leaving a trace.
  3. The shrink guard compares the new list against the number of entries ALREADY in the
     block. When the block is empty (first run) the guard is skipped by design; when the
     block has entries, losing more than 10% refuses the write.
  4. Only the <ul>…</ul> inside the data-geo block is replaced; every other byte of
     index.html is preserved. That <ul> is OWNED by this script: its items are exactly
     the generated entries and nothing else may be added by hand (no counters, no notes),
     because the shrink guard counts them.
  5. Project ids must match FB20 + 5 digits. An id in any other shape is reported as a
     WARNING and skipped rather than being silently un-listable by ID_RE.
  6. Category display: the first token before a comma is shown (the JSON carries either a
     comma-joined string or a list); no category means the "| CATEGORY" tail is omitted.

Layout contract: project pages are flat files at projects/<ID>.html (case-insensitive
lookup, so FB2024003.html and fb2024003.html both work). Sub-directories are not scanned.

Run:  python3 scripts/update_geo_index_block.py [--check] [--selftest]
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, 'index.html')
DATA = os.path.join(ROOT, 'data', 'projects.json')
PROJECTS_DIR = os.path.join(ROOT, 'projects')

SHRINK_TOLERANCE = 0.10        # refuse to lose more than 10% of the entries already live

BLOCK_RE = re.compile(
    r'(<div[^>]*data-geo=["\']portfolio-index["\'][^>]*>)(.*?)(</div>)', re.S | re.I)
UL_RE = re.compile(r'<ul>.*?</ul>', re.S | re.I)
# anchored to the start of an <li> label: "FB2024003: …" — a label that merely mentions
# another id ("supersedes FB2024001") must not be counted as a live entry
ID_RE = re.compile(r'<li[^>]*>\s*(FB20\d{5})\s*:')


def parse_iso_date(raw, page_path: str, warnings: list) -> str:
    """ISO 8601 → UTC yyyy-mm-dd, else the page mtime (with a warning)."""
    if isinstance(raw, str) and raw.strip():
        value = raw.strip()
        candidates = [value]
        if value.endswith('Z'):
            candidates.append(value[:-1] + '+00:00')
        if re.match(r'^\d{4}-\d{2}-\d{2}', value):
            candidates.append(value[:10])
        for cand in candidates:
            try:
                dt = datetime.fromisoformat(cand)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime('%Y-%m-%d')
        warnings.append(f'sortDate not ISO 8601 for {os.path.basename(page_path)}: {raw!r} '
                        f'→ falling back to file mtime')
    return datetime.fromtimestamp(os.path.getmtime(page_path),
                                  tz=timezone.utc).strftime('%Y-%m-%d')


def page_files() -> dict:
    out = {}
    try:
        for name in os.listdir(PROJECTS_DIR):
            if name.lower().endswith('.html'):
                out[name.lower()] = name
    except OSError as exc:
        raise ValueError(f'cannot list {PROJECTS_DIR}: {exc}') from exc
    return out


def load_projects():
    data = json.load(open(DATA, encoding='utf-8'))
    rows = data if isinstance(data, list) else data.get('projects', data)
    if not isinstance(rows, list):
        raise ValueError('projects.json has no project list')

    files, listed, missing, warnings = page_files(), [], [], []
    for r in rows:
        if not isinstance(r, dict):
            continue
        pid = str(r.get('id') or r.get('projectId') or '').strip()
        if not pid:
            continue
        if not re.fullmatch(r'[Ff][Bb]20\d{5}', pid):
            # ID_RE can only ever match FB20 + 5 digits; anything else would be written
            # once and then never recognised as "already listed" on the next run.
            warnings.append(f'id {pid!r} is not FB20 + 5 digits — skipped')
            continue
        real = files.get(pid.lower() + '.html')
        if not real:
            missing.append(pid.upper())
            continue
        page = os.path.join(PROJECTS_DIR, real)
        name = str(r.get('projectName') or '').strip()
        client = str(r.get('client') or '').strip()
        cat = r.get('category') or ''
        if isinstance(cat, list):
            cat = ', '.join(str(c) for c in cat)
        cat = str(cat).split(',')[0].strip()
        label = f'{pid.upper()}: {name} — {client}' + (f' | {cat}' if cat else '')
        # every <li> MUST start with "ID: " — ID_RE depends on it, so strip stray
        # whitespace/newlines that projectName could carry in from the sheet
        label = re.sub(r'\s+', ' ', label).strip()
        listed.append({'id': pid.upper(), 'label': label,
                       'date': parse_iso_date(r.get('sortDate'), page, warnings)})

    listed.sort(key=lambda x: (x['date'], x['id']), reverse=True)
    if missing:
        print(f'  WARNING: {len(missing)} project(s) have no page on disk and are NOT '
              f'listed: {sorted(missing)}')
    for w in warnings:
        print('  WARNING: ' + w)
    return listed


def main() -> int:
    sys.argv, check = sys.argv, '--check' in sys.argv
    projects = load_projects()
    if not projects:
        raise ValueError('no published projects found — refusing to blank the GEO index')

    src = open(INDEX, encoding='utf-8').read()
    m = BLOCK_RE.search(src)
    if not m:
        raise ValueError('data-geo="portfolio-index" block not found in index.html')
    inner = m.group(2)
    ul = UL_RE.search(inner)
    if not ul:
        raise ValueError('no <ul> inside the data-geo block')

    live_ids = set(ID_RE.findall(ul.group(0)))
    wanted_ids = {p['id'] for p in projects}
    to_add, to_drop = sorted(wanted_ids - live_ids), sorted(live_ids - wanted_ids)

    print(f'published pages  : {len(projects)}')
    print(f'currently listed : {len(live_ids)}')
    print(f'missing to add   : {len(to_add)} {to_add}')
    print(f'stale to drop    : {len(to_drop)} {to_drop}')

    if live_ids:
        floor = int(len(live_ids) * (1 - SHRINK_TOLERANCE))
        print(f'shrink guard     : refuse below {floor} entries (10% tolerance)')
        if len(projects) < floor:
            raise ValueError(f'refusing to write {len(projects)} entries: more than 10% '
                             f'below the {len(live_ids)} already live')
    else:
        print('shrink guard     : skipped (block currently empty — first run)')

    items = '\n'.join(f'    <li>{html.escape(p["label"], quote=False)}</li>' for p in projects)
    new_inner = inner[:ul.start()] + f'<ul>\n{items}\n  </ul>' + inner[ul.end():]
    out = src[:m.start(2)] + new_inner + src[m.end(2):]

    if check:
        print('check mode — nothing written')
        return 0
    if out == src:
        print('already up to date — nothing written')
        return 0

    tmp = INDEX + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(out)
    os.replace(tmp, INDEX)

    after = BLOCK_RE.search(open(INDEX, encoding='utf-8').read())
    after_ids = set(ID_RE.findall(UL_RE.search(after.group(2)).group(0)))
    if after_ids != wanted_ids:
        raise ValueError(f'post-write verification failed: {len(after_ids)} ids on disk')
    print(f'written. listed now: {len(after_ids)}')
    return 0


# ----------------------------------------------------------------------- selftest
def _selftest() -> int:
    """Dependency-free self-test for the parts that fail silently."""
    import shutil
    import tempfile

    failures = []

    def check(name, fn):
        try:
            fn()
            print(f'  PASS  {name}')
        except Exception as exc:                                   # noqa: BLE001
            failures.append(f'{name}: {type(exc).__name__}: {exc}')
            print(f'  FAIL  {name} -> {type(exc).__name__}: {exc}')

    tmp = tempfile.mkdtemp(prefix='geo-idx-selftest-')
    root = os.path.join(tmp, 'repo')
    os.makedirs(os.path.join(root, 'projects'))
    os.makedirs(os.path.join(root, 'data'))

    for pid, case in (('fb2024003', 'FB2024003'), ('fb2026079', 'fb2026079')):
        open(os.path.join(root, 'projects', case + '.html'), 'w').write('<html></html>')
    json.dump([{'id': 'fb2024003', 'sortDate': '2024-12-31T00:30:00+08:00',
                'projectName': 'A', 'client': 'C', 'category': 'GOVERNMENT'},
               {'id': 'fb2026079', 'sortDate': '2026-01-02', 'projectName': 'B',
                'client': 'D', 'category': 'LIFESTYLE'},
               {'id': 'fb9999999', 'sortDate': '2026-01-03', 'projectName': 'NoPage',
                'client': 'X', 'category': 'F&B'}],
              open(os.path.join(root, 'data', 'projects.json'), 'w'))

    saved = (INDEX, DATA, PROJECTS_DIR)
    try:
        globals().update(INDEX=os.path.join(root, 'index.html'),
                         DATA=os.path.join(root, 'data', 'projects.json'),
                         PROJECTS_DIR=os.path.join(root, 'projects'))

        def t_guard_empty_block():
            # block with zero <li>: guard must be skipped, write must proceed
            open(INDEX, 'w', encoding='utf-8').write(
                '<html><body><div data-geo="portfolio-index"><ul></ul></div></body></html>')
            assert main() == 0
            body = open(INDEX, encoding='utf-8').read()
            assert set(ID_RE.findall(body)) == {'FB2024003', 'FB2026079'}
            assert 'FB9999999' not in body, 'project without a page must not be listed'

        def t_id_regex_anchored():
            assert ID_RE.findall('<li>FB2024003: A</li>') == ['FB2024003']
            assert ID_RE.findall('<li>New: supersedes FB2024001: old</li>') == [], \
                'an id mentioned mid-label must not count as a live entry'

        def t_tz_normalisation():
            warns = []
            got = parse_iso_date('2024-12-31T00:30:00+08:00', INDEX, warns)
            assert got == '2024-12-30', got          # +08:00 00:30 is the previous UTC day
            assert not warns

        def t_bad_date_warns_and_keeps_trace():
            warns = []
            parse_iso_date('2024-1-5', INDEX, warns)
            assert warns, 'a non-ISO sortDate must produce a warning, not silence'

        def t_drop_detected():
            # a stale id already in the block is removed by the rewrite
            open(INDEX, 'w', encoding='utf-8').write(
                '<html><body><div data-geo="portfolio-index"><ul>'
                '<li>FB2024003: A</li><li>FB2026079: B</li><li>FB1111111: gone</li>'
                '</ul></div></body></html>')
            assert main() == 0
            body = open(INDEX, encoding='utf-8').read()
            assert 'FB1111111' not in body and 'FB2026079' in body

        def t_bad_id_skipped():
            rows = json.load(open(DATA, encoding='utf-8'))
            rows.append({'id': 'fb2024003a', 'projectName': 'Bad', 'client': 'X'})
            json.dump(rows, open(DATA, 'w'))
            try:
                got = {p['id'] for p in load_projects()}
                assert got == {'FB2024003', 'FB2026079'}, got
            finally:
                rows.pop()
                json.dump(rows, open(DATA, 'w'))

        check('empty block → guard skipped, both projects written', t_guard_empty_block)
        check('ID regex only matches an <li> that starts with the id', t_id_regex_anchored)
        check('+08:00 timestamp normalises to the previous UTC day', t_tz_normalisation)
        check('non-ISO sortDate warns instead of silently using mtime', t_bad_date_warns_and_keeps_trace)
        check('stale id already in the block is dropped on rewrite', t_drop_detected)
        check('malformed project id is skipped, not written', t_bad_id_skipped)
    finally:
        globals().update(zip(('INDEX', 'DATA', 'PROJECTS_DIR'), saved))
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print(f'SELFTEST FAILED ({len(failures)})')
        for f in failures:
            print('  - ' + f)
        return 1
    print('SELFTEST OK — 6/6')
    return 0


if __name__ == '__main__':
    if '--selftest' in sys.argv:
        sys.exit(_selftest())
    sys.exit(main())
