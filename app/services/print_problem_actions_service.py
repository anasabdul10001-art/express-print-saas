"""Admin actions for print problems (POST /admin/print-problems/...).

GET /admin/print-problems used to be display-only. The two safe actions:
- retry: kick the existing catch-up sweep (internetmarke.run_balance_retries)
  for that tenant NOW. It never buys a second stamp -- the sweep skips every
  order that already has a blocking purchase -- and it never reprints a
  label whose file was already fetched (print_recovery_service rule); the
  endpoint only triggers the sweep, idempotently.
- notify: tell the merchant again (reset print_problem_notified_at, then
  print_problems_service.notify_due pushes once more). For merchant-category
  problems this is the ONLY useful action; retrying cannot fix an empty
  balance, so a retry there is downgraded to a reminder.
No acknowledge/close action: problems close by themselves when printing
works again (print_problems_service design), a stored ack would go stale.
"""

ACTIONS = ("retry", "notify")


def plan_action(problem, action: str) -> dict:
    """problem: dict from print_problems_service.problem_for_tenant().
    Returns the operation plan or raises ValueError with a German reason."""
    if action not in ACTIONS:
        raise ValueError(f"Unbekannte Aktion: {action}")
    if not problem or not problem.get("tenant_id"):
        raise ValueError("Kein offenes Druckproblem für diesen Händler.")
    category = problem.get("category")
    if action == "retry" and category == "merchant":
        return {"action": "notify", "downgraded_from": "retry",
                "reason": "Ursache liegt beim Händler (z. B. Guthaben/Druckprogramm); "
                          "erneutes Versuchen kauft nichts und druckt nichts. "
                          "Händler wird erinnert.",
                "tenant_id": problem["tenant_id"],
                "buys_second_stamp": False, "reprints_fetched_label": False}
    if action == "retry":
        return {"action": "retry", "tenant_id": problem["tenant_id"],
                "waiting_count": problem.get("waiting_count", 0),
                "failed_jobs": problem.get("failed_jobs", 0),
                "buys_second_stamp": False, "reprints_fetched_label": False,
                "idempotent": True,
                "note": "Startet nur den vorhandenen Catch-up-Lauf für diesen "
                        "Tenant; bereits gekaufte Marken werden wiederverwendet, "
                        "nie doppelt gekauft, und ein bereits abgeholtes Label "
                        "wird nie erneut gedruckt."}
    return {"action": "notify", "tenant_id": problem["tenant_id"],
            "reset_notified_mark": True,
            "buys_second_stamp": False, "reprints_fetched_label": False,
            "note": "Setzt print_problem_notified_at zurück; notify_due sendet "
                    "genau eine neue Nachricht."}
