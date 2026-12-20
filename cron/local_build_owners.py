# Local installation: exact (canonical owner home, job ID) selectors.
import hashlib

from hermes_constants import hermes_home_key


def lookup(job_id):
    if not isinstance(job_id, str) or not job_id:
        return None
    selector = hashlib.sha256((hermes_home_key() + '\0' + job_id).encode()).hexdigest()
    return OWNERS.get(selector)

OWNERS = {'161035309a0718b220c58f265a003d01a0aa8634c52cdd68d408f61712d053e8': 'paperless-inbox', 'dbcf0fa8e87d0bacca57d006e4ae8e5edc251005983db0168e9eca683cb519e4': 'pihole-update', '56d8c2da06ab9d0ee410d6836cdcb52a409c18c0804723bfe9542502154b8896': 'session-sweep', '5cadf740e3e1a5cf725d4ff5db203e34e60564a348122c97218afa7f00531189': 'docker-hygiene'}
