import json, os, tempfile, time, unittest
from playwright.sync_api import sync_playwright, expect
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from tools.mobile_app_server import start_app_server, stop_app_server
EDGE=Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
from modules.mobile_pairing import PairingStore
APP=Path(os.environ.get("EMS_APP_DIR", r"F:\TMP\EMS-app"))
from modules.family_contacts import Directory, Conflict, recipients
class TestDirectory(unittest.TestCase):
 def test_validation_persistence_and_revision(self):
  with tempfile.TemporaryDirectory() as td:
   d=Directory(Path(td)/"family.sqlite3");a=d.snapshot();x=d.change("POST",dict(revision=a["revision"],name="甲",email="valid@example.com",enabled=True));self.assertEqual(Directory(Path(td)/"family.sqlite3").snapshot(),x)
   with self.assertRaises(Conflict):d.change("PATCH",dict(revision=1,name="乙"),x["contacts"][0]["id"])
   for addr in ("bad","x@y","a..b@example.com"):
    with self.assertRaises(ValueError):d.change("POST",dict(revision=x["revision"],name="错",email=addr,enabled=True))
   y=d.change("PATCH",dict(revision=x["revision"],enabled=False),x["contacts"][0]["id"]);self.assertEqual(recipients(y["contacts"]),[])
   self.assertEqual(d.change("DELETE",dict(revision=y["revision"]),x["contacts"][0]["id"])["contacts"],[])
