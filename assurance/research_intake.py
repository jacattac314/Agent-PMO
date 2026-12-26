"""Untrusted research intake; never executes or fetches submitted content."""
import sqlite3
import json
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

class Intake:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute('CREATE TABLE IF NOT EXISTS research (url TEXT PRIMARY KEY, payload TEXT NOT NULL, priority INTEGER NOT NULL)')

    def add(self, item):
        fields = ('url','timestamp','evidence','project','security','license','experiment')
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in fields):
            raise ValueError('missing research fields')
        if any(ord(c) < 32 or ord(c) == 127 for c in item['url']):
            raise ValueError('invalid source URL')
        u = urlsplit(item['url'])
        if u.scheme != 'https' or not u.hostname or u.username or u.password or any(c.isspace() for c in item['url']):
            raise ValueError('invalid source URL')
        stamp = datetime.fromisoformat(item['timestamp'])
        if stamp.utcoffset() is None:
            raise ValueError('timestamp must include timezone')
        for k in ('fit','quality','risk'):
            if type(item.get(k)) is not int or not 0 <= item[k] <= 5:
                raise ValueError('invalid score')
        port = u.port  # validates numeric range
        host = u.hostname.lower()
        if ':' in host:
            host = '[' + host + ']'
        authority = host + (':' + str(port) if port not in (None, 443) else '')
        url = urlunsplit((u.scheme,authority,u.path or '/',u.query,''))
        payload = {k:item[k] for k in (*fields,'fit','quality','risk')}
        payload['url'] = url
        score = 3*item['fit'] + 2*item['quality'] - 4*item['risk']
        with self.db:
            cur = self.db.execute('INSERT OR IGNORE INTO research VALUES (?,?,?)',(url,json.dumps(payload,sort_keys=True),score))
        return cur.rowcount == 1

    def ranked(self):
        return [(json.loads(p),s) for p,s in self.db.execute('SELECT payload,priority FROM research ORDER BY priority DESC,url ASC')]

    def close(self):
        self.db.close()
