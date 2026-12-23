"""One-time YouTube sign-in for batches. YouTube asks some networks to sign in
before it serves videos; the user signs in once in a separate Chrome window with
its own profile (never their everyday Chrome data), and its cookies are exported
to a private file that yt-dlp reads. Cookies are read through the window's local
DevTools port, so no Keychain access is needed."""
from __future__ import annotations
import base64, json, os, socket, struct, subprocess, threading, time, urllib.parse, urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parent
PROFILE=ROOT/'data/youtube-chrome'
COOKIES=ROOT/'data/youtube-cookies.txt'
CHROME='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
LOGIN_URL='https://accounts.google.com/ServiceLogin?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F'
DOMAINS=('youtube.com','google.com')
SIGNED_IN=('SID','__Secure-3PSID','LOGIN_INFO')
STATE={'waiting':False,'message':''};LOCK=threading.Lock()

def signed_in():
    try:return any(line.split('\t')[5] in SIGNED_IN for line in COOKIES.read_text().splitlines() if line.count('\t')==6)
    except OSError:return False

def status():
    return dict(signed_in=signed_in(),waiting=STATE['waiting'],message=STATE['message'])

# ---------- DevTools: one request over a minimal WebSocket ----------
def _recv(sock,n):
    data=b''
    while len(data)<n:
        chunk=sock.recv(n-len(data))
        if not chunk:raise OSError('DevTools 连接已关闭')
        data+=chunk
    return data

class DevTools:
    """A DevTools session over a minimal WebSocket: to the whole browser, or to one
    tab when ws is its address. Events that arrive while waiting are kept in events."""
    def __init__(self,port,ws=None,timeout=10):
        url=ws or json.loads(urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version',timeout=timeout).read())['webSocketDebuggerUrl']
        path=url.split(str(port),1)[1];self.n=0;self.events=[]
        self.sock=s=socket.create_connection(('127.0.0.1',port),timeout)
        key=base64.b64encode(os.urandom(16)).decode()
        s.sendall(f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n'.encode())
        head=b''
        while b'\r\n\r\n' not in head:head+=_recv(s,1)
        if b' 101 ' not in head.split(b'\r\n',1)[0]:s.close();raise OSError('DevTools 拒绝连接')
    def send(self,method,params=None):
        self.n+=1;body=json.dumps({'id':self.n,'method':method,'params':params or {}}).encode();mask=os.urandom(4)
        n=len(body);size=bytes([0x80|n]) if n<126 else bytes([0x80|126])+struct.pack('>H',n) if n<65536 else bytes([0x80|127])+struct.pack('>Q',n)
        self.sock.sendall(b'\x81'+size+mask+bytes(b^mask[i%4] for i,b in enumerate(body)));return self.n
    def message(self):
        message=b''
        while True:
            b0,b1=_recv(self.sock,2);n=b1&0x7f
            if n==126:n=struct.unpack('>H',_recv(self.sock,2))[0]
            elif n==127:n=struct.unpack('>Q',_recv(self.sock,8))[0]
            message+=_recv(self.sock,n)
            if not b0&0x80:continue  # fragmented: wait for the final frame
            if b0&0x0f in (1,0):return json.loads(message)
            message=b''
    def call(self,method,params=None):
        i=self.send(method,params)
        while True:
            reply=self.message()
            if reply.get('id')!=i:
                if 'method' in reply:self.events.append(reply)
                continue
            if 'error' in reply:raise OSError(reply['error'].get('message','DevTools 错误'))
            return reply['result']
    def close(self):self.sock.close()

def devtools(port,method,params=None,timeout=10,ws=None):
    """One DevTools command; to the whole browser, or to one tab when ws is its address."""
    d=DevTools(port,ws,timeout)
    try:return d.call(method,params)
    finally:d.close()

def write_cookies(cookies,target=None):
    target=Path(target or COOKIES);lines=['# Netscape HTTP Cookie File']
    for c in cookies:
        d=c['domain']
        if not any(d.lstrip('.')==x or d.endswith('.'+x) for x in DOMAINS):continue
        expires=0 if c.get('session') or c.get('expires',-1)<0 else int(c['expires'])
        lines.append('\t'.join([d,'TRUE' if d.startswith('.') else 'FALSE',c.get('path','/'),'TRUE' if c.get('secure') else 'FALSE',str(expires),c['name'],c['value']]))
    target.parent.mkdir(parents=True,exist_ok=True);tmp=target.with_suffix('.tmp')
    tmp.write_text('\n'.join(lines)+'\n');os.chmod(tmp,0o600);tmp.replace(target)

# ---------- the dedicated window ----------
def _running(profile=None):
    """Port of a window of this profile that is still open (for example after a restart)."""
    try:
        port=int((Path(profile or PROFILE)/'DevToolsActivePort').read_text().split()[0])
        urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version',timeout=2);return port
    except (OSError,ValueError,IndexError):return None

def _launch(extra,url,profile=None):
    profile=Path(profile or PROFILE);port=_running(profile)
    if port:
        urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?{urllib.parse.quote(url,safe="")}',method='PUT'),timeout=5)
        return None,port
    profile.mkdir(parents=True,exist_ok=True);port_file=profile/'DevToolsActivePort';port_file.unlink(missing_ok=True)
    proc=subprocess.Popen([CHROME,f'--user-data-dir={profile}','--remote-debugging-port=0','--no-first-run','--no-default-browser-check',*extra,url],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    for _ in range(150):
        if port_file.exists() and port_file.read_text().strip():return proc,int(port_file.read_text().split()[0])
        if proc.poll() is not None:break
        time.sleep(0.2)
    proc.kill();raise OSError('无法打开 YouTube 登录窗口（这个登录窗口可能已经开着）')

def export(port):
    cookies=devtools(port,'Storage.getCookies')['cookies'];write_cookies(cookies)
    return signed_in()

def open_login():
    """Open the sign-in window and save its cookies as soon as the user is signed in."""
    with LOCK:
        if STATE['waiting']:return status()
        STATE.update(waiting=True,message='请在弹出的 Chrome 窗口里登录 YouTube')
    try:proc,port=_launch(['--new-window'],LOGIN_URL)
    except OSError as e:
        STATE.update(waiting=False,message=str(e));raise
    def watch():
        try:
            for _ in range(900):  # up to 30 minutes
                if proc is not None and proc.poll() is not None:break
                try:
                    if export(port):STATE.update(message='已登录 YouTube，可以关闭那个窗口了');return
                except (OSError,ValueError,KeyError):pass
                time.sleep(2)
            STATE['message']='' if signed_in() else '没有检测到登录，可再点一次“登录 YouTube”'
        finally:STATE['waiting']=False
    threading.Thread(target=watch,daemon=True).start()
    return status()

def refresh():
    """Re-read the cookies of the signed-in profile (YouTube rotates them) in a hidden
    window. Returns True when a signed-in session was saved."""
    if not (PROFILE/'Default').exists() or STATE['waiting']:return False
    port=_running()
    if port:  # the sign-in window is open: read it directly, no extra tab
        try:return export(port)
        except (OSError,ValueError,KeyError):return False
    try:proc,port=_launch(['--headless=new'],'https://www.youtube.com/')
    except OSError:return False
    try:
        time.sleep(4);return export(port)
    except (OSError,ValueError,KeyError):return False
    finally:
        if proc is not None:proc.terminate();proc.wait(timeout=20)
