import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = '/data'
MAX_FILE = 1_000_000_000
BUCKET = 'whitediver-call-records'
S3_HOST = 'storage.yandexcloud.net'
REGION = 'ru-central1'
AWS_KEY = os.environ['S3_ACCESS_KEY']
AWS_SECRET = os.environ['S3_SECRET_KEY']
INTERNAL_TOKEN = os.environ['INTERNAL_TOKEN']
WEBHOOK_TOKEN = os.environ['WEBHOOK_TOKEN']
WEBHOOK_URL = os.environ['WEBHOOK_URL']
SLOT = threading.BoundedSemaphore(1)
FORMATS = {'mp3': 'MP3', 'wav': 'WAV', 'ogg': 'OGG_OPUS', 'opus': 'OGG_OPUS', 'm4a': 'MP3', 'mp4': 'MP3'}
CONVERT_EXTENSIONS = {'m4a', 'mp4'}
if not all([AWS_KEY, AWS_SECRET, INTERNAL_TOKEN, WEBHOOK_TOKEN, WEBHOOK_URL]):
    raise RuntimeError('Missing service configuration')


def db():
    connection = sqlite3.connect(os.path.join(ROOT, 'calls.sqlite3'), timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def change(job, state, message='', transcript=None):
    with db() as con:
        con.execute('UPDATE jobs SET state=?, message=?, transcript=COALESCE(?,transcript), updated=? WHERE id=?',
                    (state, message, transcript, int(time.time()), job))


def sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def duplicate_channels(filename, duration):
    positions = [0] if duration < 30 else [0, max(0, duration / 2 - 5), max(0, duration - 10)]
    active = 0
    for position in positions:
        result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(position),
                                 '-protocol_whitelist', 'file,pipe', '-i', filename, '-map', '0:a:0',
                                 '-t', '10', '-ar', '8000', '-ac', '2', '-f', 's16le', 'pipe:1'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=True)
        energy = difference = count = 0
        for left, right in struct.iter_unpack('<hh', result.stdout):
            energy += left * left + right * right
            difference += (left - right) ** 2
            count += 1
        if count and energy / count > 20_000:
            active += 1
            if difference / energy >= 0.0001:
                return False
    return active >= (1 if duration < 30 else 2)


def s3_request(method, key, filename=None):
    now = datetime.now(timezone.utc)
    amzdate = now.strftime('%Y%m%dT%H%M%SZ')
    day = now.strftime('%Y%m%d')
    uri = '/' + BUCKET + '/' + urllib.parse.quote(key, safe='/')
    headers = {'host': S3_HOST, 'x-amz-content-sha256': 'UNSIGNED-PAYLOAD', 'x-amz-date': amzdate}
    canonical = ''.join(k + ':' + headers[k] + '\n' for k in sorted(headers))
    signed = ';'.join(sorted(headers))
    request = '\n'.join([method, uri, '', canonical, signed, 'UNSIGNED-PAYLOAD'])
    scope = f'{day}/{REGION}/s3/aws4_request'
    value = '\n'.join(['AWS4-HMAC-SHA256', amzdate, scope, hashlib.sha256(request.encode()).hexdigest()])
    secret = sign(sign(sign(sign(('AWS4' + AWS_SECRET).encode(), day), REGION), 's3'), 'aws4_request')
    signature = hmac.new(secret, value.encode(), hashlib.sha256).hexdigest()
    headers['Authorization'] = f'AWS4-HMAC-SHA256 Credential={AWS_KEY}/{scope}, SignedHeaders={signed}, Signature={signature}'
    headers['Content-Length'] = str(os.path.getsize(filename) if filename else 0)
    connection = http.client.HTTPSConnection(S3_HOST, timeout=120)
    try:
        connection.putrequest(method, uri, skip_host=True)
        for name, val in headers.items():
            connection.putheader(name, val)
        connection.endheaders()
        if filename:
            with open(filename, 'rb') as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    connection.send(chunk)
        response = connection.getresponse()
        response.read()
        if response.status not in (200, 201, 204):
            raise RuntimeError('Object Storage returned HTTP ' + str(response.status))
    finally:
        connection.close()


