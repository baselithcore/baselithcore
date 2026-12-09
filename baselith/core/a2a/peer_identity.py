"""The client a verified A2A peer is, for the turn it asks the agent to run.

A request that declares ``X-A2A-Peer`` verifies against that peer's own secret
with the id bound inside the MAC, so once the signature is accepted the peer id
is as authenticated as the ``client_id`` of a token. The agent turn behind the
request used to run with no trace of which peer asked.

Only a *verified* peer is recorded. A deployment that signs nothing, a request
signed with the mesh-wide shared secret and a forged header all name nobody:
the header is a claim until a MAC says otherwise. A peer is named, not narrowed
(``scopes`` stays ``None``): per-peer capability grants are a separate decision.
A principal the request's own authentication already bound is kept as it is: a
transport peer never replaces the cap of a delegation.
"""

from __future__ import annotations

from baselith.core.auth.principal import AgentPrincipal, current_principal

__all__ = ["verified_peer"]


def verified_peer(peer_header: str | None, *, signed: bool) -> AgentPrincipal | None:
    """The principal of a peer whose signature was verified, else ``None``.

    Args:
        peer_header: The request's ``X-A2A-Peer`` value.
        signed: Whether the router verified a signature for this request (it
            is false when the deployment accepts unsigned requests).
    """
    peer = (peer_header or "").strip()
    if not signed or not peer or current_principal() is not None:
        return None
    return AgentPrincipal(client_id=peer)
