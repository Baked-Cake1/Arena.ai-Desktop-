import sys, tempfile, os, json, uuid, time, unittest
from pathlib import Path
from unittest.mock import patch, Mock
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
tmp=tempfile.TemporaryDirectory()
with patch.dict(os.environ, HOME=tmp.name, USERPROFILE=tmp.name, APPDATA=tmp.name, LOCALAPPDATA=tmp.name):
 import arena.web.app as w
class Resume(unittest.TestCase):
 def setUp(self):
  self.cid=str(uuid.uuid4())
  self.sent=[]
  self.account='test'
  self.now=1800000000
  self.config=True
  self.replies=[429,429,429]
  self.conv=dict(chat_id=self.cid,model_a='astra',mode='direct-battle',modality='chat',new=False,eval_id=str(uuid.uuid4()),_rate_account='test',_rate_attempt=0,_rate_workspace='',_rate_permission='ask',_rate_tools=False,tools=[],lane_errors={'a':[],'b':[]})
  self.mocks=patch.multiple(w, CHATS_DIR=Path(tmp.name)/'chats',_current_account_id=lambda:self.account,
    _auto_continue_on=lambda:self.config,_own_mode=lambda:False,_allowed_model_ids=lambda *x:{'astra'},
    _signed_in_somewhere=lambda c:True,get_client=lambda:object(),_engine_on=lambda:False,
    _usage_note_send=lambda *x:None,_usage_note_429=lambda *x:None,_pacer_note_429=lambda *x:None,
    _pacing_params=lambda:{'enabled':False},_send=self.send,_stopped=lambda:False,
    time=Mock(time=lambda:self.now,monotonic=time.monotonic))
  self.mocks.start()
  self.addCleanup(self.mocks.stop)
  w._save_chat(self.cid,'demo',[{'role':'user','text':'go'},{'role':'assistant','text':'previous'}],mode='direct',modality='text',model_a='astra',eval_id=self.conv['eval_id'])
 def send(self,client,path,body):
  self.sent.append(body)
  return Mock(status_code=self.replies.pop(0),text='Try again in 12 minutes.',headers={'Retry-After':'720'})
 def queue(self):
  events=list(w._turn_auto(None,'tool results only',self.conv))
  self.assertEqual(events,[])
  event={}
  w._rate_commit(self.conv,event)
  self.job=event['rate_resume']
  self.assertNotIn('content',self.job)
  self.assertGreaterEqual(self.job['due'],self.now+720)
  self.assertEqual(len(self.sent),1)
 def claim(self):
  with w.app.test_request_context('/api/chat',method='POST',json={'chat_id':self.cid,'resume_id':self.job['id']}):
   r=w.api_chat()
   if isinstance(r,tuple):return r[1]
   return [w._sse_payload(x.decode() if isinstance(x,bytes) else x) for x in r.response]
 def test_repeat(self):
  self.queue()
  self.assertEqual(self.claim(),409)
  self.now+=725
  events=self.claim()
  self.assertEqual(self.claim(),409)
  self.job=events[-1]['rate_resume']
  self.assertEqual(self.job['attempt'],2)
  self.now+=725
  events=self.claim()
  self.assertTrue(any(e.get('code')=='rate_limit' for e in events))
  self.assertIsNone(w._rate_read(self.cid))
  self.assertEqual(len(self.sent),3)
  self.assertTrue(all('tool results only' in str(b) for b in self.sent))
 def test_cancel(self):
  self.queue()
  with w.app.test_request_context('/api/rate-resume',method='POST',json=self.job):
   self.assertTrue(w.api_rate_resume().get_json()['ok'])
  self.now+=725
  self.assertEqual(self.claim(),409)
  self.assertEqual(len(self.sent),1)
 def test_restore(self):
  self.queue()
  self.conv.clear()
  with w.app.test_request_context('/api/rate-resume'):
   self.assertEqual(w.api_rate_resume().get_json()['jobs'],[self.job])
   self.account='other'
   self.assertEqual(w.api_rate_resume().get_json()['jobs'],[])
  self.now+=725
  self.assertEqual(self.claim(),409)
  self.account='test'
  self.config=False
  self.assertEqual(self.claim(),409)
 def test_changed(self):
  self.queue()
  self.now+=725
  w._save_chat(self.cid,'changed',[],mode='direct',modality='text')
  self.assertEqual(self.claim(),409)
 def test_tool_round(self):
  self.conv.update(_rate_tools=True,_rate_permission='default',_rate_workspace=tmp.name,
      _rate_loop={'round':4,'signatures':{'old':1},'targets':[[['run_cmd','example'],1]]})
  self.queue()
  self.now+=725
  self.replies=[200]
  def answer(r,conv):
   yield w._sse({'type':'text','text':'done'})
   return {'a':'done','b':''}
  with patch.object(w,'_line_events',answer),patch.object(w,'_emit_usage_from_headers',lambda *a:iter(())),patch.object(w,'_chosen_ws',lambda:Path(tmp.name)),patch.object(w,'_perm_mode',lambda:'default'),patch.object(w,'CONNECTORS',Mock(ensure_started=lambda **kw:{},guide=lambda x:'')),patch.object(w,'_delegate_models',lambda:[]),patch.object(w,'_run_cmd_live',side_effect=AssertionError('replayed command')) as run:
   events=self.claim()
   self.assertEqual(events[-1]['type'],'done')
   run.assert_not_called()
  self.assertEqual(len(self.sent),2)
  self.assertEqual(w._load_chat(self.cid)['messages'][-1]['text'],'previousdone')
  self.assertEqual(self.claim(),409)
 def test_success(self):
  self.queue()
  self.replies=[200]
  self.now+=725
  def answer(r,conv):
   yield w._sse({'type':'text','text':'success'})
   return {'a':'success','b':''}
  with patch.object(w,'_line_events',answer),patch.object(w,'_emit_usage_from_headers',lambda *a:iter(())):
   events=self.claim()
  self.assertEqual(events[-1]['type'],'done')
  self.assertEqual(w._load_chat(self.cid)['messages'][-1]['text'],'previoussuccess')
  self.assertEqual(self.claim(),409)
  self.assertEqual(len(self.sent),2)
if __name__=='__main__':unittest.main(verbosity=2)