def work(job, extension):
    source = os.path.join(ROOT, job + '.input')
    converted = os.path.join(ROOT, job + '.mp3')
    try:
        change(job, 'processing', 'Проверяем запись')
        info = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-show_entries', 'format=duration', '-of',
                               'default=noprint_wrappers=1:nokey=1', source], capture_output=True,
                              text=True, timeout=300, check=True)
        duration = float(info.stdout.strip())
        if not 0 < duration <= 4 * 60 * 60:
            raise ValueError('Длительность записи должна быть не более 4 часов')
        audio = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                                '-select_streams', 'a:0', '-show_entries', 'stream=channels',
                                '-of', 'csv=p=0', source], capture_output=True, text=True,
                               timeout=300, check=True)
        if not audio.stdout.strip():
            raise ValueError('В файле не найдена аудиодорожка')
        input_channels = int(audio.stdout.strip())
        downmix = input_channels == 2 and duplicate_channels(source, duration)
        target = source
        if extension in CONVERT_EXTENSIONS or downmix:
            change(job, 'processing', 'Конвертируем запись')
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                            '-i', source, '-map', '0:a:0', '-vn', '-c:a', 'libmp3lame', '-b:a', '96k',
                            '-ac', str(1 if downmix else min(input_channels, 2)),
                            '-threads', '1', '-y', converted], capture_output=True, timeout=3600, check=True)
            target = converted
        if os.path.getsize(target) > MAX_FILE:
            raise ValueError('Файл после конвертации превышает 1 ГБ')
        channels_info = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                                        '-select_streams', 'a:0', '-show_entries', 'stream=channels',
                                        '-of', 'csv=p=0', target], capture_output=True, text=True,
                                       timeout=300, check=True)
        channels = int(channels_info.stdout.strip())
        if channels < 1:
            raise ValueError('В файле не найдена аудиодорожка')
        key = 'web-calls/' + job + ('.mp3' if extension in CONVERT_EXTENSIONS or downmix else '.' + extension)
        change(job, 'processing', 'Загружаем запись в Object Storage')
        with db() as con:
            con.execute('UPDATE jobs SET object_key=? WHERE id=?', (key, job))
        s3_request('PUT', key, target)
        body = json.dumps({'jobId': job, 'key': key, 'format': 'MP3' if downmix else FORMATS[extension], 'channels': channels}).encode()
        request = urllib.request.Request(WEBHOOK_URL, data=body, method='POST',
                                         headers={'Content-Type': 'application/json',
                                                  'Authorization': 'Bearer ' + WEBHOOK_TOKEN})
        change(job, 'recognizing', 'Ожидаем распознавание SpeechKit')
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status >= 300:
                raise RuntimeError('Не удалось запустить workflow')
    except Exception as exc:
        change(job, 'error', str(exc)[:300] or 'Ошибка обработки записи')
    finally:
        for path in (source, converted):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        SLOT.release()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(120)

    def reply(self, status, value, content_type='application/json; charset=utf-8'):
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def owner(self):
        return self.headers.get('X-Auth-Request-Email', '').strip().lower()

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/health':
            return self.reply(200, {'ok': True})
        owner = self.owner()
        if not owner:
            return self.reply(401, {'error': 'Требуется вход'})
        if path in ('/calls', '/calls/'):
            with open('/app/index.html', 'rb') as page:
                return self.reply(200, page.read(), 'text/html; charset=utf-8')
        if path == '/calls/api/jobs':
            with db() as con:
                rows = con.execute('SELECT id,name,state,message,created,updated FROM jobs WHERE owner=? ORDER BY created DESC LIMIT 100', (owner,)).fetchall()
            return self.reply(200, [dict(row) for row in rows])
        match = re.fullmatch(r'/calls/api/jobs/([0-9a-f]{32})/download', path)
        if match:
            with db() as con:
                row = con.execute('SELECT transcript,object_key,extra_object_key FROM jobs WHERE id=? AND owner=? AND state=?', (match[1], owner, 'done')).fetchone()
            if not row:
                return self.reply(404, {'error': 'Результат не найден'})
            data = row['transcript'].encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Disposition', 'attachment; filename="transcript.txt"')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)
            cleanup_queries = {
                'object_key': 'UPDATE jobs SET object_key=NULL WHERE id=? AND object_key=?',
                'extra_object_key': 'UPDATE jobs SET extra_object_key=NULL WHERE id=? AND extra_object_key=?',
            }
            for field in ('object_key', 'extra_object_key'):
                if not row[field]:
                    continue
                try:
                    s3_request('DELETE', row[field])
                    with db() as con:
                        con.execute(cleanup_queries[field], (match[1], row[field]))
                except Exception as exc:
                    print('Object cleanup failed:', type(exc).__name__, flush=True)
            return
        return self.reply(404, {'error': 'Не найдено'})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/internal/result':
            if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + INTERNAL_TOKEN):
                return self.reply(401, {'error': 'Unauthorized'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2_000_000:
                    return self.reply(413, {'error': 'Invalid body size'})
                payload = json.loads(self.rfile.read(length))
                job, transcript, error = payload['jobId'], payload.get('transcript'), payload.get('error')
                if not re.fullmatch(r'[0-9a-f]{32}', job) or not ((isinstance(transcript, str) and transcript) or (isinstance(error, str) and error)):
                    raise ValueError()
                if error:
                    change(job, 'error', error[:300])
                else:
                    change(job, 'done', 'Готово', transcript)
                return self.reply(200, {'ok': True})
            except (ValueError, KeyError, TypeError):
                return self.reply(400, {'error': 'Invalid body'})
        if path != '/calls/api/jobs':
            return self.reply(404, {'error': 'Не найдено'})
        owner = self.owner()
        if not owner:
            return self.reply(401, {'error': 'Требуется вход'})
        origin = self.headers.get('Origin')
        if origin and origin != 'https://dev.whitediver.keenetic.link':
            return self.reply(403, {'error': 'Недопустимый источник запроса'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            name = urllib.parse.unquote(self.headers.get('X-File-Name', ''))
            extension = name.rsplit('.', 1)[-1].lower()
        except ValueError:
            return self.reply(400, {'error': 'Некорректный запрос'})
        if not 0 < length <= MAX_FILE or extension not in FORMATS:
            return self.reply(400, {'error': 'Поддерживаются MP3, WAV, OGG/Opus, M4A и MP4 до 1 ГБ'})
        if not SLOT.acquire(blocking=False):
            return self.reply(503, {'error': 'Другая запись загружается или конвертируется. Попробуйте позже.'})
        job = secrets.token_hex(16)
        target = os.path.join(ROOT, job + '.input')
        try:
            if shutil.disk_usage(ROOT).free < length + 300_000_000:
                raise OSError('Недостаточно места для загрузки')
            with open(target, 'xb') as output:
                left = length
                while left:
                    chunk = self.rfile.read(min(left, 1024 * 1024))
                    if not chunk:
                        raise EOFError('Загрузка прервалась')
                    output.write(chunk)
                    left -= len(chunk)
            now = int(time.time())
            with db() as con:
                con.execute('INSERT INTO jobs(id,owner,name,state,message,created,updated) VALUES(?,?,?,?,?,?,?)',
                            (job, owner, name[:255], 'queued', 'Загружено', now, now))
        except (OSError, EOFError, TimeoutError, sqlite3.Error) as exc:
            try:
                os.remove(target)
            except FileNotFoundError:
                pass
            SLOT.release()
            return self.reply(400, {'error': str(exc)})
        try:
            threading.Thread(target=work, args=(job, extension), daemon=True).start()
        except RuntimeError:
            os.remove(target)
            change(job, 'error', 'Не удалось запустить обработку')
            SLOT.release()
            return self.reply(503, {'error': 'Не удалось запустить обработку'})
        return self.reply(202, {'id': job})


if __name__ == '__main__':
    os.makedirs(ROOT, exist_ok=True)
    with db() as con:
        con.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,owner TEXT NOT NULL,name TEXT NOT NULL,state TEXT NOT NULL,message TEXT NOT NULL,created INTEGER NOT NULL,updated INTEGER NOT NULL,transcript TEXT,object_key TEXT)')
        columns = {row[1] for row in con.execute('PRAGMA table_info(jobs)')}
        if 'extra_object_key' not in columns:
            con.execute('ALTER TABLE jobs ADD COLUMN extra_object_key TEXT')
        con.execute("UPDATE jobs SET state='error',message='Обработка прервана перезапуском сервиса' WHERE state IN ('queued','processing')")
    for entry in os.listdir(ROOT):
        if re.fullmatch(r'[0-9a-f]{32}\.(input|mp3)', entry):
            os.remove(os.path.join(ROOT, entry))
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
