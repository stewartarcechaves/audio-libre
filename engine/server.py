"""Audio Libre engine. Only verified public-domain or CC0 source audio is accepted."""
import contextlib, json, os, re, shutil, subprocess, sys, tempfile, time, threading
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit, unquote, urlencode
from urllib.request import Request, urlopen, HTTPRedirectHandler, build_opener
from flask import Flask, request, jsonify, send_file, make_response
from werkzeug.utils import secure_filename

app = Flask(__name__, static_folder=None)
app.config['MAX_CONTENT_LENGTH'] = 8192
ROOT = Path(__file__).resolve().parent.parent
ALLOWED_ORIGIN = 'https://stewartarcechaves.github.io'
MAX_INPUT = 25 * 1024 * 1024
MAX_OUTPUT = 30 * 1024 * 1024
MAX_SECONDS = 900
FORMATS = {'mp3', 'm4a', 'wav', 'flac', 'opus', 'original'}
SAFE_EXT = {'mp3','m4a','wav','flac','opus','ogg','oga','aac','aiff','aif'}
jobs = threading.BoundedSemaphore(1)
limit_lock = threading.Lock()
recent = defaultdict(deque)

class Invalid(ValueError): pass
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None
network = build_opener(NoRedirect)

def http_json(url):
    req = Request(url, headers={'User-Agent':'AudioLibre/1.0 (public-domain audio utility)', 'Accept':'application/json'})
    with network.open(req, timeout=12) as response:
        return json.loads(response.read(2_000_000))

def clean_url(raw):
    if not isinstance(raw, str) or len(raw)>2048: raise Invalid('Enlace inválido.')
    try:
        u = urlsplit(raw.strip())
        if u.scheme!='https' or not u.hostname or u.username or u.password or u.port not in (None,443):
            raise ValueError()
    except ValueError: raise Invalid('Pega un enlace HTTPS válido.')
    return u

def commons_file(raw):
    u=clean_url(raw)
    title=None
    if u.hostname=='commons.wikimedia.org' and u.path.startswith('/wiki/File:'):
        title=unquote(u.path[len('/wiki/'):])
    elif u.hostname=='upload.wikimedia.org' and re.fullmatch(r'/wikipedia/commons/[0-9a-f]/[0-9a-f]{2}/[^/]+',u.path):
        title='File:'+unquote(u.path.rsplit('/',1)[-1])
    if not title or len(title)>400 or any(c in title for c in '\r\n|'):
        raise Invalid('Pega un enlace de archivo de Wikimedia Commons con licencia CC0 o dominio público.')
    params={'action':'query','format':'json','formatversion':'2','prop':'imageinfo','iiprop':'url|mime|mediatype|size|extmetadata','iiextmetadatafilter':'LicenseShortName|LicenseUrl|UsageTerms|Copyrighted','titles':title,'redirects':'1'}
    body=http_json('https://commons.wikimedia.org/w/api.php?'+urlencode(params))
    pages=body.get('query',{}).get('pages',[])
    if not pages or not pages[0].get('imageinfo'): raise Invalid('No encontré un archivo de audio válido.')
    p=pages[0];info=p['imageinfo'][0]; meta=info.get('extmetadata',{})
    def get(key): return str(meta.get(key,{}).get('value',''))
    lic=get('LicenseShortName').strip().lower()
    url=get('LicenseUrl').strip()
    terms=get('UsageTerms').strip().lower()
    # Require the original Commons file metadata, not a caller's license declaration.
    cc0=lic in {'cc0','cc0 1.0','cc-zero','creative commons zero, public domain dedication'} and ('creativecommons.org/publicdomain/zero/' in url or 'public domain dedication' in terms)
    pd=lic in {'public domain','pdm','public domain mark 1.0'} and get('Copyrighted').strip().lower()=='false'
    if not (cc0 or pd): raise Invalid('La fuente no demuestra dominio público o CC0. No se descargará.')
    if info.get('mediatype')!='AUDIO' and not str(info.get('mime','')).startswith('audio/'):
        raise Invalid('El enlace no es un archivo de audio.')
    media=info.get('url','');m=clean_url(media)
    media=m._replace(query='',fragment='').geturl()
    if m.hostname!='upload.wikimedia.org' or not re.fullmatch(r'/wikipedia/commons/[0-9a-f]/[0-9a-f]{2}/[^/]+',m.path):
        raise Invalid('La dirección de archivo no es compatible.')
    if u.hostname=='upload.wikimedia.org' and unquote(u.path)!=unquote(m.path): raise Invalid('El enlace no coincide con el archivo verificado.')
    sz=int(info.get('size',0))
    if sz<1 or sz>MAX_INPUT: raise Invalid('El archivo supera 25 MB o no declara su tamaño.')
    if float(info.get('duration') or 0)>MAX_SECONDS: raise Invalid('Duración máxima: 15 minutos.')
    filename=unquote(m.path.rsplit('/',1)[-1])
    ext=Path(filename).suffix.lower().lstrip('.')
    if ext not in SAFE_EXT: raise Invalid('Formato de origen no compatible.')
    return {'url':media,'size':sz,'title':Path(filename).stem,'ext':ext,'license':'CC0' if cc0 else 'Dominio público'}

def resolve(raw):
    u=clean_url(raw)
    if u.hostname=='openverse.org':
        match=re.fullmatch(r'/audio/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?',u.path,re.I)
        if not match: raise Invalid('Enlace de Openverse inválido.')
        record=http_json('https://api.openverse.org/v1/audio/'+match[1]+'/')
        if record.get('license') not in {'cc0','pdm'} or record.get('source')!='wikimedia_audio':
            raise Invalid('Solo archivos con dominio público o CC0 verificados en Commons.')
        return commons_file(record.get('url',''))
    return commons_file(raw)

