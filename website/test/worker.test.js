import assert from 'node:assert/strict';
import {test} from 'node:test';
import worker from '../src/index.js';

const origin = 'https://cloud-storage-site.example';
const backend = 'https://cloud-storage.prosto-v-odin1.workers.dev';

test('homepage stays available when the storage computer is offline', async () => {
  const result = await worker.fetch(new Request(origin), {
    ASSETS: {fetch: async () => new Response('<h1>Cloud Storage</h1>', {headers: {'Content-Type':'text/html'}})},
    STORAGE_SERVER: {fetch: async () => { throw Error('offline'); }},
  });
  assert.equal(result.status, 200);
  assert.match(await result.text(), /Cloud Storage/);
  assert.equal(result.headers.get('Cache-Control'), 'no-store');
});

test('admin paths and foreign-origin mutations cannot reach the server', async () => {
  let calls = 0;
  const env = {STORAGE_SERVER: {fetch: async () => { calls++; return Response.json({}); }}};
  assert.equal((await worker.fetch(new Request(origin+'/v1/admin/users'), env)).status, 404);
  assert.equal((await worker.fetch(new Request(origin+'/v1/web/login', {
    method:'POST', headers:{Origin:'https://foreign.example'}, body:'{}',
  }), env)).status, 403);
  assert.equal(calls, 0);
});

test('same-origin login forwards credentials only to the fixed backend and filters unrelated cookies', async () => {
  let observed;
  const response = await worker.fetch(new Request(origin+'/v1/web/login', {
    method:'POST', headers:{Origin:origin, 'Content-Type':'application/json', Cookie:'analytics=private; cloud_storage_session=qa_token; other=private'},
    body:JSON.stringify({username:'qauser',password:'synthetic-password'}),
  }), {STORAGE_SERVER:{fetch:async request => {
    observed={url:request.url,origin:request.headers.get('Origin'),cookie:request.headers.get('Cookie'),body:await request.json()};
    return Response.json({csrf:'qa-csrf'}, {headers:{'Set-Cookie':'cloud_storage_session=new_token; HttpOnly; Secure; SameSite=Strict; Path=/'}});
  }}});
  assert.equal(response.status,200);
  assert.equal(observed.url,backend+'/v1/web/login');
  assert.equal(observed.origin,backend);
  assert.equal(observed.cookie,'cloud_storage_session=qa_token');
  assert.equal(observed.body.password,'synthetic-password');
  assert.match(response.headers.get('Set-Cookie'), /HttpOnly/);
});

test('catalog retains this website URL instead of sending visitors back to the API hostname', async () => {
  const result = await worker.fetch(new Request(origin+'/v1/public/servers'), {STORAGE_SERVER:{fetch:async () => Response.json({servers:[
    {url:backend,name:'Home'}, {url:'https://other.example',name:'Other'},
  ]})}});
  const data = await result.json();
  assert.equal(data.servers[0].url,origin);
  assert.equal(data.servers[1].url,'https://other.example');
});

test('old server is identified honestly and registration is disabled until b14 is installed', async () => {
  const env = {STORAGE_SERVER:{fetch:async request => request.url.endsWith('/v1/health')
    ? Response.json({status:'ok',version:'0.10.8b13',server_name:'Home'}) : Response.json({detail:'not found'},{status:404})}};
  const result = await worker.fetch(new Request(origin+'/v1/public/servers'),env);
  const data = await result.json();
  assert.equal(data.servers[0].registration,'upgrade-required');
  assert.equal(data.servers[0].quota_gib,null);
  const signup = await worker.fetch(new Request(origin+'/v1/web/signup',{method:'POST',headers:{Origin:origin},body:'{}'}),env);
  assert.equal(signup.status,503);
  assert.match((await signup.json()).detail,/b14/);
});

test('file bodies are passed through as streams without buffering the complete upload', async () => {
  const payload = new Uint8Array(1024 * 1024).fill(42);
  let received;
  const response = await worker.fetch(new Request(origin+'/v1/uploads/session', {
    method:'PATCH',headers:{Origin:origin,'Content-Type':'application/offset+octet-stream'},body:payload,
  }),{STORAGE_SERVER:{fetch:async request => {received=new Uint8Array(await request.arrayBuffer());return Response.json({received_bytes:received.length});}}});
  assert.equal(response.status,200);
  assert.deepEqual(received,payload);
});
