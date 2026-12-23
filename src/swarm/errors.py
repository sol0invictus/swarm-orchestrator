"""The error every part of the swarm raises for a request it refuses: its message is meant for the
agent or the operator who made the request."""


class SwarmError(ValueError):
    pass
