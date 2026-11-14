"""Deterministic seed-data generation per product domain.

Generated applications ship with coherent, domain-appropriate content rendered
straight into the markup (static-first), so the DOM is complete even before any
JavaScript runs — which makes browser observation meaningful rather than
racing a client-side render.
"""
from __future__ import annotations

import random
from typing import Any

FIRST = ["Ava", "Noah", "Mia", "Liam", "Zoe", "Kai", "Ivy", "Leo", "Nora", "Finn", "Ruby", "Omar"]
LAST = ["Okafor", "Lindqvist", "Moreau", "Tanaka", "Silva", "Novak", "Haddad", "Reyes", "Kim", "Bauer"]
COMPANIES = ["Northwind", "Acme Robotics", "Helio Labs", "Vertex Health", "Lumen Freight",
             "Quanta Foods", "Bluepeak", "Orbital Press", "Castellan", "Juniper Tech"]
PRODUCTS = ["Aurora Headset", "Nimbus Desk Lamp", "Terra Backpack", "Volt Charger", "Echo Speaker",
            "Pulse Watch", "Harbor Chair", "Cobalt Mug", "Drift Sneakers", "Prism Monitor"]
CATEGORIES = ["Hardware", "Accessories", "Furniture", "Audio", "Wearables", "Office"]
STATUSES = ["Active", "Pending", "Shipped", "Blocked", "Complete"]
PRIORITIES = ["High", "Medium", "Low"]
ACTIONS = ["deployed release", "closed ticket", "merged pull request", "updated billing plan",
           "invited teammate", "exported report", "resolved incident", "archived project"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

DOMAIN_METRICS: dict[str, list[tuple[str, str, str]]] = {
    "analytics_dashboard": [("Active users", "18,420", "+12.4%"), ("Sessions", "64,901", "+4.1%"),
                            ("Conversion", "3.82%", "-0.6%"), ("Avg. latency", "182 ms", "-9.2%")],
    "finance": [("Net balance", "$84,210", "+6.8%"), ("Monthly spend", "$12,940", "-3.1%"),
                ("Invoices due", "17", "+2"), ("Runway", "14 mo", "+1 mo")],
    "task_manager": [("Open tasks", "34", "-5"), ("In progress", "12", "+3"),
                     ("Completed (7d)", "48", "+11"), ("Overdue", "3", "-2")],
    "ecommerce": [("Revenue", "$42,318", "+9.3%"), ("Orders", "1,284", "+5.7%"),
                  ("Avg. order", "$32.95", "+1.2%"), ("Refund rate", "1.4%", "-0.3%")],
    "crm": [("Pipeline", "$1.２M", "+14%"), ("Won this month", "23", "+6"),
            ("Win rate", "31%", "+2pt"), ("Avg. deal", "$8,400", "+3.1%")],
    "fitness": [("Workouts", "18", "+4"), ("Calories", "12,480", "+8%"),
                ("Active minutes", "742", "+62"), ("Streak", "9 days", "+1")],
    "social": [("Followers", "9,241", "+3.4%"), ("Posts", "128", "+12"),
               ("Engagement", "7.1%", "+0.4pt"), ("Mentions", "342", "+28")],
    "generic": [("Total items", "248", "+6"), ("Active", "132", "+4"),
                ("Issues", "9", "-2"), ("Health", "98%", "+1pt")],
}


def seed_data(domain: str, seed: int = 1337) -> dict[str, Any]:
    rng = random.Random(seed)
    metrics = DOMAIN_METRICS.get(domain, DOMAIN_METRICS["generic"])

    series = []
    base = rng.randint(40, 70)
    for i in range(12):
        base = max(12, min(100, base + rng.randint(-11, 14)))
        series.append({"label": MONTHS[i], "value": base})

    series_b = []
    base = rng.randint(20, 45)
    for i in range(12):
        base = max(8, min(92, base + rng.randint(-9, 11)))
        series_b.append({"label": MONTHS[i], "value": base})

    if domain == "ecommerce":
        rows = [{"id": f"#{1000 + i}", "name": rng.choice(PRODUCTS), "status": rng.choice(STATUSES),
                 "amount": f"${rng.randint(19, 480)}.{rng.randint(10, 99)}",
                 "date": f"{rng.randint(1, 28)} {rng.choice(MONTHS)}"} for i in range(10)]
    elif domain in ("crm", "finance"):
        rows = [{"id": f"#{2000 + i}", "name": rng.choice(COMPANIES), "status": rng.choice(STATUSES),
                 "amount": f"${rng.randint(2, 94)},{rng.randint(100, 999)}",
                 "date": f"{rng.randint(1, 28)} {rng.choice(MONTHS)}"} for i in range(10)]
    else:
        rows = [{"id": f"#{3000 + i}", "name": f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                 "status": rng.choice(STATUSES), "amount": f"{rng.randint(2, 98)}%",
                 "date": f"{rng.randint(1, 28)} {rng.choice(MONTHS)}"} for i in range(10)]

    activity = [{"who": f"{rng.choice(FIRST)} {rng.choice(LAST)}", "what": rng.choice(ACTIONS),
                 "when": f"{rng.randint(2, 59)} min ago"} for _ in range(6)]

    tasks = [{"id": f"t{i}", "title": t, "status": rng.choice(["todo", "doing", "done"]),
              "priority": rng.choice(PRIORITIES), "due": f"{rng.randint(1, 28)} {rng.choice(MONTHS)}"}
             for i, t in enumerate([
                 "Draft onboarding flow", "Fix pagination bug", "Review API contract",
                 "Prepare release notes", "Audit colour contrast", "Write integration tests",
                 "Update dependency lockfile", "Refactor billing module"])]

    cards = [{"title": t, "body": b, "tag": g} for t, b, g in [
        ("Realtime insight", "Streaming metrics with sub-second refresh across every workspace.", "Core"),
        ("Granular control", "Role-based permissions down to the individual record.", "Security"),
        ("Built to extend", "Typed APIs, webhooks and a plugin surface for custom flows.", "Platform"),
        ("Audit ready", "Immutable history of every change with one-click export.", "Compliance"),
        ("Fast by default", "Edge-cached delivery keeps interaction under 100 ms.", "Performance"),
        ("Works offline", "Local-first storage syncs as soon as you reconnect.", "Reliability"),
    ]]

    messages = [{"author": "Ava", "text": "Pushed the fix for the sidebar overlap.", "time": "09:14", "me": False},
                {"author": "You", "text": "Nice — can you add a regression test?", "time": "09:15", "me": True},
                {"author": "Ava", "text": "Already in the pipeline run.", "time": "09:16", "me": False}]

    return {"metrics": metrics, "series": series, "series_b": series_b, "rows": rows,
            "activity": activity, "tasks": tasks, "cards": cards, "messages": messages,
            "plans": [("Starter", "$0", ["1 project", "Community support", "1 GB storage"]),
                      ("Team", "$24", ["Unlimited projects", "Priority support", "100 GB storage"]),
                      ("Scale", "$79", ["SSO & SCIM", "Dedicated engineer", "1 TB storage"])],
            "nav": ["Overview", "Reports", "Customers", "Settings"],
            "sidebar": [("Overview", "▣"), ("Analytics", "◧"), ("Records", "☰"), ("Activity", "◉"),
                        ("Team", "◇"), ("Settings", "⚙")]}
