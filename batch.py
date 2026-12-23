"""Batch scores for a whole creator: list every public video of a Bilibili
uploader or YouTube channel, then download, extract, verify and export one at a
time, deleting each video as soon as its PDF is done. Local processing only."""
from __future__ import annotations
import collections, concurrent.futures, csv, hashlib, multiprocessing, json, random, re, shutil, subprocess, sys, tempfile, threading, time, traceback, urllib.parse, queue
from pathlib import Path
import engine, webgrab, youtube_login, bili_login

ROOT=Path(__file__).resolve().parent
BATCHES=ROOT/'data/batches'
OUTPUT=ROOT.parent/'output'/'批量'
# The Python module starts in under a second; the single-file binary unpacks itself
# on every run (about a minute here), which only serves as a fallback.
try:
    import yt_dlp  # noqa: F401
    YTDLP=[sys.executable,'-m','yt_dlp']
except ImportError:YTDLP=[shutil.which('yt-dlp') or str(Path.home()/'.local/bin/yt-dlp')]
# YouTube needs a JS runtime for its player challenge; apps opened from the Dock get a
# minimal PATH, so point yt-dlp at it explicitly.
DENO=shutil.which('deno') or str(Path.home()/'.deno/bin/deno')
if Path(DENO).exists():YTDLP+=['--js-runtimes',f'deno:{DENO}']
UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36'
KEYWORDS=('鼓谱','drum')
LOCK=threading.RLock();WORKERS={}
DOWNLOADS=12  # videos downloading at the same time (each is paced by the site's server)
PROCESSORS=8  # videos turned into scores at the same time, each in its own process (12 measured slower)
OUT_LOCK=threading.Lock()  # file names, summary and catalog in the output folder
# The catalog of a big batch takes seconds to draw: during a run it is redrawn in the
# background at most once a minute (and at the end), not after every score.
BACKGROUND_CATALOG=set();STALE_CATALOG=set();CATALOG_EVERY=60

def safe_name(text,limit=80):
    text=re.sub(r'[\\/:*?"<>|\0\n\r\t]+',' ',str(text or '')).strip().strip('.')
    return text[:limit] or '未命名'

# ---------- sources ----------
# Creator pages these sites only show to signed-in visitors.
LOGIN_ONLY=re.compile(r'douyin\.com/user/|xiaohongshu\.com/user/profile/|kuaishou\.com/profile/')

def links_source(urls):
    """A pasted list of video links, from any site and in any mix."""
    key=hashlib.md5('\n'.join(urls).encode()).hexdigest()[:12]
    return dict(platform='links',key=key,url=urls[0],links=urls,name=f"链接批量 {time.strftime('%Y-%m-%d %H%M')}")

def resolve_source(text):
    text=str(text or '').strip()
    if not text:raise engine.ScoreError('请粘贴 B 站 UP 主主页、YouTube 频道链接，或一组视频链接（一行一个）。')
    urls=list(dict.fromkeys(webgrab.URL.findall(text)))
    if len(urls)>1:return links_source(urls)
    if urls and LOGIN_ONLY.search(urls[0]):
        raise engine.ScoreError('抖音、小红书、快手的博主主页要登录才看得到作品列表。请把要做的视频分享链接粘进来，一行一个，可以一次贴很多个。')
    if urls and not re.search(r'bilibili\.com|b23\.tv|youtube\.com|youtu\.be',urls[0]):return links_source(urls)
    if re.search(r'(youtube\.com|youtu\.be)',text):
        m=re.search(r'https?://[^\s]+',text);url=(m.group() if m else text).split('?')[0].rstrip('/')
        if re.search(r'/(watch|shorts)/?',url) or 'youtu.be/' in url:return links_source(urls)
        if not re.search(r'/videos$',url):url+='/videos'
        return dict(platform='youtube',key=url,url=url)
    m=re.search(r'space\.bilibili\.com/(\d+)',text) or re.fullmatch(r'(?:UID[:：]?\s*)?(\d{3,})',text,re.I)
    if m:mid=int(m.group(1));return dict(platform='bilibili',key=str(mid),url=f'https://space.bilibili.com/{mid}/video')
    bv=re.search(r'BV[0-9A-Za-z]{10}',text)
    if not bv and 'b23.tv' in text:
        u=re.search(r'https://b23\.tv/[^\s]+',text)
        if u:
            resolved=engine.run(['/usr/bin/curl','-sS','-L','-o','/dev/null','-w','%{url_effective}','--max-time','20','--proto','=https',u.group()],25).decode()
            m=re.search(r'space\.bilibili\.com/(\d+)',resolved)
            if m:mid=int(m.group(1));return dict(platform='bilibili',key=str(mid),url=f'https://space.bilibili.com/{mid}/video')
            bv=re.search(r'BV[0-9A-Za-z]{10}',resolved)
    if bv:
        view=Bili().json('https://api.bilibili.com/x/web-interface/view?bvid='+bv.group())
        mid=view['data']['owner']['mid'];return dict(platform='bilibili',key=str(mid),url=f'https://space.bilibili.com/{mid}/video')
    raise engine.ScoreError('无法识别这个链接。请粘贴 B 站 UP 主主页（space.bilibili.com/数字）或 YouTube 频道链接。')

