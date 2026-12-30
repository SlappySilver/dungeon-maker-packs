"""The site's only program, run by GitHub (.github/workflows/packs.yml).

    market.py check <issue>   look at a new or edited pack and answer on its page
    market.py update          put packs labelled "approved" on the site, take closed ones off, refresh likes and downloads

A pack is an issue: its zip and pictures are attached to it, a thumbs-up on it is a like, closing it takes the pack off.
"approved" (only the owner of the site can set it) publishes what is attached now; the label then becomes "published".
Later edits change nothing on the site until it is approved again.
The zips are assets of the release "packs"; site/packs.json and site/pics/ are the website, which the app reads too.
Zips come from strangers: they are only listed and one JSON file is read, nothing is unpacked or run. The app checks them fully.
"""
import datetime
import hashlib
import http.client
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(HERE, 'site')
MB = 1 << 20
FORMATS = {'oot-dungeon-pack': 'dungeon', 'oot-room-pack': 'room', 'oot-item-pack': 'item'}
MAX_ZIP = {'dungeon': 8 * MB, 'room': 8 * MB, 'item': 25 * MB}      # the app's own limits; 25 MB: what GitHub takes in an issue
MAX_TOTAL, MAX_ENTRIES, MAX_JSON, MAX_PIC, MAX_PICS = 128 * MB, 1000, 64 << 10, 10 * MB, 5
EXTS = {'json', 'txt', 'md', 'toml', 'ts', 'tsx', 'png', 'jpg', 'glsl', 'spv', 'wav', 'ogg', 'zs', 'lspatch', 'bfres'}   # tools/item_pack_zip.py
MAX_FILES, MAX_SITE = 900, 800 * MB
VERSION = 1
BASE = {'format', 'version', 'name', 'author', 'description', 'date'}
FIELDS = {'dungeon': BASE | {'id'}, 'room': BASE | {'rooms'}, 'item': BASE - {'date'} | {'items', 'maps', 'game_files'}}   # (all of them, but an item pack may leave some out)
TOP, PART = r'[a-z0-9][a-z0-9_-]{0,80}/', r'[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,99}[A-Za-z0-9_-])?'
NAMES = {'dungeon': TOP + r'(?:pack\.json|design\.json|README\.txt)', 'room': TOP + r'(?:pack\.json|README\.txt|[A-Za-z0-9_-]{1,60}\.prefab\.json)',
         'item': rf'{TOP}(?:{PART}/){{0,5}}{PART}\.(?:{"|".join(sorted(EXTS))})'}   # the NAME_RE of dungeon_pack, room_pack and item_pack_zip
DEVICE = re.compile(r'(?i)(?:.*/)?(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?(?:/.*)?')   # (Windows takes NUL.png for a device)
MAX_FILE = {'dungeon': 4 * MB, 'room': 256 << 10, 'item': 16 * MB}
NOT_TEXT = re.compile(r'[A-Za-z]:[\\/]|(^|[\\/])\.\.($|[\\/])|^[\\/]|\\|\S{120,}')   # dungeon_design.PATH_LIKE and BLOB: the app refuses a path, a web address or data in a text
ZIP_URL = re.compile(r'https://github\.com/user-attachments/files/\d+/[\w.%-]+\.zip', re.I)
PIC_URL = re.compile(r'https://github\.com/user-attachments/assets/[0-9a-f-]{36}')


class Refused(Exception):
    pass


def gh(*args):
    r = subprocess.run(['gh', *args], capture_output=True, text=True, encoding='utf8')
    if r.returncode:
        raise RuntimeError(f'gh {args[0]} {args[1]}: {r.stderr.strip()}')
    return r.stdout


def git(*args):
    return subprocess.run(['git', '-C', HERE, *args], check=True, capture_output=True, text=True).stdout


def fetch(url, cap):
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read(cap + 1)
    except (OSError, http.client.HTTPException):
        raise Refused('An attached file could not be downloaded.') from None
    if len(data) > cap:
        raise Refused(f'A file is over {cap // MB} MB.')
    return data


