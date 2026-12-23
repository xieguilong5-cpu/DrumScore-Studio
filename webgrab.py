"""Get the video of a public page on any site (Douyin, Xiaohongshu, Kuaishou, Weibo,
Xigua…) the way a viewer does: open it in a separate Chrome window with its own
profile, let the site's own player start, and save the video stream that player
loads. No sign-in and no site-specific signatures; nothing appears on screen.
Only the picture is needed, so audio tracks are ignored."""
from __future__ import annotations
import json, plistlib, re, subprocess, threading, time, urllib.parse, urllib.request
from pathlib import Path
import engine, youtube_login as chrome

ROOT=Path(__file__).resolve().parent
PROFILE=ROOT/'data/viewer-chrome'
def chrome_version():
    try:return plistlib.loads(Path(chrome.CHROME).parents[1].joinpath('Info.plist').read_bytes())['CFBundleShortVersionString'].split('.')[0]+'.0.0.0'
    except (OSError,KeyError,ValueError):return '130.0.0.0'
UA=f'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version()} Safari/537.36'
# Headless, but with the ordinary Chrome user agent: some sites send headless
# browsers a placeholder clip instead of the video.
FLAGS=['--headless=new','--window-size=1280,860','--mute-audio','--autoplay-policy=no-user-gesture-required',f'--user-agent={UA}']
FFMPEG=__import__("shutil").which("ffmpeg") or "ffmpeg"
LOCK=threading.Lock()  # one page at a time: the player only runs in the front tab
RANGE_KEYS={'range','bytes','byterange','rn','rbuf'}

PROBE=r"""(()=>{const vids=[...document.querySelectorAll('video')];
const ok=vids.filter(v=>isFinite(v.duration)&&v.duration>0).sort((a,b)=>b.duration-a.duration);const main=ok.find(v=>v.currentTime>0)||ok[0];
const media=performance.getEntriesByType('resource').map(e=>e.name).filter(n=>/media-video|mime_type=video|\.mp4(\?|$)|\.m4s(\?|$)|\.flv(\?|$)|\/video\/tos\/|videoplayback|sns-video|weibocdn|kwaicdn|kwimgs/.test(n)&&!/audio|\.(jpe?g|png|webp|gif)(\?|$)/i.test(n));
const meta=n=>(document.querySelector(`meta[property="${n}"],meta[name="${n}"]`)||{}).content||'';
return {url:location.href,title:meta('og:title')||document.title||'',desc:meta('og:description')||meta('description'),
 duration:main&&isFinite(main.duration)?main.duration:0,playing:!!(main&&main.currentTime>0),
 srcs:vids.map(v=>v.currentSrc||v.src).filter(u=>u&&/^https?:/.test(u)),media,
 state:[...document.scripts].map(s=>s.textContent).find(t=>t.includes('__INITIAL_STATE__')&&t.includes('masterUrl'))||''}})()"""

URL=re.compile(r'https?://[^\s，。“”"\'<>]+')

def first_url(text):
    m=URL.search(str(text or ''))
    if not m:raise engine.ScoreError('没有找到视频链接，请粘贴分享链接或网址。')
    return m.group().rstrip('.,;)）】')

def strip_range(url):
    p=urllib.parse.urlsplit(url);q=[(k,v) for k,v in urllib.parse.parse_qsl(p.query,keep_blank_values=True) if k.lower() not in RANGE_KEYS]
    return urllib.parse.urlunsplit(p._replace(query=urllib.parse.urlencode(q)))

def viewer():
    port=chrome._running(PROFILE)
    if port:return port
    try:return chrome._launch(FLAGS,'about:blank',PROFILE)[1]
    except OSError as e:raise engine.ScoreError('无法启动用来打开视频页面的 Chrome：'+str(e))

def douyin_streams(data):
    """Every quality the Douyin page was offered, sharpest first."""
    v=(data.get('aweme_detail') or {}).get('video') or {}
    options=[(b.get('play_addr') or {}) for b in v.get('bit_rate') or []]+[v.get('play_addr') or {}]
    options=sorted((o for o in options if o.get('url_list')),key=lambda o:-(o.get('height') or 0)*(o.get('width') or 0))
    return [u for o in options for u in o['url_list'][:2]]