WBI_TABLE=[46,47,18,2,53,8,23,32,15,50,10,31,58,3,45,35,27,43,5,49,33,9,42,19,29,28,14,39,12,38,41,13,37,48,7,16,24,55,40,61,26,17,0,1,60,51,30,4,22,25,54,21,56,59,6,63,57,62,11,36,20,34,44,52]
class Bili:
    """Anonymous web-client session: guest buvid cookies + WBI signature, like the website itself."""
    GAP=1.0  # seconds between API calls (starts), from a domestic IP
    LIST_GAP=8.0  # the upload list is refused far sooner than the video endpoints: read it slowly
    def __init__(self,notify=lambda m:None,stopped=lambda:False):
        self.cookie='';self.key=None;self.last=0.0;self.slow={};self.gate=threading.Lock();self.login_lock=threading.RLock();self.notify=notify;self.stopped=stopped
        # Bilibili refuses each endpoint on its own (the upload list often, the video
        # endpoints rarely): a pause per endpoint, shared by every thread using it.
        self.blocked={};self.strikes={}  # slow: spacing factor per endpoint
    @staticmethod
    def endpoint(url):return urllib.parse.urlsplit(url).path
    def paused(self,key):return self.blocked.get(key,0)>time.time()
    def _pause(self,keys):
        """Sit out until the first of these endpoints may be asked again."""
        while True:
            left=min(self.blocked.get(k,0) for k in keys)-time.time()
            if left<=0:return
            if self.stopped():raise engine.ScoreError('已暂停')
            time.sleep(min(5,left))
    def _refused(self,key):
        """Refusals during one pause count once, so parallel downloads do not stretch the
        waits; the waits grow only while the probe after each pause is refused again."""
        with self.gate:
            if self.paused(key):return
            n=self.strikes.get(key,0);wait=self.WAITS[min(n,len(self.WAITS)-1)];self.strikes[key]=n+1
            self.slow[key]=min(4.0,self.slow.get(key,1.0)*2)  # this endpoint spaces out further after a refusal
            self.blocked[key]=time.time()+wait+random.random()*3
        what='投稿列表' if 'arc/search' in key else '这个网络'
        self.notify(f'B 站暂时限制{what}的访问，{wait//60 and str(wait//60)+" 分钟" or str(wait)+" 秒"}后自动重试（已等待 {n+1} 次）')
    def _get(self,url,referer='https://www.bilibili.com/'):
        """One request at the shared spacing; ('','paused') when its endpoint was refused
        while this request waited for its turn (only the probe goes out)."""
        with self.gate:  # one shared rate limit for listing and downloads
            gap=(self.LIST_GAP if 'arc/search' in url else self.GAP)*self.slow.get(self.endpoint(url),1.0)
            wait=self.last+gap-time.time()
            if wait>0:time.sleep(wait)
            if self.paused(self.endpoint(url)):return '','paused'
            self.last=time.time()
        cmd=['/usr/bin/curl','-sS','--max-time','25','--proto','=https','-A',UA,'-e',referer,'-H','Accept: application/json, text/plain, */*','-H','Accept-Language: zh-CN,zh;q=0.9','-w','\n%{http_code}']
        if self.cookie:cmd+=['-b',self.cookie]
        r=subprocess.run(cmd+[url],capture_output=True,text=True,timeout=40)
        body,_,code=r.stdout.rpartition('\n');return body,code
    WAITS=(15,30,60,120,240,600,1200,1800)  # probing a banned endpoint too often keeps the ban alive
    def json(self,url,referer='https://www.bilibili.com/',resign=None,alternatives=()):
        """GET JSON. Bilibili limits each endpoint separately and in bursts, so try
        the alternative endpoints first; only when all are refused wait with growing
        pauses (then every 10 minutes) until it recovers. Never fail a video for it."""
        while True:
            urls=[make() for make in [lambda:url,*alternatives]];keys=[self.endpoint(u) for u in urls]
            for u,k in zip(urls,keys):
                if self.paused(k):continue
                body,code=self._get(u,referer)
                if code=='paused':continue
                try:data=json.loads(body)
                except ValueError:data={'code':int(code) if code.isdigit() else -1}
                # an error page instead of an answer (gateway errors, no reply) is a refusal
                # too: it must not end the batch run
                page_error=not body.lstrip().startswith('{') and (code in ('','000','403','429') or code.startswith('5'))
                if not (data.get('code') in (-352,-412,412,-799) or code=='412' or page_error or self.empty(data)):
                    self.strikes[k]=0;self.slow[k]=max(1.0,self.slow.get(k,1.0)*0.97);return data  # and speeds up again slowly
                self._refused(k)
            self._pause(keys)  # all endpoints refused: back off
            self.login(force=True)
            if resign:url=resign()
    @staticmethod
    def empty(data):
        """A "success" with no content (or only a verification voucher) is a refusal too."""
        if data.get('code')!=0:return False
        d=data.get('data');return not isinstance(d,(dict,list)) or (isinstance(d,dict) and 'v_voucher' in d)
    def login(self,force=False):
        """Guest cookies and the signing key. These endpoints are throttled too: a
        refused answer means wait and try again, never a failed video."""
        with self.login_lock:  # downloads run in parallel; one login at a time
            if self.cookie and not force:return
            if force and time.time()-getattr(self,'logged',0)<20:return
            while True:
                try:
                    body,_=self._get('https://api.bilibili.com/x/frontend/finger/spi');spi=json.loads(body)['data'];ts=int(time.time())
                    cookie=f"buvid3={spi['b_3']}; buvid4={urllib.parse.quote(spi['b_4'])}; b_nut={ts}; _uuid={''.join(random.choice('0123456789ABCDEF') for _ in range(32))}infoc"
                    body,_=self._get('https://api.bilibili.com/x/web-interface/nav');w=json.loads(body)['data']['wbi_img']
                    raw=w['img_url'].rsplit('/',1)[1].split('.')[0]+w['sub_url'].rsplit('/',1)[1].split('.')[0]
                    account=bili_login.cookie()  # signed in by QR code: the account's far larger allowance
                    self.cookie=cookie+('; '+account if account else '');self.key=''.join(raw[i] for i in WBI_TABLE)[:32];self.logged=time.time();return
                except (ValueError,KeyError,TypeError,IndexError):
                    key='/x/frontend/finger/spi'  # guest sign-in: paused as one
                    self._refused(key);self._pause([key])
    def signed(self,base,params):
        self.login();p=dict(params,wts=int(time.time()))
        q=urllib.parse.urlencode(sorted(p.items()),quote_via=urllib.parse.quote)
        return base+'?'+q+'&w_rid='+hashlib.md5((q+self.key).encode()).hexdigest()
    def headers(self):
        self.login();return [f'Cookie: {self.cookie}',f'User-Agent: {UA}']

DM={'platform':'web','web_location':1550101,'order_avoided':'true','dm_img_list':'[]','dm_img_str':'V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ','dm_cover_img_str':'QU5HTEUgKEFwcGxlLCBBTkdMRSBNZXRhbCBSZW5kZXJlcjogQXBwbGUgTTEsIFVuc3BlY2lmaWVkIFZlcnNpb24pR29vZ2xlIEluYy4gKEFwcGxlKQ','dm_img_inter':'{"ds":[],"wh":[0,0,0],"of":[0,0,0]}'}
def list_bilibili(mid,client,progress,on_page=lambda name,items,total:None,need_more=lambda:True,stop=None,start_page=1):
    """Read the uploads 50 at a time, only when the work queue runs low. A resumed batch
    starts at the next unread page (new uploads only push older ones down, giving
    duplicates, never gaps) and looks at page 1 once at the end for new uploads."""
    items=[];page=max(1,start_page);name='';total=None
    while True:
        # Fetch the next page only when the work queue runs low: spreads requests out.
        while page>1 and not need_more():
            if stop is not None and stop.is_set():return name or f'UP主{mid}',items
            time.sleep(3)
        sign=lambda:client.signed('https://api.bilibili.com/x/space/wbi/arc/search',dict(DM,mid=mid,ps=50,pn=page,order='pubdate'))
        data=client.json(sign(),f'https://space.bilibili.com/{mid}/video',resign=sign)
        if data.get('code')!=0:raise engine.ScoreError(f"B 站没有返回投稿列表：{data.get('message','未知错误')}")
        d=data['data'];total=d['page']['count'];vl=d['list']['vlist'] or []
        for v in vl:
            name=name or v.get('author','');items.append(dict(id=v['bvid'],title=v['title'],url=f"https://www.bilibili.com/video/{v['bvid']}/",created=v.get('created'),length=v.get('length')))
        progress(f'已读取 {len(items)}/{total} 个投稿，边读边生成');on_page(name,[x for x in items[-len(vl):]] if vl else [],total)
        if not vl or page*50>=total:break
        page+=1
    if start_page>1 and not (stop is not None and stop.is_set()):
        sign=lambda:client.signed('https://api.bilibili.com/x/space/wbi/arc/search',dict(DM,mid=mid,ps=50,pn=1,order='pubdate'))
        data=client.json(sign(),f'https://space.bilibili.com/{mid}/video',resign=sign)
        vl=((data.get('data') or {}).get('list') or {}).get('vlist') or []
        fresh=[dict(id=v['bvid'],title=v['title'],url=f"https://www.bilibili.com/video/{v['bvid']}/",created=v.get('created'),length=v.get('length')) for v in vl]
        name=name or next((v.get('author','') for v in vl),'');items+=fresh;on_page(name,fresh,total)
    if not name:
        info=client.json(f'https://api.bilibili.com/x/web-interface/card?mid={mid}');name=((info.get('data') or {}).get('card') or {}).get('name','')
    return name or f'UP主{mid}',items

