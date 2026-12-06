from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_work import install_dashboard_work
from tests.api.test_dashboard_work import FIXTURE_TOKEN, owner_work_headers


def test_context_reads_use_existing_access_and_reject_client_scope(monkeypatch):
    from eva.bootstrap import dashboard_work_context as context
    calls=[];runtime=object()
    monkeypatch.setattr(context,'conversation_jobs',lambda r:calls.append((r,'conversation')) or {'contract':'EvaConversationWork/v1','jobs':[]})
    monkeypatch.setattr(context,'work_context',lambda r,w:calls.append((r,w)) or {'contract':'EvaOwnerWorkContext/v1','work_id':w,'origin':{'state':'unavailable'}})
    app=FastAPI();install_dashboard_work(app,access=DashboardAccess(FIXTURE_TOKEN),runtime=runtime);client=TestClient(app,client=("127.0.0.1",51000))
    conv='/internal/v1/dashboard/conversation/work';work='/internal/v1/dashboard/work/context'
    assert client.get(conv,headers=owner_work_headers("GET",conv)).status_code==200
    assert client.post(work,json={'work_id':'work:mine'},headers=owner_work_headers('POST',work)).headers['cache-control']=='no-store'
    assert calls==[(runtime,'conversation'),(runtime,'work:mine')]
    calls.clear()
    assert client.get(conv+'?principal_id=other',headers=owner_work_headers('GET',conv)).status_code==422
    assert client.post(work,json={'work_id':'work:mine','owner':'other'},headers=owner_work_headers('POST',work)).status_code==422
    assert client.post(work,json={'work_id':'work:mine'},headers={**owner_work_headers('POST',work),'origin':'https://other.invalid'}).status_code==403
    assert not calls


def test_context_denial_and_errors_do_not_publish_private_diagnostics(monkeypatch):
    from eva.bootstrap import dashboard_work_context as context
    class Denied:
        def require_local_work(self,request):raise HTTPException(403,'owner required')
    app=FastAPI();install_dashboard_work(app,access=Denied(),runtime=object());client=TestClient(app,client=("127.0.0.1",51000))
    assert client.get('/internal/v1/dashboard/conversation/work').status_code==403
    assert client.post('/internal/v1/dashboard/work/context',json={'work_id':'work:mine'}).status_code==403
    def fail(*args):raise RuntimeError('private diagnostic')
    monkeypatch.setattr(context,'work_context',fail)
    app=FastAPI();install_dashboard_work(app,access=DashboardAccess(FIXTURE_TOKEN),runtime=object());client=TestClient(app,client=("127.0.0.1",51000))
    path='/internal/v1/dashboard/work/context'
    response=client.post(path,json={'work_id':'work:mine'},headers=owner_work_headers('POST',path))
    assert response.status_code==503 and 'private diagnostic' not in response.text
