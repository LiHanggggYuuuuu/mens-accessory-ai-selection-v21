"""Durable queue. No transaction remains open while external work runs."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
import uuid

TERMINAL = {'SUCCEEDED', 'PARTIAL', 'FAILED', 'INTERRUPTED'}


def now():
    return datetime.now(timezone.utc).isoformat()


class Repository:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS web_schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT);
                CREATE TABLE IF NOT EXISTS web_tasks(
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL, params TEXT NOT NULL,
                    parent_id TEXT, status TEXT NOT NULL, stage TEXT, completed INTEGER DEFAULT 0,
                    created_at TEXT, updated_at TEXT, heartbeat TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS web_task_events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, time TEXT, message TEXT);
                CREATE TABLE IF NOT EXISTS web_task_results(
                    task_id TEXT NOT NULL, product_key TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(task_id,product_key));
            ''')
            db.execute('INSERT OR IGNORE INTO web_schema_migrations VALUES(1,?)', (now(),))
        with self.connect() as db:
            if not db.execute('SELECT 1 FROM web_schema_migrations WHERE version=2').fetchone():
                backup=self.path.with_name('web.pre-quality-v2.db')
                if not backup.exists():
                    target=sqlite3.connect(backup)
                    try:db.backup(target)
                    finally:target.close()
                db.execute('''CREATE TABLE IF NOT EXISTS web_feedback(
                    task_id TEXT, product_key TEXT, category TEXT, title TEXT,
                    sentiment TEXT, reason TEXT, role TEXT, updated_at TEXT,
                    PRIMARY KEY(task_id,product_key))''')
                db.execute('INSERT OR IGNORE INTO web_schema_migrations VALUES(2,?)',(now(),))
        with self.connect() as db:
            if not db.execute('SELECT 1 FROM web_schema_migrations WHERE version=3').fetchone():
                backup=self.path.with_name('web.pre-quality-v3.db')
                if not backup.exists():
                    target=sqlite3.connect(backup)
                    try:db.backup(target)
                    finally:target.close()
                db.execute('CREATE TABLE IF NOT EXISTS web_calibration_usage(task_id TEXT, product_key TEXT, PRIMARY KEY(task_id,product_key))')
                db.execute('INSERT OR IGNORE INTO web_schema_migrations VALUES(3,?)',(now(),))
        with self.connect() as db:
            if not db.execute('SELECT 1 FROM web_schema_migrations WHERE version=4').fetchone():
                backup=self.path.with_name('web.pre-taxonomy-v4.db')
                if not backup.exists():
                    target=sqlite3.connect(backup)
                    try:db.backup(target)
                    finally:target.close()
                db.execute('''CREATE TABLE IF NOT EXISTS web_references(
                    id TEXT PRIMARY KEY, major TEXT NOT NULL, url TEXT NOT NULL,
                    payload TEXT NOT NULL, updated_at TEXT, UNIQUE(major,url))''')
                db.execute('INSERT OR IGNORE INTO web_schema_migrations VALUES(4,?)',(now(),))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=15000')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def decode(row):
        if row is None:
            return None
        item = dict(row)
        item['params'] = json.loads(item['params'])
        item.pop('request_key', None)
        return item

    def create(self, payload, key, parent_id=None):
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM web_tasks WHERE request_key=?', (key,)).fetchone()
            if old:
                if old['params'] != encoded or old['parent_id'] != parent_id:
                    raise ValueError('该提交编号已用于不同任务，请重新提交')
                return self.decode(old)
            tid = uuid.uuid4().hex
            ts = now()
            db.execute('''INSERT INTO web_tasks
                (id,request_key,params,parent_id,status,stage,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)''', (tid,key,encoded,parent_id,'QUEUED','等待执行',ts,ts))
        return self.get(tid)

    def get(self, tid):
        with self.connect() as db:
            return self.decode(db.execute('SELECT * FROM web_tasks WHERE id=?', (tid,)).fetchone())

    def list(self):
        with self.connect() as db:
            return [self.decode(r) for r in db.execute('SELECT * FROM web_tasks ORDER BY created_at DESC LIMIT 200')]

    def claim(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            # Also protects against another accidental consumer despite the worker lock.
            if db.execute("SELECT 1 FROM web_tasks WHERE status='RUNNING'").fetchone():
                return None
            row = db.execute("SELECT id FROM web_tasks WHERE status='QUEUED' ORDER BY created_at LIMIT 1").fetchone()
            if not row:
                return None
            ts = now()
            db.execute("UPDATE web_tasks SET status='RUNNING',stage='准备输入',updated_at=?,heartbeat=? WHERE id=?", (ts,ts,row['id']))
        return self.get(row['id'])

    def progress(self, tid, stage, completed=0):
        with self.connect() as db:
            db.execute("UPDATE web_tasks SET stage=?,completed=?,updated_at=?,heartbeat=? WHERE id=? AND status='RUNNING'", (stage,completed,now(),now(),tid))

    def heartbeat(self, tid):
        with self.connect() as db:
            db.execute("UPDATE web_tasks SET heartbeat=? WHERE id=? AND status='RUNNING'", (now(),tid))

    def finish(self, tid, status, error=None):
        if status not in TERMINAL:
            raise ValueError('Invalid terminal status')
        with self.connect() as db:
            db.execute('UPDATE web_tasks SET status=?,stage=?,error=?,updated_at=? WHERE id=?',
                       (status,'执行结束',error,now(),tid))

    def event(self, tid, message):
        with self.connect() as db:
            db.execute('INSERT INTO web_task_events(task_id,time,message) VALUES(?,?,?)', (tid,now(),message[:1000]))

    def events(self, tid):
        with self.connect() as db:
            rows = db.execute('SELECT time,message FROM web_task_events WHERE task_id=? ORDER BY id DESC LIMIT 200', (tid,)).fetchall()
            return [dict(r) for r in reversed(rows)]

    def save_results(self, tid, rows):
        with self.connect() as db:
            db.executemany('INSERT OR REPLACE INTO web_task_results VALUES(?,?,?)',
                           [(tid,r['product_key'],json.dumps(r,ensure_ascii=False)) for r in rows])

    def results(self, tid):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM web_task_results WHERE task_id=? ORDER BY product_key', (tid,))]

    def recover(self):
        # Caller MUST own the worker instance lock before invoking recovery.
        with self.connect() as db:
            db.execute("UPDATE web_tasks SET status='INTERRUPTED',stage='上次执行已中断',error='服务退出，已保存部分结果；可创建重试任务',updated_at=? WHERE status='RUNNING'", (now(),))

    def feedback(self,tid,row,body):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO web_feedback VALUES(?,?,?,?,?,?,?,?)',
                       (tid,row['product_key'],row.get('category'),row.get('title'),body['sentiment'],body['reason'],body['role'],now()))

    def feedbacks(self,tid):
        with self.connect() as db:
            return {r['product_key']:dict(r) for r in db.execute('SELECT * FROM web_feedback WHERE task_id=?',(tid,))}

    def examples(self,category):
        reference_validation={r['product_key'] for r in self.references() if r['active'] and r['role']=='validation'}
        with self.connect() as db:
            rows=db.execute("SELECT product_key,title,sentiment,reason FROM web_feedback f WHERE category=? AND role='calibration' AND sentiment IN ('like','dislike') AND NOT EXISTS (SELECT 1 FROM web_feedback v WHERE v.product_key=f.product_key AND v.role='validation') ORDER BY updated_at DESC LIMIT 6",(category,)).fetchall()
            return [dict(r) for r in rows if r['product_key'] not in reference_validation]

    def record_calibration(self,tid,groups):
        with self.connect() as db:
            db.executemany('INSERT OR IGNORE INTO web_calibration_usage VALUES(?,?)',
                           [(tid,r['product_key']) for items in groups.values() for r in items])

    def calibrated_keys(self):
        with self.connect() as db:
            return {r[0] for r in db.execute('SELECT DISTINCT product_key FROM web_calibration_usage')}

    def references(self):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM web_references ORDER BY updated_at DESC')]

    def get_reference(self,rid):
        with self.connect() as db:
            row=db.execute('SELECT payload FROM web_references WHERE id=?',(rid,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_reference(self,data,rid=None):
        item={**data,'id':rid or uuid.uuid4().hex,'updated_at':now()}
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing=db.execute('SELECT id,payload FROM web_references WHERE major=?',(item['major'],)).fetchall()
            if any(r['id']!=item['id'] and json.loads(r['payload'])['product_key']==item['product_key'] for r in existing):
                raise sqlite3.IntegrityError('duplicate product identity')
            db.execute('''INSERT INTO web_references VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET major=excluded.major,url=excluded.url,payload=excluded.payload,updated_at=excluded.updated_at''',
                (item['id'],item['major'],item['url'],json.dumps(item,ensure_ascii=False),item['updated_at']))
        return item

    def reference_examples(self,category):
        from backend.open_taxonomy import MAJOR_OF,canonical_names
        major=MAJOR_OF.get(category) or MAJOR_OF.get(next(iter(canonical_names(category)),'')) or category
        items=self.references()
        validation={r['product_key'] for r in items if r['role']=='validation' and r['active']}
        with self.connect() as db:
            validation.update(r[0] for r in db.execute("SELECT DISTINCT product_key FROM web_feedback WHERE role='validation'"))
        result=[]
        for sentiment in ('like','dislike'):
            selected=[r for r in items if r['active'] and r['major']==major and r['role']=='calibration'
                      and r['sentiment']==sentiment and r['product_key'] not in validation and (not r['category'] or r['category']==category)]
            result.extend({'product_key':r['product_key'],'title':r['title'],'sentiment':r['sentiment'],
                           'reason':r['reason'],'source':'店主填写，链接页面未读取','reference_id':r['id']} for r in selected[:3])
        return result