# Other official player clients, tried in turn when YouTube asks this network to sign in.
YT_CLIENTS=([],['--extractor-args','youtube:player_client=tv_simply,tv'],['--extractor-args','youtube:player_client=web_safari,mweb'],['--extractor-args','youtube:player_client=android_vr'])
YT_WAITS=(30,60,120,300,600)

def bot_check(err):return 'not a bot' in err or 'Sign in to confirm' in err

def run_ytdlp(args,auth=(),notify=lambda m:None,stopped=lambda:False,timeout=1800):
    """Run yt-dlp. On the sign-in check try the other player clients first; when all
    are refused wait with growing pauses (then every 10 minutes) until it recovers."""
    attempt=0
    while True:
        for extra in YT_CLIENTS:
            r=subprocess.run([*YTDLP,'--no-warnings',*auth,*extra,*args],capture_output=True,text=True,timeout=timeout)
            if r.returncode==0 or not bot_check(r.stderr):return r
        if not auth and youtube_login.signed_in():auth=['--cookies',str(youtube_login.COOKIES)];continue  # signed in while waiting
        if '--cookies' in auth and attempt==0 and youtube_login.refresh():attempt+=1;continue  # cookies went stale: re-read them once
        wait=YT_WAITS[min(attempt,len(YT_WAITS)-1)];attempt+=1
        hint='' if auth else '；在批量页点“登录 YouTube”登录一次即可继续'
        notify(f'YouTube 暂时要求这个网络登录验证，{wait//60 and str(wait//60)+" 分钟" or str(wait)+" 秒"}后自动重试（已等待 {attempt} 次）{hint}')
        end=time.time()+wait+random.random()*5
        while time.time()<end:
            if stopped():raise engine.ScoreError('已暂停')
            if not auth and youtube_login.signed_in():break
            time.sleep(min(5,max(0,end-time.time())))

def ytdlp_auth(state):
    # The one-time sign-in window first; the user's own Chrome only when they ticked it.
    if youtube_login.signed_in():return ['--cookies',str(youtube_login.COOKIES)]
    return ['--cookies-from-browser','chrome'] if state.get('use_browser_cookies') else []

def yt_entry(e):
    vid=e.get('id')
    return dict(id=vid,title=e.get('title') or vid,url=e.get('url') if str(e.get('url','')).startswith('http') else f'https://www.youtube.com/watch?v={vid}',length=e.get('duration'))

def list_youtube(url,progress,auth=(),stopped=lambda:False,on_page=lambda name,found:None):
    """Stream the channel's videos as yt-dlp pages through it, so work starts on the
    first ones instead of waiting minutes for a big channel to be fully listed."""
    progress('读取频道视频列表');items=[];chunk=[];name=''
    with tempfile.TemporaryFile('w+') as err:
        p=subprocess.Popen([*YTDLP,'--flat-playlist','--lazy-playlist','-j','--no-warnings',*auth,url],stdout=subprocess.PIPE,stderr=err,text=True)
        try:
            for line in p.stdout:
                if stopped():break
                try:e=json.loads(line)
                except ValueError:continue
                if e.get('_type')=='playlist' or not e.get('id'):continue
                name=name or e.get('playlist_channel') or e.get('playlist_uploader') or '';items.append(yt_entry(e));chunk.append(items[-1])
                if len(chunk)>=30:progress(f'已读取 {len(items)} 个视频，边读边生成');on_page(name,chunk);chunk=[]
        finally:
            if p.poll() is None and stopped():p.kill()
            p.wait();err.seek(0);message=err.read()
    if chunk:on_page(name,chunk)
    if p.returncode and not items and not stopped():
        if not bot_check(message):raise engine.ScoreError('无法读取 YouTube 频道：'+message.strip()[-200:])
        # signed-out check on the channel page: same client fallback and waiting as downloads
        r=run_ytdlp(['--flat-playlist','--dump-single-json',url],auth,progress,stopped,timeout=900)
        if r.returncode:raise engine.ScoreError('无法读取 YouTube 频道：'+r.stderr.strip()[-200:])
        d=json.loads(r.stdout);name=d.get('channel') or d.get('uploader') or '';items=[yt_entry(e) for e in d.get('entries') or [] if e.get('id') and not e.get('entries')]
    return (name or 'YouTube 频道').replace(' - Videos',''),items

# ---------- state ----------
def bpath(bid):
    if not re.fullmatch(r'[a-z0-9]{8,32}',bid):raise engine.ScoreError('批量任务编号无效。')
    return BATCHES/bid
def load(bid):return engine.read_json(bpath(bid)/'state.json')
KEEP_BYTES=3_000_000_000  # videos of failed scores kept for a retry without downloading
def slot(vid):
    """A folder name for a video: ids can differ only in letter case (BV1ExampleAB and
    BV1ExampleAb are two songs) and the Mac's disk does not tell such names apart."""
    return vid+'-'+format(sum(1<<i for i,c in enumerate(vid) if c.isupper()),'x')
def kept(bid,vid):return bpath(bid)/'kept'/slot(vid)
def keep_video(bid,vid,job):
    """Keep a failed score's video: once recognition improves, 重试 runs again locally."""
    files=[f for f in job.glob('source.*') if f.suffix not in ('.part','.ytdl') and f.is_file()]
    video=next((f for f in files if f.suffix!='.json'),None)
    if video is None:return
    folder=kept(bid,vid);shutil.rmtree(folder,ignore_errors=True);folder.mkdir(parents=True)
    for f in files:shutil.move(str(f),folder/f.name)
    # Oldest first out, beyond the space allowed.
    def age(d):
        try:return d.stat().st_mtime
        except OSError:return 0
    dirs=sorted((d for d in folder.parent.iterdir() if d.is_dir()),key=age,reverse=True);total=0
    for d in dirs:
        try:total+=sum(f.stat().st_size for f in d.iterdir())
        except OSError:continue  # reused or trimmed by another video meanwhile
        if total>KEEP_BYTES and d!=folder:shutil.rmtree(d,ignore_errors=True)