def _text(v, what, most, least=1):
    if not isinstance(v, str) or not least <= len(v.strip()) <= most or any(unicodedata.category(c)[0] == 'C' or unicodedata.category(c) in ('Zl', 'Zp') for c in v) or NOT_TEXT.search(v):   # (room_pack._txt, the app's rule)
        raise Refused(f'The {what} in the pack is missing or not right.')
    return v.strip()


def read_pack(data):
    """{kind, name, by, desc} of a zip the Dungeon Maker saved."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        rows = z.infolist()
        if len(rows) > MAX_ENTRIES or sum(r.file_size for r in rows) > MAX_TOTAL:
            raise Refused('The pack is too big.')
        found = [r for sub in ('data/', '') for r in rows if re.fullmatch(rf'[^/]+/{sub}pack\.json', r.filename)]   # (an item pack's own is in data/)
        if not found:
            raise Refused('This is not a pack the Dungeon Maker saved.')
        with z.open(found[0]) as f:
            raw = f.read(MAX_JSON + 1)
        m = json.loads(raw) if len(raw) <= MAX_JSON else None
    except Refused:
        raise
    except Exception:   # (zipfile raises many kinds on a damaged file)
        raise Refused('The zip is damaged.') from None
    kind = FORMATS.get(m.get('format')) if isinstance(m, dict) and isinstance(m.get('format'), str) else None
    if not kind:
        raise Refused('This is not a pack the Dungeon Maker saved.')
    if type(m.get('version')) is not int or m['version'] != VERSION:
        raise Refused('The pack is from another version of the Dungeon Maker.')
    if set(m) - FIELDS[kind] or kind != 'item' and (set(m) != FIELDS[kind] or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(m['date']))):
        raise Refused('This is not a pack the Dungeon Maker saved.')
    if len(data) > MAX_ZIP[kind]:
        raise Refused(f'The zip is over {MAX_ZIP[kind] // MB} MB.')
    out = {'name': ' '.join(_text(m.get('name'), 'name', 60).split()), 'by': ' '.join(_text(m.get('author'), 'maker', 40).split()),
           'desc': _text(m.get('description', ''), 'description', 500, 0)}
    inside = m.get({'room': 'rooms', 'item': 'items'}.get(kind))
    if kind != 'dungeon' and not (isinstance(inside, list) and inside):
        raise Refused('The pack is empty.')
    for r in rows:
        if not re.fullmatch(NAMES[kind], r.filename) or DEVICE.fullmatch(r.filename) or stat.S_ISLNK(r.external_attr >> 16) or r.flag_bits & 1 or r.file_size > MAX_FILE[kind]:
            raise Refused('A pack can not hold this file: `' + re.sub(r'[^\w./ -]', '?', r.filename[-60:], flags=re.A) + '`')   # (in code marks: no @name in it calls anybody)
    top = found[0].filename.split('/')[0] + '/'
    names = {r.filename.removeprefix(top) for r in rows}
    need = {'dungeon': {'design.json', 'README.txt'}, 'room': {'README.txt', *(str(r.get('file')) for r in inside or () if isinstance(r, dict))}, 'item': {'mod.toml'}}[kind]
    if len({r.filename.lower() for r in rows}) < len(rows) or not all(r.filename.startswith(top) for r in rows) or need - names \
            or kind == 'room' and names != need | {'pack.json'} or kind == 'item' and not names & {'README.md', 'README.txt'}:
        raise Refused('This is not a pack the Dungeon Maker saved.')
    return {'kind': 'one' + kind if kind != 'dungeon' and len(inside) == 1 else kind, **out}


def pictures(datas):
    """[(full jpg, small jpg)]: drawn anew, so only the picture itself is kept."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 40_000_000
    out = []
    for d in datas:
        try:
            im = Image.open(io.BytesIO(d), formats=('PNG', 'JPEG', 'WEBP'))
            if im.width * im.height > Image.MAX_IMAGE_PIXELS:
                raise ValueError
            im = im.convert('RGB')
        except Exception:   # (Pillow raises many kinds on a broken file)
            raise Refused('A picture is damaged, too large, or not a PNG, JPG or WebP.') from None
        pair = []
        for size in ((1920, 1080), (530, 530)):
            im.thumbnail(size)
            b = io.BytesIO()
            im.save(b, 'JPEG', quality=85, optimize=True)
            pair.append(b.getvalue())
        out.append(tuple(pair))
    return out


