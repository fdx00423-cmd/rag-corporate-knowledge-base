"""Create private cloud database settings without printing credentials."""
import json
from pathlib import Path
import secrets

root=Path(__file__).resolve().parent
paths=[root/'mysql.env',root/'mysql-app.json']
if any(path.exists() for path in paths):
    raise SystemExit('Database configuration already exists; nothing overwritten')
root_password=secrets.token_urlsafe(40)
app_password=secrets.token_urlsafe(40)
paths[0].write_text('MYSQL_ROOT_PASSWORD='+root_password+'\nMYSQL_DATABASE=enterprise_kb\n'
                    'MYSQL_USER=kb_app\nMYSQL_PASSWORD='+app_password+'\n',encoding='utf-8')
paths[1].write_text(json.dumps({'host':'mysql','port':3306,'user':'kb_app',
                               'password':app_password,'database':'enterprise_kb'}),encoding='utf-8')
for path in paths:
    path.chmod(0o600)
print('Private MySQL configuration created; credentials were not printed')