class TestContacts(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.server,self.thread=start_app_server("127.0.0.1",0,APP,Path(self.tmp.name)/"phones.sqlite3")
  self.addCleanup(stop_app_server,self.server,self.thread);self.base=self.server.url
 def req(self,path,method="GET",data=None,token=None,origin=True):
  h={"X-EMS-Client":"mobile","Origin":self.base[:-1]} if origin else {"X-EMS-Client":"mobile","Origin":"http://attacker.invalid"}
  if token:h["Cookie"]="ems_pair_v1="+token
  if data is not None:h["Content-Type"]="application/json"
  return urlopen(Request(self.base+"api/"+path,method=method,headers=h,data=json.dumps(data).encode() if data is not None else None),timeout=5)
 def test_auth_and_revision_crud(self):
  with self.assertRaises(HTTPError) as e:self.req("contacts")
  self.assertEqual(e.exception.code,401);self.server.pairings.issue();_,token=self.server.pairings.bind(self.server.pairings.code)
  with self.assertRaises(HTTPError) as e:self.req("contacts","POST",{},token,False)
  self.assertEqual(e.exception.code,403)
  with self.assertRaises(HTTPError) as e:self.req("contacts","POST",{},token)
  self.assertEqual(e.exception.code,400)
  a=json.load(self.req("contacts","POST",dict(revision=1,name="甲",email="valid@example.com",enabled=True),token));row=a["contacts"][0]
  with self.assertRaises(HTTPError) as e:self.req("contacts/"+row["id"],"PATCH",dict(revision=1,name="乙"),token)
  self.assertEqual(e.exception.code,409)
  with self.assertRaises(HTTPError) as e:self.req("contacts/"+row["id"],"PATCH",dict(revision=2,email="invalid"),token)
  self.assertEqual(e.exception.code,400)
  b=json.load(self.req("contacts/"+row["id"],"PATCH",dict(revision=2,enabled=False),token));self.assertFalse(b["contacts"][0]["enabled"])
  c=json.load(self.req("contacts/"+row["id"],"DELETE",dict(revision=3),token));self.assertEqual(c["contacts"],[])
  self.server.pairings.revoke_all()
  with self.assertRaises(HTTPError) as e:self.req("contacts",token=token)
  self.assertEqual(e.exception.code,401)
 @patch("modules.email_notifier.EmailNotifier.configured", return_value=__import__("modules.email_notifier",fromlist=["EmailNotifier"]).EmailNotifier(dict(server="smtp",port=465,user="u@example.com",password="fake")))
 @patch("modules.email_notifier.smtplib.SMTP_SSL")
 def test_mocked_test_acl_and_durable_results(self,smtp,_cfg):
  smtp.return_value.sendmail.return_value={};self.server.pairings.issue();_,token=self.server.pairings.bind(self.server.pairings.code)
  a=json.load(self.req("contacts","POST",dict(revision=1,name="开",email="on@example.com",enabled=True),token))
  b=json.load(self.req("contacts","POST",dict(revision=a["revision"],name="关",email="off@example.com",enabled=False),token))
  response=json.load(self.req("notifications/test","POST",dict(revision=b["revision"]),token))
  for _ in range(50):
   rows=json.load(self.req("notifications?batch="+response["batch"],token=token))["results"]
   if rows and rows[0]["state"]!="pending":break
   time.sleep(.02)
  self.assertEqual([r["email"] for r in rows],["on@example.com"]);self.assertEqual(rows[0]["state"],"accepted")
  self.assertEqual(smtp.return_value.sendmail.call_args.args[1],["on@example.com"])
  self.assertEqual(json.load(self.req("notifications",token=token))["results"],rows)
  smtp.return_value.sendmail.side_effect=TimeoutError("fake SMTP timeout")
  r=json.load(self.req("notifications/test","POST",dict(revision=b["revision"]),token));rows=json.load(self.req("notifications?batch="+r["batch"],token=token))["results"]
  self.assertEqual(rows[0]["state"],"failed");self.assertTrue(rows[0]["reason"])
class TestCareBrowser(unittest.TestCase):
 def test_device_contacts_and_notice_state(self):
  if not EDGE.exists(): self.skipTest("Edge unavailable")
  with tempfile.TemporaryDirectory() as td:
   server,thread=start_app_server("127.0.0.1",0,APP,Path(td)/"phones.sqlite3")
   try:
    from modules.email_notifier import EmailNotifier
    with patch.object(EmailNotifier,"configured",return_value=EmailNotifier(dict(server="smtp.example.com",port=465,user="sender@example.com",password="fake"))):
     from modules.email_notifier import smtplib
     with patch.object(smtplib, "SMTP_SSL") as smtp:
      smtp.return_value.sendmail.return_value={}
      with sync_playwright() as pw:
       browser=pw.chromium.launch(executable_path=str(EDGE),headless=True)
       page=browser.new_page(viewport={"width":390,"height":844});errors=[];page.on("pageerror",lambda e:errors.append(str(e)))
       page.goto(server.url+"devices.html");server.pairings.issue();page.fill("#pair-code",server.pairings.code);page.click("#pair-form button");expect(page.locator("#pair-state")).to_have_text("已连接")
       page.goto(server.url+"care.html");expect(page.locator("#family-status")).to_contain_text("资料来自")
       expect(page.locator("#family-status")).to_contain_text("设备")
       page.fill("input[name=name]","林女士");page.fill("input[name=role]","女儿");page.fill("input[name=email]","bad");page.locator("input[name=enabled]").check();page.click("#family-save");expect(page.locator("#family-status")).to_contain_text("有效的告警邮箱")
       page.fill("input[name=email]","family@example.com");page.locator("input[name=enabled]").check();page.click("#family-save");expect(page.locator("#family-status")).to_have_text("设备已保存")
       expect(page.locator("#care-contacts")).to_contain_text("接收告警")
       page.once("dialog",lambda d:d.accept());page.get_by_role("button",name="发送测试通知").click();expect(page.locator("#notify-results")).to_contain_text("邮件服务器已接收")
       page.locator("#care-contacts").get_by_role("button",name="编辑").click();page.locator("input[name=enabled]").uncheck();page.click("#family-save");expect(page.locator("#family-status")).to_have_text("设备已保存")
       expect(page.locator("#care-contacts")).to_contain_text("不接收告警")
       page.locator("#care-contacts").get_by_role("button",name="编辑").click();page.fill("input[name=email]","family@example.com");page.locator("input[name=enabled]").check();page.click("#family-save");expect(page.locator("#family-status")).to_have_text("设备已保存")
       page.once("dialog",lambda d:d.accept());page.get_by_role("button",name="发送测试通知").click();expect(page.locator("#notify-results")).to_contain_text("邮件服务器已接收",timeout=5000)
       page.reload();expect(page.locator("#care-contacts")).to_contain_text("family@example.com")
       page.set_viewport_size({"width":320,"height":740});expect(page.locator("#family-save")).to_be_visible()
       self.assertEqual(errors,[]);browser.close()
   finally:stop_app_server(server,thread)
if __name__=="__main__":unittest.main()
