import json, re, threading, time, unittest, urllib.request, urllib.error
import app
class Smoke(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.server=app.ThreadingHTTPServer(("127.0.0.1",app.PORT),app.Handler)
    threading.Thread(target=cls.server.serve_forever,daemon=True).start()
    threading.Thread(target=app.run_worker,daemon=True).start()
  @classmethod
  def tearDownClass(cls): cls.server.shutdown();cls.server.server_close()
  def get(self,path):
    req=urllib.request.Request(app.BASE+path,headers={"X-Local-Token":app.SECRET})
    return urllib.request.urlopen(req).read()
  def post(self,**data):
    req=urllib.request.Request(app.BASE+"/api/control",data=json.dumps(data).encode(),headers={"Content-Type":"application/json","X-Local-Token":app.SECRET,"Origin":app.BASE})
    return json.loads(urllib.request.urlopen(req).read())
  def state(self): return json.loads(self.get("/api/state"))
  def test_demo_end_to_end(self):
    page=self.get("/").decode()
    self.assertIn(app.SECRET,page); self.assertIn("실시간 회의 대응",page)
    self.assertRaises(urllib.error.HTTPError,urllib.request.urlopen,app.BASE+"/api/state")
    self.post(action="demo");time.sleep(1)
    self.assertEqual(self.state()["meetings"][0]["id"],"demo")
    self.post(action="start",meeting="demo",consent=True,interval=8)
    time.sleep(6.5);s=self.state()
    self.assertGreaterEqual(len(s["entries"]),2);self.assertGreaterEqual(len(s["advice"]),2)
    self.post(action="stop");prev=self.state()["calls"];time.sleep(.6);self.assertEqual(self.state()["calls"],prev)
    self.post(action="disconnect")
  def test_delta(self):
    self.assertEqual(app.delta(app.DEMO[:1],app.DEMO[:1]),[])
    self.assertEqual(app.delta(app.DEMO[:1],app.DEMO[:2]),app.DEMO[1:2])
    a=[dict(app.DEMO[0],text="가")];b=[dict(app.DEMO[0],text="가나다")]
    self.assertEqual(app.delta(a,b)[0]["text"],"나다")
if __name__=="__main__":unittest.main()
