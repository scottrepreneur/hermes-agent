"""Trusted report hooks: local outbox only, no credentials or network."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

CONTROL = Path('/home/scoot/.config/build-wallabag/routes')
INBOX = Path('/home/scoot/.local/state/build-wallabag/inbox')
BUILD = 'x1ul6gW0hCenncWHMEtu7LXIa/Qc/mil2jf083peh9o='
CRON = {'b1e961f61e6b':'forgejo-triage','e97efab16ea4':'forgejo-review',
        '40b816f9ec68':'idea-design','bfbee95719b9':'sweep','f6f340964b7c':'hopper',
        # Ops jobs that used to deliver to Telegram; routed by job id, Telegram target only.
        '42c2c7f799f0':'docker-hygiene','a94c7cf8cbf7':'pihole-update',
        '8b552c559662':'paperless-inbox','c88172d74b6b':'session-sweep',
        # Researcher-profile event recaps; routed by job id, events Signal group only.
        '2113e7186b0a':'events-shows','9bba1450fe25':'events-meetups',
        'c9d44a982dbe':'events-conferences'}
OPS = {'docker-hygiene','pihole-update','paperless-inbox','session-sweep'}
EVENTS = {'events-shows','events-meetups','events-conferences'}
EVENTS_GROUP = 's2sXJgmyoCEWMpar1BrMO9CBvDoYxzflMWPWfgSTR9g='
KINDS = {'completed','review_requested','changes_requested','blocked','block_loop_detected',
         'gave_up','crashed','timed_out','status'}
SOURCES = set(CRON.values()) | {'kanban'}
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@/+\-]{0,199}\Z')
SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,79}\Z')
TASK = re.compile(r't_[0-9a-f]{8}\Z')
MAX = 24000

class AdmissionError(RuntimeError): pass
class Conflict(AdmissionError): pass

def enabled(source):
    return (CONTROL/source).is_file()

def matches(route):
    return (str(route.get('platform','')).lower() == 'signal' and
            route.get('chat_id') in (BUILD, 'group:'+BUILD) and not route.get('thread_id'))

def redact(text):
    text = re.sub(r'(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)', '[redacted private key]', text)
    text = ''.join(c for c in text if c in '\n\t' or (ord(c)>=32 and not 127<=ord(c)<=159 and not 0x202a<=ord(c)<=0x202e and not 0x2066<=ord(c)<=0x2069))
    text = re.sub(r'(?im)\b[\w"\'-]*(?:authorization|cookie|password|passwd|secret|token|api[_-]?key)[\w"\'-]*\s*[:=][^\n]+', '[redacted credential field]', text)
    text = re.sub(r'(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9_+.=/\-]{4,}|\b(?:ghp_|gho_|github_pat_|sk-)[A-Za-z0-9_\-]{8,}', '[redacted credential]', text)
    text = re.sub(r'(?i)https?://[^\s<>"\']+@[^\s<>"\']+', '[redacted URL credentials]', text)
    return re.sub(r'(https?://[^\s<>"\'?#]+)[?#][^\s<>"\']+', r'\1', text)

def event_key(source, ident, kind):
    return hashlib.sha256(f'build-wallabag/v1\0{source}\0{ident}\0{kind}'.encode()).hexdigest()

def enqueue(source, ident, kind, report, board='', task=''):
    if source not in SOURCES or not ID.fullmatch(ident) or kind not in KINDS|{'report','failure','direct-failure'}:
        raise ValueError('invalid Build event identity')
    if source == 'kanban' and not (SLUG.fullmatch(board) and TASK.fullmatch(task)):
        raise ValueError('invalid Build kanban source')
    if source != 'hopper':  # drop URL query/fragment first so redaction cannot swallow a Markdown link's closing paren
        report = re.sub(r'(https?://[^\s)?#]+)[?#][^\s)]*', r'\1', report)
    report = redact(report).strip()
    if not report:
        raise ValueError('empty Build report')
    if len(report) > MAX:
        report = report[:MAX]+'\n[Truncated; see the local source report.]'
    key = event_key(source,ident,kind)
    payload = dict(source=source, ident=ident, kind=kind, report=report, board=board, task=task)
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()
    final = INBOX/(key+'.json')
    fd,tmp = tempfile.mkstemp(prefix='.pending-', dir=INBOX)
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),0o640)
            f.write(encoded); f.flush(); os.fsync(f.fileno())
        try:
            os.link(tmp,final)
        except FileExistsError:
            if final.read_bytes()!=encoded:
                # Retain both sanitized inputs; an operator must adjudicate the identity collision.
                extra = hashlib.sha256(encoded).hexdigest()
                try: os.link(tmp, INBOX/(key+'.conflict-'+extra))
                except FileExistsError: pass
                _sync_dir(INBOX)
                raise Conflict('Build event identity collision; conflicting report retained') from None
        _sync_dir(INBOX)
    finally:
        os.unlink(tmp)
    return key

def _sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)

def cron(job, route, report, failure):
    source=CRON.get(job.get('id'))
    if source in OPS:
        ok_route = str(route.get('platform','')).lower()=='telegram'
    elif source in EVENTS:
        ok_route = (str(route.get('platform','')).lower()=='signal' and
                    route.get('chat_id') in (EVENTS_GROUP,'group:'+EVENTS_GROUP) and not route.get('thread_id'))
    else:
        ok_route = matches(route)
    if (not source or not ok_route or not enabled(source)
            or (not failure and source in {'sweep','hopper'})):
        return False
    identity=job.get('execution_id') or job.get('scheduled_instant') or job.get('next_run_at')
    if not identity:
        # Preflight/incident alarms can lack a run. Repeat instances of the same alarm
        # are one incident; a changed sanitized alarm gets a fresh ID.
        identity='incident-'+hashlib.sha256(redact(report).encode()).hexdigest()
    return enqueue(source, f"{job['id']}/{identity}", 'failure' if failure else 'report', report)

def kanban(route,board,task,event_id,kind,report):
    if not matches(route) or kind not in KINDS or not enabled('kanban'):
        return False
    if not isinstance(event_id,int) or event_id<1:
        raise ValueError('invalid Build event sequence')
    if kind in HANDOFF_KINDS:
        try: report = report.rstrip()+handoff_block(board,task)
        except Exception: pass  # enrichment must never block or hold delivery
    return enqueue('kanban',f'{board}/{task}/{event_id}',kind,report,board,task)

HANDOFF_KINDS = {'completed','review_requested'}
SUMMARY_HEAD = re.compile(r'(?im)^#{1,4}\s*(summary|outcome|verdict|result|tl;?dr)\b.*$')
NAME_PREF = ('review','summary','report','handoff')
TEXT_EXT = {'.md','.txt'}

def pick_summary(files):
    cands = [f for f in files if f['name'].lower().endswith(tuple(TEXT_EXT)) and 0 < f['size'] <= 200_000]
    if not cands: return None
    pref = [f for f in cands if any(k in f['name'].lower() for k in NAME_PREF)]
    return max(pref or cands, key=lambda f: f['created'])

def extract_summary(text, limit=1500):
    m = SUMMARY_HEAD.search(text)
    if m:
        rest = text[m.end():]
        nxt = re.search(r'(?m)^#{1,4}\s', rest)
        body = (rest[:nxt.start()] if nxt else rest).strip()
        if body: return body[:limit] + ('\n[truncated]' if len(body) > limit else '')
    body = re.sub(r'(?m)^#\s.*\n+', '', text, count=1).strip()
    return body[:limit] + ('\n[truncated]' if len(body) > limit else '')

def handoff_block(board, task):
    from contextlib import closing
    from hermes_cli import kanban_db, kanban_db_connect as kbc
    with closing(kbc.connect(board=board)) as conn:
        atts = kanban_db.list_attachments(conn, task)
    root = kanban_db.attachments_root(board=board).resolve()
    files = [dict(id=a.id, name=os.path.basename(a.filename), size=int(a.size or 0), created=a.created_at, path=a.stored_path) for a in atts][:20]
    if not files: return ''
    out = ['', 'Handoff files:']
    for f in files:
        out.append(f"Attachment [{f['id']}] {re.sub(r'[^A-Za-z0-9._ -]', '_', f['name'])[:80]} ({f['size']} bytes)")
    chosen = pick_summary(files)
    if chosen:
        try:
            path = Path(chosen['path']).resolve(); path.relative_to(root)
            with open(path, 'r', encoding='utf-8', errors='replace') as fh: text = fh.read(200_000)
            summ = extract_summary(text)
            if summ: out += ['', f"Summary (from {chosen['name'][:80]}):", summ]
        except Exception: pass
    return '\n'.join(out)

def sweep(snapshot_id,report):
    return enqueue('sweep',str(snapshot_id),'report',report) if enabled('sweep') else False

def hopper(repo,number,report):
    if not enabled('hopper'):
        return False
    if repo!='Hopper-X/Tamabot3000' or not isinstance(number,int) or number<1:
        raise ValueError('unexpected Hopper pull request identity')
    return enqueue('hopper',f'{repo}/{number}','report',report)

def hopper_error(run,report):
    return enqueue('hopper',run,'direct-failure',report) if enabled('hopper') else False


def script_cli():
    import sys
    cmd,*ids=sys.argv[1:]
    text=sys.stdin.read(128001)
    if len(text)>128000:
        text=text[:128000]+'\n[Input limit; see local report.]'
    result={'sweep':sweep,'hopper':hopper,'hopper_error':hopper_error}[cmd](
        *(int(x) if cmd=='hopper' and n==1 else x for n,x in enumerate(ids)),text)
    if not result:
        return 3  # Disabled only. Other errors must not fall back to Signal.
    print(result)
    return 0


if __name__ == '__main__':
    import sys
    try:
        sys.exit(script_cli())
    except (OSError,ValueError,Conflict,TypeError,KeyError) as err:
        print(f'Build outbox submission failed ({type(err).__name__})',file=sys.stderr)
        sys.exit(2)
