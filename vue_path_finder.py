#!/usr/bin/env python3
"""Extract candidate Vue routes and API paths from a URL, HAR, or saved build files."""
import argparse
import base64
import binascii
import json
import re
import sys
from collections import deque
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROUTE = re.compile(r'''\b(?:path|redirect)\s*:\s*(["'`])(/[^"'`\r\n]{0,200}?)\1''')
API = re.compile(r'''(?:fetch\s*\(|(?:axios|\w+\.)?(?:get|post|put|patch|delete)\s*\()\s*(["'`])(/[^"'`\r\n]{1,200}?)\1''')
LINK = re.compile(r'''\b(?:href|to)\s*=\s*(["'])(/[^"'`\r\n]{0,200}?)\1''')
SCRIPTS = re.compile(r'''<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']''', re.I)
PRELOAD = re.compile(r'''<link\b(?=[^>]*\brel\s*=\s*["']modulepreload["'])[^>]*\bhref\s*=\s*["']([^"']+)["']''', re.I)
IMPORTS = re.compile(r'''\b(?:import\s*\(|(?:import|export)\s+(?:[^;]*?\s+from\s+)?)\s*["']([^"']+\.js(?:\?[^"']*)?)["']''')
MAP = re.compile(r'''(?:\/\/[#@]\s*sourceMappingURL=)(\S+)''')
MAX_BYTES = 20_000_000


def clean(path):
    if not path.startswith('/') or path.startswith('//'):
        return None
    path = path.split('?', 1)[0].split('#', 1)[0]
    if not path or re.search(r'[<>{}\\\s]', path) or len(path) > 200:
        return None
    return path


def scan(text, source, found):
    for kind, pattern in [('route', ROUTE), ('api', API), ('link', LINK)]:
        for match in pattern.finditer(text):
            path = clean(match.group(2))
            if path:
                found.setdefault((kind, path), set()).add(source)


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port


class SameOriginRedirects(HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if origin(newurl) != self.allowed:
            raise URLError('cross-origin redirect blocked')
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def remote_files(url, max_files):
    allowed = origin(url)
    opener = build_opener(SameOriginRedirects(allowed))
    queue = deque([(url, 'html')])
    seen = set()
    while queue and len(seen) < max_files:
        current, kind = queue.popleft()
        current = urlunsplit(urlsplit(current)._replace(fragment=''))
        if current in seen or origin(current) != allowed:
            continue
        seen.add(current)
        try:
            with opener.open(Request(current, headers={'User-Agent': 'vue-path-finder/1.0'}), timeout=10) as response:
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    print(f'Skipped oversized file: {current}', file=sys.stderr)
                    continue
                text = raw.decode('utf-8', errors='replace')
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            print(f'Could not fetch {current}: {exc}', file=sys.stderr)
            continue
        yield current, kind, text
        refs = []
        if kind == 'html':
            refs.extend((ref, 'js') for ref in SCRIPTS.findall(text))
            refs.extend((ref, 'js') for ref in PRELOAD.findall(text))
        elif kind == 'js':
            refs.extend((ref, 'js') for ref in IMPORTS.findall(text))
            refs.extend((ref, 'map') for ref in MAP.findall(text))
        for ref, ref_kind in refs:
            target = urljoin(current, ref)
            if origin(target) == allowed:
                queue.append((target, ref_kind))


def local_files(root):
    for file in sorted(root.rglob('*')):
        if file.is_file() and file.suffix.lower() in {'.html', '.js', '.vue', '.map'} and file.stat().st_size <= MAX_BYTES:
            kind = 'map' if file.suffix.lower() == '.map' else 'html' if file.suffix.lower() == '.html' else 'js'
            yield str(file.relative_to(root)), kind, file.read_text(encoding='utf-8', errors='replace')


def har_files(file):
    try:
        data = json.loads(file.read_text(encoding='utf-8-sig'))
        entries = data['log']['entries']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f'invalid HAR: {exc}') from exc
    if not isinstance(entries, list):
        raise ValueError('invalid HAR: log.entries must be a list')
    for entry in entries:
        try:
            url = entry['request']['url']
            content = entry['response']['content']
            body = content['text']
        except (KeyError, TypeError):
            continue
        if not isinstance(url, str) or not isinstance(body, str):
            continue
        try:
            if content.get('encoding', '').lower() == 'base64':
                raw = base64.b64decode(body, validate=True)
                if len(raw) > MAX_BYTES:
                    continue
                body = raw.decode('utf-8', errors='replace')
            elif len(body.encode('utf-8')) > MAX_BYTES:
                continue
        except (ValueError, binascii.Error):
            continue
        path = urlsplit(url).path.lower()
        mime = content.get('mimeType', '').lower()
        if path.endswith('.map'):
            kind = 'map'
        elif path.endswith('.vue') or path.endswith('.js') or 'javascript' in mime:
            kind = 'js'
        elif path.endswith(('.html', '.htm')) or 'text/html' in mime:
            kind = 'html'
        else:
            continue
        yield url, kind, body


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', help='HTTP(S) URL, HAR file, or directory of saved build files')
    parser.add_argument('--json', action='store_true', help='Output machine-readable JSON')
    parser.add_argument('--max-files', type=int, default=30, help='Maximum HTTP files to request (default: 30)')
    args = parser.parse_args()
    if args.max_files < 1:
        parser.error('--max-files must be positive')
    if args.source.startswith(('http://', 'https://')):
        files = remote_files(args.source, args.max_files)
    else:
        root = Path(args.source).resolve()
        if root.is_dir():
            files = local_files(root)
        elif root.is_file() and root.suffix.lower() == '.har':
            try:
                files = list(har_files(root))
            except ValueError as exc:
                parser.error(str(exc))
        else:
            parser.error('source must be an HTTP(S) URL, HAR file, or existing directory')
    found = {}
    scripts = set()
    fetched = []
    for name, kind, text in files:
        fetched.append(name)
        if kind == 'map':
            try:
                data = json.loads(text)
                for source, content in zip(data.get('sources', []), data.get('sourcesContent', [])):
                    if isinstance(content, str):
                        scan(content, f'{name}:{source}', found)
            except (ValueError, TypeError):
                pass
        else:
            scan(text, name, found)
            if kind == 'html':
                scripts.update(SCRIPTS.findall(text))
    rows = [{'type': kind, 'path': path, 'sources': sorted(sources)}
            for (kind, path), sources in sorted(found.items())]
    if args.json:
        print(json.dumps({'candidates': rows, 'html_scripts': sorted(scripts), 'files': fetched}, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(f"{row['type']:5} {row['path']:40} {', '.join(row['sources'])}")
        if scripts:
            print('\nScripts referenced by HTML:')
            for script in sorted(scripts):
                print(script)
        print(f'\nAnalyzed {len(fetched)} file(s). URL candidates are not confirmed server directories.')


if __name__ == '__main__':
    main()
