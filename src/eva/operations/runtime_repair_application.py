"""Typed runtime-repair releases for the existing retained-volume image updater."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile

from eva.application.task_runtime import engine as native_engine
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.reviewed_component_application import _artifact, _identifier, _path
from eva.operations.image_update import image_update_services
from eva.operations.runtime_repair_target import repair_services, verified_failure_binding
from eva.operations.runtime_repair_evaluation import (
    _RUNNER, _sandbox_case,
    validate_repair_candidate, validate_repair_oracle,
)


def verify_runtime_repair_release(review_id,release):
    native = native_engine()
    data = native.release_artifacts(release, True, _artifact)
    target, candidate, comparison, review = (data[k] for k in ("target", "repair_candidate", "comparison", "review"))
    verified_failure_binding(target['failure'])
    candidate=validate_repair_candidate(target,candidate)
    if review_id!=canonical_sha256(candidate):raise ValueError('repair release identity differs')
    from eva.operations.runtime_repair_development import validate_repair_review
    validate_repair_review(target,candidate,comparison,review)
    native.repair_accept(release, data, review_id)
    _,criteria=_artifact(target['criteria']);_,oracle=_artifact(criteria['oracle'])
    validate_repair_oracle(target,oracle)
    images, meta = native.repair_images(release, data, candidate, review_id, image_update_services, _identifier)
    receipt=_path(release['update_receipt'],exists=False)
    if receipt in {_path(v['path']) for v in release.values() if isinstance(v,dict)}:
        raise ValueError('repair update receipt collides with input')
    # Parent must be an existing host-owned protected artifact directory.
    import os,stat
    info=receipt.parent.stat()
    if info.st_uid!=os.geteuid() or info.st_mode&0o022 or not stat.S_ISDIR(info.st_mode):
        raise ValueError('private managed repair receipt directory required')
    return {'review_id':review_id,'kind':'runtime_repair','project':release['project'],
        'installed':_path(release['installed']['path']),'candidate':_path(release['candidate']['path']),
        'receipt':receipt,'candidate_images':images,
        'accepted_review_sha256':canonical_sha256(review),
        'source_path':'runtime_repair','behavior_verifier':release['behavior_verifier'],
        'repair_target':target,'repair_candidate':candidate,'repair_review_work':meta}


def _repair_peer_path(release):
    receipt = release['receipt']
    return _path(receipt.with_name(receipt.name + '.peer.json'), exists=False)


def _runtime_generation(current):
    config = dict(current['Config'])
    config['Env'] = sorted(config.get('Env') or [])
    state = current['State']
    return canonical_sha256({
        'id': current['Id'], 'image': current['Image'], 'config': config,
        'host_config': current['HostConfig'],
        'mounts': sorted(current['Mounts'], key=lambda mount: json.dumps(mount, sort_keys=True)),
        'networks': current['NetworkSettings']['Networks'], 'pid': state['Pid'],
        'started_at': state['StartedAt'], 'running': state['Running'],
        'restarts': current['RestartCount'],
    })


def _repair_peer_snapshot(release, run):
    from eva.operations.runtime_image_update import require_current_storage
    from eva.operations.runtime_repair_publisher import require_unshadowed_repair_source

    target = release['repair_target']
    services = repair_services(target)
    peer, = set(target['installation']) - set(services)
    prefix = ['docker', 'compose', '--project-name', release['project'],
              '--file', str(release['installed']), '--profile', '*']
    identifiers = run([*prefix, 'ps', '--all', '-q', peer]).split()
    if len(identifiers) != 1:
        raise ValueError('single-role repair peer is unavailable or ambiguous')
    identifier = identifiers[0]
    current = json.loads(run(['docker', 'inspect', identifier]))[0]
    state = current['State']
    labels = current['Config']['Labels']
    if (not current['Id'].startswith(identifier) or current['Image'] != target['installation'][peer]['image']
            or not state['Running'] or state['Pid'] <= 0
            or state.get('Health', {}).get('Status', 'healthy') != 'healthy'
            or labels.get('com.docker.compose.project') != release['project']
            or labels.get('com.docker.compose.service') != peer
            or run([*prefix, 'config', '--hash', peer]).split()
                != [peer, labels.get('com.docker.compose.config-hash')]):
        raise ValueError('single-role repair peer differs from the bound installation')
    installed = json.loads(release['installed'].read_bytes())
    top = {key: value for key, value in installed.items() if key != 'services'}
    spec = {key: value for key, value in installed['services'][peer].items() if key != 'image'}
    if (installed['services'][peer]['image'] != current['Image']
            or canonical_sha256({'top': top, 'service': spec}) != target['installation'][peer]['configuration_sha256']):
        raise ValueError('single-role repair peer configuration pin differs')
    require_current_storage(installed, peer, current)
    require_unshadowed_repair_source(current)
    return {
        'contract': 'EvaRuntimeRepairPeerPreservation/v1',
        'target_id': target['target_id'], 'candidate_sha256': canonical_sha256(release['repair_candidate']),
        'service': peer, 'image': current['Image'], 'container': current['Id'],
        'generation_sha256': _runtime_generation(current),
    }


def record_repair_peer(release, run):
    """Reserve the unchanged peer proof before any single-role dispatch."""
    from eva.operations.reviewed_component_application import _save

    if len(repair_services(release['repair_target'])) == 1:
        if release['receipt'].exists():
            raise ValueError('inspect the existing repair dispatch before another attempt')
        _save(_repair_peer_path(release), _repair_peer_snapshot(release, run), initial=True)


def verify_repair_peer(release, run):
    """Check the same peer across pre-dispatch, verification and recovery."""
    from eva.operations.component_release_import import load_object

    if len(repair_services(release['repair_target'])) != 1:
        return None
    expected = load_object(_path(_repair_peer_path(release)))
    if _repair_peer_snapshot(release, run) != expected:
        raise ValueError('single-role repair peer changed during the update')
    return expected


def repair_dispatch_source(release, run, *, initial, recovery_dispatch=False):
    """Recheck the selected source boundary immediately before changing it."""
    from eva.operations.component_release_import import load_object
    from eva.operations.runtime_image_update import (
        _inspect_selected, _require_compose_binding, require_current_storage, same_mounts,
    )
    from eva.operations.runtime_repair_publisher import require_unshadowed_repair_source

    role, = repair_services(release['repair_target'])
    receipt = load_object(_path(release['receipt']))
    baseline, candidate, entry = native_engine().repair_dispatch(release, receipt, role, initial, recovery_dispatch)
    prefix = ['docker', 'compose', '--project-name', release['project']]
    identifier, current = _inspect_selected(prefix, release['installed'], role, run, include_stopped=True)
    native_engine().repair_generation(current, identifier, baseline if initial else candidate, entry, initial, same_mounts)
    snapshot = release['installed'] if current['Image'] == baseline else release['candidate']
    _require_compose_binding(prefix, snapshot, role, current, run)
    require_current_storage(json.loads(snapshot.read_bytes()), role, current)
    require_unshadowed_repair_source(current)
    return _runtime_generation(current)


def verify_installed_repair(observation,*,release,config,run,executor=None):
    """Read actual container pins, execute their exact images in the existing sandbox.

    No synthetic driver runs with family credentials in the live core. This
    confirms installed source plus isolated original/regression behavior; it is
    not an actuator replay or a claim about every production input.
    """
    from eva.operations.component_evaluation import ComponentEvaluator
    if executor is None:executor=ComponentEvaluator
    target,candidate=release['repair_target'],release['repair_candidate']
    _,criteria=_artifact(target['criteria']);_,oracle=_artifact(criteria['oracle'])
    validate_repair_oracle(target,oracle)
    services = repair_services(target)
    peer = verify_repair_peer(release, run)
    candidate_leg=observation['target']=='candidate'
    sources = native_engine().repair_sources(target, candidate, candidate_leg)
    expected_images=(release['candidate_images'] if candidate_leg else
        {service: target['installation'][service]['image'] for service in services})
    if observation['images']!=expected_images or set(observation['containers'])!=set(expected_images):
        raise ValueError('installed repair observation differs')
    results={};cache={};verified=True
    with tempfile.TemporaryDirectory(prefix='eva-installed-repair-') as temporary:
        directory=Path(temporary);directory.chmod(0o755)
        runner=directory/'runner.py';runner.write_text(_RUNNER);runner.chmod(0o444)
        for service,image in expected_images.items():
            identifier=observation['containers'][service]
            current=json.loads(run(['docker','inspect',identifier]))[0]
            if current['Id']!=identifier or current['Image']!=image or not current['State']['Running']:
                raise ValueError('actual installed repair container changed')
            if peer is not None:
                from eva.operations.runtime_image_update import require_current_storage, _require_compose_binding
                from eva.operations.runtime_repair_publisher import require_unshadowed_repair_source
                require_unshadowed_repair_source(current)
                snapshot = release['candidate'] if candidate_leg else release['installed']
                prefix = ['docker', 'compose', '--project-name', release['project']]
                _require_compose_binding(prefix, snapshot, service, current, run)
                require_current_storage(json.loads(snapshot.read_bytes()), service, current)
                generation = _runtime_generation(current)
            read_script=('import hashlib,json,pathlib;root=pathlib.Path("/opt/eva/src/eva");'
                'print(json.dumps({p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in '+repr(sources)+'}))')
            actual=json.loads(run(['docker','exec',identifier,'python','-I','-c',read_script]))
            if actual!=sources:raise ValueError('live container source differs from accepted repair')
            cases = []
            for case in oracle["cases"]:
                key = (image, case["id"])
                if key not in cache:
                    file_id = hashlib.sha256((image + ":" + case["id"]).encode()).hexdigest()
                    cache[key] = _sandbox_case(executor(replace(config, image=image)), image, target,
                                               case, sources, runner, file_id)
                cases.append(cache[key])
            leg, passed = native_engine().repair_leg(target, candidate, oracle, cases, candidate_leg, True)
            verified = verified and passed
            if peer is not None:
                from eva.operations.runtime_image_update import _inspect_selected
                _, fresh = _inspect_selected(prefix, snapshot, service, run)
                if _runtime_generation(fresh) != generation:
                    raise ValueError('selected repair generation changed during behavior verification')
            results[service] = {**leg, "source_hashes": actual}
    if peer is not None and verify_repair_peer(release, run) != peer:
        raise ValueError('single-role repair peer changed during behavior verification')
    proof = {'verified':verified,'verifier_sha256':release['behavior_verifier']['sha256'],
        'verification_scope':'installed_container_source_and_isolated_original_behavior',
        'target_id':target['target_id'],'candidate_sha256':canonical_sha256(candidate),
        'services':results,'external_actions_replayed':False}
    if peer is not None:
        proof['unchanged_peer'] = peer
    return proof


def completed_repair_proof(job,release):
    """Mandatory host acceptance/artifact/install verification before core closure."""
    checked=verify_runtime_repair_release(job['candidate_sha256'],release)
    from eva.operations.component_release_import import load_object
    receipt=load_object(_path(checked['receipt']))
    candidate=_artifact(release['candidate'])[1]
    from eva.operations.reviewed_component_application import _behavior_confirms
    images=checked['candidate_images']
    native_engine().repair_completed(release, receipt, candidate, images, _behavior_confirms)
    if len(repair_services(checked['repair_target'])) == 1:
        peer = load_object(_path(_repair_peer_path(checked)))
        native_engine().repair_peer(peer, receipt, checked["repair_target"], images, job)
    return {'target_id':job['target_id'],'candidate_sha256':job['candidate_sha256'],
        'comparison_sha256':job['comparison_sha256'],'independent_review_sha256':release['review']['sha256'],
        'application_receipt_sha256':hashlib.sha256(checked['receipt'].read_bytes()).hexdigest(),
        'installed_behavior_sha256':canonical_sha256(receipt['behavior_verification']),
        'review_task_id':checked['repair_review_work']['task_id']}
