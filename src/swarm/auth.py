"""Who is calling the HTTP API, and who each route is for.

A request's bearer token resolves once to a Principal: the operator or one agent. Every route declares
who it is for with one of the Guards as a dependency (`Depends(g.operator)` and the like), and `enforce`
refuses to serve an app with a route that declares none, so a route open to anyone cannot slip in."""

import secrets
from dataclasses import dataclass

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.routing import APIRoute

from .config import Config
from .db import DB, digest
from .errors import SwarmError

OPERATOR = "human"  # the operator's name on the board, in tasks and in rules
PUBLIC = {"/", "/api/exchange"}  # the dashboard page, and trading a one-time link for the operator's token


@dataclass(frozen=True)
class Principal:
    name: str  # an agent's name, or OPERATOR

    @property
    def operator(self) -> bool:
        return self.name == OPERATOR


@dataclass(frozen=True)
class Guards:
    """The dependencies a route declares: for anyone with a token, agents only, the operator only, or
    anyone in a run with a message board (agents are refused when it has none)."""

    anyone: object
    agent: object
    operator: object
    board: object


def guards(db: DB, cfg: Config) -> Guards:
    def anyone(authorization: str = Header("")) -> Principal:
        token = authorization.removeprefix("Bearer ").strip()
        known = db.meta("operator_hash")  # absent if the run's setup never finished: nobody is the operator
        if token and known and secrets.compare_digest(digest(token), known):
            return Principal(OPERATOR)
        if not (name := db.whose(token)):
            raise HTTPException(401, "missing or invalid token")
        return Principal(name)

    def agent(me: Principal = Depends(anyone)) -> Principal:
        if me.operator:
            raise HTTPException(403, "agents only")
        return me

    def operator(me: Principal = Depends(anyone)) -> Principal:
        if not me.operator:
            raise HTTPException(403, "operator only")
        return me

    def board(me: Principal = Depends(anyone)) -> Principal:
        if not me.operator and not cfg.run.board:
            raise SwarmError("there is no message board in this run")
        return me

    return Guards(anyone, agent, operator, board)


def required(route: APIRoute, g: Guards) -> str | None:
    """Who the route declares it is for: operator, agent, board or anyone; None if it declares nobody."""
    calls, todo = set(), [route.dependant]
    while todo:
        d = todo.pop()
        calls.add(d.call)
        todo += d.dependencies
    return next((n for n in ("operator", "agent", "board", "anyone") if getattr(g, n) in calls), None)


def enforce(app: FastAPI, g: Guards) -> None:
    """Refuse an app with a route that does not say who may call it (PUBLIC aside)."""
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path not in PUBLIC and required(route, g) is None:
            raise RuntimeError(f"route {route.path} does not say who may call it: give it Depends(<a guard>)")
