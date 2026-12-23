"""Bilibili QR sign-in: the session is read from the confirmed login, kept private,
and sent with Bilibili requests."""
import json, os, stat, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import batch, bili_login

class BiliLoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();root=Path(self.tmp.name)
        self.patches=[patch.object(bili_login,'ACCOUNT',root/'bili-account.json'),patch.object(bili_login,'QR',root/'qr.png')]
        for p in self.patches:p.start()
    def tearDown(self):
        for p in self.patches:p.stop()
        self.tmp.cleanup()

    def test_session_is_read_from_the_redirect_and_kept_private(self):
        url='https://passport.biligame.com/x/passport-login/web/crossDomain?DedeUserID=42&DedeUserID__ckMd5=ab&Expires=1&SESSDATA=s%2C1%2Cx&bili_jct=j&gourl=https%3A%2F%2Fwww.bilibili.com'
        values=bili_login.from_redirect(url)
        self.assertEqual(values,{'SESSDATA':'s,1,x','bili_jct':'j','DedeUserID':'42','DedeUserID__ckMd5':'ab'})
        self.assertFalse(bili_login.status()['signed_in']);self.assertEqual(bili_login.cookie(),'')
        bili_login.save_account(dict(values,name='某人'))
        self.assertEqual(stat.S_IMODE(os.stat(bili_login.ACCOUNT).st_mode),0o600)
        self.assertTrue(bili_login.status()['signed_in']);self.assertEqual(bili_login.status()['name'],'某人')
        self.assertEqual(bili_login.cookie(),'SESSDATA=s,1,x; bili_jct=j; DedeUserID=42; DedeUserID__ckMd5=ab')
        bili_login.logout();self.assertFalse(bili_login.status()['signed_in'])

    def test_session_is_read_from_set_cookie_headers(self):
        head='HTTP/2 200\r\nset-cookie: SESSDATA=s%2C9; Path=/; Domain=bilibili.com; HttpOnly\r\nSet-Cookie: bili_jct=jj; Path=/\r\nset-cookie: sid=zz; Path=/\r\ncontent-type: application/json'
        self.assertEqual(bili_login.set_cookies(head),{'SESSDATA':'s%2C9','bili_jct':'jj'})
        out='HTTP/1.1 200 Connection established\n\n'+head.replace('\r\n','\n')+'\n\n{"code":0,"data":{"code":0,"url":""}}'  # as text mode reads it, behind the proxy
        with patch.object(bili_login.subprocess,'run',lambda *a,**k:type('R',(),dict(stdout=out))()):
            data,cookies=bili_login._get('https://passport.bilibili.com/x',True)
        self.assertEqual(data['data']['code'],0);self.assertEqual(cookies['bili_jct'],'jj')

    def test_requests_carry_the_account_session(self):
        bili_login.save_account({'SESSDATA':'abc','DedeUserID':'7'})
        answers={'finger/spi':'{"data":{"b_3":"B3","b_4":"B4"}}','web-interface/nav':'{"data":{"wbi_img":{"img_url":"https://x/'+'a'*32+'.png","sub_url":"https://x/'+'b'*32+'.png"}}}'}
        def fake_run(cmd,**kw):
            body=next(v for k,v in answers.items() if k in cmd[-1]);return type('R',(),dict(stdout=body+'\n200'))()
        c=batch.Bili()
        with patch.object(batch.subprocess,'run',fake_run),patch.object(batch.time,'sleep',lambda t:None):c.login()
        self.assertIn('buvid3=B3',c.cookie);self.assertIn('SESSDATA=abc',c.cookie);self.assertIn('DedeUserID=7',c.cookie)

    def test_qr_code_is_drawn(self):
        if sys.platform!='darwin':self.skipTest('Core Image is macOS only')
        from PIL import Image
        p=bili_login.draw_qr('https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=x')
        im=Image.open(p);self.assertGreater(im.size[0],200);self.assertEqual(im.getpixel((2,2)),(255,255,255))

if __name__=='__main__':unittest.main()
