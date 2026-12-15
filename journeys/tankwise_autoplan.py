"""The planner's journey through Tankwise's Auto plan, taken from BRIEF.md ("Done when" and "Hidden tests look for") and
the app's docs/domain.md. It checks the plan on the screen against the live rules; it trusts nothing the feature computes.

It approves a plan and, for a moment, changes one safety rule (and puts it back): run it on a test database only."""
import re

LABEL = re.compile(r"^(\d+[A-Z]+): (?:empty|(CO-\d{2}-\d{5}), (\d+(?:\.\d+)?) m3)$")
LOOSE = re.compile(r"^(\d+[A-Z]+)\b(?:.*?(CO-\d{2}-\d{5})\D+(\d[\d,]*(?:\.\d+)?))?")  # reads a badly named tank too, so later checks go on
HOUR_USD = 200


def journey(t):
    page = t.page

    def login(role):
        r = page.request.post(t.base + "/api/auth/login", data={"email": f"{role}@tankwise.test", "password": "tankwise"})
        return {"authorization": "Bearer " + r.json()["token"]}
    planner, admin = login("planner"), login("admin")
    get = lambda path: page.request.get(t.base + "/api" + path, headers=planner).json()  # noqa: E731

    voyage = next((v for v in (get(f"/voyages/{x['id']}") for x in get("/voyages?status=planned&pageSize=100")["data"]
                               if x["orderCount"] >= 3) if not v["tankLoads"]), None)
    t.need("a planned voyage with orders and no tank loads exists in the test data", voyage)
    tanks = {x["code"]: x for x in get(f"/vessels/{voyage['vesselId']}/tanks")}
    by_id = {x["id"]: x for x in tanks.values()}
    products = {p["id"]: p for p in get("/products?pageSize=200")["data"]}

    def rules():
        compat = {(r["previousCategory"], r["nextCategory"]): r for r in get("/rules/compatibility")}
        adj = {frozenset((r["categoryA"], r["categoryB"])): r["canBeAdjacent"] for r in get("/rules/adjacency")}
        return compat, adj

    def order(ref):
        return next((o for o in get(f"/orders?q={ref}")["data"] if o["reference"] == ref), None)

    def clash(a, b, adj):
        pa, pb = products[a["productId"]], products[b["productId"]]
        for x, y in ((pa, pb), (pb, pa)):
            if x["needsHeating"] and (y["heatSensitive"] or y["categoryCode"] == "solvent"):
                return f"heated {x['name']} next to {y['name']}"
        if adj.get(frozenset((pa["categoryCode"], pb["categoryCode"]))) is False:
            return f"{pa['categoryCode']} next to {pb['categoryCode']} is forbidden"
        return ""

    def tank_fault(tank, o, compat):
        p, last = products[o["productId"]], tank["lastCargo"]
        if not tank["inService"]:
            return "the tank is out of service"
        if tank["coatingCode"] not in p["allowedCoatings"]:
            return f"{p['name']} does not accept coating {tank['coatingCode']}"
        if p["needsHeating"] and not tank["heatingAvailable"]:
            return f"{p['name']} needs heating and the tank has none"
        if last and not compat[last["categoryCode"], p["categoryCode"]]["allowed"]:
            return f"{p['categoryCode']} may not follow {last['categoryCode']}"
        return ""

    def wash(tank, o, compat):
        if not tank["lastCargo"]:
            return 0
        r = compat[tank["lastCargo"]["categoryCode"], products[o["productId"]]["categoryCode"]]
        return r["cleaningCostUsd"] + r["cleaningHours"] * HOUR_USD

    def faults(plan, compat, adj):
        out, carried = [], {}
        for code, (o, vol) in plan.items():
            tank = tanks[code]
            why = tank_fault(tank, o, compat)
            if why:
                out.append(f"{code}: {why}")
            if vol > tank["capacityM3"]:
                out.append(f"{code}: {vol} m3 in a tank of {tank['capacityM3']} m3")
            carried[o["reference"]] = carried.get(o["reference"], 0) + vol
            for nid in tank["adjacentTankIds"]:
                n = by_id[nid]["code"]
                if n in plan and n > code and clash(o, plan[n][0], adj):
                    out.append(f"{code} and {n}: {clash(o, plan[n][0], adj)}")
        for ref, vol in carried.items():
            if vol > order(ref)["volumeM3"] + 0.5:
                out.append(f"{ref}: {vol} m3 planned, the order is only {order(ref)['volumeM3']} m3")
        return out

    def earns(plan, compat):
        return sum(vol * o["freightRateUsdPerM3"] - wash(tanks[c], o, compat) for c, (o, vol) in plan.items())

    def simple_plan(orders, compat, adj):
        """A plain fill-the-next-best-tank planner: a real optimiser must not earn clearly less than this."""
        plan, left = {}, {o["reference"]: o["volumeM3"] for o in orders}
        while True:
            best = None
            for code, tank in tanks.items():
                if code in plan:
                    continue
                for o in orders:
                    vol = min(left[o["reference"]], tank["capacityM3"])
                    gain = vol * o["freightRateUsdPerM3"] - (wash(tank, o, compat) if vol and not tank_fault(tank, o, compat) else 0)
                    if vol <= 0 or gain <= 0 or tank_fault(tank, o, compat) or (best and gain <= best[0]):
                        continue
                    if any(by_id[n]["code"] in plan and clash(o, plan[by_id[n]["code"]][0], adj) for n in tank["adjacentTankIds"]):
                        continue
                    best = (gain, code, o, vol)
            if not best:
                return plan
            _, code, o, vol = best
            plan[code] = (o, vol)
            left[o["reference"]] -= vol

    # -- 1. the voyage page is whole, and has the tab
    def open_page():
        page.goto(f"{t.base}/voyages/{voyage['id']}", wait_until="networkidle")
        page.get_by_role("heading", name=voyage["voyageNumber"]).first.wait_for()  # the data arrives after the page itself
        page.wait_for_timeout(500)
    open_page()
    text = page.inner_text("body")
    missing = [s for s in ("Port calls", "Manifests", "Orders on this voyage") if s not in text]
    t.check("the voyage page still shows its existing sections", not missing, f"missing: {', '.join(missing)}")
    tab = page.get_by_role("tab", name="Auto plan")
    t.need("the voyage page has an 'Auto plan' tab", tab.count() == 1, "no element with role tab and that name")
    tab.click()
    panel = page.get_by_role("tabpanel").filter(visible=True).last
    page.wait_for_load_state("networkidle")

    # -- 2. choose orders, one click
    boxes = panel.get_by_role("checkbox")
    try:
        boxes.first.wait_for(timeout=10000)
    except Exception:
        pass
    t.need("the planner can choose orders (checkboxes) in the Auto plan tab", boxes.count() > 0,
           "no checkbox appears. The tab shows: " + panel.inner_text()[:200])
    t.check("each order is shown by its reference (CO-26-...)", re.search(r"CO-\d{2}-\d{5}", panel.inner_text()),
            "a planner cannot tell the orders apart. The tab shows: " + panel.inner_text()[:200])
    if not any(boxes.nth(i).is_checked() for i in range(min(4, boxes.count()))):
        for i in range(min(4, boxes.count())):
            boxes.nth(i).click()
    button = panel.get_by_role("button", name="Generate plan")
    t.need("there is a 'Generate plan' button", button.count() == 1)

    def generate():
        button.click()
        page.wait_for_timeout(1500)
        page.wait_for_load_state("networkidle")
        return drawing()

    def drawing():
        found, bad = {}, []
        for label in panel.locator("[aria-label]").evaluate_all("els => els.map(e => e.getAttribute('aria-label'))"):
            m = LOOSE.match(label)
            if m:
                found[m.group(1)] = (m.group(2), float((m.group(3) or "0").replace(",", "")))
                if not LABEL.match(label):
                    bad.append(label)
        return found, bad

    found, bad = generate()
    t.check("every tank is named like '3P: CO-26-00123, 1200 m3' or '3P: empty'", found and not bad,
            f"wrong names: {bad[:3]}" if bad else "no tank drawing with such names appears after Generate plan. The tab shows: "
            + panel.inner_text()[:200])
    t.check("the drawing shows every real tank of the ship", set(found) == set(tanks),
            f"the ship has {sorted(tanks)}, the drawing names {sorted(found)}")
    unknown = [c for c in found if c not in tanks]

    def read(found):
        return {c: (order(ref), vol) for c, (ref, vol) in found.items() if ref and c in tanks}
    plan = read(found)
    t.need("the plan puts cargo in real tanks", plan and not unknown, "no tank holds cargo after Generate plan")

    # -- 3. safe and worth the most, by the rules as they stand now
    compat, adj = rules()
    broken = faults(plan, compat, adj)
    t.check("the plan breaks no safety rule", not broken, "; ".join(broken[:5]))
    orders = list({o["reference"]: o for o, _ in plan.values()}.values())
    simple, mine = earns(simple_plan(orders, compat, adj), compat), earns(plan, compat)
    t.check("the plan earns at least what a simple planner gets from the same orders", mine >= simple * 0.98,
            f"it earns ${mine:,.0f} net; a simple safe plan earns ${simple:,.0f}")
    t.check("there is a 'Plan summary' section", "plan summary" in panel.inner_text().lower())
    shown = [float(x.replace(",", "")) for x in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)", panel.inner_text())]
    t.check("the summary shows the real net revenue (freight - cleaning - cleaning hours x $200)",
            any(abs(x - mine) <= max(1, abs(mine) * 0.001) for x in shown),
            f"the plan on the drawing earns ${mine:,.0f} net; the tab shows {shown[:8]}")

    # -- 4. rules "as they stand at that moment": forbid a pair the plan uses, plan again, put the rule back
    pair = next(((products[plan[c][0]["productId"]]["categoryCode"], products[plan[by_id[n]["code"]][0]["productId"]]["categoryCode"])
                 for c in plan for n in tanks[c]["adjacentTankIds"] if by_id[n]["code"] in plan
                 and products[plan[by_id[n]["code"]][0]["productId"]]["categoryCode"]
                 != products[plan[c][0]["productId"]]["categoryCode"]), None)
    if pair:
        rule = next(r for r in get("/rules/adjacency") if {r["categoryA"], r["categoryB"]} == set(pair))
        url = f"{t.base}/api/rules/adjacency/{rule['categoryA']}/{rule['categoryB']}"
        put = lambda ok: page.request.put(url, headers=admin, data={"canBeAdjacent": ok, "reason": rule["reason"]})  # noqa: E731
        try:
            t.need("an admin can change a safety rule", put(False).ok)
            again = faults(read(generate()[0]), *rules())
        finally:
            put(True)
        t.check("a new plan follows a safety rule an admin has just changed", not again, "; ".join(again[:4]))
        plan = read(generate()[0])

    # -- 5. edit and approve
    controls = panel.locator("select, [role=combobox]").count() + panel.get_by_role(
        "button", name=re.compile(r"edit|move|remove|clear|reassign|swap", re.I)).count()
    t.check("the planner can edit the plan", controls > 0, "no edit, move, remove or tank selection control appears with the plan")
    approve = panel.get_by_role("button", name="Approve plan")
    t.need("there is an 'Approve plan' button, and a safe plan can be approved", approve.count() == 1 and approve.is_enabled(),
           "missing or disabled")
    approve.click()
    page.wait_for_timeout(1500)
    open_page()
    tanks_with_cargo = lambda: sum(1 for x in page.locator("[aria-label]").evaluate_all(  # noqa: E731
        "els => els.map(e => e.getAttribute('aria-label'))") if (LOOSE.match(x) or [0, 0, 0])[2])
    kept = tanks_with_cargo()
    if not kept:
        tab.click()
        page.wait_for_timeout(1500)
        kept = tanks_with_cargo()
    t.check("the approved plan is still there after reloading the page", kept >= len(plan),
            f"{len(plan)} tanks were filled, {kept} show cargo after a reload")
