"""The house plan: the areas clients draw, and where each relay and sensor sits."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request, status

from pihome_hub.api.v1.schemas import HousePlan, HousePlanView, PlanAreaView, PlanPlaceView
from pihome_hub.plan import Area, Place, Plan, PlanConflictError, PlanStore
from pihome_hub.security import OperatorRequired, ViewerRequired

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/plan",
    tags=["plan"],
    # Reading is the floor; the PUT adds operator. Both run, and the stricter
    # one decides.
    dependencies=[ViewerRequired],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "The account is not allowed to do that"},
        429: {"description": "Too many failed authentication attempts"},
    },
)


def _store(request: Request) -> PlanStore:
    store: PlanStore = request.app.state.plan
    return store


def _view(plan: Plan) -> HousePlanView:
    return HousePlanView(
        revision=plan.revision,
        columns=plan.columns,
        rows=plan.rows,
        areas=[
            PlanAreaView(kind=a.kind, label=a.label, x=a.x, y=a.y, width=a.width, height=a.height)
            for a in plan.areas
        ],
        places=[PlanPlaceView(kind=p.kind, id=p.id, x=p.x, y=p.y) for p in plan.places],
    )


@router.get("", summary="Read the house plan")
def get_plan(request: Request) -> HousePlanView:
    return _view(_store(request).plan())


@router.put(
    "",
    summary="Replace the house plan, unless it changed since it was read",
    description="Send the `revision` it was read at. Anything left out is gone.",
    dependencies=[OperatorRequired],
    responses={
        409: {"description": "Somebody saved the plan since this revision; nothing was written"},
        422: {"description": "The plan breaks a rule: a size, a limit, or an area off the grid"},
    },
)
def put_plan(request: Request, desired: HousePlan) -> HousePlanView:
    plan = Plan(
        revision=desired.revision,
        columns=desired.columns,
        rows=desired.rows,
        areas=tuple(Area(a.kind, a.label, a.x, a.y, a.width, a.height) for a in desired.areas),
        places=tuple(Place(p.kind, p.id, p.x, p.y) for p in desired.places),
    )
    try:
        saved = _store(request).replace(plan, base_revision=desired.revision)
    except PlanConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    logger.info(
        "house plan set",
        extra={"revision": saved.revision, "areas": len(saved.areas), "places": len(saved.places)},
    )
    return _view(saved)