def state_streams(text):
    """Streams listed in the page's own data (Xiaohongshu and similar), sharpest first."""
    m=re.search(r'__INITIAL_STATE__\s*=\s*(\{.*\})\s*;?\s*$',text or '',re.S)
    if not m:return []
    try:data=json.loads(re.sub(r'\bundefined\b','null',m.group(1)))
    except ValueError:return []
    found=[]
    def walk(o):
        if isinstance(o,dict):
            if isinstance(o.get('masterUrl'),str):found.append((-(o.get('width') or 0)*(o.get('height') or 0),[o['masterUrl'],*(o.get('backupUrls') or [])]))
            for v in o.values():walk(v)
        elif isinstance(o,list):
            for v in o:walk(v)
    walk(data)
    return [u for _,urls in sorted(found,key=lambda x:x[0]) for u in urls[:2]]

# Site APIs whose responses list the streams directly (better than what the player picked).
HOOKS=[('/aweme/v1/web/aweme/detail/',douyin_streams)]

def look(url,timeout=50,stopped=lambda:False):
    """Open the page and wait until its player has started; returns what it loads."""
    with LOCK:
        port=viewer()
        tab=json.loads(urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?about:blank',method='PUT'),timeout=10).read())
        session=None
        try:
            session=chrome.DevTools(port,tab['webSocketDebuggerUrl'],timeout=30)
            session.call('Network.enable');session.call('Page.navigate',{'url':url})
            end=time.time()+timeout;info={};pending={};best=[]
            while time.time()<end:
                if stopped():raise engine.ScoreError('已暂停')
                time.sleep(2)
                try:info=session.call('Runtime.evaluate',{'expression':PROBE,'returnByValue':True})['result'].get('value') or info
                except OSError:continue
                events,session.events=session.events,[]
                for ev in events:
                    prm=ev.get('params',{})
                    if ev['method']=='Network.responseReceived':
                        for pattern,parse in HOOKS:
                            if pattern in prm['response']['url']:pending[prm['requestId']]=parse
                    elif ev['method']=='Network.loadingFinished' and prm.get('requestId') in pending:
                        parse=pending.pop(prm['requestId'])
                        try:best=parse(json.loads(session.call('Network.getResponseBody',{'requestId':prm['requestId']})['body'])) or best
                        except (OSError,ValueError,KeyError,TypeError):pass
                best=best or state_streams(info.get('state'))
                if best and info.get('duration'):break
                if info.get('playing') and (best or info.get('srcs') or info.get('media')):
                    if best or time.time()>end-timeout+20:break  # give the site API a moment to show up
            info['best']=best;info.pop('state',None);return info
        finally:
            if session:session.close()
            try:urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{tab['id']}",timeout=5)
            except OSError:pass

def duration_of(path):
    r=subprocess.run([FFMPEG,'-hide_banner','-i',str(path)],capture_output=True,text=True)
    m=re.search(r'Duration: (\d+):(\d+):([\d.]+)',r.stderr);video='Video:' in r.stderr
    return (int(m.group(1))*3600+int(m.group(2))*60+float(m.group(3))) if m and video else 0.0

def candidates(info):
    seen=[]
    for u in [*info.get('best',[]),*info.get('media',[]),*info.get('srcs',[])]:
        u=strip_range(u)
        if u not in seen:seen.append(u)
    return seen

def fetch(url,job,progress=lambda m:None,stopped=lambda:False):
    """Download the video of a public page into job/source.mp4; returns (path,title,page_url)."""
    url=first_url(url);progress('在后台打开视频页面')
    info=look(url,stopped=stopped);want=info.get('duration') or 0
    if not (info.get('playing') or info.get('best')):raise engine.ScoreError('视频页面没有开始播放（可能需要登录、已删除或不是视频）')
    target=Path(job)/'source.mp4'
    for u in candidates(info):
        if stopped():raise engine.ScoreError('已暂停')
        progress('下载视频画面')
        r=subprocess.run(['/usr/bin/curl','-sS','-L','--fail','--max-time','1500','-A',UA,'-e',info.get('url') or url,'-o',str(target),u],capture_output=True,text=True)
        got=duration_of(target) if r.returncode==0 and target.exists() else 0
        # the page may also preload other videos: keep the one as long as its player says
        if got and (not want or abs(got-want)<=max(2,want*0.03)):
            title=re.sub(r'\s*[-–|_]\s*(抖音|小红书|快手|微博|西瓜视频|今日头条)\s*$','',(info.get('title') or info.get('desc') or '').strip())
            engine.save_json(Path(job)/'source-info.json',dict(url=info.get('url') or url,title=title or '未命名视频'))
            return target,title or '未命名视频',info.get('url') or url
        target.unlink(missing_ok=True)
    raise engine.ScoreError('没有找到这个页面的完整视频流')
