"""Owner configuration/consent for independently reviewed packages, without chat secrets."""
import html
import hmac
import json
import re
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from eva.adapters.api.dashboard_initiatives import require_private_view
from eva.adapters.api.installer_request_json import read_small_json_request
from eva.adapters.connectors.component_evaluation import configured_component_evaluator
from eva.contracts.canonical_json import canonical_sha256


def install_dashboard_packages(app, *, access, runtime):
    client = configured_component_evaluator()
    if client is None or not client.owned_package_scopes:
        return

    def authorize(request, review_id, *, callback=False, expected=None):
        # Mutating package setup is never offered in the unauthenticated,
        # read-only development dashboard.
        if access.token is None:
            raise HTTPException(503, 'owner authentication required')
        access.require(request)
        if re.fullmatch(r'[0-9a-f]{64}', review_id) is None or (request.query_params and not callback):
            raise HTTPException(422, 'invalid package reference')
        origin = request.headers.get('origin')
        if origin and urlsplit(origin).netloc != request.headers.get('host') and not callback:
            raise HTTPException(403, 'same-origin owner request required')
        require_private_view()
        from eva.bootstrap.dashboard_work_context import owner_turn
        try:
            _, turn = owner_turn(runtime)
            scope = canonical_sha256({key: getattr(turn, key) for key in
                ('tenant_id', 'installation_id', 'principal_id')})
            if scope not in client.owned_package_scopes:
                raise ValueError('owner scope differs')
            grant = (scope, turn.conversation_id)
            if expected is not None and grant != expected:
                raise ValueError('package owner changed')
            require_private_view()
            return grant
        except Exception:
            raise HTTPException(403, 'current package owner required', headers={'Cache-Control': 'no-store'}) from None

    def page_view(review_id, grant, salt):
        # Bind this open form to its original owner grant without exposing that grant.
        value = json.dumps(["eva-package-view-v1", review_id, *grant, salt]).encode()
        return salt + hmac.digest(access.token.encode(), value, "sha256").hex()

    def call(action, review_id, scope, **values):
        try:
            return client._post('/owned-package-setup', {'action': action, 'review_id': review_id,
                'scope_sha256': scope, **values}, limit=160000)
        except Exception:
            # Neither a remote error body nor supplied credentials enter logs,
            # model context or reflected validation errors.
            raise HTTPException(503, 'package operation not confirmed') from None

    @app.get('/internal/v1/dashboard/owned-packages/{review_id}')
    def page(review_id: str, request: Request):
        grant = authorize(request, review_id)
        state = call('describe', review_id, grant[0])
        authorize(request, review_id, expected=grant)
        nonce = secrets.token_urlsafe(24)
        fields = []
        for name, schema in state['schema'].get('properties', {}).items():
            value = state['environment'].get(name, '')
            fields.append('<label>' + html.escape(name) + '<input name="env.' + html.escape(name, quote=True)
                + '" value="' + html.escape(value, quote=True) + '" autocomplete="off"></label>')
        for name in state['secret_names']:
            fields.append('<label>' + html.escape(name) + '<input name="secret.' + html.escape(name, quote=True)
                + '" type="password" autocomplete="new-password" placeholder="'
                + ('Al ingesteld' if name in state['configured_secrets'] else 'Nog nodig') + '"></label>')
        body = '<!doctype html><meta charset="utf-8"><title>Eva — voorziening activeren</title><h1>' + html.escape(state['name']) + '</h1>'
        body += '<p>Vul ontbrekende toegang hier in. Geheimen worden buiten het gesprek bewaard. Installatie en werkelijk gebruik blijven afzonderlijk gecontroleerd.</p>'
        body += '<p id="status">Status: ' + html.escape(state['state']) + '</p><form method="post" id="settings">' + ''.join(fields)
        body += '<button disabled>Instellingen opslaan</button></form><button disabled id="activate">Aanmelden bij de dienst</button><p><a id="authorization" rel="noopener noreferrer" target="_blank" hidden>Open de echte aanmeldpagina</a></p>'
        data = json.dumps({'view': page_view(review_id, grant, secrets.token_hex(16)),
                           'redirect_env': state.get('redirect_env'), 'installed': state['installed'],
                           'activation': state['activation_available']}).replace('<', '\\u003c')
        body += '<script nonce="' + nonce + '">const info=' + data + ''';
const form=document.getElementById('settings'),status=document.getElementById('status');
const redirect=form.elements.namedItem('env.'+info.redirect_env);
if(redirect&&!redirect.value)redirect.value=location.origin+location.pathname+'/callback';
const activation=document.getElementById('activate'),link=document.getElementById('authorization');
let closed=false,timer;
function conceal(failed=false){
  closed=true;
  clearTimeout(timer);
  for(const field of form.querySelectorAll('input')){field.value='';field.defaultValue='';}
  link.removeAttribute('href');
  document.body.textContent=failed===true
    ? 'De handeling is niet bevestigd. Controleer de status voordat je haar herhaalt.'
    : 'Privé-instellingen zijn afgeschermd. Open de pagina opnieuw om verder te gaan.';
}
async function check(){
  if(closed)return;
  if(document.hidden||!navigator.onLine)return conceal();
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),2000);
  try{
    const r=await fetch(location.pathname+'/privacy',{method:'POST',cache:'no-store',redirect:'error',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({view:info.view}),signal:controller.signal});
    if(!r.ok||(await r.json()).state!=='private'||controller.signal.aborted)return conceal();
    if(!closed){
      form.querySelector('button').disabled=info.installed;
      activation.disabled=!info.installed||!info.activation;
      timer=setTimeout(check,2000);
    }
  }catch{conceal();}finally{clearTimeout(timeout);}
}
addEventListener('pagehide',conceal);
addEventListener('offline',conceal);
document.addEventListener('visibilitychange',()=>{if(document.hidden)conceal();});
async function send(action,payload){
  if(closed)return;
  const r=await fetch(location.pathname+'/'+action,{method:'POST',cache:'no-store',redirect:'error',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({...payload,view:info.view})});
  if(!r.ok)throw Error();
  return await r.json();
}
form.onsubmit=async e=>{
  e.preventDefault();
  const environment={},secret_values={};
  for(const [k,v] of new FormData(form)){
    if(k.startsWith('env.'))environment[k.slice(4)]=v;
    else if(k.startsWith('secret.'))secret_values[k.slice(7)]=v;
  }
  for(const input of form.querySelectorAll('[type=password]'))input.value='';
  try{
    await send('save',{environment,secret_values});
    if(!closed)status.textContent='Instellingen opgeslagen. Vernieuw de pagina voor de actuele status.';
  }catch{conceal(true);}
};
activation.onclick=async()=>{
  try{
    const r=await send('start',{});
    if(closed)return;
    link.href=r.authorization_url;
    link.hidden=false;
    status.textContent='Gebruik de echte aanmeldpagina om toestemming te geven.';
  }catch{conceal(true);}
};
check();
</script>'''
        return HTMLResponse(body, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
            'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy':
            "default-src 'none'; script-src 'nonce-" + nonce + "'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"})

    @app.post('/internal/v1/dashboard/owned-packages/{review_id}/{action}')
    async def change(review_id: str, action: str, request: Request):
        grant = authorize(request, review_id)
        if request.headers.get('content-type', '').split(';', 1)[0].strip() != 'application/json':
            raise HTTPException(415, 'JSON request required')
        payload = await read_small_json_request(request, 24000, 'package setup')
        view = payload.pop("view", None) if isinstance(payload, dict) else None
        if (not isinstance(view, str) or not re.fullmatch("[0-9a-f]{96}", view)
                or not secrets.compare_digest(view, page_view(review_id, grant, view[:32]))):
            raise HTTPException(403, 'reopen package setup', headers={'Cache-Control': 'no-store'})
        fields = {'save': {'environment', 'secret_values'}, 'start': set(), 'privacy': set()}
        if not isinstance(payload, dict) or action not in fields or set(payload) != fields[action]:
            raise HTTPException(422, 'invalid package setup request')
        import asyncio
        def invoke():
            authorize(request, review_id, expected=grant)
            if action == "privacy":
                return {"state": "private"}
            result = call(action, review_id, grant[0], **payload)
            authorize(request, review_id, expected=grant)
            return result
        result = await asyncio.to_thread(invoke)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.get('/internal/v1/dashboard/owned-packages/{review_id}/callback')
    def callback(review_id: str, request: Request):
        grant = authorize(request, review_id, callback=True)
        query = request.url.query
        if not query or len(query.encode()) > 8192:
            raise HTTPException(422, 'bounded authorization callback required')
        call('callback', review_id, grant[0], query=query)
        authorize(request, review_id, callback=True, expected=grant)
        return HTMLResponse('<meta charset="utf-8"><p>Autorisatie ontvangen. Eva moet de echte verbinding nog controleren. Je kunt dit venster sluiten.</p>',
                            headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