def reuse_video(bid,vid,job):
    """The kept video of an earlier try, moved into the job; None when there is none."""
    folder=kept(bid,vid)
    if not folder.is_dir():
        # kept before folders carried the case mark: only an id no other one shares
        old=bpath(bid)/'kept'/vid
        if not old.is_dir() or sum(x['id'].lower()==vid.lower() for x in load(bid)['items'])!=1:return None
        folder=old
    for f in folder.iterdir():shutil.move(str(f),job/f.name)
    folder.rmdir()
    return next((f for f in job.glob('source.*') if f.suffix!='.json'),None)
def save(state):
    state['updated']=time.time();counts={}
    for it in state['items']:counts[it['status']]=counts.get(it['status'],0)+1
    state['counts']=counts;engine.save_json(bpath(state['id'])/'state.json',state)
def summary(state):
    return {k:state.get(k) for k in ['id','name','platform','url','status','message','counts','created','updated','output_dir','total','creator_total','limit','only_scores','report','catalog']}

def create(source_text,limit=None,only_scores=True,use_browser_cookies=False):
    src=resolve_source(source_text)
    BATCHES.mkdir(parents=True,exist_ok=True)
    bid=hashlib.md5(f"{src['platform']}:{src['key']}".encode()).hexdigest()[:16];path=BATCHES/bid
    if (path/'state.json').exists():
        state=load(bid)
        if state['status'] in ('listing','running'):return state
        state.update(status='queued',message='继续这个博主的批量任务',limit=limit,only_scores=only_scores,use_browser_cookies=use_browser_cookies);save(state);start(bid);return state
    path.mkdir(parents=True,exist_ok=True)
    state=dict(id=bid,platform=src['platform'],key=src['key'],url=src['url'],name='',status='queued',message='准备读取视频列表',items=[],created=time.time(),limit=limit,only_scores=only_scores,use_browser_cookies=use_browser_cookies,output_dir='')
    save(state)
    if src.get('links'):state=add_items(bid,src['name'],[dict(id=hashlib.md5(u.encode()).hexdigest()[:12],title=u,url=u) for u in src['links']])
    start(bid);return state

def update(bid,**fields):
    with LOCK:
        state=load(bid);items=fields.pop('item_updates',None)
        if items:
            for it in state['items']:
                if it['id'] in items:it.update(items[it['id']])
        state.update(fields);save(state);return state

def set_item(bid,vid,**fields):return update(bid,item_updates={vid:fields})

def control(bid,action):
    with LOCK:
        state=load(bid)
        if action=='pause':
            state.update(status='paused',message='已暂停，当前视频处理完后停止');save(state);ev=WORKERS.get(bid)
            if ev:ev.set()
        elif action=='resume':
            if bid in WORKERS and not WORKERS[bid].is_set():return state
            state.update(status='queued',message='继续处理');save(state);start(bid)
        elif action=='retry':
            for it in state['items']:
                if it['status']=='failed':it.update(status='pending',message='')
            state.update(status='queued',message='重试未通过的视频');save(state);start(bid)
        elif action=='regrade':
            # Scores made before teaching stages existed: make them again, only them.
            redo=[it for it in state['items'] if it['status']=='done' and not it.get('stage')]
            if not redo:return state
            if bid in WORKERS and not WORKERS[bid].is_set():return state
            for it in redo:
                it.update(previous={k:it.get(k) for k in ('pdf','difficulty_doc','song','artist','tempo','pages','measures')},status='pending',message='重新生成，补上教学阶段')
            state.update(status='queued',message=f'重新生成 {len(redo)} 首未定级的曲子',limit=len(redo),clear_limit_after=True);save(state);start(bid)
        elif action in ('cookies-on','cookies-off'):
            state['use_browser_cookies']=action=='cookies-on';save(state)
        return load(bid)

def start(bid):
    with LOCK:
        if bid in WORKERS and not WORKERS[bid].is_set():return
        stop=threading.Event();WORKERS[bid]=stop
    threading.Thread(target=run,args=(bid,stop),daemon=True).start()

def resume_all():
    if not BATCHES.exists():return
    for p in BATCHES.glob('*/state.json'):
        try:
            state=engine.read_json(p)
            for it in state['items']:
                if it['status'] in ('downloading','downloaded','processing'):it.update(status='pending',message='')
            if state['status'] in ('listing','running','queued'):state['status']='queued';save(state);start(state['id'])
            else:save(state)
        except (ValueError,OSError,KeyError):pass

# ---------- worker ----------
def wanted(state,item):
    return state.get('platform')=='links' or not state.get('only_scores',True) or any(k in item['title'].lower() for k in KEYWORDS)

def add_items(bid,name,found):
    with LOCK:
        state=load(bid);known={it['id'] for it in state['items']}
        for v in found:
            if v['id'] not in known:
                it=dict(v,status='pending',message='')
                if not wanted(state,it):it.update(status='skipped',message='标题不含“鼓谱”，跳过')
                state['items'].append(it);known.add(v['id'])
        if name and not state.get('name'):state['name']=name
        if state.get('name') and not state.get('output_dir'):state['output_dir']=str(OUTPUT/safe_name(state['name'],60))
        state['total']=len(state['items']);save(state);return state

