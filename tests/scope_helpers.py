"""Explicit, fictional installation grants for existing worker test fixtures."""
from codatiel_i2 import scope


def grant(state, channels=("findings", "status"), names=("o/r",)):
    repos = [{"name": name, "id": n, "private": True}
             for n, name in enumerate(names, 1)]
    scope.update_inventory(state, [{"key": "1:10", "name": "o", "all_access": True, "repos": repos}])
    org = scope.groups(state)[0]
    ids = [str(r["id"]) for r in repos]
    scope.save(state, {"org": [org["key"]], "revision": [org["revision"]],
                       "mode": ["selected"], "selected": ids,
                       **{key: ids for key in channels}})
