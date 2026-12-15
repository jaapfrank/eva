"""Private, read-only view over the same project sources used in conversation."""
from eva.bootstrap.codex_projects import linked_projects
from eva.bootstrap.dashboard_work_context import owner_turn
from eva.bootstrap.family_life import _member, _preferences
from eva.bootstrap.family_projects import project_snapshots
from eva.bootstrap.private_followup import guest_present


def project_overview(runtime):
    service, turn = owner_turn(runtime)
    now = service.now()
    result = {"contract": "EvaOwnerProjects/v1", "checked_at": now.isoformat(), "projects": []}
    if guest_present():
        return result
    member = _member(runtime, turn.principal_id, now, turn)
    if not member or member[1] != str(service.owner_principal_id) or member[4] != str(service.principal_binding_id):
        return result
    prefs = _preferences(member)
    if not prefs:
        return result
    linked = linked_projects(prefs)
    projects = []
    for row in project_snapshots(prefs, now):
        item = {key: row[key] for key in ("project_id", "name", "kind", "status")}
        if row["kind"] == "git":
            item["branch"] = row["branch"]
            commits = row.get("recent_local_commits", [])
            if commits and row["status"] == "recent":
                item["latest"] = {key: commits[0][key] for key in ("revision", "at", "subject")}
        elif row["kind"] == "outputs" and row["status"] != "unknown":
            item.update(output_count=row["output_count"], last_change=row["last_change"])
        if row['project_id'] in linked:
            item['codex_session'] = 'linked'
        projects.append(item)
    # A selection, guest mode or binding may change during filesystem access.
    if (member == _member(runtime, turn.principal_id, service.now(), turn)
            and prefs == _preferences(member) and not guest_present()):
        service.validate_authority(turn)
        result["projects"] = projects
    return result