def run(bid,stop):
    """List the creator's videos and start working as soon as the first page is in."""
    listed=threading.Event();worker=None
    try:
        state=load(bid);client=Bili(lambda m:update(bid,message=m),stop.is_set) if state['platform']=='bilibili' else None
        try:organize(bid)  # older scores into stage folders, catalog up to date
        except Exception:traceback.print_exc()
        update(bid,status='listing',message='读取视频列表',listing_done=False,run_started=time.time())
        def begin():
            nonlocal worker
            st=load(bid)
            if worker is None and st.get('output_dir') and any(it['status']=='pending' for it in st['items']):
                out=Path(load(bid)['output_dir']);out.mkdir(parents=True,exist_ok=True);update(bid,status='running')
                worker=threading.Thread(target=work,args=(bid,stop,client,out,listed),daemon=True);worker.start()
        begin()  # resuming: work on the videos already listed while the list refreshes
        def page(name,found,total=None):
            if total:update(bid,creator_total=total)
            add_items(bid,name,found);begin()
        def need_more():
            # Enough lead to keep working through a short refusal of the upload list,
            # not so much that the list is read in a burst (which gets it refused).
            st=load(bid);return sum(1 for it in st['items'] if it['status']=='pending')<80
        if state['platform']=='links':name,found='',[]
        elif state['platform']=='bilibili':name,found=list_bilibili(int(state['key']),client,lambda m:update(bid,message=m),page,need_more,stop,start_page=len(load(bid)['items'])//50+1)
        else:name,found=list_youtube(state['url'],lambda m:update(bid,message=m),ytdlp_auth(state),stop.is_set,page);add_items(bid,name,found)
        state=add_items(bid,name,found)
        if not stop.is_set():update(bid,listing_done=True,message=f"共 {state['total']} 个{'链接' if state['platform']=='links' else '公开视频'}，逐个生成中");listed.set();begin()
    except Exception as e:
        if stop.is_set():
            # Paused and resumed quickly: a newer run is already working; leave its status alone.
            with LOCK:
                if WORKERS.get(bid) is stop and load(bid)['status']!='paused':update(bid,status='paused',message='已暂停，点“继续”从断点恢复')
        else:traceback.print_exc();update(bid,status='error',message=f'批量任务中断：{e}。可点“继续”从断点重试。')
    finally:
        listed.set()
        if worker is not None:worker.join()
        with LOCK:
            if WORKERS.get(bid) is stop:WORKERS.pop(bid,None)

def signed_in_again():
    """After a Bilibili sign-in, running Bilibili batches start over with it at once
    instead of sitting out a pause earned as a guest."""
    if not BATCHES.exists():return
    for p in BATCHES.glob('*/state.json'):
        try:st=engine.read_json(p)
        except (ValueError,OSError):continue
        if st.get('platform')=='bilibili' and st.get('status') in ('queued','listing','running'):
            control(st['id'],'pause');control(st['id'],'resume')

def next_pending(bid,taken,listed=None):
    state=load(bid);limit=state.get('limit')
    if limit and len(taken)>=limit:return None  # limit counts videos handled in this run
    for it in state['items']:
        if it['status']=='pending' and it['id'] not in taken:return it
    if listed is not None and not listed.is_set():return 'wait'
    return None

def work(bid,stop,client,out,listed=None):
    """Download the next videos while others are processed: at most DOWNLOADS+PROCESSORS
    videos exist on disk, and each is deleted as soon as its PDF is written."""
    ready=queue.Queue();taken=set();jobs=bpath(bid)/'work';jobs.mkdir(exist_ok=True);pick=threading.Lock()
    # The site's server sends each video at about its playback speed, so several downloads
    # run at once to fill the line; site requests still go one by one through the
    # client's spacing, so the number and pace of requests per video are unchanged.
    slots=threading.Semaphore(DOWNLOADS+PROCESSORS);done_threads=[]
    def downloader():
        try:
            while not stop.is_set():
                slots.acquire()
                with pick:
                    it=next_pending(bid,taken,listed)
                    if isinstance(it,dict):taken.add(it['id'])
                if it=='wait':slots.release();time.sleep(2);continue
                if it is None:slots.release();break
                job=jobs/slot(it['id'])
                if job.exists():shutil.rmtree(job)
                job.mkdir();set_item(bid,it['id'],status='downloading',message='下载中')
                t=time.time()
                try:source=reuse_video(bid,it['id'],job) or retrying(lambda:download(it,job,client,ytdlp_auth(load(bid)),lambda m:set_item(bid,it['id'],message=m),stop.is_set),stop);set_item(bid,it['id'],status='downloaded',message='已下载，等待处理',title=it['title'],download_seconds=round(time.time()-t,1),api_seconds=it.get('api_seconds'));ready.put((it,job,source))
                except Exception as e:
                    shutil.rmtree(job,ignore_errors=True);slots.release()
                    if stop.is_set():set_item(bid,it['id'],status='pending',message='');break
                    set_item(bid,it['id'],status='failed',message=f'下载失败：{e}')
        finally:
            done_threads.append(1)
            if len(done_threads)==DOWNLOADS:
                for _ in range(PROCESSORS):ready.put(None)  # the last downloader closes the queue
    def processor():
        while True:
            got=ready.get()
            if got is None:break
            it,job,source=got
            if stop.is_set():
                shutil.rmtree(job,ignore_errors=True);slots.release();set_item(bid,it['id'],status='pending',message='');continue
            try:process(bid,it,job,source,out)
            finally:slots.release();set_item(bid,it['id'],finished=time.time())
    start_pool();BACKGROUND_CATALOG.add(bid);finished_work=threading.Event()
    threading.Thread(target=catalog_writer,args=(bid,out,finished_work),daemon=True).start()
    for _ in range(DOWNLOADS):threading.Thread(target=downloader,daemon=True).start()
    workers=[threading.Thread(target=processor,daemon=True) for _ in range(PROCESSORS)]
    for w in workers:w.start()
    for w in workers:w.join()
    finished_work.set();BACKGROUND_CATALOG.discard(bid)
    if bid in STALE_CATALOG:
        STALE_CATALOG.discard(bid)
        with OUT_LOCK:refresh_catalog(bid,out)
    with LOCK:
        state=load(bid)
        if state['status']=='running' and WORKERS.get(bid,stop) is stop:  # not a newer run's
            c=state['counts'];left=c.get('pending',0)
            state.update(status='done' if not left else 'paused',message=f"完成：{c.get('done',0)} 份 PDF，{c.get('failed',0)} 个未通过，{c.get('skipped',0)} 个跳过"+(f"，还有 {left} 个未处理" if left else ''))
            if state.pop('clear_limit_after',None):state['limit']=None  # a remake run does not limit later runs
            save(state)
            finished=True
            # Stopped with videos left (a limit, a remake run): stop reading the list as
            # well, so nothing keeps asking the site while no one is working; 继续 starts afresh.
            if left:stop.set()
        else:finished=False
    with LOCK:alone=WORKERS.get(bid,stop) is stop
    if alone:shutil.rmtree(jobs,ignore_errors=True)  # a newer run (paused and resumed) may be working in it
    if finished:report(bid,out)

def retrying(fn,stop,attempts=3):
    for k in range(attempts):
        try:return fn()
        except engine.ScoreError:
            if k==attempts-1 or stop.is_set():raise
            time.sleep((10,30,60)[k])

def download_bili(item,job,client):
    t0=time.time();bvid=re.search(r'BV[0-9A-Za-z]{10}',item['url']).group();ref=f'https://www.bilibili.com/video/{bvid}/'
    # The cid is all we need (the title comes from the upload list): the light
    # page-list endpoint first, the signed view endpoint as a fallback.
    pages=client.json(f'https://api.bilibili.com/x/player/pagelist?bvid={bvid}',ref,alternatives=[lambda:client.signed('https://api.bilibili.com/x/web-interface/wbi/view',dict(bvid=bvid))])
    if pages.get('code')!=0:raise engine.ScoreError('视频不可访问：'+str(pages.get('message','')))
    data=pages['data'];cid=(data[0] if isinstance(data,list) else data['pages'][0])['cid']
    info={'url':f'https://www.bilibili.com/video/{bvid}/?p=1','title':item['title'],'bvid':bvid,'cid':cid,'part':1}
    # 720p mp4 (html5): the sharpest Bilibili serves without signing in. Its DASH
    # picture-only streams stop at 480p for guests, which would cost accuracy.
    params=dict(bvid=bvid,cid=cid,qn=80,fnval=0,platform='html5',high_quality=1)
    streams=client.json('https://api.bilibili.com/x/player/playurl?'+urllib.parse.urlencode(params),ref,alternatives=[lambda:client.signed('https://api.bilibili.com/x/player/wbi/playurl',params)])
    item['api_seconds']=round(time.time()-t0,1)
    links=(streams.get('data') or {}).get('durl') or []
    if streams.get('code') or len(links)!=1:raise engine.ScoreError('这个视频没有可直接下载的清晰版本（可能是会员或付费内容）')
    urls=official([links[0]['url']]+(links[0].get('backup_url') or []))
    if not urls:raise engine.ScoreError('没有可用的视频下载节点')
    info.update(expected_bytes=links[0].get('size'),duration_ms=links[0].get('length'));engine.save_json(job/'source-info.json',info)
    headers=[f'Referer: https://www.bilibili.com/video/{bvid}/',f'User-Agent: {UA}']
    try:return engine.download_media(job,urls,links[0].get('size'),headers,lambda n,m:None)
    except engine.ScoreError:
        # Older uploads list a 720p mp4 the CDN no longer has (404). The site's own
        # player uses the separate 720p picture stream (DASH), which a signed-in
        # account is given; anything less than 720p is not taken.
        dash=client.json(client.signed('https://api.bilibili.com/x/player/wbi/playurl',dict(bvid=bvid,cid=cid,qn=64,fnval=16,fourk=0)),ref)
        videos=((dash.get('data') or {}).get('dash') or {}).get('video') or []
        video=next((v for v in videos if v.get('height')==720 and str(v.get('codecs','')).startswith('avc')),None) or next((v for v in videos if v.get('height')==720),None)
        if video is None:raise
        for f in job.glob('source.mp4*'):f.unlink()
        urls=official([video.get('baseUrl') or video.get('base_url') or '']+(video.get('backupUrl') or video.get('backup_url') or []))
        if not urls:raise
        info.update(stream='dash-720p',expected_bytes=None);engine.save_json(job/'source-info.json',info)
        return engine.download_media(job,urls,None,headers,lambda n,m:None)

def official(candidates):
    """Bilibili's own video hosts, as https."""
    urls=[]
    for u in candidates:
        if not u:continue
        u='https://'+u[7:] if u.startswith('http://') else u;host=urllib.parse.urlparse(u).hostname or ''
        if host.endswith('.bilivideo.com') or host.endswith('.bilivideo.cn') or (host.startswith('upos-') and host.endswith('.akamaized.net')):urls.append(u)  # official overseas mirror
    return urls

YOUTUBE=re.compile(r'youtube\.com|youtu\.be')

def download(item,job,client,auth=(),notify=lambda m:None,stopped=lambda:False):
    """Download one video; a pasted link that still carries its URL as title gets the real one."""
    url=item['url'];untitled=item.get('title','').startswith('http') or not item.get('title')
    if 'bilibili.com' in url or 'b23.tv' in url:
        if client is None:client=Bili(notify,stopped)
        return download_bili(item,job,client)
    if not YOUTUBE.search(url):
        path,title,_=webgrab.fetch(url,job,notify,stopped)
        if untitled:item['title']=title
        return path
    # Video stream only: notes need no audio, and it is the smallest download.
    r=run_ytdlp(['--no-playlist','-f','bv*[height<=1080][ext=mp4]/bv*[height<=1080]/b','--print','after_move:%(title)s','-o',str(job/'source.%(ext)s'),url],auth,notify,stopped)
    files=[f for f in job.glob('source.*') if f.suffix not in ('.part','.ytdl')]
    if r.returncode or not files:raise engine.ScoreError(r.stderr.strip()[-200:] or '下载失败')
    if untitled and r.stdout.strip():item['title']=r.stdout.strip().splitlines()[-1]
    engine.save_json(job/'source-info.json',dict(url=url,title=item['title']))
    return files[0]

def fetch_video(text,job,progress=lambda m:None,stopped=lambda:False):
    """A single video link from any site except Bilibili: returns (path,title,url)."""
    item=dict(url=webgrab.first_url(text),title='')
    path=download(item,job,None,ytdlp_auth({}),progress,stopped)
    return path,item['title'] or '未命名视频',item['url']

def fail(bid,it,message,**fields):
    """A failed video; a remade score that fails keeps its earlier PDF."""
    prev=it.get('previous')
    if prev:set_item(bid,it['id'],status='done',message=f'重新生成未通过（{message}），保留原来的 PDF',previous=None,**{k:v for k,v in prev.items()})
    else:set_item(bid,it['id'],status='failed',message=message,**fields)

# Failures that a closer look at the video can cure: a scrolling score can move a
# whole row past between two frames 3 s apart, and frames at more positions give a
# packed row more chances of a clean cut.
DENSER=('但下一行从','第一行不是第 1 小节','裁切线穿过符号','下方混入')
def make_score(job,source,title,url):
    try:
        rows=engine.detect_video(job,source,lambda n,m:None)
        result=engine.auto_finish(job,rows,title,url)
        if result['filename'] or not any(k in f['message'] for f in result['verification']['failures'] for k in DENSER):return result
        engine._decoded.cache_clear();shutil.rmtree(job/'frames',ignore_errors=True)
        try:
            rows=engine.detect_video(job,source,lambda n,m:None,step=1,edges=True)
            closer=engine.auto_finish(job,rows,title,url)
        except engine.ScoreError:return result
        return closer if closer['filename'] or len(closer['verification']['failures'])<len(result['verification']['failures']) else result
    finally:engine._decoded.cache_clear()  # a worker process reads one video after another

# Reading a score is pure Python: threads would share one core, so batch runs read
# their scores in worker processes (work() starts them; a direct call stays in-process).
POOL=None;POOL_LOCK=threading.Lock()
def start_pool():
    global POOL
    with POOL_LOCK:
        if POOL is None:POOL=concurrent.futures.ProcessPoolExecutor(PROCESSORS,mp_context=multiprocessing.get_context('spawn'),initializer=worker_setup)
def worker_setup():
    engine.WORKERS=2  # PROCESSORS videos at once already fill the cores: few threads and OCR jobs each

def scored(job,source,title,url):
    global POOL
    pool=POOL
    if pool is None:return make_score(job,source,title,url)
    try:return pool.submit(make_score,job,source,title,url).result()
    except concurrent.futures.process.BrokenProcessPool:
        with POOL_LOCK:
            if POOL is pool:POOL=None
        start_pool();raise engine.ScoreError('处理进程意外退出，请重试这首')

def process(bid,it,job,source,out):
    t=time.time();set_item(bid,it['id'],status='processing',message='提取谱面');keep=True
    try:
        result=scored(job,source,it['title'],it['url'])
        opt=result['options'];rec=dict(song=opt['title'],artist=opt['artist'],tempo=opt['tempo'],seconds=round(time.time()-t,1))
        if result['filename']:
            dif=result.get('difficulty') or {}
            # Each score goes into the folder of its teaching stage.
            folder=out/stage_folder(dif.get('stage'),dif.get('stage_name'));base=safe_name(f"{opt['title']} - {opt['artist']}" if opt['artist'] else opt['title'])
            with OUT_LOCK:  # two scores of the same song finishing together get two names
                folder.mkdir(parents=True,exist_ok=True);target=folder/f'{base}.pdf';n=2
                while target.exists():target=folder/f'{base} ({n}).pdf';n+=1
                shutil.copy2(job/result['filename'],target)
            extra={}
            if result.get('difficulty_doc'):
                doc=target.with_name(target.stem+' · 教学定位说明.pdf');shutil.copy2(job/result['difficulty_doc'],doc)
                extra=dict(difficulty_doc=str(doc.relative_to(out)),difficulty=dif['overall'],level=dif['level'],stars=dif['stars'],techniques=dif['techniques'],stage=dif.get('stage'),stage_name=dif.get('stage_name'),focus=dif.get('focus'))
            prev=it.get('previous')
            if prev:
                # remade: the old files go, and the old and new results are kept side by side
                new_files={target.resolve()}|({(out/extra['difficulty_doc']).resolve()} if extra.get('difficulty_doc') else set())
                for key in ('pdf','difficulty_doc'):
                    old_file=(out/prev[key]) if prev.get(key) else None
                    if old_file and old_file.exists() and old_file.resolve() not in new_files:old_file.unlink()
                extra.update(previous=None,remade=dict(old_pages=prev.get('pages'),old_measures=prev.get('measures')))
            keep=False;set_item(bid,it['id'],status='done',message='自动校验通过',pdf=str(target.relative_to(out)),pages=result['audit']['pages'],measures=result['audit']['measures'],**rec,**extra)
        else:
            reasons='；'.join(x['message'] for x in result['verification']['failures'][:3])
            fail(bid,it,'自动校验未通过：'+reasons,**rec)
    except engine.ScoreError as e:
        fail(bid,it,str(e),seconds=round(time.time()-t,1))
    except Exception as e:
        traceback.print_exc();fail(bid,it,f'处理出错：{e}',seconds=round(time.time()-t,1))
    finally:
        # Delete the video and all intermediate images right away; a failed score's video is kept.
        if keep:
            try:keep_video(bid,it['id'],job)
            except OSError:traceback.print_exc()
        shutil.rmtree(job,ignore_errors=True)
        with OUT_LOCK:
            write_summary(bid,out)
            if bid in BACKGROUND_CATALOG:STALE_CATALOG.add(bid)
            else:refresh_catalog(bid,out)

def refresh_catalog(bid,out):
    try:write_catalog(bid,out)
    except Exception:traceback.print_exc()  # the catalog is a convenience; never fail a score over it

def catalog_writer(bid,out,finished):
    while not finished.wait(CATALOG_EVERY):
        if bid in STALE_CATALOG:
            STALE_CATALOG.discard(bid)
            with OUT_LOCK:refresh_catalog(bid,out)

# Likely causes of a failed check, in words for the report.
CAUSES=[('没有终止线','视频可能只是歌曲片段，结尾缺谱'),('不是第 1 小节','视频可能从中间开始，开头的谱没拍到'),
        ('未找到完整的五线谱行','可能不是鼓谱视频，或谱面太小'),('识别为','小节号读得不一致，谱面可能太小或太模糊'),
        ('未找到小节线','谱面太小或被画面遮挡'),('裁切线穿过符号','相邻谱行挨得太近，或谱行被画面边缘切掉'),
        ('登录验证','平台要求这个网络登录'),('下载失败','视频打不开或下载中断')]

def report(bid,out):
    """Write 完成报告.txt in plain words and show a Mac notification: the user
    learns how a batch went without opening the page."""
    state=load(bid);c=state.get('counts',{});items=state['items']
    done=[i for i in items if i['status']=='done'];failed=[i for i in items if i['status']=='failed'];left=c.get('pending',0)
    name=state.get('name') or state.get('url','');minutes=round((time.time()-state.get('run_started',time.time()))/60)
    head=f"生成 {len(done)} 份 PDF，{len(failed)} 个未通过，{c.get('skipped',0)} 个跳过"+(f"，还有 {left} 个未处理" if left else '')
    lines=['鼓谱工坊 · 完成报告','',f"来源：{name}",f"完成时间：{time.strftime('%Y-%m-%d %H:%M')}（这一轮用时约 {max(minutes,1)} 分钟）",f"结果：{head}"]+(['',f'已生成（{len(done)}）'] if done else [])
    for k,it in enumerate(done,1):
        lines.append(f"{k}. {it.get('song') or it['title']}"+(f" - {it['artist']}" if it.get('artist') else '')+(f" · ♩={it['tempo']}" if it.get('tempo') else '')+f" · {it.get('pages','?')} 页 {it.get('measures','?')} 小节"+(f" · 建议第 {it['stage']} 阶段（{it.get('stage_name','')}）" if it.get('stage') else '')+(f" · 难度 {it['difficulty']}/10" if it.get('difficulty') is not None else '')+f" · {it.get('pdf','')}")
    if failed:
        lines+=['',f'未通过（{len(failed)}）：没有输出 PDF，以免给出错谱']
        for k,it in enumerate(failed,1):
            why=it.get('message','');cause=next((v for key,v in CAUSES if key in why),'')
            lines+=[f"{k}. {it['title'][:60]}",f"   原因：{why}"]+([f"   可能是：{cause}"] if cause else [])+[f"   链接：{it['url']}"]
    if c.get('skipped'):lines+=['',f"跳过（{c['skipped']}）：标题不含“鼓谱”或“drum”，详见汇总表"]
    lines+=['',f"PDF 按教学阶段放在各个“第 N 阶段”文件夹里；曲库目录.pdf 按阶段和难度从易到难列出全部曲目。",f"位置：{out}"]
    (out/'完成报告.txt').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    update(bid,report='完成报告.txt')
    notify(f'{name[:30]} 做完了',head)

def notify(title,text):
    q=lambda t:str(t).replace('\\','').replace('"',"'")
    try:subprocess.Popen(['/usr/bin/osascript','-e',f'display notification "{q(text)}" with title "鼓谱工坊" subtitle "{q(title)}" sound name "Glass"'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    except OSError:pass

def stage_folder(stage,name):
    return f'第{stage}阶段 {name}' if stage else '未定级'

def catalog_rows(state):
    """Generated scores in teaching order: stage, then difficulty, then title."""
    done=[it for it in state['items'] if it['status']=='done' and it.get('pdf')]
    return sorted(done,key=lambda it:(it.get('stage') or 99,it.get('difficulty') if it.get('difficulty') is not None else 99,it.get('song') or it['title']))

def write_catalog(bid,out):
    """曲库目录: the whole collection ordered from easiest to hardest, grouped by
    stage, as a table and a PDF a teacher can browse; rewritten after every score."""
    import difficulty
    for folder in [f for f in Path(out).iterdir() if f.is_dir()] if Path(out).is_dir() else []:
        if (folder.name=='未定级' or folder.name.startswith('第')) and not any(folder.iterdir()):folder.rmdir()  # emptied by a remake
    state=load(bid);rows=catalog_rows(state)
    if not rows:return
    with open(out/'曲库目录.csv','w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f);w.writerow(['序号','教学阶段','难度','歌曲名','艺人','速度','本曲重点','技巧','页数','PDF 文件','教学定位说明','视频链接'])
        for i,it in enumerate(rows,1):
            w.writerow([i,f"第 {it['stage']} 阶段 {it.get('stage_name','')}" if it.get('stage') else '未定级',it.get('difficulty',''),it.get('song') or it['title'],it.get('artist',''),it.get('tempo',''),
                        '；'.join(it.get('focus') or []),'、'.join(it.get('techniques') or []),it.get('pages',''),it.get('pdf',''),it.get('difficulty_doc',''),it['url']])
    from reportlab.lib.pagesizes import A4,landscape
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle
    from reportlab.lib.styles import ParagraphStyle
    pdfmetrics.registerFont(TTFont('ScoreChinese',engine.FONT,subfontIndex=0))
    st=lambda size,**kw:ParagraphStyle('s',**{'fontName':'ScoreChinese','fontSize':size,'leading':size*1.45,'wordWrap':'CJK',**kw})
    H1,H2,SMALL,CELL=st(17),st(12.5,spaceBefore=10,spaceAfter=3),st(8.3,textColor=colors.HexColor('#666666')),st(8.4)
    esc=lambda t:str(t).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('♩','')
    doc=SimpleDocTemplate(str(out/'曲库目录.pdf'),pagesize=landscape(A4),leftMargin=12*mm,rightMargin=12*mm,topMargin=12*mm,bottomMargin=12*mm,title=f"{state.get('name','')} 曲库目录")
    counts=collections.Counter(it.get('stage') for it in rows)
    story=[Paragraph(esc(f"{state.get('name') or '批量'} · 曲库目录"),H1),
           Paragraph(esc(f"共 {len(rows)} 首，按教学阶段从低到高、同一阶段内按难度从易到难排列。"+'；'.join(f"第 {k} 阶段 {v} 首" for k,v in sorted((k,v) for k,v in counts.items() if k))+(f"；未定级 {counts[None]} 首" if counts.get(None) else '')+f"。更新于 {time.strftime('%Y-%m-%d %H:%M')}。"),SMALL)]
    n=0
    for stage in sorted({it.get('stage') or 99 for it in rows}):
        group=[it for it in rows if (it.get('stage') or 99)==stage]
        title=f"第 {stage} 阶段 · {difficulty.STAGES[stage]}" if stage!=99 else '未定级'
        story.append(Paragraph(esc(f'{title}（{len(group)} 首）'),H2))
        if stage!=99:story.append(Paragraph(esc(difficulty.STAGE_TEXT[stage]),SMALL))
        table=[[Paragraph(x,CELL) for x in ('序号','歌曲','速度','难度','本曲重点','页数','文件（在“'+(stage_folder(stage,difficulty.STAGES.get(stage)) if stage!=99 else '未定级')+'”文件夹）')]]
        for it in group:
            n+=1
            table.append([Paragraph(str(n),CELL),Paragraph(esc((it.get('song') or it['title'])+(' - '+it['artist'] if it.get('artist') else '')),CELL),Paragraph(esc(it.get('tempo') or '—'),CELL),
                          Paragraph(esc(it.get('difficulty','—')),CELL),Paragraph(esc('；'.join(it.get('focus') or []) or '—'),CELL),Paragraph(esc(it.get('pages','')),CELL),Paragraph(esc(Path(it['pdf']).name),CELL)])
        t=Table(table,colWidths=[12*mm,62*mm,14*mm,13*mm,95*mm,11*mm,66*mm],repeatRows=1)
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef1ed')),('VALIGN',(0,0),(-1,-1),'TOP'),('GRID',(0,0),(-1,-1),.35,colors.HexColor('#cccccc'))]))
        story.append(t)
    story+=[Spacer(1,6),Paragraph('阶段为鼓谱工坊自定的教学阶梯（每份“教学定位说明”末尾有完整标准），不对应任何考级标准。',SMALL)]
    doc.build(story)
    update(bid,catalog='曲库目录.pdf')

def organize(bid):
    """Move scores generated before stage folders existed into their stage folder."""
    with LOCK:
        state=load(bid);out=Path(state.get('output_dir') or '')
        if not out.is_dir():return
        for it in state['items']:
            if it['status']!='done' or not it.get('pdf') or '/' in it['pdf']:continue
            folder=out/stage_folder(it.get('stage'),it.get('stage_name'));folder.mkdir(exist_ok=True)
            for key in ('pdf','difficulty_doc'):
                if it.get(key) and (out/it[key]).exists():shutil.move(str(out/it[key]),str(folder/it[key]));it[key]=f'{folder.name}/{it[key]}'
        save(state)
    write_summary(bid,out);write_catalog(bid,out)

def write_summary(bid,out):
    state=load(bid);label={'done':'已生成','failed':'未通过','skipped':'跳过','pending':'待处理','downloading':'下载中','downloaded':'已下载','processing':'处理中'}
    with open(out/'汇总.csv','w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f);w.writerow(['序号','视频标题','状态','歌曲名','艺人','速度','页数','小节','教学阶段','本曲重点','难度','技巧','PDF 文件','教学定位说明','说明','视频链接'])
        for i,it in enumerate(state['items'],1):w.writerow([i,it['title'],label.get(it['status'],it['status']),it.get('song',''),it.get('artist',''),it.get('tempo',''),it.get('pages',''),it.get('measures',''),(f"第 {it['stage']} 阶段 {it.get('stage_name','')}" if it.get('stage') else ''),'；'.join(it.get('focus') or []),it.get('difficulty',''),'、'.join(it.get('techniques') or []),it.get('pdf',''),it.get('difficulty_doc',''),it.get('message',''),it['url']])
