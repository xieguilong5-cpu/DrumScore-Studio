"""Bilibili sign-in by QR code, for batches. A guest is refused the upload list long
before a signed-in user; the user scans the code with the Bilibili app and confirms
there, so no password ever passes through here. The session is kept in a private
file (readable only by this user) and used for Bilibili requests until signed out."""
from __future__ import annotations
import json, os, subprocess, threading, time, urllib.parse
from pathlib import Path
from PIL import Image

ROOT=Path(__file__).resolve().parent
ACCOUNT=ROOT/'data/bili-account.json'
QR=ROOT/'data/bili-login-qr.png'
UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36'
KEEP=('SESSDATA','bili_jct','DedeUserID','DedeUserID__ckMd5')
STATE={'waiting':False,'message':'','scanned':False};LOCK=threading.Lock()
ON_SIGNED_IN=lambda:None  # the batch module restarts waiting runs with the new sign-in

def _get(url,with_cookies=False):
    """GET JSON; with_cookies also returns the cookies the answer sets."""
    r=subprocess.run(['/usr/bin/curl','-sS','-D','-','--max-time','15','--proto','=https','-A',UA,'-e','https://www.bilibili.com/',url],capture_output=True,text=True,timeout=30)
    text=r.stdout.replace('\r\n','\n');head,_,body=text.partition('\n\n')
    while body.startswith('HTTP/'):head,_,body=body.partition('\n\n')  # the proxy's answer came first
    data=json.loads(body)
    return (data,set_cookies(head)) if with_cookies else data

def set_cookies(head):
    found={}
    for line in head.splitlines():
        name,_,value=line.partition(':')
        if name.strip().lower()=='set-cookie':
            k,_,v=value.strip().split(';',1)[0].partition('=')
            if k in KEEP and v:found[k]=v
    return found

def account():
    try:return json.loads(ACCOUNT.read_text())
    except (OSError,ValueError):return {}

def cookie():
    """The session cookies for request headers; '' when not signed in."""
    a=account();return '; '.join(f'{k}={a[k]}' for k in KEEP if a.get(k))

def status():
    a=account();return dict(signed_in=bool(a.get('SESSDATA')),name=a.get('name',''),waiting=STATE['waiting'],scanned=STATE['scanned'],message=STATE['message'],qr=STATE['waiting'] and QR.exists())

def draw_qr(text,target=QR,scale=8,border=4):
    raw=target.with_suffix('.raw.png')
    subprocess.run(['/usr/bin/osascript','-l','JavaScript',str(ROOT/'qr.js'),text,str(raw)],check=True,capture_output=True,timeout=20)
    code=Image.open(raw).convert('RGBA');raw.unlink()
    white=Image.new('RGBA',code.size,'white');white.alpha_composite(code)
    w,h=code.size;out=Image.new('RGB',((w+2*border)*scale,(h+2*border)*scale),'white')
    out.paste(white.convert('RGB').resize((w*scale,h*scale),Image.NEAREST),(border*scale,border*scale));out.save(target)
    return target

def save_account(values):
    ACCOUNT.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(ACCOUNT,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)  # only this user may read the session
    with os.fdopen(fd,'w') as f:json.dump(values,f)
    os.chmod(ACCOUNT,0o600)

def from_redirect(url):
    """The confirmed login answers with a URL that carries the session cookies."""
    q=dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    return {k:q[k] for k in KEEP if q.get(k)}

def start():
    with LOCK:
        if STATE['waiting']:return status()
        data=_get('https://passport.bilibili.com/x/passport-login/web/qrcode/generate')['data']
        draw_qr(data['url']);STATE.update(waiting=True,scanned=False,message='请用手机 B 站 App 扫码，并在手机上点“确认登录”')
    threading.Thread(target=_wait,args=(data['qrcode_key'],),daemon=True).start()
    return status()

def _wait(key,limit=180):
    end=time.time()+limit
    try:
        while time.time()<end:
            time.sleep(2)
            try:answer,cookies=_get('https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key='+key,True);d=answer['data']
            except (ValueError,KeyError,OSError,subprocess.SubprocessError):continue
            code=d.get('code')
            if code==86090:STATE.update(scanned=True,message='已扫码，请在手机上点“确认登录”')
            elif code==86038:STATE['message']='二维码已过期，请重新点“B 站扫码登录”';return
            elif code==0:
                values={**from_redirect(d.get('url','')),**cookies}  # the session comes as cookies; older answers put it in the URL
                if not values.get('SESSDATA'):STATE['message']=f"登录没有返回凭证（收到：{'、'.join(values) or '无'}），请重试";return
                values.update(name=_name(values),signed_in_at=int(time.time()));save_account(values)
                STATE['message']=f"已登录 B 站{('：'+values['name']) if values['name'] else ''}，批量会用这个账号读投稿列表"
                try:ON_SIGNED_IN()
                except Exception:pass  # the sign-in stands; waiting runs pick it up on their next try
                return
        STATE['message']='二维码已过期，请重新点“B 站扫码登录”'
    finally:
        STATE.update(waiting=False,scanned=False)
        try:QR.unlink()
        except OSError:pass

def _name(values):
    r=subprocess.run(['/usr/bin/curl','-sS','--max-time','15','--proto','=https','-A',UA,'-b','; '.join(f'{k}={values[k]}' for k in KEEP if values.get(k)),'https://api.bilibili.com/x/web-interface/nav'],capture_output=True,text=True,timeout=30)
    try:return json.loads(r.stdout)['data'].get('uname','')
    except (ValueError,KeyError,TypeError):return ''

def logout():
    try:ACCOUNT.unlink()
    except OSError:pass
    STATE['message']='已退出 B 站登录';return status()
