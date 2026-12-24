"""Reuse the RC32 delivery gate for the directory-identity revision."""
import json
from pathlib import Path
import sys

import verify_rc32_post2 as previous

OPTIONS = dict(version='0.3.0rc32.post3', prior_releases=(
    'rc31-20261224', 'rc32-20261224', 'rc32-post1-20261224', 'rc32-post2-20261224'))


def verify_build(directory):
    return previous.verify_build(directory, **OPTIONS)


def verify_release(directory):
    return previous.verify_release(directory, **OPTIONS)


if __name__ == '__main__':
    print(json.dumps(verify_release(Path(sys.argv[1])), indent=2))
