"""Regularization — self request, manager review, monthly credit cap, scoping."""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.notification import Notification, NotificationKind
from app.models.work_session import WorkSession
from tests.conftest import _Seed, auth_headers


async def _request(client: AsyncClient, settings: Settings, actor, day: str):
    return await client.post(
        "/api/v1/attendance/regularizations",
        json={"day": day, "reason": "stuck in traffic"},
        headers=auth_headers(settings, actor),
    )


async def test_request_requires_auth(client: AsyncClient, seed: _Seed) -> None:
    resp = await client.post("/api/v1/attendance/regularizations", json={"day": "2026-06-01"})
    assert resp.status_code == 401


async def test_request_and_manager_approves(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    req = await _request(client, settings, seed.report, "2026-06-02")
    assert req.status_code == 201, req.text
    rid = req.json()["id"]
    assert req.json()["status"] == "pending"

    # Manager sees it in scope and approves.
    listed = await client.get(
        "/api/v1/attendance/regularizations", headers=auth_headers(settings, seed.manager)
    )
    assert rid in [r["id"] for r in listed.json()]
    ok = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "approved"


async def test_duplicate_day_rejected(client: AsyncClient, settings: Settings, seed: _Seed) -> None:
    assert (await _request(client, settings, seed.report, "2026-06-03")).status_code == 201
    assert (await _request(client, settings, seed.report, "2026-06-03")).status_code == 422


async def test_non_manager_cannot_review(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    rid = (await _request(client, settings, seed.report, "2026-06-04")).json()["id"]
    resp = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, seed.report),
    )
    assert resp.status_code == 403