def read_issue(issue):
    body = issue.get('body') or ''
    zips, pics = list(dict.fromkeys(ZIP_URL.findall(body))), list(dict.fromkeys(PIC_URL.findall(body)))
    if len(zips) != 1:
        raise Refused('Attach the .zip of your pack.' if not zips else 'One pack a page: attach a single .zip.')
    if len(pics) > MAX_PICS:
        raise Refused(f'{MAX_PICS} pictures at most.')
    data = fetch(zips[0], max(MAX_ZIP.values()))
    return read_pack(data), data, pictures([fetch(u, MAX_PIC) for u in pics])


def edited_since(n):
    """Was the page changed after "approved" was set? (Asked after its text was read: a swapped zip is never published.)"""
    q = ('query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){issue(number:$n){lastEditedAt '
         'timelineItems(itemTypes:LABELED_EVENT,last:50){nodes{... on LabeledEvent{createdAt label{name}}}}}}}')
    i = json.loads(gh('api', 'graphql', '-F', 'owner={owner}', '-F', 'name={repo}', '-F', f'n={n}', '-f', f'query={q}'))['data']['repository']['issue']
    set_at = max((e['createdAt'] for e in i['timelineItems']['nodes'] if e['label']['name'] == 'approved'), default='')
    return (i['lastEditedAt'] or '') >= set_at


def labels(issue):
    return {x['name'] for x in issue['labels']}


def say(n, text):
    gh('issue', 'comment', str(n), '--edit-last', '--create-if-none', '--body', text)


def check(n):
    issue = json.loads(gh('api', f'repos/{{owner}}/{{repo}}/issues/{n}'))
    if 'approved' in labels(issue):   # (edited between the approval and its run: look again first)
        gh('issue', 'edit', str(n), '--remove-label', 'approved')
    try:
        pack, data, pics = read_issue(issue)
    except Refused as e:
        return say(n, f'{e} Edit this page to fix it.')
    if issue['title'] != pack['name']:
        gh('issue', 'edit', str(n), '--title', pack['name'])
    say(n, f'The pack is complete ({len(data) / MB:.1f} MB, {len(pics)} pictures). It goes on the site once it has been looked at.')


