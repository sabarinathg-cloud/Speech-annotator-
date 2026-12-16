#!/usr/bin/python3
import json
from urllib.request import urlopen
results={}
for name,url,expected in [
    ('frontend','http://127.0.0.1:3000/login','<!DOCTYPE html>'),
    ('backend','http://127.0.0.1:8000/health','"status":"ok"')]:
    with urlopen(url,timeout=10) as response:
        body=response.read().decode()
        if response.status!=200 or expected not in body:
            raise RuntimeError(name+' health check failed')
        results[name]=response.status
print(json.dumps(results))