def run_cmd(args, timeout):
    result=subprocess.run(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=False,timeout=timeout)
    if result.returncode: raise RuntimeError('El motor no pudo procesar el archivo.')
    return result.stdout

def convert(media, fmt, folder):
    # yt-dlp is the real engine. Public CDN, no arbitrary URLs or playlists.
    out=folder/'input.%(ext)s'
    run_cmd([sys.executable,'-m','yt_dlp','--ignore-config','--compat-options','no-certifi','--no-playlist','--no-warnings','--no-progress','--socket-timeout','12','--retries','1','--max-filesize','25M','--force-generic-extractor','-o',str(out),'--',media['url']],65)
    files=[f for f in folder.iterdir() if f.is_file() and f.name.startswith('input.') and not f.name.endswith(('.part','.ytdl'))]
    if len(files)!=1: raise RuntimeError('No se recibió un archivo completo.')
    source=files[0]; size=source.stat().st_size
    if size<1 or size>MAX_INPUT: raise Invalid('El archivo supera el límite de tamaño.')
    duration=float(run_cmd(['ffprobe','-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(source)],10).decode().strip())
    if not 0<duration<=MAX_SECONDS: raise Invalid('Duración máxima: 15 minutos.')
    if fmt=='original': return source,media['ext']
    cfg={'mp3':['-c:a','libmp3lame','-q:a','0'],'m4a':['-c:a','aac','-b:a','256k'],'wav':['-c:a','pcm_s16le'],'flac':['-c:a','flac'],'opus':['-c:a','libopus','-b:a','160k']}
    result=folder/('output.'+fmt)
    run_cmd(['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-i',str(source),'-map','0:a:0','-vn','-threads','1','-map_metadata','0','-metadata','title='+media['title'],'-metadata','comment='+media['license'],*cfg[fmt],'-fs',str(MAX_OUTPUT+1),str(result)],65)
    if not result.is_file() or not 0<result.stat().st_size<MAX_OUTPUT: raise Invalid('El resultado supera 30 MB. Elige un formato comprimido.')
    converted_duration=float(run_cmd(['ffprobe','-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(result)],10).decode().strip())
    if converted_duration+0.3<duration: raise Invalid('La conversión excede el límite de tamaño. Elige un formato comprimido.')
    return result,fmt

def allowed_rate():
    now=time.monotonic()
    ip=request.headers.get('X-Render-Client-IP') or request.remote_addr or 'unknown'
    with limit_lock:
        if len(recent)>1000:
            for k in list(recent):
                if not recent[k] or now-recent[k][-1]>600: recent.pop(k,None)
        dq=recent[ip]
        while dq and now-dq[0]>600: dq.popleft()
        if len(dq)>=5:return False
        dq.append(now)
        return True

@app.after_request
def headers(response):
    if request.headers.get('Origin')==ALLOWED_ORIGIN:
        response.headers['Access-Control-Allow-Origin']=ALLOWED_ORIGIN
        response.headers['Vary']='Origin'
        response.headers['Access-Control-Allow-Headers']='Content-Type'
        response.headers['Access-Control-Allow-Methods']='POST,GET,OPTIONS'
        response.headers['Access-Control-Expose-Headers']='Content-Disposition'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['Cache-Control']='no-store'
    return response

@app.get('/')
def home(): return send_file(ROOT/'index.html')
@app.get('/health')
def health():
    import yt_dlp.version
    return jsonify(status='ok',yt_dlp=yt_dlp.version.__version__,ffmpeg=bool(shutil.which('ffmpeg')))

@app.route('/api/download',methods=['POST','OPTIONS'])
def download():
    if request.method=='OPTIONS': return ('',204)
    origin=request.headers.get('Origin')
    if origin and origin not in {ALLOWED_ORIGIN, request.host_url.rstrip('/'), 'https://'+request.host}:
        return jsonify(error='Origen no permitido.'),403
    if not allowed_rate():return jsonify(error='Espera unos minutos antes de descargar de nuevo.'),429
    body=request.get_json(silent=True)
    if not isinstance(body,dict): return jsonify(error='Solicitud inválida.'),400
    fmt=body.get('format')
    if fmt not in FORMATS:return jsonify(error='Formato no compatible.'),400
    if not jobs.acquire(blocking=False):return jsonify(error='El motor está ocupado. Inténtalo más tarde.'),429
    folder=None
    try:
        media=resolve(body.get('url'))
        folder=Path(tempfile.mkdtemp(prefix='audio-'))
        file,ext=convert(media,fmt,folder)
        name=(secure_filename(media['title'])[:100] or 'audio')+'.'+ext
        # Read into bounded memory so temporary files are removed immediately after response.
        from io import BytesIO
        content=BytesIO(file.read_bytes())
        return send_file(content,as_attachment=True,download_name=name)
    except Invalid as e: return jsonify(error=str(e)),400
    except subprocess.TimeoutExpired: return jsonify(error='El servidor tardó demasiado. Prueba un archivo más pequeño.'),504
    except Exception: return jsonify(error='No se pudo procesar el archivo desde la fuente. Inténtalo nuevamente.'),502
    finally:
        if folder:shutil.rmtree(folder,ignore_errors=True)
        jobs.release()

if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.environ.get('PORT','10000')),debug=False)