def update():
    path = os.path.join(SITE, 'packs.json')
    with open(path, encoding='utf8') as f:
        text = f.read()
    old = {p['id']: p for p in json.loads(text)['packs']}
    issues = [i for page in json.loads(gh('api', '--paginate', '--slurp', 'repos/{owner}/{repo}/issues?state=open&per_page=100'))
              for i in page if 'pull_request' not in i]
    if 'packs' not in gh('release', 'list', '--json', 'tagName', '--jq', '.[].tagName').split():
        gh('release', 'create', 'packs', '--title', 'Packs', '--notes', 'The zips of the packs on the site.')
    new, done, failed = {}, [], []

    def attempt(fn, *a):   # (GitHub does not take one call: noted, the rest goes on; an error would keep the finished site from going up)
        try:
            return fn(*a)
        except RuntimeError as e:
            failed.append(str(e))
    for i in issues:
        n, has = i['number'], labels(i)
        if 'approved' in has:
            try:
                if edited_since(n):
                    raise Refused('This page was edited after it was approved, so it has to be looked at again.')
                new[n] = publish(i, old.get(n))
                done.append(n)
                continue
            except Refused as e:
                attempt(say, n, f'{e} Edit this page to fix it.')
                attempt(gh, 'issue', 'edit', str(n), '--remove-label', 'approved')
            except RuntimeError as e:   # (still approved: the next run tries again)
                failed.append(f'{n}: {e}')
        if 'published' in has and n in old:
            new[n] = old[n]
        elif 'published' in has:   # (closed and opened again: it needs a new approval)
            attempt(gh, 'issue', 'edit', str(n), '--remove-label', 'published')
    # shortcut: GitHub keeps 1000 files in a release and 1 GB on a page (about 830 packs with four pictures); near that the run warns, and a second release or site is needed
    assets = {a['name']: a['download_count'] for a in json.loads(gh('api', 'repos/{owner}/{repo}/releases/tags/packs'))['assets']}
    for i in issues:
        if i['number'] in new:
            p, was = new[i['number']], old.get(i['number'])
            if was and was['file'] != p['file']:   # (GitHub counts each file by itself)
                p['earlier'] = was.get('earlier', 0) + assets.get(was['file'], 0)
            p['likes'], p['downloads'] = i['reactions']['+1'], p.get('earlier', 0) + assets.get(p['file'], 0)
    rows = sorted(new.values(), key=lambda p: -p['ts'])
    with open(path, 'w', encoding='utf8', newline='\n') as f:
        json.dump({'packs': rows}, f, ensure_ascii=False, indent=1)
        f.write('\n')
    pics = {n for p in rows for full in p['pictures'] for n in (full, small(full))}
    for n in os.listdir(os.path.join(SITE, 'pics')):
        if n != '.gitkeep' and f'pics/{n}' not in pics:
            os.remove(os.path.join(SITE, 'pics', n))
    git('add', '-A', 'site')
    if git('status', '--porcelain', 'site').strip():
        git('-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com', 'commit', '-m', 'Update packs')
        git('push')
    for n in done:
        attempt(gh, 'issue', 'edit', str(n), '--remove-label', 'approved', '--add-label', 'published')
        attempt(say, n, 'Your pack is on the site. Close this page to take it off.')
    for a in set(assets) - {p['file'] for p in [*rows, *old.values()]}:   # (the last version stays one more run: the site takes a minute to change)
        attempt(gh, 'release', 'delete-asset', 'packs', a, '--yes')
    size = sum(os.path.getsize(os.path.join(d, x)) for d, _, names in os.walk(SITE) for x in names)
    if len(assets) > MAX_FILES or size > MAX_SITE:
        failed.append(f'Nearly full: {len(assets)} zips of 1000, {size // MB} MB of 1000 on the page.')
    return failed


def small(full):
    return full.replace('pics/', 'pics/530-90_')   # (the name the app's pages know a small picture by)


def publish(issue, before):
    pack, data, pics = read_issue(issue)
    n, sha = issue['number'], hashlib.sha256(data).hexdigest()
    file, names = f'{n}-{sha[:12]}.zip', []
    if not before or before['file'] != file:
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, file)
            with open(p, 'wb') as f:
                f.write(data)
            gh('release', 'upload', 'packs', p, '--clobber')
    for full, tiny in pics:
        name = f'pics/{n}-{hashlib.sha256(full).hexdigest()[:12]}.jpg'
        names.append(name)
        for rel, b in ((name, full), (small(name), tiny)):
            with open(os.path.join(SITE, rel), 'wb') as f:
                f.write(b)
    ts = before['ts'] if before else int(time.time())
    return {'id': n, **pack, 'pictures': names, 'ts': ts, 'day': datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime('%Y-%m-%d'),
            'file': file, 'size': len(data), 'sha256': sha, 'url': issue['html_url'], 'likes': 0, 'downloads': 0, 'earlier': before.get('earlier', 0) if before else 0}   # earlier: downloads of the versions before this one


if __name__ == '__main__':
    if sys.argv[1] == 'check':
        check(int(sys.argv[2]))
    else:
        for line in update():
            print('::warning::' + line)
