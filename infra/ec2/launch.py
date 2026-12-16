import json,os
from pathlib import Path
release=Path('/opt/annotation-backend/current')
env=dict(os.environ)
env.update(json.loads((release/'runtime-env.json').read_text()))
env['PYTHONPATH']=str(release/'vendor')+os.pathsep+str(release/'apps/backend')
env['PYTHONUNBUFFERED']='1'
python='/mnt/amc-data/Speech-annotator-/apps/backend/.venv/bin/python'
os.execve(python,[python,'-m','uvicorn','app.main:app','--host','0.0.0.0','--port','8000','--timeout-graceful-shutdown','60'],env)
