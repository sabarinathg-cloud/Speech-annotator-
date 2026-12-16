#!/usr/bin/python3
import json, sys
from html.parser import HTMLParser
from urllib.request import urlopen
from urllib.parse import urljoin
class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths=set()
    def handle_starttag(self, tag, attrs):
        data=dict(attrs)
        source=data.get('src') if tag=='script' else data.get('href') if tag=='link' else None
        if source and source.startswith('/_next/static/'):
            self.paths.add(source)
base=sys.argv[1]
assert base in {'http://127.0.0.1:3001','http://127.0.0.1:3000','https://annotation.outcomes.ai'}
results=[]
for path in ['/login','/tasks','/hiring','/admin/people-activity']:
    with urlopen(base+path,timeout=15) as response:
        html=response.read().decode()
        assert response.status==200
        assert 'Internal Server Error' not in html
        if path=='/login':
            assert '<title>outcomes.ai speech annotator</title>' in html and 'Checking device...' in html
            parser=Assets()
            parser.feed(html)
    results.append({'path':path,'status':200})
assert parser.paths
for path in sorted(parser.paths):
    with urlopen(urljoin(base,path),timeout=15) as response:
        assert response.status==200
        assert response.read(100)
print(json.dumps({'pages':results,'static_assets_ok':len(parser.paths),'base':base}))