async def test_a_team_lead_without_the_manager_role_can_still_review_their_report(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """Being a manager is not the permission - being THEIR manager is.

    The gate was `caller.is_manager`, a ROLE check, so a team lead carrying the
    EMPLOYEE or EXECUTIVE role could see their reports' requests and got a 403 on
    every attempt to action one. Five of one lead's sat pending with nobody able
    to clear them.
    """
    from app.models.employee import Employee, EmployeeStatus, Role

    lead = Employee(
        hr_external_id="hr-lead",
        work_email="lead@corp.test",
        full_name="Lee Lead",
        role=Role.EXECUTIVE,  # runs a team without the title
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(lead)
    await db.flush()
    junior = Employee(
        hr_external_id="hr-junior",
        work_email="junior@corp.test",
        full_name="Jun Junior",
        role=Role.EXECUTIVE,
        manager_id=lead.id,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(junior)
    await db.commit()

    rid = (await _request(client, settings, junior, "2026-06-05")).json()["id"]
    resp = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, lead),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"


async def test_a_team_lead_cannot_review_outside_their_own_team(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The relationship is the permission, so it must not become a free pass:
    a lead has no say over someone who does not report to them."""
    from app.models.employee import Employee, EmployeeStatus, Role

    lead = Employee(
        hr_external_id="hr-lead2",
        work_email="lead2@corp.test",
        full_name="Lou Lead",
        role=Role.EXECUTIVE,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(lead)
    await db.flush()
    junior = Employee(
        hr_external_id="hr-junior2",
        work_email="junior2@corp.test",
        full_name="Jay Junior",
        role=Role.EXECUTIVE,
        manager_id=lead.id,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(junior)
    await db.commit()

    # seed.report belongs to seed.manager, not to this lead.
    rid = (await _request(client, settings, seed.report, "2026-06-06")).json()["id"]
    resp = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, lead),
    )
    assert resp.status_code in (403, 404)


async def test_monthly_credit_cap(client: AsyncClient, settings: Settings, seed: _Seed) -> None:
    # Default policy allows 2 approvals/month; the 3rd is rejected.
    for d in ("2026-07-01", "2026-07-02", "2026-07-03"):
        await _request(client, settings, seed.report, d)
    listed = (
        await client.get(
            "/api/v1/attendance/regularizations?month=2026-07",
            headers=auth_headers(settings, seed.manager),
        )
    ).json()
    ids = [r["id"] for r in listed]
    results = []
    for rid in ids:
        r = await client.post(
            f"/api/v1/attendance/regularizations/{rid}/review",
            json={"approve": True},
            headers=auth_headers(settings, seed.manager),
        )
        results.append(r.status_code)
    assert results.count(200) == 2
    assert 422 in results  # the 3rd exceeds the monthly credit cap


async def test_requesting_notifies_the_reporting_manager(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """A request used to be written with nobody told. The manager could see and
    approve it all along — but only if they happened to open the page, which is
    how a pile of them sat pending for weeks.
    """
    resp = await _request(client, settings, seed.report, "2026-06-09")
    assert resp.status_code == 201, resp.text

    rows = (
        (await db.execute(select(Notification).where(Notification.recipient_id == seed.manager.id)))
        .scalars()
        .all()
    )
    kinds = [n.kind for n in rows]
    assert NotificationKind.REGULARIZATION_REQUEST in kinds
    note = next(n for n in rows if n.kind is NotificationKind.REGULARIZATION_REQUEST)
    assert "2026-06-09" in (note.body or "")
    assert note.actor_id == seed.report.id


async def _hr(db: AsyncSession):
    from app.models.employee import Employee, EmployeeStatus, Role

    hr = Employee(
        hr_external_id="hr-person",
        work_email="hr.person@corp.test",
        full_name="Hana HR",
        role=Role.HR,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(hr)
    await db.commit()
    return hr


async def _request_recipients(db: AsyncSession) -> set[object]:
    rows = await db.execute(
        select(Notification.recipient_id).where(
            Notification.kind == NotificationKind.REGULARIZATION_REQUEST
        )
    )
    return set(rows.scalars().all())


async def test_a_request_from_someone_with_no_manager_falls_back_to_hr_and_admins(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """The outsider reports to nobody. Their request used to reach nobody and sit
    stranded; it now goes to HR (who can decide it) and the admins (who can fix
    the missing reporting line)."""
    hr = await _hr(db)

    resp = await _request(client, settings, seed.outsider, "2026-06-10")

    assert resp.status_code == 201
    recipients = await _request_recipients(db)
    assert hr.id in recipients
    assert seed.admin.id in recipients
    assert seed.outsider.id not in recipients


async def test_an_inactive_manager_falls_back_to_hr_and_admins(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    hr = await _hr(db)
    seed.manager.is_active = False
    await db.commit()

    resp = await _request(client, settings, seed.report, "2026-06-11")

    assert resp.status_code == 201
    recipients = await _request_recipients(db)
    assert {hr.id, seed.admin.id} <= recipients
    assert seed.manager.id not in recipients


async def test_hr_decides_a_managerless_request_and_the_requester_is_told(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    hr = await _hr(db)
    rid = (await _request(client, settings, seed.outsider, "2026-06-12")).json()["id"]

    listed = await client.get(
        "/api/v1/attendance/regularizations", headers=auth_headers(settings, hr)
    )
    assert next(r for r in listed.json() if r["id"] == rid)["can_decide"] is True
    resp = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": False, "review_note": "Badge shows 11:40"},
        headers=auth_headers(settings, hr),
    )

    assert resp.status_code == 200, resp.text
    rows = await db.execute(
        select(Notification).where(Notification.recipient_id == seed.outsider.id)
    )
    told = [n for n in rows.scalars().all() if n.title == "Attendance fix rejected"]
    assert len(told) == 1
    assert "Badge shows 11:40" in (told[0].body or "")


async def test_the_manager_approving_notifies_the_requester(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    rid = (await _request(client, settings, seed.report, "2026-06-13")).json()["id"]
    await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    rows = await db.execute(
        select(Notification.title).where(Notification.recipient_id == seed.report.id)
    )
    assert "Attendance fix approved" in rows.scalars().all()


async def test_an_admin_who_is_not_the_manager_cannot_decide(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """Aligned with leave: the direct manager or HR decides. An admin can see the
    request (org-wide attendance) but is not offered, nor allowed, the decision."""
    rid = (await _request(client, settings, seed.report, "2026-06-14")).json()["id"]
    admin = auth_headers(settings, seed.admin)

    listed = await client.get("/api/v1/attendance/regularizations", headers=admin)
    row = next(r for r in listed.json() if r["id"] == rid)
    assert row["can_decide"] is False
    resp = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review", json={"approve": True}, headers=admin
    )
    assert resp.status_code == 403


async def test_the_requester_never_sees_can_decide_on_their_own(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    rid = (await _request(client, settings, seed.report, "2026-06-15")).json()["id"]
    mine = await client.get(
        "/api/v1/attendance/regularizations", headers=auth_headers(settings, seed.report)
    )
    assert next(r for r in mine.json() if r["id"] == rid)["can_decide"] is False
    theirs = await client.get(
        "/api/v1/attendance/regularizations", headers=auth_headers(settings, seed.manager)
    )
    assert next(r for r in theirs.json() if r["id"] == rid)["can_decide"] is True


async def test_a_viewer_never_picks_up_reports_from_the_org_chart(
    client: AsyncClient, db: AsyncSession, settings: Settings, seed: _Seed
) -> None:
    """VIEWER is read-only within an EXPLICITLY granted scope, so it must not
    inherit people just because `manager_id` happens to point at it - otherwise a
    contractor left on someone's reporting line gains their screenshots."""
    from app.models.employee import Employee, EmployeeStatus, Role

    viewer = Employee(
        hr_external_id="hr-viewer",
        work_email="viewer@corp.test",
        full_name="Vic Viewer",
        role=Role.VIEWER,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(viewer)
    await db.flush()
    intern = Employee(
        hr_external_id="hr-intern",
        work_email="intern@corp.test",
        full_name="Ira Intern",
        role=Role.EXECUTIVE,
        manager_id=viewer.id,
        status=EmployeeStatus.ACTIVE,
        is_active=True,
    )
    db.add(intern)
    await db.commit()

    rid = (await _request(client, settings, intern, "2026-06-07")).json()["id"]
    listed = await client.get(
        "/api/v1/attendance/regularizations", headers=auth_headers(settings, viewer)
    )
    assert rid not in [r["id"] for r in listed.json()]
    resp = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, viewer),
    )
    assert resp.status_code in (403, 404)


# --- forgotten punch-out: a correction, not a credit ---------------------------


async def _correction(client: AsyncClient, settings: Settings, actor, day: str, *, out: str):
    return await client.post(
        "/api/v1/attendance/regularizations",
        json={
            "day": day,
            "reason": "forgot to clock out",
            "requested_clock_in_at": f"{day}T03:30:00Z",  # 09:00 IST
            "requested_clock_out_at": out,
        },
        headers=auth_headers(settings, actor),
    )


async def test_forgotten_checkout_is_corrected_and_costs_no_credit(
    client: AsyncClient, settings: Settings, seed: _Seed, db: AsyncSession
) -> None:
    """Approving a stated clock-out writes it onto the day's session and leaves
    the monthly credits alone.

    The credit pool exists for "count this bad day as good". A forgotten punch
    is an admin slip: charging it would burn an allowance meant for genuine
    lateness, and would still leave the recorded hours wrong for every report
    and payroll run downstream.
    """
    day = "2026-06-03"
    req = await _correction(client, settings, seed.report, day, out=f"{day}T13:30:00Z")
    assert req.status_code == 201, req.text
    rid = req.json()["id"]
    assert req.json()["requested_clock_out_at"] is not None

    ok = await client.post(
        f"/api/v1/attendance/regularizations/{rid}/review",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    assert ok.status_code == 200, ok.text

    session = (
        (await db.execute(select(WorkSession).where(WorkSession.employee_id == seed.report.id)))
        .scalars()
        .first()
    )
    assert session is not None, "approval should have written the day's session"
    assert session.clock_out_source == "regularized"
    worked = (session.clock_out_at - session.clock_in_at).total_seconds() / 60
    assert worked == 600  # 09:00 -> 19:00 IST

    # No credit spent: a second correction in the same month still goes through
    # even though the policy's allowance is small.
    again = await _correction(
        client, settings, seed.report, "2026-06-04", out="2026-06-04T13:30:00Z"
    )
    rid2 = again.json()["id"]
    ok2 = await client.post(
        f"/api/v1/attendance/regularizations/{rid2}/review",
        json={"approve": True},
        headers=auth_headers(settings, seed.manager),
    )
    assert ok2.status_code == 200, ok2.text


async def test_a_correction_cannot_claim_another_day_or_the_future(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    """The stated times must belong to the day being fixed, and be in the past -
    otherwise a correction could write hours onto a date nobody is looking at,
    or bank a shift that has not happened."""
    wrong_day = await _correction(
        client, settings, seed.report, "2026-06-05", out="2026-06-09T13:30:00Z"
    )
    assert wrong_day.status_code == 422, wrong_day.text

    future = await _correction(
        client, settings, seed.report, "2099-06-05", out="2099-06-05T13:30:00Z"
    )
    assert future.status_code == 422, future.text


async def test_clock_out_before_clock_in_is_rejected(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    resp = await client.post(
        "/api/v1/attendance/regularizations",
        json={
            "day": "2026-06-06",
            "requested_clock_in_at": "2026-06-06T13:30:00Z",
            "requested_clock_out_at": "2026-06-06T03:30:00Z",
        },
        headers=auth_headers(settings, seed.report),
    )
    assert resp.status_code == 422
