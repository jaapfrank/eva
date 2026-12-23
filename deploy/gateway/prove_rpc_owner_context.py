"""Pinned RPC handler + actual service access policy, isolated SQLite admin.

Authentication context is a fixture; upstream invocation is replaced by a counter.
This is not an HTTP/JWT authentication or document-effect test.
"""
import hashlib
from importlib import import_module
from importlib.util import find_spec
import asyncio
import json
from pathlib import Path
import types
from unittest.mock import patch

import sqlalchemy as sa
from mcpgateway import bootstrap_db
from mcpgateway.db import EmailUser
from mcpgateway.services.tool_service import ToolNotFoundError, ToolService
from starlette.requests import Request


class RpcFailure(Exception):
    pass


def pinned_gateway():
    """Run this check once in each pinned isolated gateway image."""
    pins = json.loads(Path(__file__).with_name('preserve-rpc-owner-context.pin.json').read_bytes())
    spec = find_spec('mcpgateway.main')
    if spec is None or not spec.origin:
        raise RuntimeError('Pinned gateway required')
    source_hash = hashlib.sha256(Path(spec.origin).read_bytes()).hexdigest()
    versions = {pins['main_original_sha256']: 'original', pins['main_candidate_sha256']: 'guarded'}
    if source_hash not in versions:
        raise RuntimeError('Unrecognized gateway source')
    gateway = import_module("mcpgateway.main")
    return versions[source_hash], gateway


async def main():
    version, gateway = pinned_gateway()
    get_rpc_filter_context = import_module("mcpgateway.auth_context").get_rpc_filter_context
    await bootstrap_db.main()
    engine = sa.create_engine('sqlite:////tmp/rpc-owner.db')
    owner = 'fixture-admin@example.invalid'
    policy = ToolService()
    class Boundary:
        accepted = 0
        payload = {}
        async def invoke_tool(self, **kwargs):
            allowed = await policy._check_tool_access(kwargs['db'], self.payload,
                                                     kwargs['user_email'], kwargs['token_teams'])
            if not allowed:
                raise ToolNotFoundError('fixture access denied')
            self.accepted += 1
            return {'content': []}
    boundary = Boundary()
    class Cancellation:
        registered = {}
        unregistered = []
        async def register_run(self, run_id, **kwargs):
            self.registered[run_id] = (kwargs['owner_email'], kwargs['owner_team_ids'])
        async def get_status(self, run_id):
            return None
        async def unregister_run(self, run_id):
            self.unregistered.append(run_id)
    cancellation = Cancellation()
    cases = [
        ('admin_own_private', owner, None, True, 'private', owner, None, True),
        ('admin_other_private', owner, None, True, 'private', 'other@example.invalid', None, False),
        ('admin_public', owner, None, True, 'public', 'other@example.invalid', None, True),
        ('admin_team', owner, None, True, 'team', 'other@example.invalid', 'team-a', True),
        ('anonymous_admin_private', None, None, True, 'private', owner, None, False),
        ('public_only_owner_private', owner, [], True, 'private', owner, None, False),
        ('scoped_owner_private', owner, ['team-a'], False, 'private', owner, None, True),
        ('unscoped_nonadmin_private', owner, None, False, 'private', owner, None, False),
        ('matching_team', owner, ['team-a'], False, 'team', 'other@example.invalid', 'team-a', True),
        ('other_team', owner, ['team-b'], False, 'team', 'other@example.invalid', 'team-a', False),
        ('missing_email', None, None, True, 'private', owner, None, False),
        ('invalid_email', {'forged': owner}, None, True, 'private', owner, None, False),
        ('unverified_jwt', owner, None, True, 'private', owner, None, False),
        ('forged_params', owner, [], True, 'private', owner, None, False),
        ('stale_session_admin', owner, None, True, 'private', owner, None, False),
    ]
    results = {}
    with patch.multiple(gateway, tool_service=boundary, cancellation_service=cancellation,
                        settings=types.SimpleNamespace(mcpgateway_tool_cancellation_enabled=True),
                        JSONRPCError=RpcFailure):
        call = gateway._execute_rpc_tools_call
        outcomes = {}
        with sa.orm.Session(engine) as db:
            for name, email, teams, admin, visibility, tool_owner, team_id, expected in cases:
                boundary.payload = {'visibility': visibility, 'owner_email': tool_owner, 'team_id': team_id}
                request = Request({'type': 'http', 'method': 'POST', 'path': '/rpc',
                                   'headers': [(b'authorization', b'Bearer unverified-forged-token')]})
                user = {'email': email, 'is_admin': admin}
                if name != 'unverified_jwt':
                    request.state._jwt_verified_payload = ('fixture-verified', {'user': user, 'teams': teams})
                    request.state.token_use = 'api'
                if name == 'stale_session_admin':
                    db.execute(sa.update(EmailUser).where(EmailUser.email == owner).values(is_admin=False))
                    db.commit()
                    request.state.token_use = 'session'
                    request.state.token_teams = None
                expected_context = get_rpc_filter_context(request, user)
                params = {'name': 'fixture-tool'}
                if name == 'forged_params':
                    params.update(user_email=owner, is_admin=True, token_teams=None,
                                  arguments={'owner_email': owner, 'is_admin': True})
                before = boundary.accepted
                try:
                    await call(request, db, user, req_id=name, params=params,
                               lowered_request_headers={}, server_id=None)
                    accepted = True
                except RpcFailure:
                    accepted = False
                expected = False if version == 'original' and name == 'admin_own_private' else expected
                if accepted != expected or boundary.accepted-before != int(expected):
                    raise RuntimeError(version + ' unexpected access outcome: ' + name)
                if cancellation.registered[name] != (expected_context[0], expected_context[1] or []):
                    raise RuntimeError('Cancellation owner binding changed')
                if name not in cancellation.unregistered:
                    raise RuntimeError('Cancellation run not unregistered')
                if name == 'stale_session_admin':
                    db.execute(sa.update(EmailUser).where(EmailUser.email == owner).values(is_admin=True))
                    db.commit()
                outcomes[name] = accepted
        results[version] = outcomes
    print(json.dumps({'status': 'passed', 'cases_per_version': len(cases), 'results': results,
                      'http_authentication_tested': False, 'upstream_effects': 0,
                      'actual_auth_context_used': True, 'cancellation_owner_binding_preserved': True,
                      'actual_rpc_handler_and_live_service_access_policy': True}))


if __name__ == "__main__":
    asyncio.run(main())
