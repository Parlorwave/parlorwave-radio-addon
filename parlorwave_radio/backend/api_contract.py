"""The add-on's side of the integration <-> add-on contract level.

The integration and the add-on are separate downloads: the integration comes
from the Home Assistant Marketplace, the add-on from the add-on store, and a
user updates them one at a time, in either order. What they must agree on is
the HTTP contract between them, not the release number. So the add-on reports
a contract LEVEL on /instance next to its release, and each side states the
oldest level of the other side it still works with:

- ``API_LEVEL``: the contract this add-on implements.
- ``INTEGRATION_API_MIN``: the oldest integration contract it still serves.

The integration (``custom_components/parlorwave_radio/compat.py``) holds the
mirror pair and raises a Repairs issue only when the two do not overlap. A
different release with an overlapping contract (a maintenance release of one
piece) is never reported.

Raise ``API_LEVEL`` when this add-on starts to need something an integration
of the previous level does not send, or stops answering something it calls;
raise ``INTEGRATION_API_MIN`` only when an older integration would break
against this add-on. The pinned contract (``release/contract_fixtures.py``,
``ha/tests/backend_contract.mjs``) is where such a change shows first.

Level 1 is the contract of every add-on before levels existed (Alpha 5 and
Alpha 6), which reported only a release.
"""

API_LEVEL = 2
INTEGRATION_API_MIN = 2
