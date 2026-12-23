import csv, json, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import batch, engine

class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();root=Path(self.tmp.name)
        self.patches=[patch.object(batch.youtube_login,'COOKIES',root/'yt-cookies.txt'),patch.object(batch.youtube_login,'PROFILE',root/'yt-profile'),patch.object(batch,'BATCHES',root/'batches'),patch.object(batch,'OUTPUT',root/'out'),patch.object(batch,'start',lambda bid:None),patch.object(batch,'start_pool',lambda:None)]
        for p in self.patches:p.start()
        batch.BATCHES.mkdir(parents=True)
    def tearDown(self):
        for p in self.patches:p.stop()
        self.tmp.cleanup()
    def make(self,items,**extra):
        bid='abcdef0123456789';(batch.BATCHES/bid).mkdir()
        state=dict(id=bid,platform='bilibili',key='1',url='u',name='',status='running',message='',items=[],created=0,limit=None,only_scores=True,output_dir='');state.update(extra)
        batch.save(state);batch.add_items(bid,'测试博主',items);return bid

    def test_sources_are_recognised(self):
        self.assertEqual(batch.resolve_source('https://space.bilibili.com/12345678/video')['key'],'12345678')
        self.assertEqual(batch.resolve_source('UID:12345678')['platform'],'bilibili')
        self.assertEqual(batch.resolve_source('https://www.youtube.com/@drums')['url'],'https://www.youtube.com/@drums/videos')
        self.assertEqual(batch.resolve_source('https://www.youtube.com/watch?v=abc')['platform'],'links')
        with self.assertRaisesRegex(engine.ScoreError,'登录'):batch.resolve_source('https://www.douyin.com/user/MS4wLjABAAAAxyz')
        with self.assertRaisesRegex(engine.ScoreError,'登录'):batch.resolve_source('https://www.xiaohongshu.com/user/profile/6256973e')
        with self.assertRaises(engine.ScoreError):batch.resolve_source('随便写的文字')

    def test_only_score_videos_are_queued_and_duplicates_ignored(self):
        bid=self.make([dict(id='a',title='河北墨麒麟【万能青年旅店】动态鼓谱',url='x'),dict(id='b',title='日常 vlog',url='y')])
        batch.add_items(bid,'测试博主',[dict(id='a',title='重复',url='x')])
        st=batch.load(bid);self.assertEqual([i['status'] for i in st['items']],['pending','skipped']);self.assertEqual(st['total'],2)
        self.assertTrue(st['output_dir'].endswith('测试博主'))

    def test_limit_counts_this_run_and_waits_while_listing(self):
        bid=self.make([dict(id=str(i),title=f'{i} 鼓谱',url='x') for i in range(3)],limit=2)
        taken=set();first=batch.next_pending(bid,taken);taken.add(first['id']);second=batch.next_pending(bid,taken);taken.add(second['id'])
        self.assertIsNone(batch.next_pending(bid,taken))
        bid2='bbbbbbbbbbbbbbbb';(batch.BATCHES/bid2).mkdir();batch.save(dict(id=bid2,items=[],limit=None))
        listing=threading.Event();self.assertEqual(batch.next_pending(bid2,set(),listing),'wait');listing.set();self.assertIsNone(batch.next_pending(bid2,set(),listing))

    def test_during_a_run_the_catalog_is_redrawn_in_the_background(self):
        bid=self.make([dict(id='v1',title='歌 鼓谱',url='https://www.bilibili.com/video/BV1/')]);st=batch.load(bid);out=Path(st['output_dir']);out.mkdir(parents=True)
        job=batch.bpath(bid)/'work'/'v1';job.mkdir(parents=True);(job/'s.pdf').write_bytes(b'%PDF')
        result=dict(filename='s.pdf',options=dict(title='歌',artist='',tempo=''),verification=dict(passed=True,failures=[]),audit=dict(pages=1,measures=8))
        drawn=[]
        with patch.object(batch,'BACKGROUND_CATALOG',{bid}),patch.object(batch,'STALE_CATALOG',set()),patch.object(batch,'write_catalog',lambda b,o:drawn.append(b)),patch.object(batch,'CATALOG_EVERY',.05):
            with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=result):batch.process(bid,batch.load(bid)['items'][0],job,job/'s.pdf',out)
            self.assertEqual(drawn,[]);self.assertIn(bid,batch.STALE_CATALOG)  # not after each score
            done=threading.Event();t=threading.Thread(target=batch.catalog_writer,args=(bid,out,done));t.start();time.sleep(.2);done.set();t.join()
            self.assertEqual(drawn,[bid]);self.assertNotIn(bid,batch.STALE_CATALOG)  # once, in the background
    def test_each_video_is_deleted_after_its_pdf_is_saved(self):
        bid=self.make([dict(id='v1',title='歌 鼓谱',url='https://www.bilibili.com/video/BV1/')]);st=batch.load(bid);out=Path(st['output_dir']);out.mkdir(parents=True)
        job=batch.bpath(bid)/'work'/'v1';(job/'frames').mkdir(parents=True);(job/'source.mp4').write_bytes(b'video');(job/'s.pdf').write_bytes(b'%PDF')
        result=dict(filename='s.pdf',options=dict(title='歌',artist='乐队',tempo='120'),verification=dict(passed=True,failures=[]),audit=dict(pages=2,measures=40))
        with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=result):batch.process(bid,batch.load(bid)['items'][0],job,job/'source.mp4',out)
        self.assertFalse(job.exists());self.assertEqual((out/'未定级'/'歌 - 乐队.pdf').read_bytes(),b'%PDF')
        it=batch.load(bid)['items'][0];self.assertEqual((it['status'],it['pages'],it['song'],it['artist'],it['tempo']),('done',2,'歌','乐队','120'))
        rows=list(csv.reader((out/'汇总.csv').read_text(encoding='utf-8-sig').splitlines()));self.assertEqual(rows[1][2],'已生成');self.assertEqual(rows[1][rows[0].index('PDF 文件')],'未定级/歌 - 乐队.pdf')

    def test_failed_verification_writes_no_pdf_and_still_deletes_video(self):
        bid=self.make([dict(id='v1',title='歌 鼓谱',url='u')]);out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True)
        job=batch.bpath(bid)/'work'/'v1';job.mkdir(parents=True);(job/'source.mp4').write_bytes(b'video')
        result=dict(filename=None,options=dict(title='歌',artist='',tempo=''),verification=dict(passed=False,failures=[dict(message='最后一行没有终止线')]),audit=None)
        with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=result):batch.process(bid,batch.load(bid)['items'][0],job,job/'source.mp4',out)
        it=batch.load(bid)['items'][0];self.assertEqual(it['status'],'failed');self.assertIn('终止线',it['message']);self.assertFalse(job.exists());self.assertFalse(list(out.rglob('*.pdf')))

    def test_same_song_twice_gets_a_distinct_file(self):
        bid=self.make([dict(id='v1',title='a 鼓谱',url='u'),dict(id='v2',title='b 鼓谱',url='u')]);out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True)
        for vid in ['v1','v2']:
            job=batch.bpath(bid)/'work'/vid;job.mkdir(parents=True);(job/'s.pdf').write_bytes(vid.encode())
            result=dict(filename='s.pdf',options=dict(title='同名',artist='',tempo=''),verification=dict(passed=True,failures=[]),audit=dict(pages=1,measures=8))
            it=next(i for i in batch.load(bid)['items'] if i['id']==vid)
            with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=result):batch.process(bid,it,job,job/'s.pdf',out)
        self.assertEqual(sorted(p.name for p in (out/'未定级').glob('*.pdf')),['同名 (2).pdf','同名.pdf'])

    def test_retry_requeues_failed_videos_and_restarts(self):
        bid=self.make([dict(id='v1',title='a 鼓谱',url='u'),dict(id='v2',title='b 鼓谱',url='u')])
        st=batch.load(bid);st['items'][0].update(status='failed',message='x');st['items'][1]['status']='done';st['status']='paused';batch.save(st);started=[]
        with patch.object(batch,'start',lambda b:started.append(b)):state=batch.control(bid,'retry')
        self.assertEqual([i['status'] for i in state['items']],['pending','done']);self.assertEqual(state['status'],'queued');self.assertEqual(started,[bid])
    def test_pause_and_cookie_switch(self):
        bid=self.make([dict(id='v1',title='a 鼓谱',url='u')]);ev=threading.Event();batch.WORKERS[bid]=ev
        try:
            self.assertEqual(batch.control(bid,'pause')['status'],'paused');self.assertTrue(ev.is_set())
            self.assertTrue(batch.control(bid,'cookies-on')['use_browser_cookies']);self.assertFalse(batch.control(bid,'cookies-off')['use_browser_cookies'])
        finally:batch.WORKERS.pop(bid,None)
    def test_interrupted_items_resume_as_pending(self):
        bid=self.make([dict(id='v1',title='a 鼓谱',url='u'),dict(id='v2',title='b 鼓谱',url='u')])
        st=batch.load(bid);st['items'][0]['status']='processing';st['items'][1]['status']='done';st['status']='running';batch.save(st)
        started=[]
        with patch.object(batch,'start',lambda b:started.append(b)):batch.resume_all()
        st=batch.load(bid);self.assertEqual([i['status'] for i in st['items']],['pending','done']);self.assertEqual(started,[bid])

    def test_rate_limit_waits_then_succeeds(self):
        client=batch.Bili();client.cookie='x';client.key='k'*32;answers=[('{"code":-412}','412')]*8+[('{"code":0,"data":{"n":1}}','200')];slept=[];clock=[0.0]
        def fake_sleep(s):slept.append(s);clock[0]+=s
        with patch.object(client,'_get',side_effect=lambda *a:answers.pop(0)),patch.object(batch.time,'sleep',fake_sleep),patch.object(batch.time,'time',lambda:clock[0]),patch.object(client,'login',lambda force=False:None):
            self.assertEqual(client.json('https://api.bilibili.com/x')['data'],{'n':1})
        self.assertGreaterEqual(sum(slept),15+30+60+120+240+600*3)  # kept waiting through 8 refusals, then succeeded
    def test_refused_endpoint_falls_back_to_an_alternative_without_waiting(self):
        client=batch.Bili();client.cookie='x';client.key='k'*32;calls=[];slept=[]
        def get(url,ref):calls.append(url);return ('{"code":-412}','412') if url.endswith('/a') else ('{"code":0,"data":{"n":2}}','200')
        with patch.object(client,'_get',side_effect=get),patch.object(batch.time,'sleep',lambda s:slept.append(s)):
            self.assertEqual(client.json('https://api.bilibili.com/a',alternatives=[lambda:'https://api.bilibili.com/b'])['data'],{'n':2})
        self.assertEqual(calls,['https://api.bilibili.com/a','https://api.bilibili.com/b']);self.assertEqual(slept,[])
    def test_pause_interrupts_a_rate_limit_wait(self):
        client=batch.Bili(stopped=lambda:True);client.cookie='x';client.key='k'*32
        with patch.object(client,'_get',return_value=('{"code":-412}','412')),patch.object(batch.time,'sleep',lambda s:None),patch.object(client,'login',lambda force=False:None):
            with self.assertRaisesRegex(engine.ScoreError,'已暂停'):client.json('https://api.bilibili.com/x')

    def test_youtube_sign_in_check_tries_other_clients_then_waits(self):
        from types import SimpleNamespace as R
        bot=R(returncode=1,stdout='',stderr="ERROR: Sign in to confirm you're not a bot")
        answers=[bot]*len(batch.YT_CLIENTS)+[bot,R(returncode=0,stdout='ok',stderr='')];calls=[];slept=[];clock=[0.0];notes=[]
        def run(cmd,**k):calls.append(cmd);return answers.pop(0)
        def fake_sleep(s):slept.append(s);clock[0]+=s
        with patch.object(batch.subprocess,'run',run),patch.object(batch.time,'sleep',fake_sleep),patch.object(batch.time,'time',lambda:clock[0]):
            self.assertEqual(batch.run_ytdlp(['url'],notify=notes.append).stdout,'ok')
        self.assertIn('youtube:player_client=tv_simply,tv',calls[1]);self.assertGreaterEqual(sum(slept),30)
        self.assertEqual(len(notes),1);self.assertIn('登录验证',notes[0])
        # any other error is returned at once, without trying other clients
        with patch.object(batch.subprocess,'run',lambda cmd,**k:R(returncode=1,stdout='',stderr='Video unavailable')):
            self.assertEqual(batch.run_ytdlp(['url']).returncode,1)
    def test_pause_interrupts_a_youtube_wait(self):
        from types import SimpleNamespace as R
        with patch.object(batch.subprocess,'run',lambda cmd,**k:R(returncode=1,stdout='',stderr='not a bot')),patch.object(batch.time,'sleep',lambda s:None):
            with self.assertRaisesRegex(engine.ScoreError,'已暂停'):batch.run_ytdlp(['url'],stopped=lambda:True)

    def test_signing_in_while_waiting_switches_to_the_saved_login(self):
        from types import SimpleNamespace as R
        bot=R(returncode=1,stdout='',stderr='not a bot');calls=[]
        def run(cmd,**k):
            calls.append(cmd)
            if '--cookies' in cmd:return R(returncode=0,stdout='ok',stderr='')
            batch.youtube_login.write_cookies([dict(domain='.youtube.com',name='SID',value='v',path='/',secure=True,expires=-1,session=True)]);return bot
        with patch.object(batch.subprocess,'run',run),patch.object(batch.time,'sleep',lambda s:None):
            self.assertEqual(batch.run_ytdlp(['url']).stdout,'ok')
        self.assertIn(str(batch.youtube_login.COOKIES),calls[-1]);self.assertEqual(batch.ytdlp_auth({}),['--cookies',str(batch.youtube_login.COOKIES)])
    def test_cookie_export_keeps_only_youtube_and_google(self):
        yl=batch.youtube_login;self.assertFalse(yl.signed_in())
        yl.write_cookies([dict(domain='.youtube.com',name='VISITOR_INFO1_LIVE',value='a',path='/',secure=True,expires=1900000000),dict(domain='.example.com',name='SID',value='x',path='/',expires=-1,session=True)])
        self.assertFalse(yl.signed_in());self.assertNotIn('example',yl.COOKIES.read_text())
        self.assertEqual(oct(yl.COOKIES.stat().st_mode&0o777),'0o600')
        yl.write_cookies([dict(domain='.google.com',name='__Secure-3PSID',value='s',path='/',secure=True,expires=1900000000)]);self.assertTrue(yl.signed_in())
        import http.cookiejar;jar=http.cookiejar.MozillaCookieJar(str(yl.COOKIES));jar.load();self.assertEqual([c.name for c in jar],['__Secure-3PSID'])

    def test_pasted_links_from_any_site_become_one_batch(self):
        text="""7.43 复制打开抖音，看看【某某的作品】 https://v.douyin.com/abc123/ 
        小红书 http://xhslink.com/a/xyz， 复制本条信息
        https://www.kuaishou.com/short-video/3xexample000000
        https://v.douyin.com/abc123/"""
        src=batch.resolve_source(text)
        self.assertEqual(src['platform'],'links');self.assertEqual(src['links'],['https://v.douyin.com/abc123/','http://xhslink.com/a/xyz','https://www.kuaishou.com/short-video/3xexample000000'])
        self.assertEqual(batch.resolve_source(text)['key'],src['key'])  # same list, same batch: resumes instead of duplicating
        state=batch.create(text);self.assertEqual([i['status'] for i in state['items']],['pending']*3)  # no "鼓谱" title filter for chosen links
        self.assertTrue(state['output_dir'])
    def test_non_bilibili_links_download_through_the_page_player(self):
        job=Path(self.tmp.name)/'job';job.mkdir();item=dict(url='https://www.douyin.com/video/1',title='https://www.douyin.com/video/1')
        with patch.object(batch.webgrab,'fetch',return_value=(job/'source.mp4','海阔天空 动态鼓谱','https://www.douyin.com/video/1')) as f:
            self.assertEqual(batch.download(item,job,None),job/'source.mp4')
        f.assert_called_once();self.assertEqual(item['title'],'海阔天空 动态鼓谱')
    def test_stream_lists_are_read_sharpest_first(self):
        wg=batch.webgrab
        detail={'aweme_detail':{'video':{'bit_rate':[{'play_addr':{'width':576,'height':1024,'url_list':['low']}},{'play_addr':{'width':1080,'height':1920,'url_list':['high','high2','high3']}}],'play_addr':{'url_list':['default']}}}}
        self.assertEqual(wg.douyin_streams(detail),['high','high2','low','default'])
        state='window.__INITIAL_STATE__={"note":{"video":{"media":{"stream":{"h264":[{"masterUrl":"http://a/720.mp4","backupUrls":["http://b/720.mp4"],"width":720,"height":1280},{"masterUrl":"http://a/1080.mp4","backupUrls":[],"width":1080,"height":1920}]}}},"x":undefined}}'
        self.assertEqual(wg.state_streams(state),['http://a/1080.mp4','http://a/720.mp4','http://b/720.mp4'])
        self.assertEqual(wg.strip_range('https://x/videoplayback?id=1&range=0-1000&rn=3'),'https://x/videoplayback?id=1')
        self.assertEqual(wg.first_url('复制打开抖音 https://v.douyin.com/abc/ 看看'),'https://v.douyin.com/abc/')

    def test_finished_batch_writes_a_plain_report_and_notifies(self):
        bid=self.make([dict(id='a',title='我的姑娘 动态鼓谱',url='https://x/a'),dict(id='b',title='深深 动态鼓谱',url='https://x/b'),dict(id='c',title='日常 vlog',url='https://x/c')])
        batch.set_item(bid,'a',status='done',song='我的姑娘',artist='杨小壮',tempo='110',pages=2,measures=74,pdf='我的姑娘 - 杨小壮.pdf')
        batch.set_item(bid,'b',status='failed',message='自动校验未通过：最后一行没有终止线，视频结尾可能缺谱')
        out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True)
        with patch.object(batch,'notify') as n:batch.report(bid,out)
        text=(out/'完成报告.txt').read_text()
        self.assertIn('生成 1 份 PDF，1 个未通过，1 个跳过',text);self.assertIn('我的姑娘 - 杨小壮 · ♩=110 · 2 页 74 小节',text)
        self.assertIn('可能是：视频可能只是歌曲片段',text);self.assertIn('https://x/b',text)
        n.assert_called_once();self.assertIn('生成 1 份 PDF',n.call_args[0][1])
        self.assertEqual(batch.load(bid)['report'],'完成报告.txt')

    def test_scores_are_filed_by_stage_and_listed_easiest_first(self):
        bid=self.make([dict(id=v,title=f'{v} 鼓谱',url='u') for v in ('a','b','c')]);out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True)
        songs={'a':('难歌',6,'进阶律动',6.2),'b':('易歌',2,'八分音符变化',2.1),'c':('中歌',2,'八分音符变化',3.4)}
        for vid,(song,stage,name,score) in songs.items():
            job=batch.bpath(bid)/'work'/vid;job.mkdir(parents=True);(job/'s.pdf').write_bytes(b'%PDF');(job/'d.pdf').write_bytes(b'%PDF')
            dif=dict(overall=score,level='',stars='',techniques=[],stage=stage,stage_name=name,focus=['重点'])
            result=dict(filename='s.pdf',difficulty_doc='d.pdf',difficulty=dif,options=dict(title=song,artist='',tempo='100'),verification=dict(passed=True,failures=[]),audit=dict(pages=1,measures=8))
            it=next(i for i in batch.load(bid)['items'] if i['id']==vid)
            with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=result):batch.process(bid,it,job,job/'s.pdf',out)
        self.assertTrue((out/'第2阶段 八分音符变化'/'易歌.pdf').exists());self.assertTrue((out/'第6阶段 进阶律动'/'难歌 · 教学定位说明.pdf').exists())
        rows=list(csv.reader((out/'曲库目录.csv').read_text(encoding='utf-8-sig').splitlines()))
        self.assertEqual([r[3] for r in rows[1:]],['易歌','中歌','难歌'])  # stage, then difficulty
        self.assertTrue((out/'曲库目录.pdf').read_bytes().startswith(b'%PDF'));self.assertEqual(batch.load(bid)['catalog'],'曲库目录.pdf')
    def test_older_scores_are_moved_into_stage_folders(self):
        bid=self.make([dict(id='a',title='a 鼓谱',url='u')]);out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True)
        (out/'旧歌.pdf').write_bytes(b'%PDF');(out/'旧歌 · 教学定位说明.pdf').write_bytes(b'%PDF')
        batch.set_item(bid,'a',status='done',pdf='旧歌.pdf',difficulty_doc='旧歌 · 教学定位说明.pdf',song='旧歌',stage=3,stage_name='十六分音符入门',difficulty=4.0)
        batch.organize(bid)
        it=batch.load(bid)['items'][0];self.assertEqual(it['pdf'],'第3阶段 十六分音符入门/旧歌.pdf')
        self.assertTrue((out/it['pdf']).exists());self.assertTrue((out/it['difficulty_doc']).exists());self.assertFalse((out/'旧歌.pdf').exists())

    def test_regrade_remakes_unrated_scores_and_keeps_old_ones_on_failure(self):
        bid=self.make([dict(id='a',title='a 鼓谱',url='u'),dict(id='b',title='b 鼓谱',url='u'),dict(id='c',title='c 鼓谱',url='u')],limit=None);out=Path(batch.load(bid)['output_dir']);(out/'未定级').mkdir(parents=True)
        for vid,song in (('a','甲'),('b','乙')):
            (out/'未定级'/f'{song}.pdf').write_bytes(b'old');batch.set_item(bid,vid,status='done',pdf=f'未定级/{song}.pdf',song=song,pages=2,measures=40)
        with patch.object(batch,'start') as started:batch.control(bid,'regrade')
        st=batch.load(bid);started.assert_called_once()
        self.assertEqual([i['status'] for i in st['items']],['pending','pending','pending']);self.assertEqual(st['limit'],2)
        ok=dict(filename='s.pdf',difficulty_doc='d.pdf',difficulty=dict(overall=3.0,level='',stars='',techniques=[],stage=3,stage_name='十六分音符入门',focus=[]),
                options=dict(title='甲',artist='',tempo='100'),verification=dict(passed=True,failures=[]),audit=dict(pages=2,measures=40))
        bad=dict(filename=None,options=dict(title='乙',artist='',tempo=''),verification=dict(passed=False,failures=[dict(message='最后一行没有终止线')]),audit=None)
        for vid,result in (('a',ok),('b',bad)):
            job=batch.bpath(bid)/'work'/vid;job.mkdir(parents=True);(job/'s.pdf').write_bytes(b'%PDF');(job/'d.pdf').write_bytes(b'%PDF')
            it=next(i for i in batch.load(bid)['items'] if i['id']==vid)
            with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=result):batch.process(bid,it,job,job/'s.pdf',out)
        a,b,c=batch.load(bid)['items']
        self.assertEqual((a['status'],a['stage'],a['pdf']),('done',3,'第3阶段 十六分音符入门/甲.pdf'));self.assertFalse((out/'未定级'/'甲.pdf').exists())
        self.assertEqual(a['remade'],dict(old_pages=2,old_measures=40))
        self.assertEqual((b['status'],b['pdf']),('done','未定级/乙.pdf'));self.assertTrue((out/'未定级'/'乙.pdf').exists());self.assertIn('保留原来的 PDF',b['message'])
        self.assertEqual(c['status'],'pending')

    def test_a_limited_run_stops_the_list_reader_too(self):
        bid=self.make([dict(id=v,title=f'{v} 鼓谱',url='https://www.bilibili.com/video/BV1/') for v in 'abc'],limit=1)
        out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True);batch.update(bid,status='running')
        stop=threading.Event();listing=threading.Event()  # the list is still being read
        def fake_process(bid_,it,job,source,out_):batch.set_item(bid_,it['id'],status='done',pdf='x.pdf')
        with patch.object(batch,'download',return_value=Path('x')),patch.object(batch,'process',fake_process),patch.object(batch,'report'):
            batch.work(bid,stop,None,out,listing)
        st=batch.load(bid)
        self.assertTrue(stop.is_set());self.assertEqual(st['status'],'paused');self.assertEqual(st['counts'],{'done':1,'pending':2})

    def test_listing_resumes_from_the_page_reached(self):
        asked=[]
        class Client:
            def signed(self,base,params):return params['pn']
            def json(self,pn,referer,resign=None):
                asked.append(pn);vl=[dict(bvid=f'BV{pn:02d}{i:08d}',title=f'{pn}-{i}',author='UP') for i in range(50 if pn<4 else 10)]
                return dict(code=0,data=dict(page=dict(count=160),list=dict(vlist=vl)))
        name,items=batch.list_bilibili(1,Client(),lambda m:None,start_page=3)
        self.assertEqual(asked,[3,4,1]);self.assertEqual(name,'UP');self.assertEqual(len(items),50+10+50)
        asked.clear();batch.list_bilibili(1,Client(),lambda m:None);self.assertEqual(asked,[1,2,3,4])
    def test_scores_are_read_in_a_worker_process(self):
        pool=batch.concurrent.futures.ProcessPoolExecutor(1,mp_context=batch.multiprocessing.get_context('spawn'))
        try:
            with patch.object(batch,'POOL',pool):
                with self.assertRaises(engine.ScoreError):batch.scored(Path(self.tmp.name),Path(self.tmp.name)/'missing.mp4','t','u')  # the error crosses back
        finally:pool.shutdown()
    def test_ids_differing_only_in_case_keep_apart(self):
        bid=self.make([dict(id=v,title=f'{v} 鼓谱',url='https://www.bilibili.com/video/BV1/') for v in ('BV1ExampleAB','BV1ExampleAb')])
        self.assertNotEqual(batch.kept(bid,'BV1ExampleAB').name.lower(),batch.kept(bid,'BV1ExampleAb').name.lower())
        old=batch.bpath(bid)/'kept'/'BV1ExampleAB';old.mkdir(parents=True);(old/'source.mp4').write_bytes(b'v')
        job=Path(self.tmp.name)/'job';job.mkdir()
        self.assertIsNone(batch.reuse_video(bid,'BV1ExampleAb',job))  # an old shared folder: whose video is it? not reused
    def test_an_older_run_leaves_the_newer_runs_work_folder(self):
        bid=self.make([dict(id='a',title='a 鼓谱',url='https://www.bilibili.com/video/BV1/',status='done')])
        out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True);batch.update(bid,status='running')
        newer=batch.bpath(bid)/'work'/'b';newer.mkdir(parents=True);(newer/'source.mp4').write_bytes(b'v')
        listed=threading.Event();listed.set();old=threading.Event();old.set()
        with patch.dict(batch.WORKERS,{bid:threading.Event()}),patch.object(batch,'report'):batch.work(bid,old,None,out,listed)
        self.assertTrue((newer/'source.mp4').exists())  # paused, resumed: the newer run is downloading here
    def test_a_missing_720p_mp4_falls_back_to_the_720p_picture_stream(self):
        job=Path(self.tmp.name)/'job';job.mkdir();asked=[]
        class Client:
            def json(self,url,referer,alternatives=()):
                if 'pagelist' in url:return dict(code=0,data=[dict(cid=7)])
                if url=='dash':return dict(code=0,data=dict(dash=dict(video=[dict(id=32,height=480,codecs='avc1',baseUrl='https://a.bilivideo.com/480.m4s'),dict(id=64,height=720,codecs='avc1',baseUrl='https://a.bilivideo.com/720.m4s')])))
                return dict(code=0,data=dict(durl=[dict(url='https://a.bilivideo.com/720.mp4',size=10,length=1000)]))
            def signed(self,base,params):return 'dash'
        def download(job_,urls,expected,headers,progress):
            asked.append(urls[0])
            if urls[0].endswith('.mp4'):raise engine.ScoreError('404')
            return job_/'source.mp4'
        with patch.object(engine,'download_media',download):batch.download_bili(dict(url='https://www.bilibili.com/video/BV1234567890/',title='t'),job,Client())
        self.assertEqual(asked,['https://a.bilivideo.com/720.mp4','https://a.bilivideo.com/720.m4s'])  # never the 480p stream

    def test_downloads_and_processing_overlap_within_the_disk_limit(self):
        bid=self.make([dict(id=v,title=f'{v} 鼓谱',url='https://www.bilibili.com/video/BV1/') for v in [f'v{i:02d}' for i in range(3*(batch.DOWNLOADS+batch.PROCESSORS))]])
        out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True);batch.update(bid,status='running')
        active=[0];peak=[0];busy=[0];busy_peak=[0];disk=[0];disk_peak=[0];lock=threading.Lock()
        def fake_download(it,job,client,*a):
            with lock:active[0]+=1;disk[0]+=1;peak[0]=max(peak[0],active[0]);disk_peak[0]=max(disk_peak[0],disk[0])
            time.sleep(.15)
            with lock:active[0]-=1
            return Path('x')
        def fake_process(bid_,it,job,source,out_):
            with lock:busy[0]+=1;busy_peak[0]=max(busy_peak[0],busy[0])
            time.sleep(.2);batch.set_item(bid_,it['id'],status='done',pdf='x.pdf')
            with lock:busy[0]-=1;disk[0]-=1
        listed=threading.Event();listed.set()
        with patch.object(batch,'download',fake_download),patch.object(batch,'process',fake_process),patch.object(batch,'report'):
            batch.work(bid,threading.Event(),None,out,listed)
        self.assertEqual(peak[0],batch.DOWNLOADS);self.assertEqual(busy_peak[0],batch.PROCESSORS)
        self.assertLessEqual(disk_peak[0],batch.DOWNLOADS+batch.PROCESSORS)
        st=batch.load(bid);self.assertEqual(st['counts'],{'done':3*(batch.DOWNLOADS+batch.PROCESSORS)});self.assertTrue(all(i.get('finished') for i in st['items']))
        self.assertEqual(st['status'],'done')

    def test_refusals_pause_only_their_own_endpoint(self):
        client=batch.Bili();client.cookie='c';client.logged=1e12;clock=[0.0];sent=[]
        LIST='https://api.bilibili.com/x/space/wbi/arc/search?pn=4';PAGES='https://api.bilibili.com/x/player/pagelist?bvid=BV1'
        def fake_run(cmd,**kw):
            url=cmd[-1];sent.append((url,clock[0]))
            out='{"code":-412}\n412' if 'arc/search' in url and clock[0]<100 else '{"code":0,"data":{}}\n200'
            return type('R',(),dict(stdout=out))()
        def fake_sleep(t):clock[0]+=t
        key=batch.Bili.endpoint(LIST)
        with patch.object(batch.time,'sleep',fake_sleep),patch.object(batch.time,'time',lambda:clock[0]):
            client._refused(key);first=client.blocked[key]
            clock[0]+=1;client._refused(key)  # a second refusal in the same pause counts once
            self.assertEqual(client.blocked[key],first);self.assertEqual(client.strikes[key],1)
            self.assertEqual(client.slow[key],2.0);self.assertNotIn(batch.Bili.endpoint(PAGES),client.slow)  # only the list spaces out
            with patch.object(batch.subprocess,'run',fake_run):
                self.assertEqual(client.json(PAGES)['code'],0)  # the video endpoint is not held up
                self.assertLess(clock[0],first)
                self.assertEqual(client.json(LIST)['code'],0)
        self.assertEqual(client.strikes[key],0)
        self.assertTrue(all(t>=first for u,t in sent if 'arc/search' in u))  # nobody asked the list while paused

    def test_an_error_page_is_retried_not_fatal(self):
        client=batch.Bili();client.cookie='c';client.logged=1e12;clock=[0.0];answers=['<html>502 Bad Gateway</html>\n502','\n000','{"code":0,"data":{"list":{}}}\n200']
        def fake_run(cmd,**kw):return type('R',(),dict(stdout=answers.pop(0)))()
        with patch.object(batch.time,'sleep',lambda t:clock.__setitem__(0,clock[0]+t)),patch.object(batch.time,'time',lambda:clock[0]),patch.object(batch.subprocess,'run',fake_run),patch.object(client,'login'):
            self.assertEqual(client.json('https://api.bilibili.com/x/space/wbi/arc/search?pn=2')['code'],0)
        self.assertEqual(answers,[]);self.assertGreater(clock[0],15)  # waited, then asked again
    def test_empty_success_counts_as_a_refusal(self):
        self.assertTrue(batch.Bili.empty({'code':0}));self.assertTrue(batch.Bili.empty({'code':0,'data':{'v_voucher':'voucher_x'}}))
        self.assertFalse(batch.Bili.empty({'code':0,'data':[{'cid':1}]}));self.assertFalse(batch.Bili.empty({'code':-404,'message':'啥都木有'}))

    def test_a_stopped_run_does_not_mark_the_newer_run_paused(self):
        bid=self.make([dict(id='a',title='a 鼓谱',url='https://www.bilibili.com/video/BV1/',status='done')]);old=threading.Event()
        batch.update(bid,platform='bilibili',key='1');batch.set_item(bid,'a',status='done')
        def paused_and_resumed(*a,**k):
            # while the list waits, 暂停 then 继续: a newer run takes over
            old.set();batch.WORKERS[bid]=threading.Event();batch.update(bid,status='listing')
            raise engine.ScoreError('已暂停')
        try:
            batch.WORKERS[bid]=old
            with patch.object(batch,'list_bilibili',paused_and_resumed),patch.object(batch,'organize',lambda bid:None):batch.run(bid,old)
            self.assertEqual(batch.load(bid)['status'],'listing')
        finally:batch.WORKERS.pop(bid,None)

    def test_failed_video_is_kept_and_reused_on_retry(self):
        bid=self.make([dict(id='a',title='a 鼓谱',url='https://www.bilibili.com/video/BV1/')])
        out=Path(batch.load(bid)['output_dir']);out.mkdir(parents=True)
        job=batch.bpath(bid)/'work'/'a';job.mkdir(parents=True);(job/'source.mp4').write_bytes(b'video');(job/'source-info.json').write_text('{}')
        bad=dict(filename=None,options=dict(title='a',artist='',tempo=''),verification=dict(passed=False,failures=[dict(message='最后一行没有终止线')]),audit=None)
        it=batch.load(bid)['items'][0]
        with patch.object(engine,'detect_video',return_value=[]),patch.object(engine,'auto_finish',return_value=bad):batch.process(bid,it,job,job/'source.mp4',out)
        self.assertFalse(job.exists());self.assertEqual((batch.kept(bid,'a')/'source.mp4').read_bytes(),b'video')
        batch.control(bid,'retry');batch.update(bid,status='running')
        got=[]
        def fake_process(bid_,it_,job_,source,out_):got.append(source.read_bytes());batch.set_item(bid_,it_['id'],status='done',pdf='x.pdf')
        listed=threading.Event();listed.set()
        with patch.object(batch,'download',side_effect=AssertionError('downloaded again')),patch.object(batch,'process',fake_process),patch.object(batch,'report'):
            batch.work(bid,threading.Event(),None,out,listed)
        self.assertEqual(got,[b'video']);self.assertFalse(batch.kept(bid,'a').exists())

    def test_throttled_guest_login_waits_instead_of_failing(self):
        client=batch.Bili();answers=[('{"code":-412,"message":"请求被拦截"}','412'),('{"code":0,"data":{"b_3":"x","b_4":"y"}}','200'),
            ('{"code":0,"data":{"wbi_img":{"img_url":"https://i/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.png","sub_url":"https://i/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.png"}}}','200')]
        slept=[];clock=[0.0]
        def fake_sleep(t):slept.append(t);clock[0]+=t
        with patch.object(client,'_get',side_effect=lambda *a:answers.pop(0)),patch.object(batch.time,'sleep',fake_sleep),patch.object(batch.time,'time',lambda:clock[0]):
            client.login()
        self.assertTrue(client.cookie.startswith('buvid3=x'));self.assertEqual(len(client.key),32);self.assertGreaterEqual(sum(slept),15)

if __name__=='__main__':unittest.main()
