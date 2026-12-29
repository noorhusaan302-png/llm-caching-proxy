import os,subprocess,time,socket,concurrent.futures,json,sys,threading
sys.path.insert(0,'tests')
from mock_ollama import MockOllama
from client import ask,request
mock=MockOllama(delay=0.1,port=0)
p=subprocess.Popen([sys.argv[1]],env={**os.environ,'PROXY_PORT':'18120','UPSTREAM':f'127.0.0.1:{mock.server.server_port}','PROXY_WORKERS':'1','PROXY_QUEUE':'1','IO_TIMEOUT_SECONDS':'2'},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
sockets=[]
peak_rss = [0]
monitor_stop = threading.Event()
def monitor():
 while not monitor_stop.is_set():
  try: peak_rss[0] = max(peak_rss[0], int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(p.pid)], text=True).strip()))
  except (ValueError, subprocess.CalledProcessError): pass
  monitor_stop.wait(.01)
thread = threading.Thread(target=monitor); thread.start()
try:
 time.sleep(0.4)
 with concurrent.futures.ThreadPoolExecutor(1) as ex:
  active=ex.submit(ask,'slow-upstream-test',port=18120)
  deadline=time.monotonic()+2
  while not mock.calls and time.monotonic()<deadline:time.sleep(.01)
  queued=socket.create_connection(('127.0.0.1',18120),timeout=2);queued.sendall(b'GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n');time.sleep(.03)
  start=time.monotonic(); fails=0
  for i in range(800):
   try:
    s=socket.create_connection(('127.0.0.1',18120),timeout=.2);s.sendall(b'POST /api/generate HTTP/1.1\r\nHost: incomplete');sockets.append(s)
   except OSError:fails+=1
  print('rss_kib',subprocess.check_output(['ps','-o','rss=','-p',str(p.pid)],text=True).strip(),flush=True)
  print('opened',len(sockets),'open_failures',fails,'seconds',round(time.monotonic()-start,3),flush=True)
  statuses={}
  for s in sockets:
   try:
    s.settimeout(1); data=s.recv(256); key='503' if b'503' in data else 'other';statuses[key]=statuses.get(key,0)+1
   except OSError:statuses['socket_error']=statuses.get('socket_error',0)+1
   finally:s.close()
  print('responses',statuses,flush=True);queued.close();active.result();time.sleep(.4)
  status=request('/healthz',method='GET',port=18120)[1]; metrics=json.loads(request('/metrics',method='GET',port=18120)[3]); print('recovery',status,flush=True); print('metrics',json.dumps(metrics),flush=True); assert '200' in status and metrics['reject_peak']==512 and metrics['reject_evicted']>0 and metrics['reject_active']==0
finally:
 monitor_stop.set();thread.join();print('sampled_peak_rss_kib',peak_rss[0],flush=True);p.terminate();p.wait(timeout=5);mock.stop()
